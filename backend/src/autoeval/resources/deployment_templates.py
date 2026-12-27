"""由平台部署结果合成执行模板与环境绑定。

场景 Runtime 与数据集资产通过部署页落到节点后，执行模板应由平台产生而不是要求管理员
在 SSH 资源池手工登记：镜像身份取自 ``runtime_inventory``，数据目录取自
``asset_inventory`` 的绑定路径。旧的手工模板仅用于历史快照回放。
"""

from __future__ import annotations

from pathlib import PurePosixPath

from autoeval.catalog.datasets import dataset_asset_key

SCENARIO_BY_FAMILY = {
    "aisbench": "llm_accuracy",
    "harbor": "harbor_agent",
    "pier": "pier_agent",
}
# 执行族对应的 Runtime 工具身份：Pier 是独立工具，其余两族仍属 ais_bench
TOOL_BY_FAMILY = {"aisbench": "ais_bench", "harbor": "ais_bench", "pier": "pier"}
# 需要节点 Docker socket 与场景解释器的执行族
AGENT_FAMILIES = ("harbor", "pier")
FAMILY_PYTHON = {"harbor": "/opt/venvs/harbor/bin/python", "pier": "/opt/venvs/pier/bin/python"}
# 场景 Runtime 镜像内的 AISBench 源码根与数据目录约定（两个线镜像实测均为 /benchmark）
IN_IMAGE_TOOL_ROOT = "/benchmark"
AISBENCH_DATASETS_TARGET = "/benchmark/ais_bench/datasets"
# Harbor/Pier 网络预算由运行时预检从 Docker 默认地址池自动计算，可由
# AE_HARBOR_NETWORK_CAPACITY 显式覆盖（兼容旧手工模板）。
# 宿主机辅助资产在运行容器内的挂载点（Harbor 从此目录按 agent 名挑选离线包）
HOST_ASSET_TARGETS = {"mini-swe-agent": "/opt/autoeval/agent-deps"}
# 精度数据集附加绑定（MMMU-Pro 冒烟/全量资产的图片目录）在容器内的挂载点
DATASET_BINDING_TARGETS = {
    ("mmmu_pro", "images"): "/smoke/img",
}
# Harbor 场景镜像内运行 AISBench/Harbor 的解释器（场景描述符声明，与节点无关）
HARBOR_PYTHON = "/opt/venvs/harbor/bin/python"
# BFCL 的 import 会在项目根下创建 result/score 目录，必须指向可写位置
BFCL_PROJECT_ROOT = "/tmp/autoeval-bfcl"


def default_mount_target(scenario: str) -> str | None:
    return AISBENCH_DATASETS_TARGET if scenario == "llm_accuracy" else None


def image_digest(image_id: str | None) -> str | None:
    """执行模板只记录可核对的镜像身份 ``sha256:...``；发布引用保留在 ``deployed_runtime``。"""
    text = str(image_id or "").strip()
    if not text:
        return None
    digest = text.split("@")[-1]
    return digest if digest.startswith("sha256:") else text


def _version_key(value) -> tuple:
    parts: list[tuple[int, int, str]] = []
    for chunk in str(value or "").replace("_", "-").replace(".", "-").split("-"):
        parts.append((0, int(chunk), "") if chunk.isdigit() else (1, 0, chunk))
    return tuple(parts)


def _dataset_rank(version, sha256, entry=None) -> tuple:
    from autoeval.resources.release_asset_meta import is_smoke_asset

    data = {"dataset_version": version}
    if isinstance(entry, dict):
        data = {**data, **entry}
    return (
        0 if is_smoke_asset(data) else 1,
        _version_key(version),
        str(sha256 or ""),
    )


def template_from_selection(
    selection: dict,
    *,
    family: str,
    revision: str | None,
    mount_target: str | None = None,
    dataset: str | None = None,
    dataset_version: str | None = None,
    dataset_version_metadata: dict | None = None,
) -> dict | None:
    """把库存解析结果转成执行模板；缺 Runtime 或缺数据集资产时返回 ``None``。"""
    from autoeval.resources.runtime_selection import dataset_version_matches

    runtime = selection.get("runtime")
    assets = selection.get("datasets") or []
    if not runtime or not assets:
        return None
    candidates = [
        item
        for item in assets
        if (dataset is None or item.get("dataset_key") == dataset_asset_key(dataset))
        and (
            dataset_version is None
            or dataset_version_matches(
                dataset_version, dataset_version_metadata, item.get("dataset_version")
            )
        )
    ]
    asset = (
        max(
            candidates,
            key=lambda item: _dataset_rank(
                item.get("dataset_version"), item.get("manifest_sha256"), item
            ),
        )
        if candidates
        else None
    )
    if asset is None or not asset.get("node_path"):
        return None
    source = str(asset["node_path"])
    dataset_key = str(asset.get("dataset_key") or "")
    dataset_dir = dataset_asset_key(dataset) if dataset else dataset_key
    base_target = str(
        mount_target
        or (AISBENCH_DATASETS_TARGET if family == "aisbench" else None)
        or source
    ).rstrip("/")
    if family == "aisbench" and dataset_dir:
        # 精度数据集资产根目录对应 datasets/<dataset_key>，而不是 datasets 根
        target = (
            base_target
            if PurePosixPath(base_target).name == dataset_dir
            else f"{base_target}/{dataset_dir}"
        )
    else:
        target = base_target
    host_assets = []
    seen_host: set[str] = set()
    selected_host: dict[str, dict] = {}
    for item in selection.get("host_assets") or []:
        asset_key = str(item.get("asset_key") or "")
        if not asset_key or not item.get("node_path"):
            continue
        current = selected_host.get(asset_key)
        rank = (
            _version_key(item.get("asset_version")),
            str(item.get("sha256") or ""),
        )
        if current is None or rank > current[0]:
            selected_host[asset_key] = (rank, item)
    for asset_key in sorted(selected_host):
        item = selected_host[asset_key][1]
        node_path = str(item.get("node_path") or "")
        in_container = HOST_ASSET_TARGETS.get(asset_key)
        if not node_path or in_container is None or asset_key in seen_host:
            continue
        seen_host.add(asset_key)
        host_assets.append(
            {
                "asset_key": asset_key,
                "asset_version": item.get("asset_version"),
                "sha256": item.get("sha256"),
                "node_path": node_path,
                "target": in_container,
            }
        )
    mounts = [{"source": source, "target": target}]
    seen_targets = {target}
    dataset_bindings = (
        asset.get("bindings") if isinstance(asset.get("bindings"), dict) else {}
    )
    container_targets = (
        asset.get("container_targets")
        if isinstance(asset.get("container_targets"), dict)
        else {}
    )
    for binding_name, binding_path in sorted(dataset_bindings.items()):
        if binding_name == "root" or not binding_path:
            continue
        container_target = (
            container_targets.get(binding_name)
            or DATASET_BINDING_TARGETS.get((dataset_key, str(binding_name)))
        )
        if not container_target or container_target in seen_targets:
            continue
        mounts.append({"source": str(binding_path), "target": container_target})
        seen_targets.add(container_target)
    for item in host_assets:
        if item["target"] in seen_targets:
            continue
        seen_targets.add(item["target"])
        mounts.append({"source": item["node_path"], "target": item["target"]})
    return {
        "family": family,
        "revision": revision,
        "image_id": image_digest(runtime.get("image_id")) or runtime.get("image_id"),
        # 数据集目录按节点路径挂到容器同一路径（或编译配置指定的容器路径）；
        # 已部署的宿主机辅助资产挂到镜像约定的目录
        "readonly_mounts": mounts,
        "host_assets": host_assets,
        "environment": {
            # BFCL 在 import 时会在项目根下建 result/score；容器以节点用户运行时
            # 不能写 site-packages，统一落到可写目录
            "BFCL_PROJECT_ROOT": BFCL_PROJECT_ROOT,
            # 已准备的数据集资产即视为通过验证，供预检判定支持范围
            **({"AE_VALIDATED_DATASETS": dataset} if dataset else {}),
        },
        # Harbor/Pier 场景使用节点 Docker socket（可受信外层 Runner）；Case 容器不挂该 socket
        **({"host_docker_socket": True} if family in AGENT_FAMILIES else {}),
        # 场景镜像默认解释器不含 Harbor/Pier，运行与预检都改用镜像内的场景解释器
        **({"python_executable": FAMILY_PYTHON[family]} if family in FAMILY_PYTHON else {}),
        "deployed_runtime": {
            "runtime_version": runtime.get("runtime_version"),
            "arch": runtime.get("arch"),
            "manifest_sha256": runtime.get("manifest_sha256"),
            "resolved_from": runtime.get("resolved_from"),
            "image_reference": runtime.get("image_id"),
            "dataset_key": asset.get("dataset_key"),
            "dataset_version": asset.get("dataset_version"),
            "asset_manifest_sha256": asset.get("manifest_sha256"),
            "node_path": source,
        },
    }


async def deployment_environment(
    session,
    resource_ids,
    *,
    scenario: str,
    dataset: str,
    mount_target: str | None = None,
    dataset_version: str | None = None,
    dataset_version_metadata: dict | None = None,
    tool: str | None = None,
) -> dict:
    """批量读取节点库存，返回 ``{resource_id: {"mounts": [...], "runtime": {...}}}``。

    只返回同时具备已安装 Runtime 与已准备数据集资产的节点；其它节点由调用方按原有
    错误路径处理。``tool`` 缺省时按场景归到 ``ais_bench``。
    """
    import uuid

    from sqlalchemy import select

    from autoeval.resources.runtime_deployments import (
        AssetInventory,
        HostAssetInventory,
        RuntimeInventory,
    )

    ids = []
    for item in resource_ids or []:
        try:
            ids.append(uuid.UUID(str(item)))
        except (TypeError, ValueError):
            continue
    result: dict[str, dict] = {}
    if not ids:
        return result
    dataset_key = dataset_asset_key(dataset)
    if dataset_key is None:
        return result
    tool_name = tool or scenario_tool(scenario)
    runtime_rows = (
        await session.scalars(
            select(RuntimeInventory).where(
                RuntimeInventory.ssh_resource_id.in_(ids),
                RuntimeInventory.tool == tool_name,
                RuntimeInventory.scenario == scenario,
                RuntimeInventory.state == "installed",
            )
        )
    ).all()
    asset_rows = (
        await session.scalars(
            select(AssetInventory).where(
                AssetInventory.ssh_resource_id.in_(ids),
                AssetInventory.tool == tool_name,
                AssetInventory.scenario == scenario,
                AssetInventory.dataset_key == dataset_key,
                AssetInventory.state == "ready",
            )
        )
    ).all()
    from autoeval.resources.runtime_selection import dataset_version_matches

    assets_by_node: dict[str, list] = {}
    for row in asset_rows:
        if not row.node_path:
            continue
        if dataset_version is not None and not dataset_version_matches(
            dataset_version, dataset_version_metadata, row.dataset_version
        ):
            continue
        assets_by_node.setdefault(str(row.ssh_resource_id), []).append(row)
    host_rows = (
        await session.scalars(
            select(HostAssetInventory).where(
                HostAssetInventory.ssh_resource_id.in_(ids),
                HostAssetInventory.tool == tool_name,
                HostAssetInventory.scenario == scenario,
                HostAssetInventory.state == "installed",
            )
        )
    ).all()
    host_assets_by_node: dict[str, dict[str, tuple[tuple, dict]]] = {}
    for row in host_rows:
        if not row.node_path:
            continue
        node = str(row.ssh_resource_id)
        rank = (_version_key(row.asset_version), str(row.sha256 or ""))
        current = host_assets_by_node.setdefault(node, {}).get(row.asset_key)
        if current is None or rank > current[0]:
            host_assets_by_node[node][row.asset_key] = (
                rank,
                {
                    "asset_key": row.asset_key,
                    "asset_version": row.asset_version,
                    "sha256": row.sha256,
                    "node_path": row.node_path,
                },
            )
    runtimes: dict[str, list] = {}
    for row in runtime_rows:
        runtimes.setdefault(str(row.ssh_resource_id), []).append(row)
    for node, rows in runtimes.items():
        assets = assets_by_node.get(node) or []
        if not assets:
            continue
        asset = max(
            assets,
            key=lambda row: _dataset_rank(
                row.dataset_version,
                row.manifest_sha256,
                {
                    "dataset_version": row.dataset_version,
                    "asset_scope": getattr(row, "asset_scope", None),
                },
            ),
        )
        if not asset.node_path:
            continue
        default = [row for row in rows if row.is_default]
        chosen = max(
            default or rows, key=lambda row: _version_key(row.runtime_version)
        )
        source = str(asset.node_path)
        result[node] = {
            "runtime": {
                "runtime_version": chosen.runtime_version,
                "arch": chosen.arch,
                "manifest_sha256": chosen.manifest_sha256,
                "image_id": chosen.image_id,
                "is_default": chosen.is_default,
                "resolved_from": "default" if default else "latest",
            },
            "tool_root": IN_IMAGE_TOOL_ROOT,
            "asset": {
                "dataset_key": asset.dataset_key,
                "dataset_version": asset.dataset_version,
                "manifest_sha256": asset.manifest_sha256,
                "node_path": source,
                "bindings": asset.bindings,
                "container_targets": getattr(asset, "container_targets", None),
                "asset_scope": getattr(asset, "asset_scope", None),
            },
            "mounts": [
                str(mount_target or default_mount_target(scenario) or source)
            ],
            "host_assets": [
                item[1]
                for _, item in sorted(
                    host_assets_by_node.get(node, {}).items()
                )
            ],
        }
    return result


def scenario_tool(scenario: str) -> str:
    """场景 → Runtime 工具身份；仅 ``pier_agent`` 属于 pier 工具。"""
    return "pier" if scenario == "pier_agent" else "ais_bench"


def scenario_for_benchmark(benchmark: str, subcommand: str | None = None) -> tuple[str, str] | None:
    """标准基准 → （数据集, 场景）；``subcommand`` 缺省用基准登记的缺省子命令。"""
    from autoeval.catalog.standard_compilation import BENCHMARK_SUBCOMMANDS, BENCHMARKS

    entry = BENCHMARKS.get(str(benchmark or ""))
    if not entry:
        return None
    dataset, _, default = entry
    chosen = subcommand or default
    if chosen not in BENCHMARK_SUBCOMMANDS.get(str(benchmark), (default,)):
        return None
    return dataset, chosen


async def deployment_template(
    session,
    resource_id,
    *,
    dataset: str,
    family: str,
    revision: str | None,
    mount_target: str | None = None,
    dataset_version: str | None = None,
    dataset_version_metadata: dict | None = None,
):
    """按单个节点合成执行模板（供提交/预检在缺少手工模板时使用）。"""
    scenario = SCENARIO_BY_FAMILY.get(family)
    if scenario is None:
        return None
    environments = await deployment_environment(
        session,
        [resource_id],
        scenario=scenario,
        dataset=dataset,
        mount_target=mount_target,
        dataset_version=dataset_version,
        dataset_version_metadata=dataset_version_metadata,
        tool=TOOL_BY_FAMILY.get(family),
    )
    entry = environments.get(str(resource_id))
    if entry is None:
        return None
    return template_from_selection(
        {
            "runtime": entry["runtime"],
            "datasets": [entry["asset"]],
            "host_assets": entry.get("host_assets") or [],
        },
        family=family,
        revision=revision,
        mount_target=mount_target,
        dataset=dataset,
        dataset_version=dataset_version,
        dataset_version_metadata=dataset_version_metadata,
    )
