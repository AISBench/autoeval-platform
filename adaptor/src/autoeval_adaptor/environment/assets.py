"""数据集资产定义、节点就绪检查与准备回执。

数据集资源独立于 Runtime 发布：``tool/scenario/dataset_key/dataset_version`` 一条定义，
记录上游版本、节点目录布局（逻辑绑定 → 绝对路径）、必检文件的大小与 SHA-256、
目录最小条目数，以及 ``case_id → 镜像引用及预期身份`` 映射。``harbor_agent`` 的任务树
与 case 镜像、``llm_accuracy`` 的数据文件与附件都由这类定义描述。

对应 ``autoeval-environment assets list/check/prepare``：

- ``check`` 只读，返回逐项结论与问题清单；
- ``prepare`` 复验通过后在主绑定目录写入 ``.autoeval-asset.json`` 标记并返回回执，
  已有标记且摘要一致时直接跳过（零下载）；
- 缺失来源、架构不支持或未登记可用来源时返回可定位错误。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .descriptor import normalize_arch
from .image_identity import (
    actual_image_id,
    image_identity_matches,
    inspect_document,
)
from .install import Runner, file_sha256, run_command
from .protocol import ContractError, ErrorCode, sha256_hex

ASSET_MARKER = ".autoeval-asset.json"
DATA_DIR = Path(__file__).with_name("data")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_KEY_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")

DockerCommand = tuple[str, ...]


def _tail(raw: bytes, limit: int = 400) -> str:
    return raw.decode("utf-8", "replace").strip()[-limit:]


def _require_absolute(value: str, field: str) -> str:
    """节点路径必须绝对且不含 ``..``；POSIX 与本地绝对路径都接受（测试在 Windows 上跑）。"""
    text = str(value or "")
    posix = PurePosixPath(text)
    ok_posix = posix.is_absolute() and str(posix) == text and ".." not in posix.parts
    ok_native = Path(text).is_absolute() and ".." not in Path(text).parts
    if not (ok_posix or ok_native):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"{field} 必须是规范化的绝对路径",
            {"field": field, "value": value},
        )
    return value


@dataclass(frozen=True)
class Binding:
    """逻辑绑定：``{workdir}/...`` 为节点可写模板，也可由调用方覆盖为绝对路径。"""

    name: str
    default_path: str

    @property
    def templated(self) -> bool:
        return self.default_path.startswith("{workdir}/")

    def validate(self) -> Binding:
        if not _KEY_RE.fullmatch(self.name or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"绑定名非法: {self.name!r}",
                {"field": "bindings.name", "value": self.name},
            )
        if self.templated:
            relative = PurePosixPath(self.default_path[len("{workdir}/") :])
            if relative.is_absolute() or ".." in relative.parts or not str(relative):
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"绑定模板必须是 {{workdir}}/ 下的相对路径: {self.default_path}",
                    {"field": f"bindings.{self.name}.default_path"},
                )
        else:
            _require_absolute(self.default_path, f"bindings.{self.name}.default_path")
        return self

    def resolve(self, workdir: str | None) -> str:
        if not self.templated:
            return self.default_path
        if not workdir:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"绑定 {self.name} 需要节点工作目录（--workdir）才能展开",
                {"field": f"bindings.{self.name}", "template": self.default_path},
            )
        return f"{workdir.rstrip('/')}/{self.default_path[len('{workdir}/') :]}"

    def to_dict(self) -> dict:
        return {"name": self.name, "default_path": self.default_path}


@dataclass(frozen=True)
class Archive:
    """按绑定分发的资产包：部署时下载、传输并解包到该绑定目录。"""

    binding: str
    object: str
    size: int
    sha256: str

    def validate(self) -> Archive:
        if not (self.object or "").strip():
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "资产包缺少对象名",
                {"binding": self.binding},
            )
        if not _SHA256_RE.fullmatch(self.sha256 or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"资产包 {self.object} 的摘要非法",
                {"field": "archives.sha256", "value": self.sha256},
            )
        if int(self.size) <= 0:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"资产包 {self.object} 的大小非法",
                {"field": "archives.size", "value": self.size},
            )
        return self

    def to_dict(self) -> dict:
        return {
            "binding": self.binding,
            "object": self.object,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class AssetFile:
    """资产内必检文件：相对绑定路径、大小与摘要。"""

    binding: str
    path: str
    size: int
    sha256: str

    def validate(self) -> AssetFile:
        relative = PurePosixPath(self.path or "")
        if not self.path or relative.is_absolute() or ".." in relative.parts:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"资产文件路径必须是相对路径: {self.path!r}",
                {"field": "files.path", "value": self.path},
            )
        if not _SHA256_RE.fullmatch(self.sha256 or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"资产文件 {self.path} 的摘要非法",
                {"field": "files.sha256", "value": self.sha256},
            )
        if int(self.size) < 0:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"资产文件 {self.path} 的大小非法",
                {"field": "files.size", "value": self.size},
            )
        return self

    def to_dict(self) -> dict:
        return {
            "binding": self.binding,
            "path": self.path,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class AssetDirectory:
    """资产内必检目录：只要求存在且条目数不少于声明值。"""

    binding: str
    path: str
    min_entries: int

    def to_dict(self) -> dict:
        return {
            "binding": self.binding,
            "path": self.path,
            "min_entries": self.min_entries,
        }


@dataclass(frozen=True)
class CaseImage:
    """单个 case 需要的镜像引用与预期完整身份。"""

    case_id: str
    reference: str
    image_id: str

    def validate(self) -> CaseImage:
        if not (self.case_id or "").strip() or not (self.reference or "").strip():
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "case 映射缺少 case_id 或镜像引用",
                {"case_id": self.case_id, "reference": self.reference},
            )
        if not _DIGEST_RE.fullmatch(self.image_id or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"case {self.case_id} 的镜像身份必须是 sha256 摘要",
                {"case_id": self.case_id, "image_id": self.image_id},
            )
        return self

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "reference": self.reference,
            "image_id": self.image_id,
        }


@dataclass(frozen=True)
class DatasetAsset:
    tool: str
    scenario: str
    dataset_key: str
    dataset_version: str
    architectures: tuple[str, ...]
    bindings: tuple[Binding, ...]
    files: tuple[AssetFile, ...] = ()
    directories: tuple[AssetDirectory, ...] = ()
    cases: tuple[CaseImage, ...] = ()
    archives: tuple[Archive, ...] = ()
    loader: str = ""
    source: str = ""
    available: bool = True
    unavailable_reason: str = ""

    @property
    def key(self) -> str:
        return f"{self.tool}/{self.scenario}/{self.dataset_key}@{self.dataset_version}"

    @property
    def primary_binding(self) -> str:
        return self.bindings[0].name

    def validate(self) -> DatasetAsset:
        for field in ("tool", "scenario"):
            if not _KEY_RE.fullmatch(getattr(self, field) or ""):
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"{field} 非法: {getattr(self, field)!r}",
                    {"field": field},
                )
        if not _KEY_RE.fullmatch(self.dataset_key or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"dataset_key 非法: {self.dataset_key!r}",
                {"field": "dataset_key", "value": self.dataset_key},
            )
        if not _VERSION_RE.fullmatch(self.dataset_version or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"dataset_version 非法: {self.dataset_version!r}",
                {"field": "dataset_version", "value": self.dataset_version},
            )
        if not self.bindings:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "数据集资产至少需要一个绑定",
                {"dataset_key": self.dataset_key},
            )
        names = {binding.name for binding in self.bindings}
        if len(names) != len(self.bindings):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "绑定名不可重复",
                {"bindings": sorted(names)},
            )
        for binding in self.bindings:
            binding.validate()
        for item in self.files:
            item.validate()
            if item.binding not in names:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"资产文件引用了未声明的绑定: {item.binding}",
                    {"dataset_key": self.dataset_key, "binding": item.binding},
                )
        for archive in self.archives:
            archive.validate()
            if archive.binding not in names:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"资产包引用了未声明的绑定: {archive.binding}",
                    {"dataset_key": self.dataset_key, "binding": archive.binding},
                )
        for directory in self.directories:
            if directory.binding not in names:
                raise ContractError(
                    ErrorCode.INVALID_REQUEST,
                    f"资产目录引用了未声明的绑定: {directory.binding}",
                    {"dataset_key": self.dataset_key, "binding": directory.binding},
                )
        for case in self.cases:
            case.validate()
        if not self.architectures:
            raise ContractError(
                ErrorCode.ARCH_UNSUPPORTED,
                "数据集资产必须声明支持架构",
                {"dataset_key": self.dataset_key},
            )
        for arch in self.architectures:
            if normalize_arch(arch) != arch:
                raise ContractError(
                    ErrorCode.ARCH_UNSUPPORTED,
                    f"架构写法必须规范化: {arch}",
                    {"dataset_key": self.dataset_key, "arch": arch},
                )
        if not self.available and not self.unavailable_reason:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "不可用资产必须给出原因",
                {"dataset_key": self.dataset_key},
            )
        return self

    def fingerprint(self) -> dict:
        """资产内容身份：不含节点路径与可用性状态，改路径不影响已登记摘要。"""
        return {
            "tool": self.tool,
            "scenario": self.scenario,
            "dataset_key": self.dataset_key,
            "dataset_version": self.dataset_version,
            "architectures": list(self.architectures),
            "loader": self.loader,
            "source": self.source,
            "bindings": [binding.name for binding in self.bindings],
            "files": [item.to_dict() for item in self.files],
            "directories": [item.to_dict() for item in self.directories],
            "cases": [item.to_dict() for item in self.cases],
            "archives": [item.to_dict() for item in self.archives],
        }

    def manifest_sha256(self) -> str:
        return sha256_hex(self.fingerprint())

    def default_bindings(self) -> dict[str, str]:
        return {binding.name: binding.default_path for binding in self.bindings}

    def case_index(self) -> dict[str, CaseImage]:
        return {case.case_id: case for case in self.cases}

    def to_dict(self) -> dict:
        """平台可读的资产目录条目；``manifest_sha256`` 锁定内容身份。"""
        return {
            "tool": self.tool,
            "scenario": self.scenario,
            "dataset_key": self.dataset_key,
            "dataset_version": self.dataset_version,
            "manifest_sha256": self.manifest_sha256(),
            "architectures": list(self.architectures),
            "bindings": [binding.to_dict() for binding in self.bindings],
            "files": [item.to_dict() for item in self.files],
            "directories": [item.to_dict() for item in self.directories],
            "cases": [item.to_dict() for item in self.cases],
            "archives": [item.to_dict() for item in self.archives],
            "case_count": len(self.cases),
            "file_count": len(self.files),
            "loader": self.loader,
            "source": self.source,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason or None,
        }


def _load_deepswe_cases() -> tuple[CaseImage, ...]:
    payload = json.loads((DATA_DIR / "deepswe_cases.json").read_text(encoding="utf-8"))
    return tuple(
        CaseImage(
            case_id=str(item["case_id"]),
            reference=str(item["reference"]),
            image_id=str(item["image_id"]),
        )
        for item in payload
    )


def _definitions() -> tuple[DatasetAsset, ...]:
    return (
        DatasetAsset(
            tool="ais_bench",
            scenario="llm_accuracy",
            dataset_key="gpqa",
            dataset_version="smoke-v1",
            architectures=("x86_64", "aarch64"),
            bindings=(
                Binding("root", "{workdir}/assets/llm_accuracy/gpqa/smoke-v1"),
            ),
            files=(
                AssetFile(
                    binding="root",
                    path="gpqa_diamond.csv",
                    size=126,
                    sha256="1d44f4f6d0c37d25ab3b6ebb10ce29f8a29285f1fa800664f8c4bb634683ce65",
                ),
            ),
            archives=(
                Archive(
                    "root",
                    "data.tar.zst",
                    477,
                    "e170cce583b5750de8391d3e4c6f5313831fffe9fdf78cf90e61f3f3cea79644",
                ),
            ),
            loader="llm_accuracy: ais_bench/datasets/gpqa/gpqa_diamond.csv",
            source="内部 smoke 夹具（GPQA Diamond 子集，7 个空前置列沿用上游布局）",
        ),
        DatasetAsset(
            tool="ais_bench",
            scenario="llm_accuracy",
            dataset_key="mmmu_pro",
            dataset_version="smoke-v1",
            architectures=("x86_64", "aarch64"),
            bindings=(
                Binding("root", "{workdir}/assets/llm_accuracy/mmmu_pro/smoke-v1"),
                Binding(
                    "images", "{workdir}/assets/llm_accuracy/mmmu_pro/smoke-v1/img"
                ),
            ),
            files=(
                AssetFile(
                    binding="root",
                    path="MMMU_Pro_10c.tsv",
                    size=241,
                    sha256="cc0cce32bc47d99301f201fab5fcd1e31f2513be0183195d93dab8dbf084ed4e",
                ),
                AssetFile(
                    binding="images",
                    path="case1.png",
                    size=70,
                    sha256="c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77",
                ),
                AssetFile(
                    binding="images",
                    path="case2.png",
                    size=70,
                    sha256="c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77",
                ),
            ),
            archives=(
                Archive(
                    "root",
                    "root.tar.zst",
                    717,
                    "4fb820b26bcf6e09aec16c3d3a3e4352e5c6db4b6bfd2fe96225c8e9531eee68",
                ),
                Archive(
                    "images",
                    "images.tar.zst",
                    212,
                    "d79106c02c56d06d458fe1a50c68f2683258b07a248c6659ff650efdd00c89b1",
                ),
            ),
            loader="llm_accuracy: ais_bench/datasets/MMMU_Pro/MMMU_Pro_10c.tsv，image_path 指向挂载后的 img 目录",
            source="内部 smoke 夹具（MMMU-Pro 视觉子集，含 2 张附件图）",
        ),
        DatasetAsset(
            tool="ais_bench",
            scenario="harbor_agent",
            dataset_key="deepswe",
            dataset_version="0b9fabb",
            # case 镜像只构建了 amd64，其它架构必须明确阻塞
            architectures=("x86_64",),
            bindings=(
                Binding(
                    "tasks",
                    "{workdir}/assets/harbor_agent/deepswe/0b9fabb/tasks",
                ),
            ),
            directories=(
                AssetDirectory(binding="tasks", path=".", min_entries=113),
            ),
            cases=_load_deepswe_cases(),
            archives=(
                Archive(
                    "tasks",
                    "data.tar.zst",
                    3039890,
                    "33bd8f06c917dc4e3a178065cdc873c2719e8c97d56ec9bbe7ddf3815f014015",
                ),
            ),
            loader="harbor_agent: 任务树 tasks/<case_id>/task.toml，case 镜像按 environment.docker_image 引用",
            source="datasets/deep-swe@0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea，case 镜像来自 public.ecr.aws/d3j8x8q7/swe-bench-202605",
        ),
        # Pier 与 Harbor 共用同一份 DeepSWE 任务树；case 镜像同样只有 amd64。
        DatasetAsset(
            tool="pier",
            scenario="pier_agent",
            dataset_key="deepswe",
            dataset_version="0b9fabb",
            architectures=("x86_64",),
            bindings=(
                Binding(
                    "tasks",
                    "{workdir}/assets/pier_agent/deepswe/0b9fabb/tasks",
                ),
            ),
            directories=(
                AssetDirectory(binding="tasks", path=".", min_entries=113),
            ),
            cases=_load_deepswe_cases(),
            archives=(
                Archive(
                    "tasks",
                    "data.tar.zst",
                    3039890,
                    "33bd8f06c917dc4e3a178065cdc873c2719e8c97d56ec9bbe7ddf3815f014015",
                ),
            ),
            loader="pier_agent: 任务树 tasks/<case_id>/task.toml，case 镜像按 task.toml 引用",
            source="datasets/deep-swe@0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea，与 harbor_agent 资产同字节",
        ),
        DatasetAsset(
            tool="ais_bench",
            scenario="harbor_agent",
            dataset_key="automation_bench",
            dataset_version="latest",
            architectures=("x86_64",),
            bindings=(
                Binding(
                    "tasks",
                    "{workdir}/assets/harbor_agent/automation_bench/latest/tasks",
                ),
            ),
            loader="harbor_agent: 任务树 task.toml（与 DeepSWE 同构）",
            source="未登记",
            available=False,
            unavailable_reason="未找到可信的数据与 case 清单来源（上游版本、摘要与镜像身份均未固定），暂不支持准备",
        ),
    )


def _catalog() -> tuple[DatasetAsset, ...]:
    return tuple(item.validate() for item in _definitions())


ASSETS: tuple[DatasetAsset, ...] = _catalog()


def list_assets(tool: str | None = None, scenario: str | None = None) -> tuple[DatasetAsset, ...]:
    return tuple(
        asset
        for asset in ASSETS
        if (tool is None or asset.tool == tool)
        and (scenario is None or asset.scenario == scenario)
    )


def get_asset(
    tool: str, scenario: str, dataset_key: str, dataset_version: str | None = None
) -> DatasetAsset:
    candidates = [asset for asset in list_assets(tool, scenario) if asset.dataset_key == dataset_key]
    if not candidates:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            f"{tool}/{scenario} 没有登记数据集 {dataset_key}",
            {
                "tool": tool,
                "scenario": scenario,
                "dataset_key": dataset_key,
                "known": sorted(asset.key for asset in list_assets(tool, scenario)),
            },
        )
    if dataset_version:
        matched = [asset for asset in candidates if asset.dataset_version == dataset_version]
        if not matched:
            raise ContractError(
                ErrorCode.ASSET_MISSING,
                f"数据集 {dataset_key} 没有版本 {dataset_version}",
                {
                    "dataset_key": dataset_key,
                    "dataset_version": dataset_version,
                    "known": sorted(asset.dataset_version for asset in candidates),
                },
            )
        return matched[0]
    return candidates[0]


def parse_asset_ref(value: str) -> tuple[str, str, str, str | None]:
    """解析 ``tool/scenario/dataset_key@dataset_version``。"""
    text = str(value or "").strip()
    ref, _, version = text.partition("@")
    parts = ref.split("/")
    if len(parts) != 3 or not all(parts):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            "数据集参数必须是 tool/scenario/dataset_key[@dataset_version]",
            {"value": value},
        )
    return parts[0], parts[1], parts[2], version or None


def resolve_bindings(
    asset: DatasetAsset,
    overrides: Mapping[str, str] | None = None,
    *,
    workdir: str | None = None,
) -> dict[str, str]:
    """合并缺省绑定与调用方覆盖；``{workdir}`` 模板按节点工作目录展开。"""
    known_names = {binding.name for binding in asset.bindings}
    overrides = dict(overrides or {})
    unknown = sorted(set(overrides) - known_names)
    if unknown:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"未声明的绑定: {', '.join(unknown)}",
            {
                "dataset_key": asset.dataset_key,
                "unknown": unknown,
                "known": sorted(known_names),
            },
        )
    # 只展开未被覆盖的模板，调用方给了路径时不再要求节点工作目录
    values = {
        binding.name: overrides.get(binding.name) or binding.resolve(workdir)
        for binding in asset.bindings
    }
    for name, path in values.items():
        _require_absolute(path, f"bindings.{name}")
    return values


def docker_command(socket: str | None = None) -> DockerCommand:
    """私有 daemon 检查用 ``-H unix://<socket>``；缺省用本机默认 daemon。"""
    return ("docker", "-H", f"unix://{socket}") if socket else ("docker",)


def docker_ready(*, runner: Runner = run_command, docker: DockerCommand = ("docker",)) -> bool:
    completed = runner([*docker, "info", "--format", "{{.ServerVersion}}"])
    return completed.returncode == 0


def image_digest(
    reference: str, *, runner: Runner = run_command, docker: DockerCommand = ("docker",)
) -> str | None:
    return actual_image_id(inspect_document(reference, runner=runner, docker=docker))


def _directory_entries(path: Path) -> int | None:
    if not path.is_dir():
        return None
    return sum(1 for _ in path.iterdir())


def check_asset(
    asset: DatasetAsset,
    bindings: Mapping[str, str] | None = None,
    *,
    arch: str | None = None,
    runner: Runner = run_command,
    docker: DockerCommand = ("docker",),
    case_limit: int = 200,
    workdir: str | None = None,
) -> dict:
    """只读核对文件、目录与 case 镜像；返回逐项结论与问题清单。"""
    if not asset.available:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            f"数据集 {asset.key} 未登记可用来源",
            {
                "dataset_key": asset.dataset_key,
                "dataset_version": asset.dataset_version,
                "reason": asset.unavailable_reason,
            },
        )
    resolved_arch = normalize_arch(arch or asset.architectures[0])
    if resolved_arch not in asset.architectures:
        raise ContractError(
            ErrorCode.ARCH_UNSUPPORTED,
            f"数据集 {asset.key} 无 {resolved_arch} 架构产物",
            {
                "dataset_key": asset.dataset_key,
                "requested": resolved_arch,
                "supported": list(asset.architectures),
            },
        )

    resolved = resolve_bindings(asset, bindings, workdir=workdir)
    problems: list[dict] = []
    files: list[dict] = []
    for item in asset.files:
        target = Path(resolved[item.binding]) / item.path
        entry = {"binding": item.binding, "path": str(target), "sha256": item.sha256}
        if not target.is_file():
            problems.append(
                {
                    "kind": "file_missing",
                    "path": str(target),
                    "expected": item.sha256,
                    "message": f"缺少资产文件: {item.path}",
                }
            )
            files.append({**entry, "state": "missing"})
            continue
        actual_size = target.stat().st_size
        actual_sha = file_sha256(target)
        if actual_size != item.size or actual_sha != item.sha256:
            problems.append(
                {
                    "kind": "file_digest_mismatch",
                    "path": str(target),
                    "expected": {"size": item.size, "sha256": item.sha256},
                    "actual": {"size": actual_size, "sha256": actual_sha},
                    "message": f"资产文件与清单摘要不一致: {item.path}",
                }
            )
            files.append({**entry, "state": "mismatch", "actual_sha256": actual_sha})
            continue
        files.append({**entry, "state": "ok"})

    directories: list[dict] = []
    for item in asset.directories:
        target = Path(resolved[item.binding]) / item.path
        entries = _directory_entries(target)
        directories.append(
            {"binding": item.binding, "path": str(target), "entries": entries}
        )
        if entries is None:
            problems.append(
                {
                    "kind": "directory_missing",
                    "path": str(target),
                    "message": f"缺少资产目录: {item.path}",
                }
            )
        elif entries < item.min_entries:
            problems.append(
                {
                    "kind": "directory_too_small",
                    "path": str(target),
                    "expected": item.min_entries,
                    "actual": entries,
                    "message": f"资产目录条目不足: {item.path}",
                }
            )

    cases: list[dict] = []
    missing_cases: list[dict] = []
    if asset.cases:
        if not docker_ready(runner=runner, docker=docker):
            problems.append(
                {
                    "kind": "docker_unavailable",
                    "path": str(docker[-1]),
                    "message": "目标机 Docker daemon 不可用，无法核对 case 镜像",
                }
            )
        else:
            for case in asset.cases[:case_limit]:
                document = inspect_document(
                    case.reference, runner=runner, docker=docker
                )
                if image_identity_matches(document, case.image_id):
                    cases.append({"case_id": case.case_id, "state": "ok"})
                    continue
                actual = actual_image_id(document)
                missing_cases.append(
                    {
                        "case_id": case.case_id,
                        "reference": case.reference,
                        "expected": case.image_id,
                        "actual": actual,
                    }
                )
                problems.append(
                    {
                        "kind": "case_image_missing" if actual is None else "case_image_mismatch",
                        "case_id": case.case_id,
                        "reference": case.reference,
                        "expected": case.image_id,
                        "actual": actual,
                        "message": (
                            f"case {case.case_id} 的镜像缺失"
                            if actual is None
                            else f"case {case.case_id} 的镜像身份不符"
                        ),
                    }
                )
            if len(asset.cases) > case_limit:
                problems.append(
                    {
                        "kind": "case_scan_truncated",
                        "expected": len(asset.cases),
                        "scanned": case_limit,
                        "message": "case 镜像核对超出单次上限，剩余项未核对",
                    }
                )

    return {
        "dataset_key": asset.dataset_key,
        "dataset_version": asset.dataset_version,
        "manifest_sha256": asset.manifest_sha256(),
        "arch": resolved_arch,
        "bindings": resolved,
        "state": "ready" if not problems else "not_ready",
        "files": files,
        "directories": directories,
        "cases": {
            "total": len(asset.cases),
            "verified": len(cases),
            "missing": missing_cases,
        },
        "problems": problems,
    }


def _read_marker(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def prepare_asset(
    asset: DatasetAsset,
    bindings: Mapping[str, str] | None = None,
    *,
    arch: str | None = None,
    force: bool = False,
    runner: Runner = run_command,
    docker: DockerCommand = ("docker",),
    case_limit: int = 200,
    workdir: str | None = None,
) -> dict:
    """复验通过后写标记并返回回执；摘要一致的既有标记直接跳过（零下载）。"""
    report = check_asset(
        asset,
        bindings,
        arch=arch,
        runner=runner,
        docker=docker,
        case_limit=case_limit,
        workdir=workdir,
    )
    if report["problems"]:
        raise ContractError(
            ErrorCode.ASSET_MISSING,
            f"数据集 {asset.key} 未就绪，无法准备",
            {
                "dataset_key": asset.dataset_key,
                "dataset_version": asset.dataset_version,
                "arch": report["arch"],
                "problems": report["problems"][:50],
                "problem_count": len(report["problems"]),
            },
        )

    primary = Path(report["bindings"][asset.primary_binding])
    marker_path = primary / ASSET_MARKER
    current = _read_marker(marker_path)
    same = (
        current.get("manifest_sha256") == report["manifest_sha256"]
        and current.get("bindings") == report["bindings"]
    )
    action = "prepared"
    if same and not force:
        action = "skipped"
    elif same and force or current:
        action = "reprepared"

    receipt = {
        "dataset_key": asset.dataset_key,
        "dataset_version": asset.dataset_version,
        "manifest_sha256": report["manifest_sha256"],
        "arch": report["arch"],
        "bindings": report["bindings"],
        "files": [item for item in report["files"] if item["state"] == "ok"],
        "directories": report["directories"],
        "cases": {
            "total": report["cases"]["total"],
            "verified": report["cases"]["verified"],
        },
        "marker": str(marker_path),
        "action": action,
        "downloaded_bytes": 0,
    }
    if action != "skipped":
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps(
                {
                    "dataset_key": asset.dataset_key,
                    "dataset_version": asset.dataset_version,
                    "manifest_sha256": report["manifest_sha256"],
                    "bindings": report["bindings"],
                    "files": report["files"],
                    "cases": receipt["cases"],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return receipt


def asset_catalog(tool: str | None = None, scenario: str | None = None) -> list[dict]:
    """平台发布索引使用的资产目录片段。"""
    return [asset.to_dict() for asset in list_assets(tool, scenario)]


def merge_catalog(index: Mapping[str, Any]) -> dict:
    """把资产目录并入发布索引；同名条目按摘要刷新，其它键保持不变。"""
    assets = {asset["manifest_sha256"]: asset for asset in asset_catalog()}
    merged = {**dict(index), "assets": sorted(assets.values(), key=lambda item: (
        item["tool"], item["scenario"], item["dataset_key"], item["dataset_version"]
    ))}
    return merged
