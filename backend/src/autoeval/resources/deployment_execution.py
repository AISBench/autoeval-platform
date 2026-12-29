"""部署执行链路：对象下载、SSH/SFTP 传输、镜像导入与辅助资产落盘。

平台只做编排与库存：下载按发布清单的对象键与摘要取包，对象摘要即缓存键，命中时
报告零下载；传输入口固定为登记 SSH 节点的受管工作目录，导入后复核完整镜像身份；
场景级宿主机辅助资产（``harbor_agent`` 的 ``mini-swe-agent`` 离线依赖）解包到清单
约定的绝对路径，登记 ``asset_key/asset_version``、SHA-256 与落盘路径。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shlex
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Protocol

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from autoeval.resources.models import SSHResourceBinding
from autoeval.resources.planning_containers import ensure_planning_container
from autoeval.resources.release_asset_meta import asset_scope, binding_container_targets
from autoeval.resources.runtime_deployments import (
    DATASET_COMPONENT,
    HOST_ASSET_COMPONENT,
    RUNTIME_COMPONENT,
    AssetInventory,
    DeploymentComponent,
    DeploymentLog,
    HostAssetInventory,
    RuntimeDeployment,
    RuntimeInventory,
    aggregate_status,
    dataset_assets_for,
    load_release_index,
    release_store,
    select_release,
)

OBJECT_ROOT = "images/autoeval_benchmark_runtimes"
ASSET_ROOT = "images/autoeval_benchmark_runtimes/assets"
RUNTIME_OBJECT = "image.docker.tar.zst"
HOST_ASSET_MARKER = ".autoeval-host-asset.json"
KIND_ORDER = {RUNTIME_COMPONENT: 0, HOST_ASSET_COMPONENT: 1, "dataset": 2}
log = logging.getLogger(__name__)

# 同一节点同一对象身份的并发部署在进程内去重：后到者等待复用前者的结果
_ARTIFACT_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def artifact_lock(node_scope: str, sha256: str) -> asyncio.Lock:
    key = (node_scope, sha256)
    lock = _ARTIFACT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ARTIFACT_LOCKS[key] = lock
    return lock


class DeploymentStepError(Exception):
    """带阶段与错误码的组件失败；只影响当前组件。"""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _size_matches(path: Path, size: int | None) -> bool:
    return size is None or Path(path).stat().st_size == size


@dataclass(frozen=True)
class FetchResult:
    path: Path
    sha256: str
    size: int
    transferred_bytes: int
    cache_hit: bool
    resumed_from: int = 0


class ReleaseSource(Protocol):
    def fetch(
        self,
        *,
        key_prefix: str,
        object_name: str,
        sha256: str,
        size: int | None,
        progress: Callable[[int], None] | None = None,
    ) -> FetchResult: ...


def release_key_prefix(entry: dict) -> str:
    return (
        f"{OBJECT_ROOT}/{entry['tool']}/{entry['scenario']}/"
        f"{entry['runtime_version']}/{entry['arch']}"
    )


class S3ReleaseSource:
    """按对象摘要缓存发布对象；``proxies={}`` 为直连，``None`` 继承进程代理配置。"""

    def __init__(self, settings, *, cache_dir: Path | None = None, proxies: dict | None = None):
        self.settings = settings
        self.cache_dir = Path(cache_dir or settings.deployment_cache_dir)
        self.proxies = proxies
        self._bucket = release_store(settings)["bucket"]

    def _client(self):
        import boto3
        from botocore.config import Config

        store = release_store(self.settings)
        return boto3.client(
            "s3",
            endpoint_url=store["endpoint"],
            aws_access_key_id=store["access_key"],
            aws_secret_access_key=store["secret_key"],
            region_name="us-east-1",
            config=Config(
                connect_timeout=10,
                read_timeout=600,
                retries={"max_attempts": 2},
                proxies=self.proxies,
                # S3 兼容存储的复合校验和与本地计算口径可能不同，仅在服务端强制要求时校验
                response_checksum_validation="when_required",
                request_checksum_calculation="when_required",
            ),
        )

    def fetch(
        self,
        *,
        key_prefix: str,
        object_name: str,
        sha256: str,
        size: int | None,
        progress: Callable[[int], None] | None = None,
    ) -> FetchResult:
        cached = self.cache_dir / sha256
        if (
            cached.is_file()
            and _size_matches(cached, size)
            and sha256_file(cached) == sha256
        ):
            return FetchResult(
                path=cached,
                sha256=sha256,
                size=cached.stat().st_size,
                transferred_bytes=0,
                cache_hit=True,
            )
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        key = f"{key_prefix.rstrip('/')}/{object_name}"
        temp = cached.with_name(cached.name + ".part")
        # 同一对象身份下续传：保留 .part，按已有字节数发起 Range 请求
        offset = temp.stat().st_size if temp.is_file() else 0
        if size is not None and offset >= size:
            temp.unlink(missing_ok=True)
            offset = 0
        resumed_from = offset
        client = self._client()

        def download(start: int) -> int:
            request: dict = {"Bucket": self._bucket, "Key": key}
            if start:
                request["Range"] = f"bytes={start}-"
            response = client.get_object(**request)
            total = start
            with temp.open("ab" if start else "wb") as handle:
                for chunk in response["Body"].iter_chunks(1024 * 1024):
                    handle.write(chunk)
                    total += len(chunk)
                    if progress is not None:
                        progress(total)
            return total

        try:
            total = download(offset)
            if size is not None and total != size:
                # 服务端可能忽略 Range 返回完整对象：清理后续传，整份重下一次
                temp.unlink(missing_ok=True)
                resumed_from = 0
                total = download(0)
        except Exception as exc:
            temp.unlink(missing_ok=True)
            raise DeploymentStepError(
                "object_download_failed",
                f"下载发布对象中断: {object_name}",
                {"key": key, "error": str(exc)[:400]},
            ) from exc
        if (size is not None and total != size) or sha256_file(temp) != sha256:
            actual = sha256_file(temp) if temp.is_file() else ""
            temp.unlink(missing_ok=True)
            raise DeploymentStepError(
                "object_digest_mismatch",
                f"发布对象与清单摘要不一致: {object_name}",
                {"expected": sha256, "actual": actual, "size": total},
            )
        temp.replace(cached)
        return FetchResult(
            path=cached,
            sha256=sha256,
            size=total,
            transferred_bytes=total - resumed_from,
            cache_hit=False,
            resumed_from=resumed_from,
        )


class SSHNodeTransport:
    """登记 SSH 节点上的最小操作集合：固定命令、SFTP 上传与摘要读取。"""

    def __init__(self, connection, *, scope: str):
        from autoeval.resources.ssh_executor import SSHExecutor

        self.connection = connection
        self.executor = SSHExecutor(connection)
        self.staging_dir = (
            f"{connection.workdir}/.autoeval/{connection.owner_id}/deployments/{scope}"
        )

    def _run(self, client, argv, timeout):
        stdin, stdout, stderr = client.exec_command(shlex.join(argv), timeout=timeout)
        stdin.channel.shutdown_write()
        out = stdout.read(4 * 1024 * 1024)
        err = stderr.read(65537)
        return stdout.channel.recv_exit_status(), out.decode("utf-8", "replace"), err.decode(
            "utf-8", "replace"
        )

    def run(self, argv, *, timeout: int = 300) -> str:
        with self.executor.connect() as client:
            code, out, err = self._run(client, list(argv), timeout)
        if code != 0:
            raise DeploymentStepError(
                "remote_command_failed",
                f"远端命令失败: {' '.join(list(argv)[:3])}",
                {"exit_code": code, "stderr": err.strip()[-400:]},
            )
        return out

    def container_identity(self, reference: str) -> dict | None:
        """读取 Docker 容器 inspect JSON；不存在或失配时返回 ``None``。"""
        with self.executor.connect() as client:
            code, out, _ = self._run(
                client,
                ["docker", "container", "inspect", "--format", "{{json .}}", "--", reference],
                60,
            )
        if code != 0 or not out.strip():
            return None
        try:
            payload = json.loads(out)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def image_identity(self, reference: str) -> dict | None:
        """读取镜像 inspect JSON；跨后端身份校验不能只看 ``.Id``。"""
        with self.executor.connect() as client:
            code, out, _ = self._run(
                client,
                ["docker", "image", "inspect", "--format", "{{json .}}", "--", reference],
                60,
            )
        if code != 0 or not out.strip():
            return None
        try:
            payload = json.loads(out)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def image_identities(self, references: list[str]) -> dict[str, dict | None]:
        """一次连接批量读取镜像 inspect JSON，避免逐条 SSH。"""
        if not references:
            return {}
        script = (
            'for ref in "$@"; do '
            'out=$(docker image inspect --format "{{json .}}" -- "$ref" 2>/dev/null) || out=""; '
            'printf "%s\\t%s\\n" "$ref" "$out"; done'
        )
        with self.executor.connect() as client:
            code, out, _ = self._run(client, ["bash", "-c", script, "_", *references], 1800)
        result: dict[str, dict | None] = {}
        if code != 0:
            return {reference: None for reference in references}
        for line in out.splitlines():
            reference, _, payload = line.partition("\t")
            if not reference:
                continue
            try:
                parsed = json.loads(payload) if payload.strip() else None
            except ValueError:
                parsed = None
            result[reference] = parsed if isinstance(parsed, dict) else None
        for reference in references:
            result.setdefault(reference, None)
        return result

    def image_digest(self, reference: str) -> str | None:
        identity = self.image_identity(reference)
        return _image_identity_actual(identity)

    def image_digests(self, references: list[str]) -> dict[str, str | None]:
        return {
            reference: _image_identity_actual(identity)
            for reference, identity in self.image_identities(references).items()
        }

    def upload(
        self,
        local: Path,
        remote: str,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        parent = remote.rsplit("/", 1)[0]
        self.run(["mkdir", "-p", parent], timeout=60)
        callback = (lambda transferred, total: progress(transferred)) if progress else None
        with self.executor.connect() as client, client.open_sftp() as sftp:
            sftp.get_channel().settimeout(7200)
            sftp.put(str(local), remote, confirm=True, callback=callback)

    def remote_sha256(self, path: str) -> str | None:
        with self.executor.connect() as client:
            code, out, _ = self._run(client, ["sha256sum", path], 3600)
        parts = out.strip().split()
        return parts[0] if code == 0 and parts else None

    def remote_sha256_many(
        self, paths: list[str], *, chunk_size: int = 256
    ) -> dict[str, str | None]:
        """一次 SSH 连接校验一批文件，避免每个资产文件都新建 SSH。"""
        results: dict[str, str | None] = {}
        if not paths:
            return results
        script = (
            'for path in "$@"; do '
            'digest=$(sha256sum -z -- "$path" 2>/dev/null | cut -d" " -f1); '
            "digest=${digest%% *}; "
            'printf "%s\\000%s\\000" "$path" "$digest"; '
            "done"
        )
        for start in range(0, len(paths), chunk_size):
            chunk = paths[start : start + chunk_size]
            with self.executor.connect() as client:
                code, out, _ = self._run(
                    client, ["bash", "-c", script, "_", *chunk], 3600
                )
            if code != 0:
                for path in chunk:
                    results.setdefault(path, None)
                continue
            # NUL 分隔可安全处理包含制表符或换行的路径。
            tokens = out.split("\0")
            for index in range(0, len(tokens) - 1, 2):
                path = tokens[index]
                if not path:
                    continue
                parts = tokens[index + 1].strip().split()
                results[path] = parts[0] if parts else None
            for path in chunk:
                results.setdefault(path, None)
        return results

    def read_text(self, path: str) -> str | None:
        with self.executor.connect() as client:
            try:
                with client.open_sftp() as sftp:
                    sftp.get_channel().settimeout(60)
                    with sftp.open(path, "rb") as stream:
                        return stream.read(1024 * 1024).decode("utf-8", "replace")
            except OSError:
                return None

    def write_text(self, path: str, text: str) -> None:
        parent = path.rsplit("/", 1)[0]
        self.run(["mkdir", "-p", parent], timeout=60)
        with self.executor.connect() as client, client.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            with sftp.open(path, "wb") as stream:
                stream.write(text.encode("utf-8"))
            sftp.chmod(path, 0o600)

    def available_bytes(self, path: str) -> int | None:
        self.run(["mkdir", "-p", path], timeout=60)
        with self.executor.connect() as client:
            code, out, _ = self._run(client, ["df", "-Pk", path], 60)
        lines = out.strip().splitlines()
        if code != 0 or len(lines) < 2:
            return None
        parts = lines[-1].split()
        try:
            return int(parts[3]) * 1024 if len(parts) >= 4 else None
        except ValueError:
            return None

    def remove(self, path: str) -> None:
        with self.executor.connect() as client:
            self._run(client, ["rm", "-f", path], 60)

    def count_entries(self, path: str) -> int | None:
        """目录条目数；目录不存在时返回 ``None``。"""
        with self.executor.connect() as client:
            code, out, _ = self._run(
                client,
                ["bash", "-c", "if [ -d \"$1\" ]; then ls -1A \"$1\" | wc -l; fi", "_", path],
                300,
            )
        value = out.strip().splitlines()
        if code != 0 or not value:
            return None
        try:
            return int(value[0].strip())
        except ValueError:
            return None


@dataclass(frozen=True)
class ComponentSpec:
    component_kind: str
    component_key: str
    object_name: str
    sha256: str
    size: int | None
    image_id: str | None
    target_dir: str | None
    asset_key: str | None
    asset_version: str | None
    force: bool
    # 数据集资产的节点绑定与逐项核对清单（来自发布索引的资产目录）
    bindings: dict[str, str] | None = None
    files: tuple[dict, ...] = ()
    directories: tuple[dict, ...] = ()
    cases: tuple[dict, ...] = ()
    # 数据集资产包：部署时下载、传输并解包到对应绑定目录
    archives: tuple[dict, ...] = ()
    asset_prefix: str = ""
    # 发布清单可选记录的跨 Docker 存储后端稳定内容指纹（新发布格式）
    image_content_id: str | None = None

    @classmethod
    def from_row(
        cls,
        row: DeploymentComponent,
        entry: dict,
        dataset_entry: dict | None = None,
    ) -> ComponentSpec:
        objects = {item.get("name"): item for item in entry.get("objects") or []}
        entry_manifest = str(entry.get("manifest_sha256") or "").strip()
        host = entry.get("host_assets") or {}
        if row.component_kind == RUNTIME_COMPONENT and entry_manifest != str(
            row.manifest_sha256
        ):
            raise DeploymentStepError(
                "release_manifest_mismatch",
                "发布索引清单摘要与部署任务冻结摘要不一致，请重新提交部署",
                {
                    "expected": str(row.manifest_sha256),
                    "actual": entry_manifest or None,
                },
            )
        # 宿主机辅助资产的冻结摘要是资产对象摘要，与发布清单摘要分属不同身份
        if row.component_kind == HOST_ASSET_COMPONENT:
            declared_host = str(host.get("sha256") or "").strip()
            if declared_host != str(row.manifest_sha256):
                raise DeploymentStepError(
                    "release_manifest_mismatch",
                    "发布索引宿主机辅助资产摘要与部署任务冻结摘要不一致，请重新提交部署",
                    {
                        "expected": str(row.manifest_sha256),
                        "actual": declared_host or None,
                    },
                )
        object_name = row.object_name or RUNTIME_OBJECT
        declared = objects.get(object_name) or {}
        # Runtime 传输必须按发布对象摘要校验；索引缺少对象摘要时明确拒绝，不能用清单摘要顶替
        if row.component_kind == RUNTIME_COMPONENT and not declared.get("sha256"):
            raise DeploymentStepError(
                "release_objects_missing",
                "发布索引缺少该 Runtime 的对象摘要，请重新发布该版本",
                {"object": object_name, "manifest_sha256": row.manifest_sha256},
            )
        if row.component_kind == DATASET_COMPONENT:
            if dataset_entry is None:
                raise DeploymentStepError(
                    "dataset_catalog_missing",
                    "发布索引缺少该数据集的资产定义，请重新登记资产目录",
                    {
                        "dataset_key": row.component_key,
                        "dataset_version": row.dataset_version,
                    },
                )
            dataset_manifest = str(dataset_entry.get("manifest_sha256") or "").strip()
            if dataset_manifest != str(row.manifest_sha256):
                raise DeploymentStepError(
                    "dataset_manifest_mismatch",
                    "发布索引数据集清单摘要与部署任务冻结摘要不一致，请重新提交部署",
                    {
                        "dataset_key": row.component_key,
                        "dataset_version": row.dataset_version,
                        "expected": str(row.manifest_sha256),
                        "actual": dataset_manifest or None,
                    },
                )
            bindings = dict(
                row.bindings
                or {
                    str(item.get("name")): str(item.get("default_path"))
                    for item in dataset_entry.get("bindings") or []
                }
            )
            return cls(
                component_kind=row.component_kind,
                component_key=row.component_key,
                object_name="",
                # 数据集组件不下载对象，行摘要是资产清单身份
                sha256=str(row.manifest_sha256),
                size=None,
                image_id=None,
                target_dir=row.target_dir,
                asset_key=None,
                asset_version=str(row.dataset_version),
                force=bool(row.force),
                bindings=bindings,
                files=tuple(dict(item) for item in dataset_entry.get("files") or []),
                directories=tuple(
                    dict(item) for item in dataset_entry.get("directories") or []
                ),
                cases=tuple(dict(item) for item in dataset_entry.get("cases") or []),
                archives=tuple(
                    dict(item) for item in dataset_entry.get("archives") or []
                ),
                asset_prefix=(
                    f"{ASSET_ROOT}/{dataset_entry.get('tool')}/"
                    f"{dataset_entry.get('scenario')}/"
                    f"{dataset_entry.get('dataset_key')}/"
                    f"{dataset_entry.get('dataset_version')}"
                ),
            )
        return cls(
            component_kind=row.component_kind,
            component_key=row.component_key,
            object_name=object_name,
            # 传输按发布对象摘要校验；Runtime 组件的行摘要是发布清单身份，不能当对象摘要用
            sha256=str(declared.get("sha256") or row.manifest_sha256),
            size=declared.get("size"),
            image_id=entry.get("image_id") if row.component_kind == RUNTIME_COMPONENT else None,
            image_content_id=(
                entry.get("image_content_id")
                if row.component_kind == RUNTIME_COMPONENT
                else None
            ),
            target_dir=row.target_dir or host.get("target_dir"),
            asset_key=row.component_key if row.component_kind == HOST_ASSET_COMPONENT else None,
            asset_version=(
                row.dataset_version if row.component_kind == HOST_ASSET_COMPONENT else None
            ),
            force=bool(row.force),
        )


def _image_digest(image_id: str) -> str:
    return str(image_id).split("@")[-1]


def _normalized_image_config(config):
    """去掉 Docker 版本之间以默认值出现或被省略的空 Config 字段。"""
    if not isinstance(config, dict):
        return config
    normalized = {}
    for key, value in config.items():
        if value is None or value is False:
            continue
        if isinstance(value, (str, list, dict)) and len(value) == 0:
            continue
        normalized[key] = value
    return normalized


def _image_content_id(document: dict | None) -> str | None:
    """跨 Docker 存储后端稳定的镜像内容指纹。

    containerd image store 下 ``docker image inspect .Id`` 是 manifest/index digest，
    传统 overlay2 下是 config digest；两者数值不同但 ``Config`` 与 ``RootFS.Layers``
    一致。对规范化后的公共内容字段求 SHA-256，可在任意后端复核同一镜像。
    """
    if not isinstance(document, dict):
        return None
    config = document.get("Config")
    layers = (document.get("RootFS") or {}).get("Layers")
    if config is None or not isinstance(layers, list):
        return None
    payload = {
        "architecture": document.get("Architecture"),
        "os": document.get("Os"),
        "created": document.get("Created"),
        "config": _normalized_image_config(config),
        "layers": layers,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _image_identity_actual(document: dict | None) -> str | None:
    if not isinstance(document, dict):
        return None
    value = document.get("Id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _image_identity_digests(document: dict | None) -> set[str]:
    if not isinstance(document, dict):
        return set()
    digests: set[str] = set()

    def add(value) -> None:
        if not isinstance(value, str):
            return
        text = value.strip()
        if len(text) == 71 and text.startswith("sha256:"):
            digests.add(text)
            return
        if "@sha256:" in text:
            digest = text.rsplit("@", 1)[1]
            if len(digest) == 71 and digest.startswith("sha256:"):
                digests.add(digest)

    add(document.get("Id"))
    descriptor = document.get("Descriptor")
    if isinstance(descriptor, dict):
        add(descriptor.get("digest"))
    for item in document.get("RepoDigests") or []:
        add(item)
    content = _image_content_id(document)
    if content:
        digests.add(content)
    return digests


def _image_identity_matches(
    document: dict | None, expected: str, expected_content_id: str | None = None
) -> bool:
    if not isinstance(document, dict):
        return False
    expected_digest = _image_digest(expected)
    if expected_content_id:
        return _image_content_id(document) == _image_digest(expected_content_id)
    if expected_digest in _image_identity_digests(document):
        return True
    # 兼容只返回单个 Id 的轻量测试节点/旧适配器
    actual = _image_identity_actual(document)
    return actual is not None and _image_digest(actual) == expected_digest


def _loaded_image_reference(output: object) -> str | None:
    if not isinstance(output, str):
        return None
    for line in reversed(output.splitlines()):
        text = line.strip()
        for prefix in ("Loaded image ID:", "Loaded image:"):
            if text.startswith(prefix):
                reference = text[len(prefix) :].strip()
                if reference:
                    return reference
    return None


def _require_space(node, required: int | None, path: str) -> None:
    if not required:
        return
    available = node.available_bytes(path)
    if available is not None and available < required:
        raise DeploymentStepError(
            "insufficient_space",
            "目标机可用空间不足",
            {"required": required, "available": available, "path": path},
        )


def _remote_archive(node, spec: ComponentSpec) -> str:
    return f"{node.staging_dir}/{spec.sha256[:16]}-{spec.object_name}"


def _transfer(
    source,
    node,
    spec: ComponentSpec,
    key_prefix: str,
    log: Callable,
    report: Callable[[str, int], None] | None = None,
) -> FetchResult:
    if report is not None:
        report("downloading", 0)
    fetched = source.fetch(
        key_prefix=key_prefix,
        object_name=spec.object_name,
        sha256=spec.sha256,
        size=spec.size,
        progress=(lambda done: report("downloading", done)) if report else None,
    )
    log(
        "downloading",
        f"{spec.object_name}: "
        + (
            f"从 {fetched.resumed_from} 字节续传，本次新增 {fetched.transferred_bytes} 字节"
            if fetched.resumed_from
            else ("缓存命中，零下载" if fetched.cache_hit else f"已下载 {fetched.transferred_bytes} 字节")
        ),
    )
    _require_space(node, fetched.size, node.staging_dir)
    remote = _remote_archive(node, spec)
    if report is not None:
        report("transferring", 0)
    node.upload(
        fetched.path,
        remote,
        progress=(lambda done: report("transferring", done)) if report else None,
    )
    log("transferring", f"已传输到目标机 {remote}（{fetched.size} 字节）")
    if node.remote_sha256(remote) != spec.sha256:
        raise DeploymentStepError(
            "transfer_checksum_mismatch",
            "目标机对象摘要与清单不一致",
            {"object": spec.object_name, "remote": remote},
        )
    return fetched


def execute_runtime_component(
    spec: ComponentSpec,
    *,
    source: ReleaseSource,
    node,
    key_prefix: str,
    log: Callable[[str, str], None],
    report: Callable[[str, int], None] | None = None,
    force: bool = False,
) -> dict:
    """导入镜像并复核完整镜像身份；已存在同一镜像时零下载跳过。"""
    if not spec.image_id:
        raise DeploymentStepError("runtime_identity_missing", "组件缺少完整镜像身份")
    expected = _image_digest(spec.image_id)

    if report is not None:
        report("checking", 0)
    log("checking", f"核对目标机镜像身份 {spec.image_id}")
    if hasattr(node, "image_identity"):
        identity = node.image_identity(spec.image_id)
        actual = _image_identity_actual(identity)
        matched = _image_identity_matches(identity, expected, spec.image_content_id)
    else:
        actual = node.image_digest(spec.image_id)
        matched = actual is not None and _image_digest(actual) == expected
    if matched and not (force or spec.force):
        if report is not None:
            report("verifying", 0)
        log("verifying", "目标机已存在同一镜像，跳过下载与导入")
        actual = actual or expected
        # 旧节点适配器只能比较镜像摘要，未实际计算内容身份时不得声明按 image_content_id 校验
        verified_by = (
            "image_content_id"
            if hasattr(node, "image_identity") and spec.image_content_id
            else "image_identity"
        )
        content_id = spec.image_content_id if verified_by == "image_content_id" else None
        return {
            "state": "skipped",
            "stage": "verifying",
            "transferred_bytes": 0,
            "image_id": spec.image_id,
            "image_digest": actual,
            "image_content_id": content_id,
            "identity_verified_by": verified_by,
            "cache_hit": True,
            "receipt": {
                "kind": "runtime",
                "image_id": spec.image_id,
                "image_digest": actual,
                "image_content_id": content_id,
                "identity_verified_by": verified_by,
                "object_sha256": spec.sha256,
                "cache_hit": True,
                "resumed_from": 0,
            },
        }

    fetched = _transfer(source, node, spec, key_prefix, log, report=report)
    remote = _remote_archive(node, spec)
    if report is not None:
        report("installing", fetched.size)
    load_output = node.run(["docker", "load", "-i", remote], timeout=7200)
    if report is not None:
        report("verifying", fetched.size)
    log("installing", "docker load 完成，复核导入后镜像身份")
    loaded_reference = _loaded_image_reference(load_output)
    identity_verified_by = None
    loaded_content_id = None
    if hasattr(node, "image_identity") and loaded_reference:
        loaded_identity = node.image_identity(loaded_reference)
        actual = _image_identity_actual(loaded_identity)
        matched = _image_identity_matches(loaded_identity, expected, spec.image_content_id)
        loaded_content_id = _image_content_id(loaded_identity)
        if spec.image_content_id:
            if not actual or not matched:
                raise DeploymentStepError(
                    "image_identity_mismatch",
                    "导入后镜像内容身份与清单不一致",
                    {
                        "expected": expected,
                        "expected_content_id": _image_digest(spec.image_content_id),
                        "actual": actual,
                        "actual_content_id": loaded_content_id,
                        "loaded_reference": loaded_reference,
                    },
                )
            identity_verified_by = "image_content_id"
        elif not actual:
            raise DeploymentStepError(
                "image_identity_mismatch",
                "导入后镜像身份与清单不一致",
                {
                    "expected": expected,
                    "actual": actual,
                    "loaded_reference": loaded_reference,
                },
            )
        elif matched:
            identity_verified_by = "image_identity"
        else:
            # 旧签名清单只有构建环境镜像 ID；不同 Docker/存储后端加载后 ID 会变化。
            # 镜像包对象摘要与签名已校验，docker load 明确返回了引用且目标机实际镜像存在，
            # 按加载引用登记实际镜像身份并保留清单期望值供审计。
            log(
                "verifying",
                "构建镜像 ID 与目标节点加载身份不同；按已验签发布包与加载引用登记实际镜像身份",
            )
            identity_verified_by = "loaded_reference"
    else:
        if hasattr(node, "image_identity"):
            identity = node.image_identity(spec.image_id)
            actual = _image_identity_actual(identity)
            matched = _image_identity_matches(identity, expected, spec.image_content_id)
            loaded_content_id = _image_content_id(identity)
            verified_by = "image_content_id" if spec.image_content_id else "image_identity"
        else:
            actual = node.image_digest(spec.image_id)
            matched = actual is not None and _image_digest(actual) == expected
            loaded_content_id = None
            verified_by = "image_identity"
        if not matched or not actual:
            raise DeploymentStepError(
                "image_identity_mismatch",
                "导入后镜像身份与清单不一致",
                {
                    "expected": expected,
                    "actual": actual,
                    "loaded_reference": loaded_reference,
                },
            )
        identity_verified_by = verified_by
    # 入库记录目标机实际可用的镜像 ID：containerd 与 classic daemon 的 Id 口径可能不同，
    # 后续创建任务容器必须使用目标机自己的 Docker 能解析的 ID。
    node.remove(remote)
    resolved_content_id = (
        loaded_content_id or spec.image_content_id
        if hasattr(node, "image_identity")
        else None
    )
    return {
        "state": "succeeded",
        "stage": "verifying",
        "transferred_bytes": fetched.transferred_bytes,
        "image_id": spec.image_id,
        "image_digest": actual,
        "image_content_id": resolved_content_id,
        "identity_verified_by": identity_verified_by,
        "cache_hit": fetched.cache_hit,
        "receipt": {
            "kind": "runtime",
            "image_id": spec.image_id,
            "image_digest": actual,
            "image_content_id": resolved_content_id,
            "identity_verified_by": identity_verified_by,
            "loaded_reference": loaded_reference,
            "object_sha256": spec.sha256,
            "cache_hit": fetched.cache_hit,
            "resumed_from": fetched.resumed_from,
        },
    }


def execute_host_asset_component(
    spec: ComponentSpec,
    *,
    source: ReleaseSource,
    node,
    key_prefix: str,
    log: Callable[[str, str], None],
    report: Callable[[str, int], None] | None = None,
    force: bool = False,
) -> dict:
    """解包场景级宿主机辅助资产并登记路径；摘要一致的既有落盘直接跳过。"""
    if not spec.target_dir or not spec.asset_key or not spec.asset_version:
        raise DeploymentStepError(
            "host_asset_identity_missing",
            "宿主机辅助资产缺少落盘目录或版本",
            {"component_key": spec.component_key},
        )
    marker_path = f"{spec.target_dir.rstrip('/')}/{HOST_ASSET_MARKER}"
    if report is not None:
        report("checking", 0)
    log("checking", f"核对宿主机辅助资产 {spec.asset_key}@{spec.asset_version}")
    current = node.read_text(marker_path)
    if current and not (force or spec.force):
        try:
            payload = json.loads(current)
        except json.JSONDecodeError:
            payload = {}
        if (
            payload.get("sha256") == spec.sha256
            and payload.get("asset_key") == spec.asset_key
            and payload.get("asset_version") == spec.asset_version
        ):
            if report is not None:
                report("verifying", 0)
            log("verifying", f"目标机资产摘要一致，跳过：{spec.target_dir}")
            return {
                "state": "skipped",
                "stage": "verifying",
                "transferred_bytes": 0,
                "path": spec.target_dir,
                "sha256": spec.sha256,
                "cache_hit": True,
                "receipt": {
                    "kind": "host_asset",
                    "asset_key": spec.asset_key,
                    "asset_version": spec.asset_version,
                    "path": spec.target_dir,
                    "sha256": spec.sha256,
                    "cache_hit": True,
                    "resumed_from": 0,
                },
            }

    fetched = _transfer(source, node, spec, key_prefix, log, report=report)
    remote = _remote_archive(node, spec)
    if report is not None:
        report("installing", fetched.size)
    node.run(["mkdir", "-p", spec.target_dir], timeout=60)
    node.run(["tar", "--zstd", "-xf", remote, "-C", spec.target_dir], timeout=3600)
    if report is not None:
        report("verifying", fetched.size)
    log("installing", f"解包到 {spec.target_dir}")
    node.write_text(
        marker_path,
        json.dumps(
            {
                "asset_key": spec.asset_key,
                "asset_version": spec.asset_version,
                "sha256": spec.sha256,
                "object": spec.object_name,
            },
            sort_keys=True,
        )
        + "\n",
    )
    node.remove(remote)
    return {
        "state": "succeeded",
        "stage": "verifying",
        "transferred_bytes": fetched.transferred_bytes,
        "path": spec.target_dir,
        "sha256": spec.sha256,
        "cache_hit": fetched.cache_hit,
        "receipt": {
            "kind": "host_asset",
            "asset_key": spec.asset_key,
            "asset_version": spec.asset_version,
            "path": spec.target_dir,
            "sha256": spec.sha256,
            "object": spec.object_name,
            "cache_hit": fetched.cache_hit,
            "resumed_from": fetched.resumed_from,
        },
    }


DATASET_MARKER = ".autoeval-asset.json"


def _verify_dataset_content(
    spec: ComponentSpec,
    node,
    log: Callable[[str, str], None],
    bindings: dict[str, str] | None = None,
) -> tuple[list[dict], list[dict]]:
    active = bindings or spec.bindings or {}
    problems: list[dict] = []
    file_items = [
        (
            item,
            f"{str(active[str(item['binding'])]).rstrip('/')}/{item['path']}",
        )
        for item in spec.files
    ]
    targets = [target for _, target in file_items]
    if hasattr(node, "remote_sha256_many"):
        actuals = node.remote_sha256_many(targets)
    else:
        actuals = {target: node.remote_sha256(target) for target in targets}
    for item, target in file_items:
        actual = actuals.get(target)
        if actual == item["sha256"]:
            continue
        problems.append(
            {
                "kind": "file_missing" if actual is None else "file_digest_mismatch",
                "path": target,
                "expected": item["sha256"],
                "actual": actual,
            }
        )
        log("verifying", f"资产文件不符: {target}")
    for item in spec.directories:
        base = str(active[str(item["binding"])]).rstrip("/")
        relative = str(item.get("path") or "").strip()
        target = base if relative in {"", "."} else f"{base}/{relative}"
        entries = node.count_entries(target)
        if entries is not None and entries >= int(item.get("min_entries") or 0):
            continue
        problems.append(
            {
                "kind": "directory_missing" if entries is None else "directory_too_small",
                "path": target,
                "expected": item.get("min_entries"),
                "actual": entries,
            }
        )
        log("verifying", f"资产目录不符: {target}")

    missing_cases: list[dict] = []
    # 精度数据集（GPQA/MMMU-Pro）的 cases 只声明样本范围，不含 case 镜像引用；
    # 只有登记了镜像引用的条目才需要核对 Docker 镜像身份。
    image_cases = [
        case
        for case in spec.cases
        if isinstance(case, dict) and str(case.get("reference") or "").strip()
    ]
    if image_cases:
        references = [str(case["reference"]) for case in image_cases]
        if hasattr(node, "image_identities"):
            identities = node.image_identities(references)
        elif hasattr(node, "image_identity"):
            identities = {
                reference: node.image_identity(reference) for reference in references
            }
        elif hasattr(node, "image_digests"):
            digests = node.image_digests(references)
            identities = {
                reference: ({"Id": digests.get(reference)} if digests.get(reference) else None)
                for reference in references
            }
        else:
            identities = {}
            for reference in references:
                digest = node.image_digest(reference)
                identities[reference] = {"Id": digest} if digest else None
        for case in image_cases:
            reference = str(case["reference"])
            expected_image_id = str(case.get("image_id") or "")
            identity = identities.get(reference)
            if expected_image_id and _image_identity_matches(identity, expected_image_id):
                continue
            actual = _image_identity_actual(identity)
            missing_cases.append(
                {
                    "case_id": case.get("case_id"),
                    "reference": case["reference"],
                    "expected": expected_image_id,
                    "actual": actual,
                }
            )
    if missing_cases:
        log(
            "verifying",
            f"{len(missing_cases)}/{len(image_cases)} 个 case 镜像未就绪，首个："
            f"{missing_cases[0]['case_id']}",
        )
    return problems, missing_cases


def _raise_dataset_problems(
    spec: ComponentSpec,
    version: str,
    problems: list[dict],
    missing_cases: list[dict],
) -> None:
    if not problems and not missing_cases:
        return
    missing = any(
        item["kind"] in {"file_missing", "directory_missing", "directory_too_small"}
        for item in problems
    ) or any(item["actual"] is None for item in missing_cases)
    if problems:
        detail = f"：{problems[0]['kind']} {problems[0].get('path')}"
    else:
        detail = (
            f"：case {missing_cases[0]['case_id']} 镜像未就绪"
            f"（{missing_cases[0]['reference']}）"
        )
    raise DeploymentStepError(
        "asset_missing" if missing else "asset_digest_mismatch",
        f"数据集 {spec.component_key}@{version} 在目标节点未就绪{detail}",
        {
            "problems": problems[:20],
            "missing_cases": missing_cases[:20],
            "problem_count": len(problems) + len(missing_cases),
        },
    )


def _write_dataset_marker(spec: ComponentSpec, version: str, marker_path: str, node) -> None:
    node.write_text(
        marker_path,
        json.dumps(
            {
                "dataset_key": spec.component_key,
                "dataset_version": version,
                "manifest_sha256": spec.sha256,
                "bindings": spec.bindings,
                "files": [{"path": item["path"], "sha256": item["sha256"]} for item in spec.files],
                "directories": [
                    {
                        "binding": item["binding"],
                        "path": item.get("path") or "",
                        "min_entries": item.get("min_entries"),
                    }
                    for item in spec.directories
                ],
                "cases": {"total": len(spec.cases)},
            },
            sort_keys=True,
        )
        + "\n",
    )


def execute_dataset_component(
    spec: ComponentSpec,
    *,
    node,
    log: Callable[[str, str], None],
    report: Callable[[str, int], None] | None = None,
    force: bool = False,
    source: ReleaseSource | None = None,
) -> dict:
    """按资产目录核对节点文件、目录与 case 镜像，通过后写标记并登记路径。

    零下载跳过路径同样核对实际文件/目录/case 镜像；强制准备先解包到临时目录，
    复验通过后原子切换，失败不覆盖现有资产。
    """
    if not spec.bindings:
        raise DeploymentStepError(
            "dataset_binding_missing",
            "数据集组件缺少节点绑定",
            {"component_key": spec.component_key},
        )
    version = str(spec.asset_version or "")
    primary = str(spec.target_dir or next(iter(spec.bindings.values()))).rstrip("/")
    marker_path = f"{primary}/{DATASET_MARKER}"
    if report is not None:
        report("checking", 0)
    log("checking", f"核对数据集资产 {spec.component_key}@{version} 于 {primary}")

    if not (force or spec.force):
        current = node.read_text(marker_path)
        payload: dict = {}
        if current:
            try:
                payload = json.loads(current)
            except json.JSONDecodeError:
                payload = {}
        if (
            payload.get("manifest_sha256") == spec.sha256
            and payload.get("bindings") == spec.bindings
        ):
            problems, missing_cases = _verify_dataset_content(spec, node, log)
            if not problems and not missing_cases:
                if report is not None:
                    report("verifying", 0)
                log("verifying", "节点资产标记与内容一致，跳过准备（零下载）")
                return {
                    "state": "skipped",
                    "stage": "skipped",
                    "transferred_bytes": 0,
                    "path": primary,
                    "sha256": spec.sha256,
                    "cache_hit": True,
                    "receipt": {
                        "kind": "dataset",
                        "dataset_key": spec.component_key,
                        "dataset_version": version,
                        "manifest_sha256": spec.sha256,
                        "bindings": spec.bindings,
                        "path": primary,
                        "marker": marker_path,
                        "files_verified": len(spec.files),
                        "directories_verified": len(spec.directories),
                        "cases_verified": len(spec.cases),
                        "cache_hit": True,
                    },
                }
            log("verifying", "标记一致但节点内容缺失或漂移，重新执行准备")

    transferred = 0
    staging_by_binding: dict[str, str] = {}
    staging_root = f"{primary}.autoeval-staging-{uuid.uuid4().hex[:12]}"
    try:
        if spec.archives:
            if source is None:
                raise DeploymentStepError(
                    "dataset_archive_unavailable",
                    "缺少对象存储访问，无法下载数据集资产包",
                    {"component_key": spec.component_key},
                )
            for archive in spec.archives:
                binding = str(archive["binding"])
                staging = f"{staging_root}/{binding}"
                if report is not None:
                    report("downloading", transferred)
                fetched = source.fetch(
                    key_prefix=spec.asset_prefix,
                    object_name=str(archive["object"]),
                    sha256=str(archive["sha256"]),
                    size=archive.get("size"),
                    progress=(
                        (lambda done, _base=transferred: report("downloading", _base + done))
                        if report
                        else None
                    ),
                )
                log(
                    "downloading",
                    f"{archive['object']}: "
                    + (
                        "缓存命中，零下载"
                        if fetched.cache_hit
                        else f"已下载 {fetched.transferred_bytes} 字节"
                    ),
                )
                remote = (
                    f"{node.staging_dir}/{str(archive['sha256'])[:16]}-{archive['object']}"
                )
                if report is not None:
                    report("transferring", transferred)
                node.upload(
                    fetched.path,
                    remote,
                    progress=(
                        (lambda done, _base=transferred: report("transferring", _base + done))
                        if report
                        else None
                    ),
                )
                log("transferring", f"已传输 {archive['object']} 到 {remote}")
                if node.remote_sha256(remote) != str(archive["sha256"]):
                    raise DeploymentStepError(
                        "transfer_checksum_mismatch",
                        "数据集资产包摘要与清单不一致",
                        {"object": archive["object"], "remote": remote},
                    )
                node.run(["mkdir", "-p", staging], timeout=60)
                if report is not None:
                    report("installing", transferred + fetched.size)
                node.run(["tar", "--zstd", "-xf", remote, "-C", staging], timeout=3600)
                node.remove(remote)
                staging_by_binding[binding] = staging
                transferred += fetched.transferred_bytes
                log("installing", f"解包 {archive['object']} → {staging}（待复验后切换）")

        verify_bindings = {
            **spec.bindings,
            **{binding: path for binding, path in staging_by_binding.items()},
        }
        problems, missing_cases = _verify_dataset_content(
            spec, node, log, bindings=verify_bindings
        )
        _raise_dataset_problems(spec, version, problems, missing_cases)

        # 复验通过后再原子切换到最终绑定目录；失败保留原资产
        backups: dict[str, str] = {}
        committed: list[str] = []
        try:
            # 嵌套绑定（如 root 与 root/img）必须先提交父目录再提交子目录
            ordered_staging = sorted(
                staging_by_binding.items(),
                key=lambda item: str(spec.bindings[item[0]]).rstrip("/").count("/"),
            )
            for binding, staging in ordered_staging:
                target = str(spec.bindings[binding]).rstrip("/")
                parent = target.rsplit("/", 1)[0] if "/" in target else "."
                node.run(["mkdir", "-p", parent], timeout=60)
            for binding, staging in ordered_staging:
                target = str(spec.bindings[binding]).rstrip("/")
                backup = f"{target}.autoeval-backup-{uuid.uuid4().hex[:12]}"
                exists = _remote_exists(node, target)
                if exists:
                    node.run(["mv", target, backup], timeout=60)
                    backups[binding] = backup
                node.run(["mv", staging, target], timeout=60)
                committed.append(binding)
        except Exception:
            for binding in reversed(list(backups)):
                target = str(spec.bindings[binding]).rstrip("/")
                backup = backups[binding]
                try:
                    # 备份成功后立即登记恢复：即使 mv staging → target 失败也要还原旧目录
                    node.run(["rm", "-rf", target], timeout=60)
                    node.run(["mv", backup, target], timeout=60)
                except Exception:
                    logging.getLogger(__name__).debug(
                        "回滚数据集目录失败 target=%s", target, exc_info=True
                    )
            for binding, staging in staging_by_binding.items():
                if binding not in committed:
                    try:
                        node.run(["rm", "-rf", staging], timeout=60)
                    except Exception:
                        logging.getLogger(__name__).debug(
                            "清理数据集临时目录失败 staging=%s", staging, exc_info=True
                        )
            raise
        for binding, backup in backups.items():
            try:
                node.run(["rm", "-rf", backup], timeout=60)
            except Exception:
                logging.getLogger(__name__).debug(
                    "清理数据集备份目录失败 backup=%s", backup, exc_info=True
                )
        staging_by_binding.clear()
    finally:
        for staging in staging_by_binding.values():
            try:
                node.run(["rm", "-rf", staging], timeout=60)
            except Exception:
                logging.getLogger(__name__).debug(
                    "清理数据集临时目录失败 staging=%s", staging, exc_info=True
                )
        try:
            node.run(["rm", "-rf", staging_root], timeout=60)
        except Exception:
            logging.getLogger(__name__).debug(
                "清理数据集暂存根目录失败 staging=%s", staging_root, exc_info=True
            )

    if report is not None:
        report("installing", 0)
    _write_dataset_marker(spec, version, marker_path, node)
    log("installing", f"写入资产标记 {marker_path}")
    if report is not None:
        report("verifying", 0)
    log(
        "verifying",
        f"资产核对完成：{len(spec.files)} 个文件、{len(spec.directories)} 个目录、"
        f"{len(spec.cases)} 个 case 镜像",
    )
    return {
        "state": "succeeded",
        "stage": "verifying",
        "transferred_bytes": transferred,
        "path": primary,
        "sha256": spec.sha256,
        "cache_hit": False,
        "receipt": {
            "kind": "dataset",
            "dataset_key": spec.component_key,
            "dataset_version": version,
            "manifest_sha256": spec.sha256,
            "bindings": spec.bindings,
            "path": primary,
            "marker": marker_path,
            "files_verified": len(spec.files),
            "directories_verified": len(spec.directories),
            "cases_verified": len(spec.cases),
            "archives_installed": len(spec.archives),
            "cache_hit": False,
            "resumed_from": 0,
        },
    }


def _remote_exists(node, path: str) -> bool:
    """检查远端路径是否存在；不存在时 test 返回非零视为 False。"""
    try:
        result = node.run(["test", "-e", path], timeout=30)
    except Exception:  # noqa: BLE001 - test 非零或传输失败按不存在处理
        return False
    if isinstance(result, tuple):
        return bool(result[0] == 0)
    return result is not None


def execute_component(
    spec: ComponentSpec,
    *,
    source: ReleaseSource,
    node,
    key_prefix: str,
    log: Callable[[str, str], None],
    report: Callable[[str, int], None] | None = None,
) -> dict:
    if spec.component_kind == RUNTIME_COMPONENT:
        return execute_runtime_component(
            spec, source=source, node=node, key_prefix=key_prefix, log=log, report=report
        )
    if spec.component_kind == HOST_ASSET_COMPONENT:
        return execute_host_asset_component(
            spec, source=source, node=node, key_prefix=key_prefix, log=log, report=report
        )
    if spec.component_kind == DATASET_COMPONENT:
        return execute_dataset_component(
            spec, node=node, log=log, report=report, source=source
        )
    raise DeploymentStepError(
        "component_kind_unsupported",
        f"未知组件类型: {spec.component_kind}",
        {"component_key": spec.component_key},
    )


def _proxies_for(mode: str) -> dict | None:
    """直连显式禁用进程代理；受管代理与中转沿用下载进程的受控代理配置。"""
    return {} if mode == "direct" else None


def test_download_connectivity(settings, entry: dict, download_mode: str, object_name: str = RUNTIME_OBJECT):
    """从实际下载端探测发布对象可达性，返回脱敏的连通结果。"""
    source = S3ReleaseSource(settings, proxies=_proxies_for(download_mode))
    client = source._client()
    key = f"{release_key_prefix(entry)}/{object_name}"
    started = time.monotonic()
    try:
        response = client.head_object(Bucket=source._bucket, Key=key)
        return {
            "ok": True,
            "route": download_mode,
            "object": object_name,
            "key": key,
            "size": response.get("ContentLength"),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 -- 连通失败需要区分连接、鉴权与对象缺失
        return {
            "ok": False,
            "route": download_mode,
            "object": object_name,
            "key": key,
            "size": None,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "error": str(exc)[:400],
        }


def verify_release_entry_artifacts(
    entry: dict, manifest: dict, signature: dict, public_key: str
) -> None:
    """核对发布清单摘要、Ed25519 签名及索引条目字段，拒绝被篡改的发布。"""
    from autoeval.resources.release_signature import (
        manifest_digest,
        verify_manifest_signature,
    )

    digest = manifest_digest(manifest)
    expected_digest = str(entry.get("manifest_sha256") or "")
    if digest != expected_digest:
        raise DeploymentStepError(
            "release_manifest_mismatch",
            "发布清单摘要与索引条目不一致",
            {"expected": expected_digest, "actual": digest},
        )
    if not str(public_key or "").strip():
        raise DeploymentStepError(
            "release_signature_unverified",
            "未配置受信发布公钥，拒绝部署未验证发布",
            {"manifest_sha256": expected_digest},
        )
    ok, reason = verify_manifest_signature(manifest, signature, public_key)
    if not ok:
        raise DeploymentStepError(
            "release_signature_invalid",
            f"发布清单签名校验失败: {reason}",
            {"manifest_sha256": expected_digest, "reason": reason},
        )
    for field in ("tool", "scenario", "runtime_version", "arch", "image_id", "os"):
        if str(manifest.get(field) or "") != str(entry.get(field) or ""):
            raise DeploymentStepError(
                "release_manifest_mismatch",
                f"发布清单字段 {field} 与索引条目不一致",
                {
                    "field": field,
                    "manifest": manifest.get(field),
                    "index": entry.get(field),
                },
            )
    manifest_content = manifest.get("image_content_id")
    entry_content = entry.get("image_content_id")
    if (manifest_content or entry_content) and (
        not isinstance(manifest_content, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_content)
        or manifest_content != entry_content
    ):
        raise DeploymentStepError(
            "release_manifest_mismatch",
            "发布清单内容身份 image_content_id 非法或与索引条目不一致",
            {
                "field": "image_content_id",
                "manifest": manifest_content,
                "index": entry_content,
            },
        )
    manifest_objects = {
        str(item.get("name")): {
            "size": item.get("size"),
            "sha256": item.get("sha256"),
        }
        for item in manifest.get("objects") or []
        if isinstance(item, dict)
    }
    entry_objects = {
        str(item.get("name")): {
            "size": item.get("size"),
            "sha256": item.get("sha256"),
        }
        for item in entry.get("objects") or []
        if isinstance(item, dict)
    }
    if entry_objects and manifest_objects != entry_objects:
        raise DeploymentStepError(
            "release_manifest_mismatch",
            "发布清单对象列表与索引条目不一致",
            {"manifest": manifest_objects, "index": entry_objects},
        )
    if manifest.get("host_assets") != entry.get("host_assets"):
        raise DeploymentStepError(
            "release_manifest_mismatch",
            "发布清单宿主机辅助资产与索引条目不一致",
            {"manifest": manifest.get("host_assets"), "index": entry.get("host_assets")},
        )


def _release_object_store(settings):
    from autoeval.resources import runtime_deployments

    release_store = getattr(runtime_deployments, "release_store", None)
    if release_store is not None:
        store = release_store(settings)
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3",
            endpoint_url=store["endpoint"],
            aws_access_key_id=store["access_key"],
            aws_secret_access_key=store["secret_key"],
            region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=30, retries={"max_attempts": 2}),
        )
        return client, store["bucket"]
    from autoeval.catalog.datasets import storage

    return storage(settings), settings.s3_bucket


def _verify_release_entry(settings, entry: dict) -> None:
    client, bucket = _release_object_store(settings)
    prefix = release_key_prefix(entry)
    try:
        manifest = json.loads(
            client.get_object(Bucket=bucket, Key=f"{prefix}/manifest.json")["Body"].read()
        )
        signature = json.loads(
            client.get_object(Bucket=bucket, Key=f"{prefix}/manifest.sig")["Body"].read()
        )
    except Exception as exc:
        raise DeploymentStepError(
            "release_manifest_unavailable",
            f"读取发布清单或签名失败: {exc}",
            {"manifest_sha256": entry.get("manifest_sha256")},
        ) from exc
    verify_release_entry_artifacts(
        entry,
        manifest,
        signature,
        str(getattr(settings, "release_public_key", "") or ""),
    )


def _release_context(settings, deployment: RuntimeDeployment) -> tuple[dict, dict[tuple[str, str], dict]]:
    """同时取回发布条目与同场景的数据集资产定义，供数据集组件核对。"""
    index = load_release_index(settings)
    entry = select_release(
        index,
        deployment.tool,
        deployment.scenario,
        manifest_sha256=deployment.manifest_sha256,
        arch=deployment.arch,
    )
    assets = {
        (str(item.get("dataset_key")), str(item.get("dataset_version"))): item
        for item in dataset_assets_for(
            index, deployment.tool, deployment.scenario, deployment.arch
        )
    }
    return entry, assets


def ordered_components(rows: list[DeploymentComponent]) -> list[DeploymentComponent]:
    return sorted(
        rows,
        key=lambda row: (
            KIND_ORDER.get(row.component_kind, 9),
            row.component_key,
            str(row.id),
        ),
    )


async def _claim(sessions, component_id, attempt_id: str) -> bool:
    async with sessions() as session, session.begin():
        row = await session.scalar(
            select(DeploymentComponent)
            .where(DeploymentComponent.id == component_id)
            .with_for_update()
        )
        if row is None or row.state != "queued" or row.attempt_id != attempt_id:
            return False
        row.state = "checking"
        row.stage = "checking"
        return True


COMPONENT_RUNNING_STATES = {"checking", "downloading", "transferring", "installing", "verifying"}


async def _append_log(
    sessions,
    deployment_id,
    component_key: str,
    attempt_id: str,
    seq: int,
    line: str,
    *,
    complete: bool = False,
) -> None:
    """按尝试逐条追加日志块，前端轮询即可看到进行中的阶段输出。"""
    content = line if line.endswith("\n") else line + "\n"
    async with sessions() as session, session.begin():
        session.add(
            DeploymentLog(
                deployment_id=deployment_id,
                component_key=component_key,
                attempt_id=attempt_id,
                seq=seq,
                content=content,
                sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                complete=complete,
            )
        )


async def _mark_logs_complete(session, deployment_id, component_key: str, attempt_id: str) -> None:
    await session.execute(
        update(DeploymentLog)
        .where(
            DeploymentLog.deployment_id == deployment_id,
            DeploymentLog.component_key == component_key,
            DeploymentLog.attempt_id == attempt_id,
        )
        .values(complete=True)
    )


async def _set_progress(
    sessions, component_id, attempt_id: str, stage: str, transferred_bytes: int
) -> None:
    """刷新进行中的阶段与字节数；只更新同一尝试且未结束的组件。"""
    async with sessions() as session, session.begin():
        row = await session.scalar(
            select(DeploymentComponent)
            .where(DeploymentComponent.id == component_id)
            .with_for_update()
        )
        if row is None or row.attempt_id != attempt_id:
            return
        if row.state in {"succeeded", "skipped", "failed", "needs_reconcile"}:
            return
        if stage in COMPONENT_RUNNING_STATES:
            row.state = stage
        row.stage = stage
        row.transferred_bytes = max(0, int(transferred_bytes))


async def _finish_component(sessions, component_id, result: dict) -> None:
    async with sessions() as session, session.begin():
        row = await session.scalar(
            select(DeploymentComponent)
            .where(DeploymentComponent.id == component_id)
            .with_for_update()
        )
        if row is None:
            return
        row.state = result["state"]
        row.stage = result["stage"]
        row.transferred_bytes = int(result.get("transferred_bytes") or 0)
        # 辅助资产的清单身份以执行端核验通过的摘要为准，避免沿用未核实的声明值
        if result.get("sha256"):
            row.manifest_sha256 = str(result["sha256"])
        row.error_code = None
        row.error_message = None
        row.receipt = result.get("receipt")
        await _mark_logs_complete(session, row.deployment_id, row.component_key, row.attempt_id)


async def _fail_component(sessions, component_id, exc: Exception) -> None:
    async with sessions() as session, session.begin():
        row = await session.scalar(
            select(DeploymentComponent)
            .where(DeploymentComponent.id == component_id)
            .with_for_update()
        )
        if row is None:
            return
        row.state = "failed"
        row.stage = "failed"
        if isinstance(exc, DeploymentStepError):
            row.error_code = exc.code
            row.error_message = exc.message
        else:
            row.error_code = "internal_error"
            row.error_message = str(exc)[:500]
        await _mark_logs_complete(session, row.deployment_id, row.component_key, row.attempt_id)


async def _upsert_runtime_inventory(
    session, deployment, entry: dict, image_id: str | None = None
) -> None:
    selected_image_id = str(image_id or entry.get("image_id") or "")
    row = await session.scalar(
        select(RuntimeInventory).where(
            RuntimeInventory.ssh_resource_id == deployment.ssh_resource_id,
            RuntimeInventory.manifest_sha256 == deployment.manifest_sha256,
        )
    )
    if row is None:
        row = RuntimeInventory(
            ssh_resource_id=deployment.ssh_resource_id,
            tool=deployment.tool,
            scenario=deployment.scenario,
            runtime_version=deployment.runtime_version,
            os=str(entry.get("os") or "linux"),
            arch=deployment.arch,
            image_id=selected_image_id,
            manifest_sha256=deployment.manifest_sha256,
            installed_at=datetime.now(UTC),
        )
        session.add(row)
    else:
        row.state = "installed"
        row.image_id = selected_image_id
        row.installed_at = datetime.now(UTC)


async def _upsert_host_asset(session, deployment, component: DeploymentComponent) -> None:
    row = await session.scalar(
        select(HostAssetInventory).where(
            HostAssetInventory.ssh_resource_id == deployment.ssh_resource_id,
            HostAssetInventory.tool == deployment.tool,
            HostAssetInventory.scenario == deployment.scenario,
            HostAssetInventory.asset_key == component.component_key,
            HostAssetInventory.asset_version == str(component.dataset_version),
        )
    )
    values = {
        "object_name": component.object_name or "",
        "sha256": component.manifest_sha256,
        "node_path": component.target_dir or "",
        "state": "installed",
        "installed_at": datetime.now(UTC),
    }
    if row is None:
        session.add(
            HostAssetInventory(
                ssh_resource_id=deployment.ssh_resource_id,
                tool=deployment.tool,
                scenario=deployment.scenario,
                asset_key=component.component_key,
                asset_version=str(component.dataset_version),
                **values,
            )
        )
    else:
        for key, value in values.items():
            setattr(row, key, value)


async def _upsert_asset(
    session, deployment, component: DeploymentComponent, dataset_entry: dict | None = None
) -> None:
    row = await session.scalar(
        select(AssetInventory).where(
            AssetInventory.ssh_resource_id == deployment.ssh_resource_id,
            AssetInventory.tool == deployment.tool,
            AssetInventory.scenario == deployment.scenario,
            AssetInventory.dataset_key == component.component_key,
            AssetInventory.dataset_version == str(component.dataset_version),
        )
    )
    targets = binding_container_targets(dataset_entry)
    values = {
        "manifest_sha256": component.manifest_sha256,
        "node_path": component.target_dir,
        # 记录本次成功使用的绑定，供页面下次回填
        "bindings": component.bindings,
        "asset_scope": asset_scope(
            dataset_entry or {"dataset_version": str(component.dataset_version)}
        ),
        "container_targets": targets or None,
        "state": "ready",
        "prepared_at": datetime.now(UTC),
    }
    if row is None:
        session.add(
            AssetInventory(
                ssh_resource_id=deployment.ssh_resource_id,
                tool=deployment.tool,
                scenario=deployment.scenario,
                dataset_key=component.component_key,
                dataset_version=str(component.dataset_version),
                **values,
            )
        )
    else:
        for key, value in values.items():
            setattr(row, key, value)


async def _finalize_once(
    sessions,
    deployment_id,
    entry: dict,
    dataset_assets: dict | None = None,
    settings=None,
) -> str:
    """汇总组件结果；辅助资产失败时阻止本次 Runtime 登记为可部署。"""
    async with sessions() as session, session.begin():
        deployment = await session.scalar(
            select(RuntimeDeployment)
            .where(RuntimeDeployment.id == deployment_id)
            .with_for_update()
        )
        if deployment is None:
            raise DeploymentStepError("deployment_missing", "部署任务不存在")
        # 同节点不同部署任务并发 finalize 时串行化库存 upsert，避免唯一约束冲突
        sync_session = getattr(session, "sync_session", session)
        bind = getattr(sync_session, "bind", None)
        if bind is None and hasattr(sync_session, "get_bind"):
            try:
                bind = sync_session.get_bind()
            except Exception:  # noqa: BLE001 - 无法判断方言时跳过 advisory lock
                bind = None
        if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"deploy-finalize:{deployment.ssh_resource_id}"},
            )
        rows = (
            await session.scalars(
                select(DeploymentComponent).where(
                    DeploymentComponent.deployment_id == deployment_id
                )
            )
        ).all()
        deployment.status = aggregate_status([row.state for row in rows])
        runtime_rows = [row for row in rows if row.component_kind == RUNTIME_COMPONENT]
        host_rows = [row for row in rows if row.component_kind == HOST_ASSET_COMPONENT]
        dataset_rows = [row for row in rows if row.component_kind == DATASET_COMPONENT]
        completed = {"succeeded", "skipped"}
        if (
            runtime_rows
            and all(row.state in completed for row in runtime_rows)
            and all(row.state in completed for row in host_rows)
        ):
            actual_image_id = None
            for row in runtime_rows:
                receipt = row.receipt if isinstance(row.receipt, dict) else {}
                if str(receipt.get("image_digest") or "").strip():
                    actual_image_id = str(receipt["image_digest"])
                    break
            await _upsert_runtime_inventory(
                session, deployment, entry, actual_image_id
            )
        for row in host_rows:
            # 已就绪而跳过（stage=skipped）的项库存不变；只有经过执行端复验的项才写入
            if row.state in completed and row.stage != "skipped":
                await _upsert_host_asset(session, deployment, row)
        for row in dataset_rows:
            # 入队跳过要求库存路径与本次绑定一致，执行端跳过则已核验该路径标记；
            # 两种情况都以行内路径登记，避免库存路径与实际目录漂移
            if row.state in completed:
                dataset_entry = (dataset_assets or {}).get(
                    (row.component_key, str(row.dataset_version))
                )
                await _upsert_asset(session, deployment, row, dataset_entry)
                if settings is not None and dataset_entry is not None:
                    # 样本范围属于部署后的便捷登记，失败不阻断已成功的数据集库存
                    try:
                        from autoeval.resources.dataset_catalog import (
                            ensure_deployed_dataset_catalog,
                        )

                        async with session.begin_nested():
                            await ensure_deployed_dataset_catalog(
                                session, settings, deployment, row, dataset_entry
                            )
                    except Exception:
                        log.warning(
                            "登记数据集样本范围失败 dataset=%s",
                            row.component_key,
                            exc_info=True,
                        )
        return deployment.status


async def _finalize(
    sessions,
    deployment_id,
    entry: dict,
    dataset_assets: dict | None = None,
    settings=None,
) -> str:
    """库存 upsert 冲突时短暂重试，避免部署状态因并发提交回滚。"""
    for attempt in range(3):
        try:
            return await _finalize_once(
                sessions, deployment_id, entry, dataset_assets, settings
            )
        except IntegrityError:
            if attempt == 2:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))
    raise RuntimeError("unreachable")


async def _fail_pending(sessions, deployment_id, plan, exc: Exception) -> None:
    """准备阶段失败：把所有待执行组件标记为失败，保留已完成的组件结果。"""
    error = (
        exc
        if isinstance(exc, DeploymentStepError)
        else DeploymentStepError("deployment_unavailable", str(exc)[:400])
    )
    for component_id, attempt_id, _kind, key, _state in plan:
        if await _claim(sessions, component_id, attempt_id):
            await _append_log(
                sessions,
                deployment_id,
                key,
                attempt_id,
                1,
                f"[failed] {error.message}",
                complete=True,
            )
            await _fail_component(sessions, component_id, error)


TRANSIENT_COMPONENT_STATES = (
    "queued",
    "checking",
    "downloading",
    "transferring",
    "installing",
    "verifying",
)


class _Throttle:
    """进度上报限流：同一阶段 0.8 秒内只发一次事件。"""

    def __init__(self) -> None:
        self.stage: str | None = None
        self.at = 0.0

    def should_send(self, stage: str) -> bool:
        now = time.monotonic()
        if stage == self.stage and now - self.at < 0.8:
            return False
        self.stage = stage
        self.at = now
        return True


async def _write_with_retry(action, attempts: int = 3) -> None:
    """日志与进度写入失败时短暂重试；仍失败只降级为进程日志，不中断部署。"""
    for attempt in range(attempts):
        try:
            await action()
            return
        except SQLAlchemyError:
            if attempt == attempts - 1:
                log.warning("部署日志/进度写入失败，已降级为进程日志", exc_info=True)
                return
            await asyncio.sleep(0.2)


async def reconcile_interrupted_deployments(sessions) -> int:
    """API 重启后没有后台任务在推进：把非终态组件标为待对账，等待管理员重试。

    重试时执行端会先核对镜像 ID、资产标记或暂存对象，再决定跳过还是继续。
    """
    async with sessions() as session, session.begin():
        rows = (
            await session.scalars(
                select(DeploymentComponent).where(
                    DeploymentComponent.state.in_(TRANSIENT_COMPONENT_STATES)
                )
            )
        ).all()
        if not rows:
            return 0
        deployment_ids = {row.deployment_id for row in rows}
        for row in rows:
            row.state = "needs_reconcile"
            row.stage = "needs_reconcile"
        for deployment_id in deployment_ids:
            components = (
                await session.scalars(
                    select(DeploymentComponent).where(
                        DeploymentComponent.deployment_id == deployment_id
                    )
                )
            ).all()
            deployment = await session.get(RuntimeDeployment, deployment_id)
            if deployment is not None:
                deployment.status = aggregate_status([item.state for item in components])
        return len(deployment_ids)


async def run_deployment(sessions, settings, deployment_id: uuid.UUID) -> dict:
    """按组件执行一次部署；组件失败只影响自身，成功项与旧库存保持不变。"""
    async with sessions() as session:
        deployment = await session.get(RuntimeDeployment, deployment_id)
        if deployment is None:
            raise DeploymentStepError("deployment_missing", "部署任务不存在")
        binding = await session.get(SSHResourceBinding, deployment.ssh_resource_id)
        if binding is None:
            raise DeploymentStepError("node_missing", "目标 SSH 节点已不存在")
        rows = (
            await session.scalars(
                select(DeploymentComponent).where(
                    DeploymentComponent.deployment_id == deployment_id
                )
            )
        ).all()
        ordered = ordered_components(list(rows))
        plan = [
            (row.id, row.attempt_id, row.component_kind, row.component_key, row.state)
            for row in ordered
        ]
        active_resource_ids = {
            str(item) for item in (await session.scalars(select(SSHResourceBinding.id))).all()
        }

    try:
        entry, dataset_assets = await asyncio.to_thread(
            _release_context, settings, deployment
        )
        await asyncio.to_thread(_verify_release_entry, settings, entry)
        from autoeval.resources.ssh_resources import connection_for

        connection = connection_for(binding, settings)
        node = SSHNodeTransport(connection, scope=str(deployment_id))
        source = S3ReleaseSource(settings, proxies=_proxies_for(deployment.download_mode))
        key_prefix = release_key_prefix(entry)
    except Exception as exc:  # noqa: BLE001 -- 准备失败需要落到所有待执行组件
        await _fail_pending(sessions, deployment_id, plan, exc)
        await _finalize(sessions, deployment_id, {})
        return {
            "deployment_id": str(deployment_id),
            "status": "failed",
            "error": str(exc)[:400],
        }

    # 执行线程通过线程安全事件队列上报阶段、字节与日志，主协程按顺序落库
    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()
    seqs: dict[tuple[str, str], int] = {}

    def next_seq(key: str, attempt_id: str) -> int:
        seqs[(key, attempt_id)] = seqs.get((key, attempt_id), 0) + 1
        return seqs[(key, attempt_id)]

    async def consume() -> None:
        while True:
            item = await events.get()
            try:
                if item is None:
                    return
                if item[0] == "log":
                    _, did, ckey, attempt, stage, message = item
                    await _write_with_retry(
                        partial(
                            _append_log,
                            sessions,
                            did,
                            ckey,
                            attempt,
                            next_seq(ckey, attempt),
                            f"[{stage}] {message}",
                        )
                    )
                else:
                    _, cid, attempt, stage, transferred = item
                    await _write_with_retry(
                        partial(_set_progress, sessions, cid, attempt, stage, transferred)
                    )
            finally:
                events.task_done()

    consumer = asyncio.create_task(consume())
    try:
        for component_id, attempt_id, _kind, key, state in plan:
            if state != "queued":
                continue
            if not await _claim(sessions, component_id, attempt_id):
                continue

            throttle = _Throttle()

            def log(stage: str, message: str, _key=key, _attempt=attempt_id) -> None:
                loop.call_soon_threadsafe(
                    events.put_nowait, ("log", deployment_id, _key, _attempt, stage, message)
                )

            def report(
                stage: str,
                transferred: int,
                _cid=component_id,
                _attempt=attempt_id,
                _throttle=throttle,
            ) -> None:
                if not _throttle.should_send(stage):
                    return
                loop.call_soon_threadsafe(
                    events.put_nowait, ("progress", _cid, _attempt, stage, int(transferred))
                )

            try:
                async with sessions() as session:
                    row = await session.get(DeploymentComponent, component_id)
                    dataset_entry = dataset_assets.get(
                        (row.component_key, str(row.dataset_version))
                    )
                    spec = ComponentSpec.from_row(row, entry, dataset_entry)
                lock = artifact_lock(str(deployment.ssh_resource_id), spec.sha256)
                if lock.locked():
                    log("checking", "同节点同产物部署进行中，等待复用其结果")
                async with lock:
                    result = await asyncio.to_thread(
                        execute_component,
                        spec,
                        source=source,
                        node=node,
                        key_prefix=key_prefix,
                        log=log,
                        report=report,
                    )
                if spec.component_kind == RUNTIME_COMPONENT:
                    receipt = result.get("receipt")
                    if not isinstance(receipt, dict):
                        receipt = {}
                        result["receipt"] = receipt
                    runtime_image = str(
                        result.get("image_digest")
                        or receipt.get("image_digest")
                        or spec.image_id
                    )
                    try:
                        planning = await asyncio.to_thread(
                            ensure_planning_container,
                            node,
                            settings,
                            deployment.ssh_resource_id,
                            runtime_image,
                            active_resource_ids=active_resource_ids,
                        )
                        receipt["planning_container"] = planning
                        if planning.get("registered"):
                            log(
                                "verifying",
                                f"固定规划容器已登记 {planning['name']} "
                                f"({str(planning.get('container_id'))[:12]})",
                            )
                        else:
                            log(
                                "verifying",
                                f"固定规划容器 {planning['name']} 未能登记到 planning config："
                                f"{planning.get('registration_error')}",
                            )
                    except Exception as exc:  # noqa: BLE001 -- 由预检明确阻塞，不丢失已部署 Runtime
                        receipt["planning_container"] = {
                            "error": f"{type(exc).__name__}: {exc}"[:400]
                        }
                        log(
                            "verifying",
                            f"固定规划容器准备失败：{type(exc).__name__}: {str(exc)[:300]}",
                        )
                await events.join()
                await _finish_component(sessions, component_id, result)
            except Exception as exc:  # noqa: BLE001 -- 组件失败需要落到该项状态与日志
                await events.join()
                await _append_log(
                    sessions,
                    deployment_id,
                    key,
                    attempt_id,
                    next_seq(key, attempt_id),
                    f"[failed] {exc}",
                )
                await _fail_component(sessions, component_id, exc)
    finally:
        events.put_nowait(None)
        await consumer

    status = await _finalize(sessions, deployment_id, entry, dataset_assets, settings)
    return {"deployment_id": str(deployment_id), "status": status}
