"""``autoeval-environment`` 命令行：按 ``autoeval.environment.v1`` 输出 JSON 信封。

stdout 只写一份 JSON；人读诊断写 stderr。失败时使用非零退出码，
错误码供平台区分协议、场景、架构、运行时、资产、冻结身份与 owner 问题。
"""

from __future__ import annotations

import argparse
import os
import platform
from pathlib import Path

from .assets import (
    check_asset,
    docker_command,
    get_asset,
    list_assets,
    parse_asset_ref,
    prepare_asset,
)
from .descriptor import RUNTIME_IDENTITY_FIELDS, normalize_arch
from .install import HostAssetInstall, check_install, import_image
from .protocol import (
    NODE_PROTOCOL_VERSION,
    PROTOCOL,
    ContractError,
    ErrorCode,
    diagnose,
    emit,
    fail_envelope,
    ok_envelope,
    require_protocol,
)
from .release import publish_release, verify_release
from .signature import signature_verifier
from .scenarios import (
    MIN_NODE_PROTOCOL_VERSION,
    get_scenario,
    list_scenarios,
    resolve_runtime,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autoeval-environment",
        description="按 autoeval.environment.v1 提供场景运行时描述与节点能力查询",
    )
    parser.add_argument(
        "--protocol",
        default=PROTOCOL,
        help=f"协议版本，默认 {PROTOCOL}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("handshake", help="输出节点协议、架构与已注册场景")

    describe = subparsers.add_parser("describe", help="输出场景运行时描述")
    describe.add_argument("--tool", required=True)
    describe.add_argument("--scenario", required=True)
    describe.add_argument("--arch", help="目标架构，缺省用当前主机架构")
    describe.add_argument("--runtime-version", help="覆盖场景默认运行时版本")

    scenarios = subparsers.add_parser("scenarios", help="列出已注册场景")
    scenarios.add_argument("--tool", help="只列出指定工具的场景")

    release = subparsers.add_parser("release", help="发布归档核验与索引登记")
    release_sub = release.add_subparsers(dest="release_command", required=True)
    verify = release_sub.add_parser("verify", help="核验单架构发布目录")
    verify.add_argument("--release-dir", required=True)
    verify.add_argument("--manifest-sha256", help="预期清单摘要")
    verify.add_argument(
        "--public-key",
        help="受信 Ed25519 公钥（hex/base64 或文件路径）；缺省读取 AE_RELEASE_PUBLIC_KEY",
    )
    publish = release_sub.add_parser("publish", help="核验后登记到发布索引")
    publish.add_argument("--release-dir", required=True)
    publish.add_argument("--index", required=True, help="index.json 路径")
    publish.add_argument("--manifest-sha256", help="预期清单摘要")
    publish.add_argument(
        "--public-key",
        help="受信 Ed25519 公钥（hex/base64 或文件路径）；缺省读取 AE_RELEASE_PUBLIC_KEY",
    )

    env = subparsers.add_parser("env", help="宿主机镜像导入与安装校验")
    env_sub = env.add_subparsers(dest="env_command", required=True)
    env_import = env_sub.add_parser("import", help="docker load 指定归档并复核镜像身份")
    env_import.add_argument("--archive", required=True, help="镜像归档路径")
    env_import.add_argument("--image-id", required=True, help="清单记录的完整镜像身份")
    env_import.add_argument("--manifest-sha256", help="预期清单摘要，仅用于回执")
    for name, text in (
        ("inspect", "只读核对目标机镜像与辅助资产是否就绪"),
        ("check-install", "核对镜像并落盘宿主机辅助资产"),
    ):
        item = env_sub.add_parser(name, help=text)
        item.add_argument("--image-id", required=True, help="清单记录的完整镜像身份")
        item.add_argument("--manifest-sha256", help="预期清单摘要，仅用于回执")
        item.add_argument("--host-assets-archive", help="host-assets.tar.zst 本地路径")
        item.add_argument("--host-assets-target-dir", help="辅助资产落盘目录")
        item.add_argument("--host-assets-sha256", help="辅助资产归档摘要")
        item.add_argument("--asset-key", help="辅助资产逻辑键")
        item.add_argument("--asset-version", help="辅助资产版本")
        item.add_argument(
            "--host-assets-allowed-root",
            help="辅助资产 target_dir 必须位于该绝对路径下（可选）",
        )

    assets = subparsers.add_parser("assets", help="数据集资产目录、就绪检查与准备")
    assets_sub = assets.add_subparsers(dest="assets_command", required=True)
    assets_list = assets_sub.add_parser("list", help="列出已登记的数据集资产")
    assets_list.add_argument("--tool", help="只列出指定工具的资产")
    assets_list.add_argument("--scenario", help="只列出指定场景的资产")
    for name, text in (
        ("check", "只读核对数据集资产的文件、目录与 case 镜像"),
        ("prepare", "复验通过后写入节点标记并返回回执"),
    ):
        item = assets_sub.add_parser(name, help=text)
        item.add_argument(
            "--dataset",
            required=True,
            help="tool/scenario/dataset_key[@dataset_version]",
        )
        item.add_argument(
            "--bind",
            action="append",
            default=[],
            metavar="NAME=PATH",
            help="逻辑绑定到节点绝对路径，可重复",
        )
        item.add_argument("--arch", help="目标架构，缺省用资产声明的首个架构")
        item.add_argument("--docker-socket", help="用私有 daemon socket 核对 case 镜像")
        item.add_argument("--workdir", help="节点工作目录，用于展开 {workdir} 绑定模板")
        item.add_argument("--case-limit", type=int, default=200, help="单次核对 case 上限")
        if name == "prepare":
            item.add_argument("--force", action="store_true", help="忽略既有标记重新复验")
    return parser


def detect_arch() -> str | None:
    try:
        return normalize_arch(platform.machine())
    except ContractError:
        return None


def _host_asset_args(args: argparse.Namespace) -> HostAssetInstall | None:
    """辅助资产参数要么全给，要么全不给；半份声明直接拒绝。"""
    values = {
        "archive": args.host_assets_archive,
        "target_dir": args.host_assets_target_dir,
        "sha256": args.host_assets_sha256,
        "asset_key": args.asset_key,
        "asset_version": args.asset_version,
    }
    provided = {key: value for key, value in values.items() if value}
    if not provided:
        return None
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"宿主机辅助资产参数不完整，缺少: {', '.join(missing)}",
            {"missing": missing},
        )
    return HostAssetInstall(
        **values, allowed_root=getattr(args, "host_assets_allowed_root", None)
    ).validate()


def _bindings(values: list[str]) -> dict[str, str]:
    """``--bind name=path`` 转为绑定映射；格式错误直接拒绝。"""
    resolved: dict[str, str] = {}
    for item in values:
        name, sep, path = str(item).partition("=")
        if not sep or not name.strip() or not path.strip():
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"绑定参数必须是 name=path: {item!r}",
                {"value": item},
            )
        resolved[name.strip()] = path.strip()
    return resolved


def _asset_command(args: argparse.Namespace) -> tuple[dict, list[str]]:
    if args.assets_command == "list":
        return (
            {
                "assets": [
                    asset.to_dict()
                    for asset in list_assets(args.tool, args.scenario)
                ]
            },
            [],
        )
    tool, scenario, dataset_key, dataset_version = parse_asset_ref(args.dataset)
    asset = get_asset(tool, scenario, dataset_key, dataset_version)
    bindings = _bindings(args.bind)
    docker = docker_command(args.docker_socket)
    arch = normalize_arch(args.arch) if args.arch else None
    if args.assets_command == "check":
        return (
            check_asset(
                asset,
                bindings,
                arch=arch,
                docker=docker,
                case_limit=args.case_limit,
                workdir=args.workdir,
            ),
            [],
        )
    return (
        prepare_asset(
            asset,
            bindings,
            arch=arch,
            force=args.force,
            docker=docker,
            case_limit=args.case_limit,
            workdir=args.workdir,
        ),
        [],
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        require_protocol(args.protocol)
        data, warnings = _dispatch(args)
    except ContractError as exc:
        emit(fail_envelope(exc))
        diagnose(exc.message)
        return exc.exit_code

    emit(ok_envelope(data, warnings))
    return 0


def _release_verifier(args: argparse.Namespace):
    """发布核验必须提供受信公钥，未配置时直接拒绝。"""
    value = args.public_key or os.environ.get("AE_RELEASE_PUBLIC_KEY")
    if not str(value or "").strip():
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            "未配置受信公钥：请传 --public-key 或设置 AE_RELEASE_PUBLIC_KEY",
            {"field": "public_key"},
        )
    return signature_verifier(value)


def _dispatch(args: argparse.Namespace) -> tuple[dict, list[str]]:
    if args.command == "handshake":
        arch = detect_arch()
        warnings = [] if arch else ["无法识别当前主机架构，请显式指定架构"]
        return (
            {
                "protocols": [PROTOCOL],
                "node_protocol_version": NODE_PROTOCOL_VERSION,
                "min_node_protocol_version": MIN_NODE_PROTOCOL_VERSION,
                "arch": arch,
                "scenarios": [scenario.key for scenario in list_scenarios()],
            },
            warnings,
        )

    if args.command == "scenarios":
        return (
            {
                "scenarios": [
                    scenario.to_dict() for scenario in list_scenarios(args.tool)
                ]
            },
            [],
        )

    if args.command == "describe":
        scenario = get_scenario(args.tool, args.scenario)
        arch = normalize_arch(args.arch) if args.arch else detect_arch()
        if arch is None:
            raise ContractError(
                ErrorCode.ARCH_UNSUPPORTED,
                "无法识别当前主机架构，请显式传 --arch",
                {"supported": list(scenario.architectures)},
            )
        runtime = resolve_runtime(
            args.tool, args.scenario, arch, runtime_version=args.runtime_version
        )
        return (
            {
                "scenario": scenario.to_dict(),
                "runtime": runtime,
                "required_identity_fields": list(RUNTIME_IDENTITY_FIELDS),
                "descriptor_protocol": PROTOCOL,
            },
            [],
        )

    if args.command == "release":
        release_dir = Path(args.release_dir)
        verifier = _release_verifier(args)
        if args.release_command == "verify":
            return (
                verify_release(
                    release_dir,
                    expected_manifest_sha256=args.manifest_sha256,
                    signature_verifier=verifier,
                ),
                [],
            )
        return (
            publish_release(
                release_dir,
                Path(args.index),
                expected_manifest_sha256=args.manifest_sha256,
                signature_verifier=verifier,
            ),
            [],
        )

    if args.command == "env":
        if args.env_command == "import":
            return (
                import_image(
                    Path(args.archive),
                    args.image_id,
                    manifest_sha256=args.manifest_sha256,
                ),
                [],
            )
        host_assets = _host_asset_args(args)
        if args.env_command == "inspect":
            return (
                check_install(
                    args.image_id,
                    host_assets=host_assets,
                    extractor=None,
                    manifest_sha256=args.manifest_sha256,
                ),
                [],
            )
        return (
            check_install(
                args.image_id,
                host_assets=host_assets,
                manifest_sha256=args.manifest_sha256,
            ),
            [],
        )

    if args.command == "assets":
        return _asset_command(args)

    raise ContractError(
        ErrorCode.INVALID_REQUEST,
        f"未知命令: {args.command}",
        {"command": args.command},
    )


if __name__ == "__main__":
    raise SystemExit(main())
