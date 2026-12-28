"""按节点库存解析场景 Runtime 与数据集资产，供预检与提交使用。

对应 T4.1：预检不再只看静态执行模板，而是按 ``tool/scenario`` 的默认版本或管理员
显式选择的版本，结合节点架构，从 ``runtime_inventory`` 解析唯一镜像；随后逐个检查
所请求数据集在该节点 ``asset_inventory`` 中的准备状态，缺失或不兼容时返回可定位阻塞。
解析结果只描述"库存里有什么"，不触发下载或安装。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from autoeval.catalog.datasets import dataset_asset_key
from autoeval.resources.release_asset_meta import asset_scope, is_smoke_asset

COMPONENT_READY = "installed"
ASSET_READY = "ready"


def asset_key_for(dataset: str) -> str | None:
    return dataset_asset_key(dataset)


def dataset_version_matches(
    catalog_version: str | None,
    metadata: dict | None,
    candidate: str | None,
) -> bool:
    """判断库存 ``dataset_version`` 是否对应用户选定清单的目录版本。

    优先使用部署登记时写入的显式映射；兼容历史目录版本中携带部署版本前缀/子串
    （如 ``v1.1-0b9fabbb...`` 与 ``0b9fabb``）的情况。
    """
    candidate_text = str(candidate or "")
    if not candidate_text:
        return False
    mapped: list[str] = []
    if isinstance(metadata, dict):
        mapped = [str(item) for item in (metadata.get("deployment_dataset_versions") or []) if item]
        if metadata.get("deployment_dataset_version"):
            mapped.append(str(metadata["deployment_dataset_version"]))
    if mapped:
        return candidate_text in mapped
    version = str(catalog_version or "")
    if not version:
        return True
    if candidate_text == version:
        return True
    if len(candidate_text) >= 6 and candidate_text in version:
        return True
    return len(version) >= 6 and version in candidate_text


@dataclass
class SelectionBlocker:
    code: str
    message: str
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


def _blocker(code: str, message: str, **details) -> SelectionBlocker:
    return SelectionBlocker(code=code, message=message, details=details)


def _version_key(value) -> tuple:
    """版本号按数字段排序，兼容 `v3.1-20261207-master` 这类带前缀写法。"""
    parts: list[tuple[int, int, str]] = []
    for chunk in str(value or "").replace("_", "-").replace(".", "-").split("-"):
        parts.append((0, int(chunk), "") if chunk.isdigit() else (1, 0, chunk))
    return tuple(parts)


def is_smoke_dataset_version(value) -> bool:
    """兼容旧调用的版本名判断；新条目应声明 ``asset_scope``。"""
    return asset_scope({"dataset_version": value}) == "smoke"


def _asset_version_rank(row: dict) -> tuple:
    """全量版本优先于 smoke，同层级再按版本号与摘要稳定排序。"""
    return (
        0 if is_smoke_asset(row) else 1,
        _version_key(row.get("dataset_version")),
        str(row.get("manifest_sha256") or ""),
    )


def full_asset_publication_blockers(
    release_index: dict,
    *,
    tool: str,
    scenario: str,
    dataset_keys: list[str],
    full_versions_by_key: dict[str, list[str]],
) -> list[SelectionBlocker]:
    """已登记全量版本未在 OBS 发布索引中发布时给出明确阻塞。"""
    assets = [
        item
        for item in release_index.get("assets") or []
        if item.get("tool") == tool and item.get("scenario") == scenario
    ]
    blockers: list[SelectionBlocker] = []
    for key in dataset_keys:
        expected = [
            str(item)
            for item in (full_versions_by_key.get(str(key)) or [])
            if str(item).strip()
        ]
        if not expected:
            continue
        published = [
            str(item.get("dataset_version"))
            for item in assets
            if str(item.get("dataset_key")) == str(key)
        ]
        published_full = [
            str(item.get("dataset_version"))
            for item in assets
            if str(item.get("dataset_key")) == str(key) and not is_smoke_asset(item)
        ]
        missing = [
            version
            for version in expected
            if not any(
                dataset_version_matches(version, None, candidate)
                for candidate in published_full
            )
        ]
        if not missing:
            continue
        blockers.append(
            _blocker(
                "full_dataset_asset_not_published",
                f"数据集 {key} 已登记全量版本 {', '.join(missing)} 尚未在 OBS 发布",
                dataset_key=str(key),
                dataset_version=missing[0],
                missing=[
                    {"dataset_key": str(key), "dataset_version": version}
                    for version in missing
                ],
                published_versions=sorted(published),
            )
        )
    return blockers


def _runtime_version_key(row: dict) -> tuple:
    return _version_key(row.get("runtime_version"))


def _runtime_view(row: dict, *, resolved_from: str) -> dict:
    return {
        "runtime_version": str(row.get("runtime_version")),
        "arch": str(row.get("arch")),
        "manifest_sha256": str(row.get("manifest_sha256")),
        "image_id": str(row.get("image_id")),
        "is_default": bool(row.get("is_default")),
        "resolved_from": resolved_from,
    }


def _asset_view(row: dict) -> dict:
    return {
        "dataset_key": str(row.get("dataset_key")),
        "dataset_version": str(row.get("dataset_version")),
        "manifest_sha256": str(row.get("manifest_sha256")),
        "node_path": row.get("node_path"),
        "bindings": row.get("bindings"),
        "container_targets": row.get("container_targets"),
        "state": str(row.get("state")),
        "asset_scope": asset_scope(row),
        "is_smoke": is_smoke_asset(row),
    }


def select_runtime(
    runtime_rows: list[dict],
    asset_rows: list[dict],
    *,
    tool: str,
    scenario: str,
    dataset_keys: list[str] | None = None,
    runtime_version: str | None = None,
    runtime_manifest_sha256: str | None = None,
    arch: str | None = None,
    asset_versions: dict[str, str] | None = None,
    asset_version_metadata: dict[str, dict] | None = None,
    asset_manifest_sha256s: dict[str, str] | None = None,
) -> dict:
    """纯逻辑解析：默认版本优先，其次显式版本；数据集逐个核对准备状态。

    失败不抛异常，统一放进 ``blockers``；``ready`` 为 ``blockers`` 为空的便捷标记。
    显式传入冻结/清单绑定的版本或摘要时按精确身份选择，不回退到最新版本。
    """
    installed = [row for row in runtime_rows if str(row.get("state")) == COMPONENT_READY]
    available_versions = sorted(
        {str(row.get("runtime_version")) for row in installed}, key=_version_key
    )
    blockers: list[SelectionBlocker] = []
    warnings: list[str] = []
    runtime: dict | None = None

    if runtime_version:
        matched = [
            row
            for row in installed
            if str(row.get("runtime_version")) == runtime_version
            and (
                not runtime_manifest_sha256
                or str(row.get("manifest_sha256")) == runtime_manifest_sha256
            )
        ]
        if matched:
            runtime = _runtime_view(max(matched, key=_runtime_version_key), resolved_from="explicit")
        else:
            blockers.append(
                _blocker(
                    "runtime_not_installed",
                    f"{tool}/{scenario} 在目标节点没有安装 {runtime_version}",
                    requested=runtime_version,
                    requested_manifest_sha256=runtime_manifest_sha256,
                    available=available_versions,
                )
            )
    elif installed:
        defaults = [row for row in installed if row.get("is_default")]
        if defaults:
            runtime = _runtime_view(max(defaults, key=_runtime_version_key), resolved_from="default")
        else:
            runtime = _runtime_view(max(installed, key=_runtime_version_key), resolved_from="latest")
            warnings.append("未设置默认 Runtime 版本，按已安装的最新版本解析")
    else:
        blockers.append(
            _blocker(
                "runtime_not_installed",
                f"{tool}/{scenario} 尚未在目标节点部署 Runtime",
                available=available_versions,
            )
        )

    if runtime is not None and arch is not None and runtime["arch"] != arch:
        blockers.append(
            _blocker(
                "arch_unsupported",
                f"已安装版本只有 {runtime['arch']} 架构产物，请求为 {arch}",
                requested=arch,
                installed=runtime["arch"],
            )
        )

    ready_rows: dict[str, list[dict]] = {}
    for row in asset_rows:
        if str(row.get("state")) != ASSET_READY:
            continue
        ready_rows.setdefault(str(row.get("dataset_key")), []).append(row)
    known_assets = sorted(
        {str(row.get("dataset_key")) for row in asset_rows if row.get("dataset_key")}
    )
    datasets: list[dict] = []
    requested_versions = {str(key): str(value) for key, value in (asset_versions or {}).items()}
    requested_metadata = {
        str(key): value for key, value in (asset_version_metadata or {}).items()
    }
    requested_hashes = {
        str(key): str(value) for key, value in (asset_manifest_sha256s or {}).items()
    }
    requested_keys = list(dataset_keys or [])
    for key in requested_versions:
        if key not in requested_keys:
            requested_keys.append(key)
    for raw_key in requested_keys:
        key = str(raw_key)
        rows = ready_rows.get(key, [])
        expected_version = requested_versions.get(key)
        expected_sha = requested_hashes.get(key)
        if expected_version is not None or expected_sha is not None:
            matched = [
                row
                for row in rows
                if (
                    expected_version is None
                    or dataset_version_matches(
                        expected_version,
                        requested_metadata.get(key),
                        row.get("dataset_version"),
                    )
                )
                and (
                    expected_sha is None
                    or str(row.get("manifest_sha256")) == expected_sha
                )
            ]
            if not matched:
                blockers.append(
                    _blocker(
                        "dataset_asset_not_prepared",
                        f"节点尚未准备数据集 {key}"
                        + (
                            f" 的指定版本 {expected_version}"
                            if expected_version is not None
                            else ""
                        ),
                        dataset_key=key,
                        requested_version=expected_version,
                        requested_manifest_sha256=expected_sha,
                        available=known_assets,
                    )
                )
                continue
            row = max(matched, key=_asset_version_rank)
        else:
            if not rows:
                blockers.append(
                    _blocker(
                        "dataset_asset_not_prepared",
                        f"节点尚未准备数据集 {key}，请先在部署页完成准备",
                        dataset_key=key,
                        available=known_assets,
                    )
                )
                continue
            row = max(rows, key=_asset_version_rank)
        datasets.append(_asset_view(row))

    return {
        "tool": tool,
        "scenario": scenario,
        "runtime": runtime,
        "datasets": datasets,
        "resolved_from": runtime["resolved_from"] if runtime else None,
        "blockers": [item.to_dict() for item in blockers],
        "warnings": warnings,
        "ready": not blockers,
    }


async def load_runtime_selection(
    session,
    ssh_resource_id,
    *,
    tool: str,
    scenario: str,
    dataset_keys: list[str] | None = None,
    runtime_version: str | None = None,
    runtime_manifest_sha256: str | None = None,
    arch: str | None = None,
    asset_versions: dict[str, str] | None = None,
    asset_version_metadata: dict[str, dict] | None = None,
    asset_manifest_sha256s: dict[str, str] | None = None,
    release_index: dict | None = None,
    full_versions: dict[str, list[str]] | None = None,
) -> dict:
    """从数据库读取该节点的 Runtime 与数据集库存后解析。"""
    from sqlalchemy import select

    from autoeval.resources.runtime_deployments import AssetInventory, RuntimeInventory

    runtime_rows = (
        await session.scalars(
            select(RuntimeInventory).where(
                RuntimeInventory.ssh_resource_id == ssh_resource_id,
                RuntimeInventory.tool == tool,
                RuntimeInventory.scenario == scenario,
            )
        )
    ).all()
    asset_rows = (
        await session.scalars(
            select(AssetInventory).where(
                AssetInventory.ssh_resource_id == ssh_resource_id,
                AssetInventory.tool == tool,
                AssetInventory.scenario == scenario,
            )
        )
    ).all()
    result = select_runtime(
        [
            {
                "runtime_version": row.runtime_version,
                "arch": row.arch,
                "manifest_sha256": row.manifest_sha256,
                "image_id": row.image_id,
                "is_default": row.is_default,
                "state": row.state,
            }
            for row in runtime_rows
        ],
        [
            {
                "dataset_key": row.dataset_key,
                "dataset_version": row.dataset_version,
                "manifest_sha256": row.manifest_sha256,
                "node_path": row.node_path,
                "bindings": row.bindings,
                "container_targets": getattr(row, "container_targets", None),
                "asset_scope": getattr(row, "asset_scope", None),
                "state": row.state,
            }
            for row in asset_rows
        ],
        tool=tool,
        scenario=scenario,
        dataset_keys=dataset_keys,
        runtime_version=runtime_version,
        runtime_manifest_sha256=runtime_manifest_sha256,
        arch=arch,
        asset_versions=asset_versions,
        asset_version_metadata=asset_version_metadata,
        asset_manifest_sha256s=asset_manifest_sha256s,
    )
    if release_index is not None and full_versions:
        requested_keys = list(
            dict.fromkeys(
                [
                    *(dataset_keys or []),
                    *(asset_versions or {}).keys(),
                ]
            )
        )
        extra = full_asset_publication_blockers(
            release_index,
            tool=tool,
            scenario=scenario,
            dataset_keys=requested_keys,
            full_versions_by_key=full_versions,
        )
        if extra:
            result["blockers"].extend(item.to_dict() for item in extra)
            result["ready"] = False
    return result


async def preflight_selection(
    session,
    resource_id,
    *,
    scenario: str,
    dataset: str,
    dataset_version: str | None = None,
    dataset_version_metadata: dict | None = None,
    settings=None,
) -> dict | None:
    """提交/预检用的最佳努力解析：库存不可用时返回 ``None``，保持旧模板路径可用。"""
    import uuid

    from sqlalchemy.exc import SQLAlchemyError

    dataset_key = asset_key_for(dataset)
    if dataset_key is None:
        return None
    try:
        parsed = uuid.UUID(str(resource_id))
    except (TypeError, ValueError):
        return None
    try:
        from autoeval.resources.deployment_templates import scenario_tool

        tool = scenario_tool(scenario)
        full_versions: dict[str, list[str]] = {}
        release_index = None
        if settings is not None:
            from autoeval.resources.dataset_catalog import full_dataset_manifest_versions
            from autoeval.resources.runtime_deployments import (
                DeploymentError,
                load_release_index,
            )

            try:
                release_index = load_release_index(settings)
            except DeploymentError:
                release_index = None
            full_versions = await full_dataset_manifest_versions(
                session, [dataset_key], release_index=release_index
            )
        return await load_runtime_selection(
            session,
            parsed,
            tool=tool,
            scenario=scenario,
            dataset_keys=[dataset_key],
            asset_versions=({dataset_key: dataset_version} if dataset_version else None),
            asset_version_metadata=(
                {dataset_key: dataset_version_metadata}
                if dataset_version_metadata
                else None
            ),
            release_index=release_index,
            full_versions=full_versions or None,
        )
    except SQLAlchemyError:
        return None


SCENARIO_BY_FAMILY = {"aisbench": "llm_accuracy", "harbor": "harbor_agent"}


def selection_from_template(template: dict, base: dict | None = None) -> dict:
    """用实际选中的部署模板构造库存解析结果，确保模板与冻结身份同源。"""
    deployed = template.get("deployed_runtime") or {}
    base = base or {}
    runtime = dict(base.get("runtime") or {})
    runtime.update(
        {
            "runtime_version": deployed.get("runtime_version")
            or runtime.get("runtime_version"),
            "arch": deployed.get("arch") or runtime.get("arch"),
            "manifest_sha256": deployed.get("manifest_sha256")
            or runtime.get("manifest_sha256"),
            "image_id": deployed.get("image_reference") or runtime.get("image_id"),
            "is_default": bool(runtime.get("is_default")),
            "resolved_from": deployed.get("resolved_from")
            or runtime.get("resolved_from")
            or "default",
        }
    )
    dataset_key = deployed.get("dataset_key")
    base_asset = next(
        (
            item
            for item in base.get("datasets") or []
            if item.get("dataset_key") == dataset_key
        ),
        {},
    )
    asset = {
        **base_asset,
        "dataset_key": dataset_key,
        "dataset_version": deployed.get("dataset_version")
        or base_asset.get("dataset_version"),
        "manifest_sha256": deployed.get("asset_manifest_sha256")
        or base_asset.get("manifest_sha256"),
        "node_path": deployed.get("node_path") or base_asset.get("node_path"),
    }
    scenario = base.get("scenario") or SCENARIO_BY_FAMILY.get(
        str(template.get("family"))
    )
    return {
        "tool": base.get("tool") or "ais_bench",
        "scenario": scenario,
        "runtime": runtime,
        "datasets": [asset],
        "resolved_from": runtime.get("resolved_from"),
        "blockers": list(base.get("blockers") or []),
        "warnings": list(base.get("warnings") or []),
        "ready": not (base.get("blockers") or []),
    }
