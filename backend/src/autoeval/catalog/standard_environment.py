"""Resolve standard input paths from the registered execution environment."""

from pathlib import PurePosixPath

from autoeval.catalog.standard_compilation import BENCHMARKS, leaves, read_repository_config
from autoeval.resources.node_inventory import SharedImage, planning_config


def repository_environment(
    entry, body, settings, registered, history=(), *, automatic=False, deployments=None
):
    from autoeval.planning.planning_transport import readonly_mount_paths

    config = planning_config(settings)
    dataset, _, default_subcommand = BENCHMARKS[entry["benchmark"]]
    subcommand = entry.get("subcommand") or default_subcommand
    agent = subcommand in {"harbor_agent", "pier_agent"}
    family = "pier" if subcommand == "pier_agent" else ("harbor" if agent else "aisbench")
    path_key = "path" if agent else "datasets_dir"
    field = "task_path" if agent else "datasets_dir"
    source = entry["files"].get("benchmark_config.json")
    params = read_repository_config(source)["params"] if source else {}
    locked = entry.get("locked_fields") or leaves(read_repository_config(entry["files"]["standard_config.json"]))
    locked_root = locked.get("params.ais_bench_root")
    root = body.tool_root or locked_root
    directory = getattr(body, field) or locked.get("params." + path_key) or params.get(path_key)
    roots = set()
    mounts = set()
    selected_nodes = []
    legacy = set()
    for resource_id in body.resource_ids or registered:
        node = config.get(str(resource_id), {})
        if "datasets" in node and family != "pier":
            if body.execution != "docker" or dataset not in node["datasets"]:
                continue
            image = SharedImage.model_validate(config["aisbench_runtime"])
            roots.add(image.tool_root)
            targets = [readonly_mount_paths(m)[1] for m in node["datasets"][dataset]]
            mounts.update(targets)
            selected_nodes.append((image.tool_root, targets))
            if any(path and path != image.tool_root for path in (body.tool_root, locked_root)):
                raise ValueError("标准或手选源码目录与已登记镜像不一致")
        else:
            executors = node.get("executors", {})
            if any(
                key.split("@")[0] == family and value.get("image_id")
                for key, value in executors.items()
            ):
                legacy.add(str(resource_id))
    if not selected_nodes and not root:
        root = params.get("ais_bench_root")
    execution = body.execution
    bindings = []
    matched_ids = set()
    for saved in history:
        if saved["config"].get("subcommand", default_subcommand) != subcommand:
            continue
        runtime = saved.get("runtime_config") or {}
        ids = set(runtime.get("resource_ids", []))
        if ids & legacy:
            matched_ids.update(ids & legacy)
            bindings.append({**saved["config"]["params"], **runtime})
    using_legacy = False
    if automatic:
        # Automatic resolution always prefers the newest Docker binding and ignores
        # historical local or other execution modes.
        bindings = [binding for binding in bindings if binding.get("execution") == "docker"][:1]
    else:
        # A manually selected execution mode must not be overridden by unrelated history.
        bindings = [binding for binding in bindings if binding.get("execution") == execution]
        using_legacy = not roots and bool(bindings)
    for binding in bindings:
        if binding.get("execution") == execution:
            if binding.get("ais_bench_root"):
                roots.add(binding["ais_bench_root"])
            if binding.get(path_key):
                mounts.add(binding[path_key])
    deployed = [
        deployments[str(item)]
        for item in (body.resource_ids or [])
        if deployments and str(item) in (deployments or {})
    ]
    if deployed:
        # 平台部署的 Runtime 自带工具源码（镜像内固定根），数据目录直接来自资产绑定路径
        targets: list[str] = []
        for item in deployed:
            if item.get("tool_root"):
                roots.add(item["tool_root"])
            mounts.update(item.get("mounts") or [])
            for mount in item.get("mounts") or []:
                if mount not in targets:
                    targets.append(mount)
        if not directory and len(targets) == 1:
            directory = targets[0]
    if body.resource_ids and selected_nodes:
        # Selected shared-image nodes own the executable source and dataset roots.
        image_roots = {node_root for node_root, _ in selected_nodes}
        if len(image_roots) > 1:
            raise ValueError("候选资源使用不同的 AISBench 源码目录，请选择资源或指定目录")
        candidates = []
        for _, targets in selected_nodes:
            for target in targets:
                if target not in candidates:
                    candidates.append(target)
        if directory:
            if not any(PurePosixPath(directory).is_relative_to(target) for target in candidates):
                if len(candidates) == 1:
                    directory = candidates[0]
                elif candidates:
                    raise ValueError(
                        "候选资源登记了多个数据目录，请选择资源或在配置详情指定目录："
                        + ", ".join(candidates)
                    )
        elif len(candidates) > 1:
            raise ValueError(
                "候选资源登记了多个数据目录，请选择资源或在配置详情指定目录："
                + ", ".join(candidates)
            )
        root = next(iter(image_roots))
        mounts = set(candidates)
    else:
        if not directory and len(mounts) > 1 and not deployed:
            raise ValueError("候选资源登记了多个数据目录，请选择资源或在配置详情指定目录")
        if not root and len(roots) > 1:
            raise ValueError("候选资源使用不同的 AISBench 源码目录，请选择资源或指定目录")
    if body.resource_ids and not deployed and (
        not legacy if family == "pier" else not (root or roots)
    ):
        label = {"harbor": "Harbor", "pier": "Pier"}.get(family, "AISBench")
        raise ValueError(
            f"所选服务器没有登记 {dataset} 的 {label} 执行模板或源码目录；"
            "请在 SSH 资源池补充对应工具模板后重试。"
        )
    updates = {
        "execution": execution,
        "tool_root": root or next(iter(roots), None),
        field: directory or next(iter(mounts), None),
    }
    if using_legacy and not body.resource_ids:
        updates["resource_ids"] = sorted(matched_ids)
    # Preserve omitted fields, especially the adapter chosen by repository_body.
    return type(body).model_validate({**body.model_dump(exclude_unset=True), **updates})
