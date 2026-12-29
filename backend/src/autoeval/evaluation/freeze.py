"""标准输入、Runtime 与数据集资产的独立冻结，以及派发前复核。

冻结身份随任务进入运行快照：Runtime 记版本、架构、发布清单摘要与完整镜像 ID，
每个数据集记版本、资产清单摘要、节点路径与绑定；标准输入记基准 revision 与评分文件
摘要。派发前用当前库存重算并逐项比较，出现漂移时阻塞该任务，未冻结的旧任务保持原
模板路径不受影响。
"""

from __future__ import annotations

from autoeval.catalog.standard_inputs import digest as standard_digest

SNAPSHOT_VERSION = "planned-run.v2"


def _samples_digest(samples: list[dict]) -> str | None:
    if not samples:
        return None
    return standard_digest({"samples": samples})


def build_frozen_identity(task: dict) -> dict | None:
    """从任务载荷生成冻结身份；没有库存解析结果时返回 ``None``（旧路径）。"""
    selection = task.get("runtime_selection") or {}
    runtime = selection.get("runtime")
    assets = selection.get("datasets") or []
    if not runtime and not assets:
        return None
    baseline = task.get("standard_baseline_source") or {}
    tool = task.get("tool") or {}
    identity = {
        "snapshot_version": SNAPSHOT_VERSION,
        "tool": {
            "family": tool.get("family"),
            "revision": tool.get("revision"),
        },
        "scenario": selection.get("scenario") or task.get("execution_mode"),
        "runtime": (
            {
                "runtime_version": runtime.get("runtime_version"),
                "arch": runtime.get("arch"),
                "manifest_sha256": runtime.get("manifest_sha256"),
                "image_id": runtime.get("image_id"),
                "resolved_from": runtime.get("resolved_from"),
            }
            if runtime
            else None
        ),
        "assets": [
            {
                "dataset_key": item.get("dataset_key"),
                "dataset_version": item.get("dataset_version"),
                "manifest_sha256": item.get("manifest_sha256"),
                "node_path": item.get("node_path"),
                "bindings": item.get("bindings"),
            }
            for item in assets
        ],
        "standard": {
            "revision": baseline.get("revision"),
            "repository": baseline.get("repository"),
            "benchmark": baseline.get("benchmark"),
            "baseline_sha256": (baseline.get("file") or {}).get("sha256"),
            "manifest_sha256": task.get("manifest_sha256"),
            "profile_sha256": task.get("profile_sha256"),
            "samples_sha256": _samples_digest(task.get("samples") or []),
        },
        "compilation_sha256": task.get("compilation_sha256"),
    }
    identity["digest"] = standard_digest(identity)
    return identity


def _drift(field: str, frozen, current) -> dict:
    return {"field": field, "frozen": frozen, "current": current}


def compare_identity(frozen: dict, current: dict) -> list[dict]:
    """用当前库存解析结果核对冻结身份；返回逐项漂移（空表示一致）。"""
    drift: list[dict] = []
    frozen_runtime = frozen.get("runtime")
    current_runtime = current.get("runtime")
    if frozen_runtime:
        if not current_runtime:
            drift.append(
                _drift("runtime", frozen_runtime.get("runtime_version"), None)
            )
        else:
            for field in ("runtime_version", "manifest_sha256", "image_id", "arch"):
                if frozen_runtime.get(field) != current_runtime.get(field):
                    drift.append(
                        _drift(
                            f"runtime.{field}",
                            frozen_runtime.get(field),
                            current_runtime.get(field),
                        )
                    )
    current_assets = {
        str(item.get("dataset_key")): item for item in current.get("datasets") or []
    }
    for asset in frozen.get("assets") or []:
        key = str(asset.get("dataset_key"))
        live = current_assets.get(key)
        if live is None:
            drift.append(_drift(f"asset.{key}", asset.get("dataset_version"), None))
            continue
        for field in ("dataset_version", "manifest_sha256", "node_path"):
            if asset.get(field) != live.get(field):
                drift.append(_drift(f"asset.{key}.{field}", asset.get(field), live.get(field)))
        if (asset.get("bindings") or {}) != (live.get("bindings") or {}):
            drift.append(
                _drift(
                    f"asset.{key}.bindings",
                    asset.get("bindings"),
                    live.get("bindings"),
                )
            )
    return drift


def standard_warnings(frozen: dict, current: dict) -> list[str]:
    """标准参考或评分文件偏差只告警，不阻塞执行。"""
    frozen_standard = frozen.get("standard") or {}
    current_standard = current.get("standard") or {}
    warnings: list[str] = []
    for field, label in (
        ("revision", "标准输入 revision"),
        ("baseline_sha256", "评分基线文件"),
        ("manifest_sha256", "样本清单"),
    ):
        before = frozen_standard.get(field)
        after = current_standard.get(field)
        if before and after and before != after:
            warnings.append(f"{label} 与冻结值不一致（冻结 {str(before)[:12]} / 当前 {str(after)[:12]}）")
    return warnings


def identity_digest(identity: dict) -> str:
    """独立摘要便于快照与审计核对。"""
    body = {key: value for key, value in identity.items() if key != "digest"}
    return standard_digest(body)


async def frozen_drift(session, task: dict, resource_id) -> list[dict]:
    """派发前复核：按当前库存重算并比较冻结身份。"""
    import uuid

    from sqlalchemy.exc import SQLAlchemyError

    from autoeval.resources.runtime_selection import load_runtime_selection

    frozen = task.get("frozen_identity")
    if not frozen or not resource_id:
        return []
    try:
        parsed = uuid.UUID(str(resource_id))
    except (TypeError, ValueError):
        return []
    scenario = str(frozen.get("scenario") or "")
    if not scenario:
        return []
    try:
        from autoeval.resources.deployment_templates import scenario_tool

        frozen_runtime = frozen.get("runtime") or {}
        frozen_assets = frozen.get("assets") or []
        dataset_keys = [str(item.get("dataset_key")) for item in frozen_assets]
        asset_versions = {
            str(item.get("dataset_key")): str(item.get("dataset_version"))
            for item in frozen_assets
            if item.get("dataset_key") is not None and item.get("dataset_version")
        }
        asset_hashes = {
            str(item.get("dataset_key")): str(item.get("manifest_sha256"))
            for item in frozen_assets
            if item.get("dataset_key") is not None and item.get("manifest_sha256")
        }
        current = await load_runtime_selection(
            session,
            parsed,
            tool=scenario_tool(scenario),
            scenario=scenario,
            dataset_keys=dataset_keys,
            runtime_version=frozen_runtime.get("runtime_version"),
            runtime_manifest_sha256=frozen_runtime.get("manifest_sha256"),
            asset_versions=asset_versions or None,
            asset_manifest_sha256s=asset_hashes or None,
        )
    except SQLAlchemyError:
        return []
    drift = compare_identity(frozen, current)
    if drift:
        drift.append({"field": "frozen_digest", "frozen": frozen.get("digest"), "current": None})
    return drift
