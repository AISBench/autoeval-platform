"""按节点库存解析场景 Runtime 与数据集资产，供预检与提交使用。

对应 T4.1：预检不再只看静态执行模板，而是按 ``tool/scenario`` 的默认版本或管理员
显式选择的版本，结合节点架构，从 ``runtime_inventory`` 解析唯一镜像；随后逐个检查
所请求数据集在该节点 ``asset_inventory`` 中的准备状态，缺失或不兼容时返回可定位阻塞。
解析结果只描述"库存里有什么"，不触发下载或安装。
"""

from __future__ import annotations

from dataclasses import dataclass, field

COMPONENT_READY = "installed"
ASSET_READY = "ready"

# 数据集展示名 → 资产目录键；未登记的数据集不参与库存核对
DATASET_ASSET_KEYS = {
    "GPQA": "gpqa",
    "MMMU-Pro": "mmmu_pro",
    "DeepSWE": "deepswe",
    "AutomationBench": "automation_bench",
}


def asset_key_for(dataset: str) -> str | None:
    return DATASET_ASSET_KEYS.get(str(dataset or "").strip())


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
        "state": str(row.get("state")),
    }


def select_runtime(
    runtime_rows: list[dict],
    asset_rows: list[dict],
    *,
    tool: str,
    scenario: str,
    dataset_keys: list[str] | None = None,
    runtime_version: str | None = None,
    arch: str | None = None,
) -> dict:
    """纯逻辑解析：默认版本优先，其次显式版本；数据集逐个核对准备状态。

    失败不抛异常，统一放进 ``blockers``；``ready`` 为 ``blockers`` 为空的便捷标记。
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
            row for row in installed if str(row.get("runtime_version")) == runtime_version
        ]
        if matched:
            runtime = _runtime_view(matched[-1], resolved_from="explicit")
        else:
            blockers.append(
                _blocker(
                    "runtime_not_installed",
                    f"{tool}/{scenario} 在目标节点没有安装 {runtime_version}",
                    requested=runtime_version,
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

    ready_assets: dict[str, dict] = {}
    for row in asset_rows:
        if str(row.get("state")) != ASSET_READY:
            continue
        key = str(row.get("dataset_key"))
        rank = (
            _version_key(row.get("dataset_version")),
            str(row.get("manifest_sha256") or ""),
        )
        current = ready_assets.get(key)
        if current is None or rank > current[0]:
            ready_assets[key] = (rank, row)
    ready_assets = {key: value[1] for key, value in ready_assets.items()}
    known_assets = sorted(
        {str(row.get("dataset_key")) for row in asset_rows if row.get("dataset_key")}
    )
    datasets: list[dict] = []
    for key in dataset_keys or []:
        row = ready_assets.get(str(key))
        if row is None:
            blockers.append(
                _blocker(
                    "dataset_asset_not_prepared",
                    f"节点尚未准备数据集 {key}，请先在部署页完成准备",
                    dataset_key=key,
                    available=known_assets,
                )
            )
            continue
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
    arch: str | None = None,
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
    return select_runtime(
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
                "state": row.state,
            }
            for row in asset_rows
        ],
        tool=tool,
        scenario=scenario,
        dataset_keys=dataset_keys,
        runtime_version=runtime_version,
        arch=arch,
    )


async def preflight_selection(
    session, resource_id, *, scenario: str, dataset: str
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
        return await load_runtime_selection(
            session,
            parsed,
            tool="ais_bench",
            scenario=scenario,
            dataset_keys=[dataset_key],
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
