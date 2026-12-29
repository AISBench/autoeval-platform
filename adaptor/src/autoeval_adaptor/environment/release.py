"""单架构发布归档、签名清单、对象核验与索引更新。

一个发布目录（OBS ``obs://aisbench/images/autoeval_benchmark_runtimes/`` 下的
``tool/scenario/runtime_version/arch/``）必须包含：``manifest.json``、``manifest.sig``、
``image.docker.tar.zst``、``smoke-report.json``、``smoke-logs.tar.zst``，按需包含
``host-assets.tar.zst``。只有对象摘要、签名、smoke 证据与镜像身份全部核对通过，
才允许登记到 ``index.json``；已发布版本不可覆盖。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping

from .descriptor import RuntimeIdentity, normalize_arch
from .protocol import (
    NODE_PROTOCOL_VERSION,
    PROTOCOL,
    ContractError,
    ErrorCode,
    canonical_json,
    sha256_hex,
)
from .scenarios import MIN_NODE_PROTOCOL_VERSION, get_scenario

OBS_ROOT = "obs://aisbench/images/autoeval_benchmark_runtimes"
REQUIRED_OBJECTS = (
    "manifest.json",
    "manifest.sig",
    "image.docker.tar.zst",
    "smoke-report.json",
    "smoke-logs.tar.zst",
)
# 清单 objects[] 只登记可独立摘要的有效载荷，不包含自引用的 manifest.json/manifest.sig
REQUIRED_PAYLOAD_OBJECTS = (
    "image.docker.tar.zst",
    "smoke-report.json",
    "smoke-logs.tar.zst",
)
OPTIONAL_OBJECTS = ("host-assets.tar.zst",)
HOST_ASSETS_OBJECT = "host-assets.tar.zst"
MANIFEST_NAME = "manifest.json"
SIGNATURE_NAME = "manifest.sig"
SMOKE_REPORT_NAME = "smoke-report.json"
SMOKE_LOGS_NAME = "smoke-logs.tar.zst"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ASSET_KEY_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")
_ASSET_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")

SignatureVerifier = Callable[[Mapping[str, Any], str], bool]


@dataclass(frozen=True)
class HostAsset:
    """场景级宿主机辅助资产：随 Runtime 发布，按 ``asset_key/asset_version`` 版本化。

    ``harbor_agent`` 的 ``mini-swe-agent`` 离线依赖（Harbor ``agent-deps`` 包）属于该类。
    归档对象名固定为 ``host-assets.tar.zst``，大小与摘要由清单 ``objects[]`` 提供。
    """

    asset_key: str
    asset_version: str
    target_dir: str
    acquisition: str = "harbor agent-deps build"
    object: str = HOST_ASSETS_OBJECT

    def validate(self) -> "HostAsset":
        if not _ASSET_KEY_RE.fullmatch(self.asset_key or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"host_assets.asset_key 非法: {self.asset_key!r}",
                {"field": "host_assets.asset_key", "value": self.asset_key},
            )
        if not _ASSET_VERSION_RE.fullmatch(self.asset_version or ""):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"host_assets.asset_version 非法: {self.asset_version!r}",
                {"field": "host_assets.asset_version", "value": self.asset_version},
            )
        path = PurePosixPath(self.target_dir or "")
        if (
            not path.is_absolute()
            or path.parent == path
            or str(path) != self.target_dir
            or ".." in path.parts
        ):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "host_assets.target_dir 必须是规范化的绝对路径",
                {"field": "host_assets.target_dir", "value": self.target_dir},
            )
        if self.object != HOST_ASSETS_OBJECT:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"宿主机辅助资产对象名固定为 {HOST_ASSETS_OBJECT}",
                {"field": "host_assets.object", "value": self.object},
            )
        return self

    def to_dict(self) -> dict:
        return {
            "asset_key": self.asset_key,
            "asset_version": self.asset_version,
            "target_dir": self.target_dir,
            "object": self.object,
            "acquisition": self.acquisition,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "HostAsset":
        if not isinstance(payload, Mapping):
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                "host_assets 必须是对象",
                {"field": "host_assets", "value": payload},
            )
        missing = [
            field
            for field in ("asset_key", "asset_version", "target_dir")
            if not str(payload.get(field) or "").strip()
        ]
        if missing:
            raise ContractError(
                ErrorCode.INVALID_REQUEST,
                f"host_assets 缺少字段: {', '.join(missing)}",
                {"field": "host_assets", "missing": missing},
            )
        return cls(
            asset_key=str(payload["asset_key"]).strip(),
            asset_version=str(payload["asset_version"]).strip(),
            target_dir=str(payload["target_dir"]).strip(),
            acquisition=str(payload.get("acquisition") or "").strip(),
            object=str(payload.get("object") or HOST_ASSETS_OBJECT).strip(),
        )


@dataclass(frozen=True)
class PackageObject:
    name: str
    size: int
    sha256: str

    def to_dict(self) -> dict:
        return {"name": self.name, "size": self.size, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PackageObject":
        for field in ("name", "size", "sha256"):
            if field not in payload:
                raise ContractError(
                    ErrorCode.RELEASE_REJECTED,
                    f"对象条目缺少字段: {field}",
                    {"field": field, "object": dict(payload)},
                )
        return cls(
            name=str(payload["name"]),
            size=int(payload["size"]),
            sha256=str(payload["sha256"]),
        )


def release_prefix(tool: str, scenario: str, runtime_version: str, arch: str) -> str:
    return f"{OBS_ROOT}/{tool}/{scenario}/{runtime_version}/{normalize_arch(arch)}/"


def file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reject(stage: str, message: str, **details: Any) -> ContractError:
    payload = {"stage": stage}
    payload.update(details)
    return ContractError(ErrorCode.RELEASE_REJECTED, message, payload)


def _require_sha256(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not _SHA256_RE.fullmatch(text):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"字段 {field} 必须是 64 位十六进制 SHA-256",
            {"field": field, "value": value},
        )
    return text


def _require_digest(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not _DIGEST_RE.fullmatch(text):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"字段 {field} 必须是 sha256:<64 位十六进制> 摘要",
            {"field": field, "value": value},
        )
    return text


def _normalize_host_asset(value: Any) -> HostAsset | None:
    if value is None:
        return None
    if isinstance(value, HostAsset):
        return value.validate()
    if isinstance(value, Mapping):
        return HostAsset.from_dict(value).validate()
    raise ContractError(
        ErrorCode.INVALID_REQUEST,
        "host_assets 必须是对象或 HostAsset",
        {"field": "host_assets", "value": value},
    )


def _host_asset_entry(item, value: Any, objects: list[PackageObject]) -> dict | None:
    """校验可选依赖声明，并把对象大小与摘要写入清单；未声明时返回 None。"""
    asset = _normalize_host_asset(value)
    if asset is None:
        return None
    matched = next((obj for obj in objects if obj.name == asset.object), None)
    if matched is None:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"清单缺少宿主机辅助资产对象: {asset.object}",
            {"scenario": item.key, "object": asset.object},
        )
    return {
        **asset.to_dict(),
        "size": matched.size,
        "sha256": matched.sha256,
    }


def build_manifest(
    *,
    tool: str,
    scenario: str,
    runtime_version: str,
    arch: str,
    image_id: str,
    base_image: str,
    base_digest: str,
    build_commit: str,
    objects: Iterable[PackageObject],
    host_assets: HostAsset | Mapping[str, Any] | None = None,
    node_protocol_version: str = NODE_PROTOCOL_VERSION,
    image_content_id: str | None = None,
) -> dict:
    """构造规范化清单；镜像、架构、底座与对象摘要在此做入参校验。"""
    item = get_scenario(tool, scenario)
    identity = RuntimeIdentity(
        tool=tool,
        scenario=scenario,
        runtime_version=runtime_version,
        os=item.os,
        arch=arch,
        image_id=image_id,
        manifest_sha256="0" * 64,
    ).validate()

    normalized = normalize_arch(arch)
    if normalized not in item.architectures:
        raise ContractError(
            ErrorCode.ARCH_UNSUPPORTED,
            f"{item.key} 无 {normalized} 架构产物",
            {"tool": tool, "scenario": scenario, "requested": normalized},
        )

    payload_objects = list(objects)
    names = [obj.name for obj in payload_objects]
    missing = [name for name in REQUIRED_PAYLOAD_OBJECTS if name not in names]
    if missing:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"发布清单缺少必需对象: {', '.join(missing)}",
            {"missing": missing},
        )
    unexpected = [
        name
        for name in names
        if name not in REQUIRED_PAYLOAD_OBJECTS + OPTIONAL_OBJECTS
    ]
    if unexpected:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"发布清单包含未约定对象: {', '.join(unexpected)}",
            {"unexpected": unexpected},
        )

    host_asset = _host_asset_entry(item, host_assets, payload_objects)
    manifest = {
        "schema_version": 1,
        "protocol": PROTOCOL,
        "tool": identity.tool,
        "scenario": identity.scenario,
        "runtime_version": identity.runtime_version,
        "os": identity.os,
        "arch": normalized,
        "image_id": identity.image_id,
        "base_image": str(base_image),
        "base_digest": _require_digest(base_digest, "base_digest"),
        "build_commit": str(build_commit or "").strip(),
        "node_protocol_version": str(node_protocol_version),
        "min_node_protocol_version": MIN_NODE_PROTOCOL_VERSION,
        "smoke": {"report": SMOKE_REPORT_NAME, "logs": SMOKE_LOGS_NAME},
        "objects": [
            obj.to_dict() for obj in sorted(payload_objects, key=lambda item: item.name)
        ],
    }
    if host_asset is not None:
        manifest["host_assets"] = host_asset
    if image_content_id is not None:
        manifest["image_content_id"] = _require_digest(
            image_content_id, "image_content_id"
        )
    if not manifest["build_commit"]:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            "清单必须记录构建提交",
            {"field": "build_commit"},
        )
    return manifest


def manifest_sha256(manifest: Mapping[str, Any]) -> str:
    return sha256_hex(dict(manifest))


def write_manifest_json(manifest: Mapping[str, Any], path: Path) -> None:
    path.write_text(
        json.dumps(dict(manifest), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def load_manifest(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _reject("manifest", f"无法读取发布清单: {exc}", path=str(path)) from None


def _check_signature(
    release_dir: Path,
    manifest: Mapping[str, Any],
    expected_digest: str,
    verifier: SignatureVerifier | None,
) -> dict:
    signature_path = release_dir / SIGNATURE_NAME
    if not signature_path.is_file():
        raise _reject("signature", "缺少签名清单 manifest.sig", path=str(signature_path))
    try:
        signature = json.loads(signature_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _reject("signature", f"签名清单不是合法 JSON: {exc}") from None

    recorded = str(signature.get("manifest_sha256") or "")
    if recorded != expected_digest:
        raise _reject(
            "signature",
            "签名清单记录的摘要与实际清单不一致",
            expected=expected_digest,
            recorded=recorded,
        )
    if verifier is None:
        raise _reject(
            "signature",
            "未配置受信公钥，拒绝核验与发布未验签清单",
            recorded=recorded,
        )
    algorithm = str(signature.get("algorithm") or "").strip().lower()
    if algorithm != "ed25519":
        raise _reject(
            "signature",
            "签名算法必须为 ed25519",
            recorded=recorded,
            algorithm=algorithm or None,
        )
    token = str(signature.get("signature") or "").strip()
    if not token:
        raise _reject("signature", "签名清单缺少 signature 字段", recorded=recorded)
    if not verifier(manifest, token):
        raise _reject("signature", "签名校验失败", recorded=recorded)
    return dict(signature)


def _check_object(release_dir: Path, obj: PackageObject) -> None:
    path = release_dir / obj.name
    if not path.is_file():
        raise _reject("objects", f"缺少发布对象: {obj.name}", object=obj.name)
    actual_size = path.stat().st_size
    if actual_size != obj.size:
        raise _reject(
            "objects",
            f"对象大小与清单不一致: {obj.name}",
            object=obj.name,
            expected=obj.size,
            actual=actual_size,
        )
    actual_digest = file_sha256(path)
    if actual_digest != obj.sha256:
        raise _reject(
            "objects",
            f"对象摘要与清单不一致: {obj.name}",
            object=obj.name,
            expected=obj.sha256,
            actual=actual_digest,
        )


def _check_smoke(release_dir: Path, manifest: Mapping[str, Any]) -> dict:
    report_path = release_dir / SMOKE_REPORT_NAME
    if not report_path.is_file():
        raise _reject("smoke", "缺少 smoke 报告", path=str(report_path))
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _reject("smoke", f"smoke 报告不是合法 JSON: {exc}") from None

    if not report.get("ok"):
        raise _reject("smoke", "smoke 未通过，拒绝登记", checks=report.get("checks"))
    try:
        reported_arch = normalize_arch(str(report.get("arch") or ""))
    except ContractError:
        reported_arch = str(report.get("arch") or "")
    if reported_arch != manifest["arch"]:
        raise _reject(
            "smoke",
            "smoke 证据的架构与清单不一致",
            expected=manifest["arch"],
            actual=report.get("arch"),
        )
    if report.get("image_id") != manifest["image_id"]:
        raise _reject(
            "smoke",
            "smoke 证据的镜像 ID 与清单不一致",
            expected=manifest["image_id"],
            actual=report.get("image_id"),
        )
    if report.get("scenario") and report["scenario"] != manifest["scenario"]:
        raise _reject(
            "smoke",
            "smoke 证据的场景与清单不一致",
            expected=manifest["scenario"],
            actual=report["scenario"],
        )
    failed = [
        check
        for check in report.get("checks") or []
        if str(check.get("status")) != "pass"
    ]
    if failed:
        raise _reject("smoke", "smoke 存在未通过检查项", failed=failed)
    return report


def _check_host_assets(
    release_dir: Path,
    manifest: Mapping[str, Any],
    objects: list[PackageObject],
) -> dict | None:
    """可选依赖独立校验：声明、对象登记、落盘摘要三者必须一致。"""
    declared = manifest.get("host_assets")
    if declared is None:
        return None
    try:
        asset = HostAsset.from_dict(declared).validate()
    except ContractError as exc:
        raise _reject("host_assets", exc.message, cause=exc.to_dict()) from None

    by_name = {obj.name: obj for obj in objects}
    obj = by_name.get(asset.object)
    if obj is None:
        raise _reject(
            "host_assets",
            "清单未登记宿主机辅助资产对象",
            object=asset.object,
        )
    if declared.get("size") != obj.size or declared.get("sha256") != obj.sha256:
        raise _reject(
            "host_assets",
            "宿主机辅助资产的大小或摘要与对象条目不一致",
            object=asset.object,
            declared={"size": declared.get("size"), "sha256": declared.get("sha256")},
            recorded={"size": obj.size, "sha256": obj.sha256},
        )
    _check_object(release_dir, obj)
    return {
        **asset.to_dict(),
        "size": obj.size,
        "sha256": obj.sha256,
    }


def verify_release(
    release_dir: Path,
    *,
    expected_manifest_sha256: str | None = None,
    signature_verifier: SignatureVerifier | None = None,
) -> dict:
    """核验一个单架构发布目录；任一项不通过即抛 ``release_rejected``。"""
    release_dir = Path(release_dir)
    manifest_path = release_dir / MANIFEST_NAME
    manifest = load_manifest(manifest_path)
    digest = manifest_sha256(manifest)

    if expected_manifest_sha256 is not None:
        expected = _require_sha256(expected_manifest_sha256, "manifest_sha256")
        if expected != digest:
            raise _reject(
                "manifest_digest",
                "清单摘要与预期不一致",
                expected=expected,
                actual=digest,
            )

    try:
        identity = RuntimeIdentity(
            tool=str(manifest.get("tool")),
            scenario=str(manifest.get("scenario")),
            runtime_version=str(manifest.get("runtime_version")),
            os=str(manifest.get("os")),
            arch=str(manifest.get("arch")),
            image_id=str(manifest.get("image_id")),
            manifest_sha256=digest,
        ).validate()
    except ContractError as exc:
        raise _reject("manifest", exc.message, cause=exc.to_dict()) from None
    try:
        get_scenario(identity.tool, identity.scenario)
    except ContractError as exc:
        raise _reject("manifest", exc.message, cause=exc.to_dict()) from None

    objects = [PackageObject.from_dict(payload) for payload in manifest.get("objects") or []]
    names = {obj.name for obj in objects}
    missing = [name for name in REQUIRED_PAYLOAD_OBJECTS if name not in names]
    if missing:
        raise _reject("manifest", "清单缺少必需对象", missing=missing)

    _check_signature(release_dir, manifest, digest, signature_verifier)
    for obj in objects:
        _check_object(release_dir, obj)
    host_assets = _check_host_assets(release_dir, manifest, objects)
    report = _check_smoke(release_dir, manifest)

    return {
        "manifest_sha256": digest,
        "release_prefix": release_prefix(
            identity.tool, identity.scenario, identity.runtime_version, identity.arch
        ),
        "identity": identity.to_dict(),
        "image_content_id": manifest.get("image_content_id"),
        "package_bytes": sum(obj.size for obj in objects),
        "objects": [obj.to_dict() for obj in objects],
        "host_assets": host_assets,
        "smoke": {
            "ok": True,
            "checks": report.get("checks") or [],
            "report_sha256": file_sha256(release_dir / SMOKE_REPORT_NAME),
        },
    }


def release_entry(verification: Mapping[str, Any]) -> dict:
    identity = dict(verification["identity"])
    scenario = get_scenario(identity["tool"], identity["scenario"])
    entry = {
        "tool": identity["tool"],
        "scenario": identity["scenario"],
        "runtime_version": identity["runtime_version"],
        "os": identity["os"],
        "arch": identity["arch"],
        "image_id": identity["image_id"],
        "manifest_sha256": verification["manifest_sha256"],
        "package_bytes": verification["package_bytes"],
        "objects": [dict(item) for item in verification.get("objects") or []],
        # 该 Runtime 支持的数据集：部署页据此展示可多选的数据集资源
        "datasets": list(scenario.datasets),
    }
    if verification.get("image_content_id"):
        entry["image_content_id"] = verification["image_content_id"]
    if verification.get("host_assets"):
        entry["host_assets"] = dict(verification["host_assets"])
    return entry


def _entry_key(entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(entry.get("tool")),
        str(entry.get("scenario")),
        str(entry.get("runtime_version")),
        str(entry.get("arch")),
    )


def load_index(path: Path) -> dict:
    if not Path(path).is_file():
        return {"schema_version": 1, "releases": []}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _reject("index", f"索引不是合法 JSON: {exc}", path=str(path)) from None
    payload.setdefault("releases", [])
    return payload


def update_index(index: Mapping[str, Any], entry: Mapping[str, Any]) -> dict:
    """登记已核验版本；同版本不可覆盖，保留 assets 等其它顶层字段。"""
    base = dict(index)
    base["schema_version"] = index.get("schema_version", 1) or 1
    releases = [dict(item) for item in index.get("releases") or []]
    key = _entry_key(entry)
    for item in releases:
        if _entry_key(item) == key:
            if item.get("manifest_sha256") == entry.get("manifest_sha256"):
                base["releases"] = releases
                return base
            raise _reject(
                "index",
                "已发布版本不可覆盖",
                key="/".join(key),
                published=item.get("manifest_sha256"),
                incoming=entry.get("manifest_sha256"),
            )
    releases.append(dict(entry))
    releases.sort(
        key=lambda item: (
            str(item.get("tool")),
            str(item.get("scenario")),
            str(item.get("runtime_version")),
            str(item.get("arch")),
        )
    )
    base["releases"] = releases
    return base


def _index_lock(path: Path):
    """跨进程串行化索引读改写；POSIX 用 flock，Windows 用 msvcrt。"""
    import contextlib
    import threading

    lock_path = Path(path).with_name(Path(path).name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    thread_lock = _INDEX_THREAD_LOCKS.setdefault(str(lock_path), threading.Lock())

    @contextlib.contextmanager
    def acquire():
        with thread_lock:
            handle = lock_path.open("a+b")
            try:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except ImportError:
                    import msvcrt

                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"\0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except ImportError:
                    try:
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                handle.close()

    return acquire()


_INDEX_THREAD_LOCKS: dict[str, Any] = {}


def write_index(index: Mapping[str, Any], path: Path) -> None:
    """原子写索引：唯一临时文件写入并 fsync 后替换，避免并发共用 .tmp。"""
    import time
    import uuid

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(dict(index), ensure_ascii=False, sort_keys=True, indent=2)
                + "\n"
            )
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def publish_release(
    release_dir: Path,
    index_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
    signature_verifier: SignatureVerifier | None = None,
) -> dict:
    """先核验发布目录，再在索引锁内更新索引；核验失败不触碰索引。"""
    verification = verify_release(
        release_dir,
        expected_manifest_sha256=expected_manifest_sha256,
        signature_verifier=signature_verifier,
    )
    entry = release_entry(verification)
    index_path = Path(index_path)
    with _index_lock(index_path):
        index = load_index(index_path)
        updated = update_index(index, entry)
        changed = canonical_json(updated) != canonical_json(index)
        if changed:
            write_index(updated, index_path)
    return {
        "entry": entry,
        "index_path": str(index_path),
        "release_count": len(updated["releases"]),
        "published": changed,
    }
