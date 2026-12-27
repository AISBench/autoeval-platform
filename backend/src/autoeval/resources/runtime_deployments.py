"""Runtime 镜像与数据集资产下发：可部署版本查询、部署、重试、日志与默认切换。

平台只做编排与库存：每个 ``tool/scenario/runtime_version/os/arch`` 对应一个完整镜像身份，
数据集按 ``dataset_key/dataset_version`` 独立登记。部署记录把 Runtime 与各数据集拆成独立
组件，失败项可单独重试并生成新的 ``attempt_id``；未复验通过的候选项不写入库存。
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from autoeval.identity.guards import Principal, require_admin
from autoeval.infrastructure.audit import record_audit
from autoeval.infrastructure.models import Base, Record
from autoeval.resources.models import SSHResourceBinding
from autoeval.resources.release_asset_meta import (
    asset_scope,
    binding_container_targets,
    is_smoke_asset,
)

RELEASE_INDEX_KEY = "images/autoeval_benchmark_runtimes/index.json"
RUNTIME_COMPONENT = "runtime"
HOST_ASSET_COMPONENT = "host_asset"
DATASET_COMPONENT = "dataset"
DEFAULT_DATASET_VERSION = "latest"
SUPPORTED_ARCHES = ("x86_64", "aarch64")

ADMIN_GUARD = Depends(require_admin)
log = logging.getLogger(__name__)


class RuntimeInventory(Record, Base):
    """按宿主机 + Runtime 发布身份登记的镜像库存。"""

    __tablename__ = "runtime_inventory"
    ssh_resource_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ssh_resource_binding.id", ondelete="RESTRICT")
    )
    tool: Mapped[str] = mapped_column(String(64))
    scenario: Mapped[str] = mapped_column(String(64))
    runtime_version: Mapped[str] = mapped_column(String(64))
    os: Mapped[str] = mapped_column(String(16), server_default="linux")
    arch: Mapped[str] = mapped_column(String(16))
    image_id: Mapped[str] = mapped_column(String(256))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), server_default="installed")
    is_default: Mapped[bool] = mapped_column(Boolean, server_default="false")
    installed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("ssh_resource_id", "manifest_sha256"),
        CheckConstraint("state IN ('installed','failed','pending')", name="ck_runtime_state"),
        CheckConstraint("arch IN ('x86_64','aarch64')", name="ck_runtime_arch"),
        Index("ix_runtime_inventory_scope", "ssh_resource_id", "tool", "scenario"),
    )


class AssetInventory(Record, Base):
    """按宿主机 + 数据集清单身份登记的资产库存。"""

    __tablename__ = "asset_inventory"
    ssh_resource_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ssh_resource_binding.id", ondelete="RESTRICT")
    )
    tool: Mapped[str] = mapped_column(String(64))
    scenario: Mapped[str] = mapped_column(String(64))
    dataset_key: Mapped[str] = mapped_column(String(128))
    dataset_version: Mapped[str] = mapped_column(String(64))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    node_path: Mapped[str | None] = mapped_column(String(512))
    # 上次成功准备使用的逻辑绑定 → 节点路径，页面据此回填
    bindings: Mapped[dict | None] = mapped_column(JSONB)
    # 发布条目的全量/smoke 层级与附加绑定容器挂载点；新资产不再依赖代码表
    asset_scope: Mapped[str | None] = mapped_column(String(16))
    container_targets: Mapped[dict | None] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(16), server_default="ready")
    is_default: Mapped[bool] = mapped_column(Boolean, server_default="false")
    prepared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "ssh_resource_id", "tool", "scenario", "dataset_key", "dataset_version"
        ),
        CheckConstraint("state IN ('ready','failed','preparing')", name="ck_asset_state"),
    )


class HostAssetInventory(Record, Base):
    """按宿主机 + ``tool/scenario/asset_key/asset_version`` 登记的宿主机辅助资产。

    ``harbor_agent`` 的 ``mini-swe-agent`` 离线依赖属于该类，与数据集资产互不覆盖。
    """

    __tablename__ = "host_asset_inventory"
    ssh_resource_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ssh_resource_binding.id", ondelete="RESTRICT")
    )
    tool: Mapped[str] = mapped_column(String(64))
    scenario: Mapped[str] = mapped_column(String(64))
    asset_key: Mapped[str] = mapped_column(String(128))
    asset_version: Mapped[str] = mapped_column(String(64))
    object_name: Mapped[str] = mapped_column(String(128))
    sha256: Mapped[str] = mapped_column(String(64))
    node_path: Mapped[str] = mapped_column(String(512))
    state: Mapped[str] = mapped_column(String(16), server_default="installed")
    installed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint(
            "ssh_resource_id", "tool", "scenario", "asset_key", "asset_version"
        ),
        CheckConstraint(
            "state IN ('installed','failed','pending')", name="ck_host_asset_state"
        ),
        Index(
            "ix_host_asset_inventory_scope",
            "ssh_resource_id",
            "tool",
            "scenario",
        ),
    )


class RuntimeDeployment(Record, Base):
    __tablename__ = "runtime_deployment"
    ssh_resource_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ssh_resource_binding.id", ondelete="RESTRICT")
    )
    tool: Mapped[str] = mapped_column(String(64))
    scenario: Mapped[str] = mapped_column(String(64))
    runtime_version: Mapped[str] = mapped_column(String(64))
    arch: Mapped[str] = mapped_column(String(16))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    download_mode: Mapped[str] = mapped_column(String(16), server_default="direct")
    proxy_ref: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), server_default="queued")
    created_by: Mapped[str] = mapped_column(String(256), server_default="local-operator")
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','succeeded','partial','failed')",
            name="ck_deployment_status",
        ),
        CheckConstraint(
            "download_mode IN ('direct','proxy','relay')", name="ck_deployment_mode"
        ),
        Index("ix_deployment_scope", "ssh_resource_id", "created_at"),
    )


class DeploymentComponent(Record, Base):
    __tablename__ = "deployment_component"
    deployment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runtime_deployment.id", ondelete="CASCADE")
    )
    component_kind: Mapped[str] = mapped_column(String(16))
    component_key: Mapped[str] = mapped_column(String(128))
    dataset_version: Mapped[str | None] = mapped_column(String(64))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    # 发布对象键与落盘目录在入队时锁定，重试沿用同一目标
    object_name: Mapped[str | None] = mapped_column(String(128))
    target_dir: Mapped[str | None] = mapped_column(String(512))
    # 数据集资产的逻辑绑定 → 节点路径，同样在入队时锁定
    bindings: Mapped[dict | None] = mapped_column(JSONB)
    force: Mapped[bool] = mapped_column(Boolean, server_default="false")
    state: Mapped[str] = mapped_column(String(24), server_default="queued")
    stage: Mapped[str] = mapped_column(String(24), server_default="queued")
    attempt_id: Mapped[str] = mapped_column(String(32))
    transferred_bytes: Mapped[int] = mapped_column(BigInteger, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    # 安装回执：镜像身份、对象摘要、落盘路径等可对账字段
    receipt: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (
        UniqueConstraint(
            "deployment_id", "component_kind", "component_key", "dataset_version",
            name="uq_deployment_component",
        ),
        CheckConstraint(
            "component_kind IN ('runtime','dataset','host_asset')", name="ck_component_kind"
        ),
        CheckConstraint(
            "state IN ('queued','checking','downloading','transferring','installing',"
            "'verifying','skipped','succeeded','failed','needs_reconcile')",
            name="ck_component_state",
        ),
    )


class DeploymentLog(Record, Base):
    """按尝试分块保存的脱敏日志；``complete`` 仅在完整性核对通过后置位。"""

    __tablename__ = "deployment_log"
    deployment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runtime_deployment.id", ondelete="CASCADE")
    )
    component_key: Mapped[str] = mapped_column(String(128))
    attempt_id: Mapped[str] = mapped_column(String(32))
    seq: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    complete: Mapped[bool] = mapped_column(Boolean, server_default="false")
    __table_args__ = (
        UniqueConstraint("deployment_id", "component_key", "attempt_id", "seq"),
    )


class DeploymentError(Exception):
    """可映射为 HTTP 响应的部署选择错误。"""

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class BindingOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=512)


class DatasetSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_key: str = Field(min_length=1, max_length=128)
    # 未显式给出时由平台使用数据集默认版本，页面无需手工填写
    dataset_version: str | None = Field(default=None, min_length=1, max_length=64)
    # 逻辑绑定 → 节点路径；缺省用资产定义登记的目录
    bindings: list[BindingOverride] = Field(default_factory=list)
    force: bool = False


class DeploymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    arch: str | None = None
    # 可选依赖按需选择；未选择时不生成组件
    host_assets: list[str] = Field(default_factory=list)
    datasets: list[DatasetSelection] = Field(default_factory=list)
    download_mode: Literal["direct", "proxy", "relay"] = "direct"
    proxy_ref: str | None = Field(default=None, max_length=128)


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    components: list[str] = Field(min_length=1)


class DefaultRuntimeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1, max_length=64)
    scenario: str = Field(min_length=1, max_length=64)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ConnectivityRequest(BaseModel):
    """下载端连通测试：在真正发起下载的 Worker 上探测发布对象。"""

    model_config = ConfigDict(extra="forbid")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    download_mode: Literal["direct", "proxy", "relay"] = "direct"
    proxy_ref: str | None = Field(default=None, max_length=128)


async def _execute_in_background(sessions, settings, deployment_id: uuid.UUID) -> None:
    """后台推进组件；并发与重启安全由组件尝试号与状态机兜底。"""
    from autoeval.resources.deployment_execution import run_deployment

    try:
        await run_deployment(sessions, settings, deployment_id)
    except Exception:
        log.exception("部署任务执行失败 deployment=%s", deployment_id)


def _actor(principal: Principal) -> str:
    return f"{principal.provider}:{principal.login}"


def release_store(settings) -> dict:
    """发布索引与镜像对象的存储配置；AE_RELEASE_S3_* 未配置时复用证据存储。"""
    access = settings.release_s3_access_key or settings.s3_access_key
    secret = settings.release_s3_secret_key or settings.s3_secret_key
    return {
        "endpoint": settings.release_s3_endpoint or settings.s3_endpoint,
        "bucket": settings.release_s3_bucket or settings.s3_bucket,
        "access_key": access.get_secret_value(),
        "secret_key": secret.get_secret_value(),
    }


def load_release_index(settings) -> dict:
    """读取发布索引；未配置对象存储时明确失败，不猜测版本。"""
    import boto3
    from botocore.config import Config

    store = release_store(settings)
    if not store["bucket"]:
        raise DeploymentError(503, "storage_unconfigured", "对象存储未配置，无法查询可部署版本")
    try:
        client = boto3.client(
            "s3",
            endpoint_url=store["endpoint"],
            aws_access_key_id=store["access_key"],
            aws_secret_access_key=store["secret_key"],
            region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=30, retries={"max_attempts": 2}),
        )
        payload = (
            client.get_object(Bucket=store["bucket"], Key=RELEASE_INDEX_KEY)["Body"].read()
        )
        return json.loads(payload)
    except Exception as exc:  # 对象存储客户端异常类型不稳定，统一转为可读错误
        raise DeploymentError(
            503, "release_index_unavailable", f"读取发布索引失败: {exc}"
        ) from exc


def select_releases(index: dict, tool: str, scenario: str) -> list[dict]:
    entries = [
        dict(item)
        for item in index.get("releases") or []
        if item.get("tool") == tool and item.get("scenario") == scenario
    ]
    entries.sort(key=lambda item: (str(item.get("runtime_version")), str(item.get("arch"))))
    return entries


def select_release(
    index: dict,
    tool: str,
    scenario: str,
    manifest_sha256: str | None = None,
    arch: str | None = None,
) -> dict:
    entries = select_releases(index, tool, scenario)
    if not entries:
        raise DeploymentError(
            404,
            "release_not_found",
            f"{tool}/{scenario} 没有已发布版本",
            {"tool": tool, "scenario": scenario},
        )
    if manifest_sha256 is not None:
        matched = [item for item in entries if item.get("manifest_sha256") == manifest_sha256]
        if not matched:
            raise DeploymentError(
                404,
                "release_not_found",
                "指定的发布摘要未登记",
                {"manifest_sha256": manifest_sha256},
            )
        entries = matched
    if arch is not None:
        matched = [item for item in entries if item.get("arch") == arch]
        if not matched:
            raise DeploymentError(
                409,
                "arch_unsupported",
                f"该版本没有 {arch} 架构产物",
                {
                    "requested": arch,
                    "supported": sorted({str(item.get("arch")) for item in entries}),
                },
            )
        entries = matched
    return entries[-1]


def load_asset_catalog(index: dict) -> list[dict]:
    """发布索引中的数据集资产目录；缺省为空，不猜测版本。"""
    return [dict(item) for item in index.get("assets") or []]


def expand_binding_path(path: str, workdir: str | None) -> str | None:
    """展开 ``{workdir}/...`` 绑定模板；缺工作目录时返回 ``None``。"""
    text = str(path or "")
    if text.startswith("{workdir}/"):
        if not workdir:
            return None
        return f"{str(workdir).rstrip('/')}/{text[len('{workdir}/') :]}"
    return text


def _binding_path(value: str, field: str) -> str:
    text = str(value or "").strip()
    if not text.startswith("/") or ".." in text.split("/") or text == "/":
        raise DeploymentError(
            422,
            "invalid_binding_path",
            f"{field} 必须是规范化绝对路径",
            {"value": value},
        )
    return text


def dataset_assets_for(
    index: dict, tool: str, scenario: str, arch: str | None = None
) -> list[dict]:
    """某场景已登记的数据集资产，附带架构支持结论。"""
    rows = [
        dict(item)
        for item in load_asset_catalog(index)
        if item.get("tool") == tool and item.get("scenario") == scenario
    ]
    rows.sort(key=lambda item: (str(item.get("dataset_key")), str(item.get("dataset_version"))))
    for item in rows:
        supported = [str(value) for value in item.get("architectures") or []]
        blocked = arch is not None and arch not in supported
        item["arch_supported"] = not blocked
        item["unsupported_reason"] = (
            f"该数据集只有 {'/'.join(supported)} 架构产物，节点为 {arch}" if blocked else None
        )
        item["asset_scope"] = asset_scope(item)
        item["is_smoke"] = is_smoke_asset(item)
        item["container_targets"] = binding_container_targets(item)
    return rows


def _dataset_asset_rank(item: dict) -> tuple:
    """默认版本优先全量资产，避免 smoke 版本按字典序压过全量版本。"""
    return (
        0 if is_smoke_asset(item) else 1,
        str(item.get("dataset_version") or ""),
    )


def resolve_dataset_selection(
    index: dict,
    tool: str,
    scenario: str,
    selection: dict,
    arch: str | None,
    workdir: str | None = None,
    full_manifest_versions: list[str] | None = None,
) -> dict:
    """锁定数据集版本、清单摘要与节点绑定；未可用或架构不兼容时明确拒绝。"""
    from autoeval.resources.runtime_selection import dataset_version_matches

    dataset_key = str(selection.get("dataset_key"))
    entries = [
        dict(item)
        for item in load_asset_catalog(index)
        if item.get("tool") == tool
        and item.get("scenario") == scenario
        and item.get("dataset_key") == dataset_key
    ]
    if not entries:
        raise DeploymentError(
            404,
            "dataset_not_found",
            f"{tool}/{scenario} 没有登记数据集 {dataset_key}",
            {
                "dataset_key": dataset_key,
                "known": sorted(
                    str(item.get("dataset_key"))
                    for item in dataset_assets_for(index, tool, scenario)
                ),
            },
        )
    full_versions = [
        str(item) for item in (full_manifest_versions or []) if str(item).strip()
    ]
    published_full = [item for item in entries if not is_smoke_asset(item)]

    def published_versions() -> list[str]:
        return sorted(str(item.get("dataset_version")) for item in entries)

    def matches_published_full(version: str) -> bool:
        return any(
            dataset_version_matches(
                version, None, str(item.get("dataset_version") or "")
            )
            for item in published_full
        )

    missing_full = [
        version for version in full_versions if not matches_published_full(version)
    ]

    def missing_full_asset(requested: str | None = None) -> DeploymentError:
        versions = list(missing_full)
        if requested and requested not in versions and not matches_published_full(requested):
            versions.append(requested)
        if not versions and full_versions:
            versions = list(full_versions)
        return DeploymentError(
            409,
            "full_dataset_asset_not_published",
            f"数据集 {dataset_key} 已登记全量版本 {', '.join(versions)} 尚未在 OBS 发布",
            {
                "dataset_key": dataset_key,
                "dataset_version": versions[0] if versions else None,
                "missing": [
                    {"dataset_key": dataset_key, "dataset_version": version}
                    for version in versions
                ],
                "published_versions": published_versions(),
            },
        )

    version = str(selection.get("dataset_version") or DEFAULT_DATASET_VERSION)
    if version == DEFAULT_DATASET_VERSION:
        if full_versions:
            if missing_full:
                raise missing_full_asset()
            candidates = [
                item
                for item in published_full
                if any(
                    dataset_version_matches(
                        expected, None, str(item.get("dataset_version") or "")
                    )
                    for expected in full_versions
                )
            ]
            if not candidates:
                raise missing_full_asset()
            entry = max(candidates, key=_dataset_asset_rank)
        else:
            # 未指定版本时优先全量版本；仅当不存在全量 manifest 时才允许退回 smoke
            entry = max(entries, key=_dataset_asset_rank)
    else:
        matched = [item for item in entries if str(item.get("dataset_version")) == version]
        if not matched:
            if full_versions and missing_full:
                raise missing_full_asset(version)
            raise DeploymentError(
                404,
                "dataset_version_not_found",
                f"数据集 {dataset_key} 没有版本 {version}",
                {
                    "dataset_key": dataset_key,
                    "dataset_version": version,
                    "known": sorted(str(item.get("dataset_version")) for item in entries),
                },
            )
        entry = max(matched, key=_dataset_asset_rank)
        if not is_smoke_asset(entry) and full_versions and missing_full:
            raise missing_full_asset()
    resolved_version = str(entry.get("dataset_version"))
    if not entry.get("available", True):
        raise DeploymentError(
            409,
            "dataset_unavailable",
            f"数据集 {dataset_key}@{resolved_version} 不可用: "
            f"{entry.get('unavailable_reason') or '未登记可信来源'}",
            {"dataset_key": dataset_key, "dataset_version": resolved_version},
        )
    supported = [str(value) for value in entry.get("architectures") or []]
    if arch is not None and arch not in supported:
        raise DeploymentError(
            409,
            "arch_unsupported",
            f"数据集 {dataset_key}@{resolved_version} 无 {arch} 架构产物",
            {"requested": arch, "supported": supported},
        )
    declared = entry.get("bindings") or []
    bindings: dict[str, str] = {}
    for item in declared:
        name = str(item.get("name"))
        resolved = expand_binding_path(str(item.get("default_path") or ""), workdir)
        if resolved is None:
            raise DeploymentError(
                422,
                "binding_workdir_missing",
                f"数据集 {dataset_key} 的绑定 {name} 需要节点工作目录才能展开",
                {"dataset_key": dataset_key, "binding": name},
            )
        bindings[name] = _binding_path(resolved, f"bindings.{name}")
    for override in selection.get("bindings") or []:
        name = str(override.get("name"))
        if name not in bindings:
            raise DeploymentError(
                422,
                "invalid_binding",
                f"数据集 {dataset_key} 没有绑定 {name}",
                {"dataset_key": dataset_key, "unknown": name, "known": sorted(bindings)},
            )
        bindings[name] = _binding_path(override.get("path"), f"bindings.{name}")
    if not bindings:
        raise DeploymentError(
            422,
            "dataset_binding_missing",
            f"数据集 {dataset_key} 未声明节点绑定",
            {"dataset_key": dataset_key},
        )
    primary = next(iter(bindings))
    return {
        **entry,
        "tool": tool,
        "scenario": scenario,
        "dataset_version": resolved_version,
        "bindings_resolved": bindings,
        "target_dir": bindings[primary],
        "force": bool(selection.get("force")),
    }


def plan_components(
    runtime_entry: dict,
    datasets: list[dict],
    existing_host_assets: dict[tuple[str, str], dict] | None = None,
    requested_host_assets: list[str] | None = None,
) -> list[dict]:
    """Runtime、可选依赖与数据集拆成独立组件；未选择的依赖与数据集不生成组件。

    ``datasets`` 为已锁定版本与摘要的资产条目（见 ``resolve_dataset_selection``）：
    数据集组件一律入队，由执行端按绑定目录与资产标记判断是否零下载跳过，避免按
    库存记录推断而漏检绑定变化。``existing_host_assets`` 以 ``(asset_key,
    asset_version)`` 为键，状态为 ``installed`` 且摘要一致时跳过。
    """
    components = [
        {
            "component_kind": RUNTIME_COMPONENT,
            "component_key": RUNTIME_COMPONENT,
            "dataset_version": None,
            "manifest_sha256": runtime_entry["manifest_sha256"],
            "object_name": "image.docker.tar.zst",
            "target_dir": None,
            "force": False,
            "state": "queued",
            "stage": "queued",
        }
    ]
    host = runtime_entry.get("host_assets")
    requested = list(dict.fromkeys(requested_host_assets or []))
    if requested:
        if not host:
            raise DeploymentError(
                422,
                "host_asset_not_available",
                "该 Runtime 版本未声明可选依赖",
                {"requested": requested},
            )
        if host.get("asset_key") not in requested:
            raise DeploymentError(
                422,
                "host_asset_not_available",
                f"该版本没有可选依赖 {requested[0]}",
                {"requested": requested, "available": [host.get("asset_key")]},
            )
        current = (existing_host_assets or {}).get(
            (host.get("asset_key"), host.get("asset_version"))
        )
        ready = (
            current is not None
            and current.get("state") == "installed"
            and current.get("sha256") == host.get("sha256")
        )
        components.append(
            {
                "component_kind": HOST_ASSET_COMPONENT,
                "component_key": str(host["asset_key"]),
                "dataset_version": str(host["asset_version"]),
                "manifest_sha256": str(host["sha256"]),
                "object_name": str(host.get("object") or "host-assets.tar.zst"),
                "target_dir": str(host["target_dir"]),
                "force": False,
                "state": "skipped" if ready else "queued",
                "stage": "skipped" if ready else "queued",
            }
        )
    seen: set[tuple[str, str]] = set()
    for item in datasets:
        version = str(item["dataset_version"])
        key = (item["dataset_key"], version)
        if key in seen:
            raise DeploymentError(
                422,
                "duplicate_dataset",
                f"数据集重复选择: {item['dataset_key']}@{version}",
                {"dataset_key": item["dataset_key"]},
            )
        seen.add(key)
        components.append(
            {
                "component_kind": DATASET_COMPONENT,
                "component_key": item["dataset_key"],
                "dataset_version": version,
                "manifest_sha256": str(item["manifest_sha256"]),
                "object_name": None,
                "target_dir": str(item["target_dir"]),
                "bindings": dict(item["bindings_resolved"]),
                "force": bool(item.get("force")),
                "state": "queued",
                "stage": "queued",
            }
        )
    return components


def aggregate_status(states: list[str]) -> str:
    """部署整体状态：单项失败为失败，存在跳过或成功混合时为部分完成。"""
    if not states:
        return "queued"
    if any(state in {"queued", "checking", "downloading", "transferring", "installing", "verifying"} for state in states):
        return "running"
    failed = [state for state in states if state in {"failed", "needs_reconcile"}]
    succeeded = [state for state in states if state in {"succeeded", "skipped"}]
    if failed and not succeeded:
        return "failed"
    if failed:
        return "partial"
    return "succeeded"


def retryable_components(components: list[dict], keys: list[str]) -> list[dict]:
    """只允许重试失败组件；成功或跳过项保持不变。"""
    failed = {
        item["component_key"]: item
        for item in components
        if item.get("state") in {"failed", "needs_reconcile"}
    }
    unknown = [key for key in keys if key not in failed]
    if unknown:
        raise DeploymentError(
            409,
            "component_not_retryable",
            "只能重试失败的组件",
            {"requested": keys, "failed": sorted(failed)},
        )
    return [failed[key] for key in keys]


def apply_default(values: list[dict], manifest_sha256: str) -> list[dict]:
    """默认版本映射独立更新：同一作用域只保留一个默认项，目标必须已安装。"""
    target = next(
        (item for item in values if item.get("manifest_sha256") == manifest_sha256),
        None,
    )
    if target is None:
        raise DeploymentError(
            404, "inventory_not_found", "该版本未安装到目标节点", {"manifest_sha256": manifest_sha256}
        )
    state = target.get("state")
    if state is not None and state != "installed":
        raise DeploymentError(
            409,
            "runtime_not_installed",
            "目标版本尚未安装完成，不能设为默认",
            {"manifest_sha256": manifest_sha256, "state": state},
        )
    for item in values:
        item["is_default"] = item.get("manifest_sha256") == manifest_sha256
    return values


def component_view(row: DeploymentComponent) -> dict:
    return {
        "component_kind": row.component_kind,
        "component_key": row.component_key,
        "dataset_version": row.dataset_version,
        "manifest_sha256": row.manifest_sha256,
        "object_name": row.object_name,
        "target_dir": row.target_dir,
        "bindings": row.bindings,
        "force": row.force,
        "state": row.state,
        "stage": row.stage,
        "attempt_id": row.attempt_id,
        "transferred_bytes": row.transferred_bytes,
        "error_code": row.error_code,
        "error_message": row.error_message,
        "receipt": row.receipt,
    }


def release_view(
    entry: dict,
    installed: dict[str, dict],
    arch: str | None,
    asset_entries: list[dict] | None = None,
    prepared: dict[tuple[str, str], dict] | None = None,
    workdir: str | None = None,
) -> dict:
    current = installed.get(entry.get("manifest_sha256", ""), {})
    unsupported = None
    if arch is not None and entry.get("arch") != arch:
        unsupported = f"该版本只有 {entry.get('arch')} 架构产物，节点为 {arch}"
    dataset_assets = []
    for item in asset_entries or []:
        # 同一 dataset_key/version 可能被不同工具/场景共用（如 Harbor 与 Pier 的 DeepSWE），
        # 优先按完整作用域匹配，未带作用域的旧调用仍按 dataset_key/version 回退。
        scoped_key = (
            str(entry.get("tool")),
            str(entry.get("scenario")),
            str(item.get("dataset_key")),
            str(item.get("dataset_version")),
        )
        legacy_key = (str(item.get("dataset_key")), str(item.get("dataset_version")))
        status = (prepared or {}).get(scoped_key) or (prepared or {}).get(legacy_key, {})
        # 旧库存行只记了主路径：按首个绑定名回填，避免退回与节点无关的缺省目录
        prepared_bindings = status.get("bindings")
        if not prepared_bindings and status.get("node_path"):
            declared = item.get("bindings") or []
            if declared:
                prepared_bindings = {
                    str(declared[0].get("name")): str(status["node_path"])
                }
        dataset_assets.append(
            {
                "dataset_key": item.get("dataset_key"),
                "dataset_version": item.get("dataset_version"),
                "asset_scope": asset_scope(item),
                "is_smoke": bool(item.get("is_smoke", is_smoke_asset(item))),
                "manifest_sha256": item.get("manifest_sha256"),
                "architectures": list(item.get("architectures") or []),
                "available": bool(item.get("available", True)),
                "unavailable_reason": item.get("unavailable_reason"),
                "arch_supported": bool(item.get("arch_supported", True)),
                "unsupported_reason": item.get("unsupported_reason"),
                "container_targets": dict(item.get("container_targets") or {}),
                "bindings": [
                    {
                        "name": binding.get("name"),
                        "default_path": (
                            expand_binding_path(
                                str(binding.get("default_path") or ""), workdir
                            )
                            or binding.get("default_path")
                        ),
                        "container_target": binding.get("container_target")
                        or binding.get("target"),
                    }
                    for binding in item.get("bindings") or []
                ],
                "file_count": len(item.get("files") or []),
                "case_count": int(item.get("case_count") or 0),
                "sample_count": int(item.get("case_count") or 0),
                "loader": item.get("loader"),
                "source": item.get("source"),
                "prepared": status.get("state") == "ready",
                "prepared_manifest_sha256": status.get("manifest_sha256"),
                # 上次成功准备的绑定路径，页面优先回填
                "prepared_bindings": prepared_bindings,
            }
        )
    return {
        "tool": entry.get("tool"),
        "scenario": entry.get("scenario"),
        "runtime_version": entry.get("runtime_version"),
        "os": entry.get("os"),
        "arch": entry.get("arch"),
        "manifest_sha256": entry.get("manifest_sha256"),
        "image_id": entry.get("image_id"),
        "package_bytes": entry.get("package_bytes"),
        "installed": bool(current),
        "installed_state": current.get("state"),
        "is_default": bool(current.get("is_default")),
        "host_assets": entry.get("host_assets"),
        "dataset_assets": dataset_assets,
        "deployable": unsupported is None,
        "unsupported_reason": unsupported,
    }


router = APIRouter(prefix="/api/autoeval/v1", tags=["runtime deployments"])


async def _binding_or_404(session, binding_id: uuid.UUID) -> SSHResourceBinding:
    row = await session.get(SSHResourceBinding, binding_id)
    if row is None:
        raise HTTPException(404, "SSH 节点未登记")
    return row


@router.get("/ssh-resources/{binding_id}/runtime-releases")
async def list_runtime_releases(
    binding_id: uuid.UUID,
    request: Request,
    principal: Principal = ADMIN_GUARD,
    tool: str | None = None,
    scenario: str | None = None,
    arch: str | None = None,
):
    if arch is not None and arch not in SUPPORTED_ARCHES:
        raise HTTPException(422, f"arch 必须是 {', '.join(SUPPORTED_ARCHES)} 之一")
    try:
        index = load_release_index(request.app.state.settings)
        async with request.app.state.sessions() as session:
            binding = await _binding_or_404(session, binding_id)
            rows = (
                await session.scalars(
                    select(RuntimeInventory).where(
                        RuntimeInventory.ssh_resource_id == binding_id,
                        RuntimeInventory.tool == tool if tool else True,
                        RuntimeInventory.scenario == scenario if scenario else True,
                    )
                )
            ).all()
            installed = {row.manifest_sha256: {
                "state": row.state, "is_default": row.is_default
            } for row in rows}
            asset_rows = (
                await session.scalars(
                    select(AssetInventory).where(
                        AssetInventory.ssh_resource_id == binding_id
                    )
                )
            ).all()
            prepared = {
                (row.tool, row.scenario, row.dataset_key, row.dataset_version): {
                    "state": row.state,
                    "manifest_sha256": row.manifest_sha256,
                    "node_path": row.node_path,
                    "bindings": row.bindings,
                }
                for row in asset_rows
            }
        entries = [
            item
            for item in index.get("releases") or []
            if (tool is None or item.get("tool") == tool)
            and (scenario is None or item.get("scenario") == scenario)
        ]
        entries.sort(
            key=lambda item: (
                str(item.get("tool")),
                str(item.get("scenario")),
                str(item.get("runtime_version")),
                str(item.get("arch")),
            )
        )
        data = [
            release_view(
                item,
                installed,
                arch,
                dataset_assets_for(
                    index,
                    str(item.get("tool")),
                    str(item.get("scenario")),
                    arch,
                ),
                prepared,
                workdir=binding.workdir,
            )
            for item in entries
        ]
        if not data:
            raise HTTPException(404, "没有匹配的可部署版本")
    except DeploymentError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署库存数据库不可用") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.get("/ssh-resources/{binding_id}/runtime-selection")
async def resolve_runtime_selection(
    binding_id: uuid.UUID,
    request: Request,
    principal: Principal = ADMIN_GUARD,
    tool: str = "",
    scenario: str = "",
    datasets: str = "",
    runtime_version: str | None = None,
    arch: str | None = None,
):
    """预检与提交使用的场景库存解析：唯一 Runtime 身份 + 数据集准备状态。"""
    if not tool or not scenario:
        raise HTTPException(422, "必须指定 tool 与 scenario")
    from autoeval.resources.runtime_selection import load_runtime_selection

    requested = [item.strip() for item in datasets.split(",") if item.strip()]
    try:
        from autoeval.resources.dataset_catalog import full_dataset_manifest_versions

        async with request.app.state.sessions() as session:
            await _binding_or_404(session, binding_id)
            try:
                release_index = load_release_index(request.app.state.settings)
            except DeploymentError:
                release_index = None
            full_versions = await full_dataset_manifest_versions(
                session, requested, release_index=release_index
            )
            data = await load_runtime_selection(
                session,
                binding_id,
                tool=tool,
                scenario=scenario,
                dataset_keys=requested,
                runtime_version=runtime_version,
                arch=arch,
                release_index=release_index,
                full_versions=full_versions or None,
            )
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署库存数据库不可用") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.post("/ssh-resources/{binding_id}/deployment-connectivity")
async def check_deployment_connectivity(
    binding_id: uuid.UUID,
    body: ConnectivityRequest,
    request: Request,
    principal: Principal = ADMIN_GUARD,
    tool: str = "",
    scenario: str = "",
):
    """从实际下载端探测发布对象；页面据此提示直连、代理或中转是否可用。"""
    if not tool or not scenario:
        raise HTTPException(422, "必须指定 tool 与 scenario")
    try:
        index = load_release_index(request.app.state.settings)
        entry = select_release(
            index, tool, scenario, manifest_sha256=body.manifest_sha256
        )
        async with request.app.state.sessions() as session:
            await _binding_or_404(session, binding_id)
        from autoeval.resources.deployment_execution import test_download_connectivity

        data = await asyncio.to_thread(
            test_download_connectivity,
            request.app.state.settings,
            entry,
            body.download_mode,
        )
    except DeploymentError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署库存数据库不可用") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.get("/ssh-resources/{binding_id}/asset-inventory")
async def list_asset_inventory(
    binding_id: uuid.UUID,
    request: Request,
    principal: Principal = ADMIN_GUARD,
    tool: str | None = None,
    scenario: str | None = None,
):
    """节点上已准备的数据集资产与宿主机辅助资产库存，供页面展示就绪状态。"""
    try:
        async with request.app.state.sessions() as session:
            await _binding_or_404(session, binding_id)
            asset_query = select(AssetInventory).where(
                AssetInventory.ssh_resource_id == binding_id
            )
            if tool:
                asset_query = asset_query.where(AssetInventory.tool == tool)
            if scenario:
                asset_query = asset_query.where(AssetInventory.scenario == scenario)
            rows = (await session.scalars(asset_query)).all()
            host_query = select(HostAssetInventory).where(
                HostAssetInventory.ssh_resource_id == binding_id
            )
            if tool:
                host_query = host_query.where(HostAssetInventory.tool == tool)
            if scenario:
                host_query = host_query.where(HostAssetInventory.scenario == scenario)
            host_rows = (await session.scalars(host_query)).all()
        data = {
            "datasets": [
                {
                    "tool": row.tool,
                    "scenario": row.scenario,
                    "dataset_key": row.dataset_key,
                    "dataset_version": row.dataset_version,
                    "manifest_sha256": row.manifest_sha256,
                    "node_path": row.node_path,
                    "bindings": row.bindings,
                    "asset_scope": row.asset_scope,
                    "container_targets": row.container_targets,
                    "state": row.state,
                    "is_default": row.is_default,
                    "prepared_at": row.prepared_at.isoformat() if row.prepared_at else None,
                }
                for row in rows
            ],
            "host_assets": [
                {
                    "tool": row.tool,
                    "scenario": row.scenario,
                    "asset_key": row.asset_key,
                    "asset_version": row.asset_version,
                    "object_name": row.object_name,
                    "sha256": row.sha256,
                    "node_path": row.node_path,
                    "state": row.state,
                    "installed_at": row.installed_at.isoformat() if row.installed_at else None,
                }
                for row in host_rows
            ],
        }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署库存数据库不可用") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.post("/ssh-resources/{binding_id}/deployments", status_code=201)
async def create_deployment(
    binding_id: uuid.UUID,
    body: DeploymentRequest,
    request: Request,
    background: BackgroundTasks,
    principal: Principal = ADMIN_GUARD,
    tool: str = "",
    scenario: str = "",
):
    if not tool or not scenario:
        raise HTTPException(422, "必须指定 tool 与 scenario")
    if body.arch is not None and body.arch not in SUPPORTED_ARCHES:
        raise HTTPException(422, f"arch 必须是 {', '.join(SUPPORTED_ARCHES)} 之一")
    try:
        index = load_release_index(request.app.state.settings)
        entry = select_release(
            index, tool, scenario, manifest_sha256=body.manifest_sha256, arch=body.arch
        )
        async with request.app.state.sessions() as session, session.begin():
            binding = await _binding_or_404(session, binding_id)
            from autoeval.resources.dataset_catalog import full_dataset_manifest_versions

            full_versions = await full_dataset_manifest_versions(
                session,
                [item.dataset_key for item in body.datasets],
                release_index=index,
            )
            host_rows = (
                await session.scalars(
                    select(HostAssetInventory).where(
                        HostAssetInventory.ssh_resource_id == binding_id,
                        HostAssetInventory.tool == tool,
                        HostAssetInventory.scenario == scenario,
                    )
                )
            ).all()
            existing_host_assets = {
                (row.asset_key, row.asset_version): {
                    "state": row.state,
                    "sha256": row.sha256,
                }
                for row in host_rows
            }
            resolved_datasets = [
                resolve_dataset_selection(
                    index,
                    tool,
                    scenario,
                    item.model_dump(),
                    str(entry["arch"]),
                    workdir=binding.workdir,
                    full_manifest_versions=full_versions.get(item.dataset_key),
                )
                for item in body.datasets
            ]
            components = plan_components(
                entry,
                resolved_datasets,
                existing_host_assets,
                body.host_assets,
            )
            deployment = RuntimeDeployment(
                ssh_resource_id=binding_id,
                tool=tool,
                scenario=scenario,
                runtime_version=str(entry["runtime_version"]),
                arch=str(entry["arch"]),
                manifest_sha256=str(entry["manifest_sha256"]),
                download_mode=body.download_mode,
                proxy_ref=body.proxy_ref,
                status=aggregate_status([item["state"] for item in components]),
                created_by=_actor(principal),
            )
            session.add(deployment)
            await session.flush()
            for item in components:
                session.add(
                    DeploymentComponent(
                        deployment_id=deployment.id,
                        attempt_id=uuid.uuid4().hex,
                        **item,
                    )
                )
            record_audit(
                session,
                action="deployment.create",
                resource_type="runtime_deployment",
                resource_id=str(deployment.id),
                run_id=None,
                outcome="accepted",
                request_id=request.state.request_id,
                details={
                    "ssh_resource_id": str(binding_id),
                    "tool": tool,
                    "scenario": scenario,
                    "manifest_sha256": body.manifest_sha256,
                    "download_mode": body.download_mode,
                    "host_assets": body.host_assets,
                    "datasets": [
                        {
                            "dataset_key": item["dataset_key"],
                            "dataset_version": item["dataset_version"],
                            "force": item["force"],
                            "bindings": item["bindings_resolved"],
                        }
                        for item in resolved_datasets
                    ],
                },
                actor=_actor(principal),
            )
            data = {
                "deployment_id": str(deployment.id),
                "status": deployment.status,
                "components": components,
            }
    except DeploymentError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署任务数据库不可用") from exc
    background.add_task(
        _execute_in_background,
        request.app.state.sessions,
        request.app.state.settings,
        uuid.UUID(data["deployment_id"]),
    )
    return {"data": data, "request_id": request.state.request_id}


@router.get("/deployments/{deployment_id}")
async def get_deployment(
    deployment_id: uuid.UUID, request: Request, principal: Principal = ADMIN_GUARD
):
    try:
        async with request.app.state.sessions() as session:
            deployment = await session.get(RuntimeDeployment, deployment_id)
            if deployment is None:
                raise HTTPException(404, "部署任务不存在")
            rows = (
                await session.scalars(
                    select(DeploymentComponent)
                    .where(DeploymentComponent.deployment_id == deployment_id)
                    .order_by(DeploymentComponent.component_kind, DeploymentComponent.component_key)
                )
            ).all()
        data = {
            "deployment_id": str(deployment.id),
            "ssh_resource_id": str(deployment.ssh_resource_id),
            "tool": deployment.tool,
            "scenario": deployment.scenario,
            "runtime_version": deployment.runtime_version,
            "arch": deployment.arch,
            "manifest_sha256": deployment.manifest_sha256,
            "download_mode": deployment.download_mode,
            "status": deployment.status,
            "created_by": deployment.created_by,
            "components": [component_view(row) for row in rows],
        }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署任务数据库不可用") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.post("/deployments/{deployment_id}/retry")
async def retry_deployment(
    deployment_id: uuid.UUID,
    body: RetryRequest,
    request: Request,
    background: BackgroundTasks,
    principal: Principal = ADMIN_GUARD,
):
    try:
        async with request.app.state.sessions() as session, session.begin():
            deployment = await session.scalar(
                select(RuntimeDeployment)
                .where(RuntimeDeployment.id == deployment_id)
                .with_for_update()
            )
            if deployment is None:
                raise HTTPException(404, "部署任务不存在")
            rows = (
                await session.scalars(
                    select(DeploymentComponent).where(
                        DeploymentComponent.deployment_id == deployment_id
                    )
                )
            ).all()
            selected = retryable_components([component_view(row) for row in rows], body.components)
            by_key = {row.component_key: row for row in rows}
            for item in selected:
                row = by_key[item["component_key"]]
                row.state = "queued"
                row.stage = "queued"
                row.attempt_id = uuid.uuid4().hex
                row.error_code = None
                row.error_message = None
                row.transferred_bytes = 0
                row.receipt = None
            states = [row.state for row in rows]
            deployment.status = aggregate_status(states)
            record_audit(
                session,
                action="deployment.retry",
                resource_type="runtime_deployment",
                resource_id=str(deployment_id),
                run_id=None,
                outcome="accepted",
                request_id=request.state.request_id,
                details={"components": body.components},
                actor=_actor(principal),
            )
            data = {
                "deployment_id": str(deployment_id),
                "status": deployment.status,
                "attempts": {
                    item["component_key"]: by_key[item["component_key"]].attempt_id
                    for item in selected
                },
            }
    except DeploymentError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署任务数据库不可用") from exc
    background.add_task(
        _execute_in_background,
        request.app.state.sessions,
        request.app.state.settings,
        deployment_id,
    )
    return {"data": data, "request_id": request.state.request_id}


@router.get("/deployments/{deployment_id}/logs")
async def deployment_logs(
    deployment_id: uuid.UUID,
    request: Request,
    principal: Principal = ADMIN_GUARD,
    component: str | None = None,
    attempt_id: str | None = None,
    offset: int = 0,
    limit: int = 200,
):
    if offset < 0 or not 1 <= limit <= 500:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            deployment = await session.get(RuntimeDeployment, deployment_id)
            if deployment is None:
                raise HTTPException(404, "部署任务不存在")
            query = select(DeploymentLog).where(DeploymentLog.deployment_id == deployment_id)
            if component:
                query = query.where(DeploymentLog.component_key == component)
            if attempt_id:
                query = query.where(DeploymentLog.attempt_id == attempt_id)
            rows = (
                await session.scalars(
                    query.order_by(
                        DeploymentLog.component_key, DeploymentLog.attempt_id, DeploymentLog.seq
                    )
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
        data = [
            {
                "component_key": row.component_key,
                "attempt_id": row.attempt_id,
                "seq": row.seq,
                "content": row.content,
                "sha256": row.sha256,
                "complete": row.complete,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows[:limit]
        ]
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署日志数据库不可用") from exc
    return {
        "data": data,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


@router.post("/ssh-resources/{binding_id}/runtime-default")
async def switch_default_runtime(
    binding_id: uuid.UUID,
    body: DefaultRuntimeRequest,
    request: Request,
    principal: Principal = ADMIN_GUARD,
):
    """默认版本切换与安装分开授权，独立记审计。"""
    try:
        async with request.app.state.sessions() as session, session.begin():
            await _binding_or_404(session, binding_id)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": json.dumps(["runtime-default", str(binding_id), body.tool, body.scenario])},
            )
            rows = (
                await session.scalars(
                    select(RuntimeInventory)
                    .where(
                        RuntimeInventory.ssh_resource_id == binding_id,
                        RuntimeInventory.tool == body.tool,
                        RuntimeInventory.scenario == body.scenario,
                    )
                    .with_for_update()
                )
            ).all()
            values = apply_default(
                [
                    {
                        "manifest_sha256": row.manifest_sha256,
                        "is_default": row.is_default,
                        "state": row.state,
                        "row": row,
                    }
                    for row in rows
                ],
                body.manifest_sha256,
            )
            for item in values:
                item["row"].is_default = item["is_default"]
            record_audit(
                session,
                action="runtime.default.switch",
                resource_type="ssh_resource",
                resource_id=str(binding_id),
                run_id=None,
                outcome="accepted",
                request_id=request.state.request_id,
                details={
                    "tool": body.tool,
                    "scenario": body.scenario,
                    "manifest_sha256": body.manifest_sha256,
                },
                actor=_actor(principal),
            )
    except DeploymentError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "部署库存数据库不可用") from exc
    return {
        "data": {
            "ssh_resource_id": str(binding_id),
            "tool": body.tool,
            "scenario": body.scenario,
            "default_manifest_sha256": body.manifest_sha256,
        },
        "request_id": request.state.request_id,
    }
