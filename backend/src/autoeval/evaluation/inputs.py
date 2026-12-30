import asyncio
import copy

from fastapi import HTTPException

from autoeval.billing.transport import requires_direct_https
from autoeval.catalog.adaptor_versions import EXECUTION_ADAPTORS
from autoeval.catalog.datasets import DatasetManifest, manifest_dataset_matches, read_manifest
from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion
from autoeval.planning.planning_engine import PLANNER_REVISION, apply_concurrency, selected_samples
from autoeval.resources.node_inventory import checked_aliases, planning_config
from autoeval.resources.target_versions import (
    current_target,
    frozen_version_id,
    snapshot_pin,
    version_pin,
)


async def target_data(session, target_id):
    target = await current_target(session, target_id)
    if target is None or getattr(target, "archived", False):
        raise HTTPException(404, "Target not found")
    return {"base_url": target.base_url, "model": target.remote_model, **version_pin(target)}


async def resolve_inputs(session, settings, body, *, preflight=False, preview=False):
    from autoeval.catalog.profiles import (
        PROFILE_FAMILY_BY_SUBCOMMAND,
        allowed_manifest_ids,
        resolve_profile,
        resolve_version_profile,
    )
    from autoeval.catalog.registry import Asset, AssetVersion

    target = await target_data(session, body.target_id)
    pin = snapshot_pin(target)
    target.pop("target_version_id", None)
    from autoeval.planning.schemas import PerformanceTask

    if isinstance(body, PerformanceTask):
        from autoeval.evaluation.performance import performance_inputs

        return {**performance_inputs(settings, body, target), **pin}
    try:
        inventory = planning_config(settings)
        aliases = await checked_aliases(session, inventory)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(503, "SSH 节点登记配置无效，请检查旧节点映射") from exc
    tasks = []
    for spec in body.tasks:
        if spec.compilation_id in getattr(settings, "archived_compilation_ids", []):
            raise HTTPException(409, "该执行配置已归档，请选择新版配置")
        if spec.manifest_id in settings.archived_manifest_ids:
            raise HTTPException(409, "该样本清单已归档，请重新选择可用清单")
        compilation = await session.get(StandardInputCompilation, spec.compilation_id)
        manifest = await session.get(DatasetManifest, spec.manifest_id)
        if not compilation or not manifest:
            raise HTTPException(
                404,
                "Compilation or manifest not found. 请先为该数据集登记样本清单与评分规则后再提交。",
            )
        version = await session.get(AssetVersion, manifest.dataset_version_id)
        asset_row = await session.get(Asset, version.asset_id)
        if not manifest_dataset_matches(spec.dataset, asset_row.asset_key):
            raise HTTPException(422, "Manifest dataset identity mismatch")
        expected_dataset_version = str(getattr(version, "version", "") or "").strip() or None
        expected_dataset_version_metadata = getattr(version, "metadata_json", None)
        compiled = copy.deepcopy(compilation.payload)
        compiled_config = compiled.get("config") or {}
        if (
            not preview
            and getattr(settings, "enforce_task_budget", False)
            and not body.ignore_budget
            and requires_direct_https(spec.dataset, compiled)
        ):
            raise HTTPException(422, "AutomationBench Pier 需要 HTTPS，暂不支持当前预算计量网关")
        custom = compiled.get("custom_version")
        if custom:
            profile = await resolve_version_profile(session, compilation, spec.dataset, manifest, settings)
        else:
            profile = await resolve_profile(
                session,
                spec.dataset,
                manifest.id,
                spec.compilation_id,
                family=PROFILE_FAMILY_BY_SUBCOMMAND.get(compiled_config.get("subcommand")),
            )
        if not profile:
            raise HTTPException(
                422,
                "Versioned tool/scorer profile required for selected manifest. "
                "请先为该数据集登记评分规则（Profile）后再提交。",
            )
        resource_ids = compiled.get("runtime_config", {}).get("resource_ids")
        from autoeval.evaluation.resource_allocation import allocate_resource

        candidates = body.resource_ids or [body.resource_id]
        if resource_ids is not None:
            resource_ids = list(
                dict.fromkeys([*resource_ids, *(aliases[i] for i in resource_ids if i in aliases)])
            )
            if not (preflight or preview):
                allocate_resource(candidates, resource_ids)
            allowed = {str(item) for item in resource_ids}
            eligible = [str(item) for item in candidates if str(item) in allowed]
        else:
            eligible = [str(item) for item in candidates]
        if not compiled.get("input_ready"):
            raise HTTPException(422, "Compilation is blocked or incomplete")
        if compiled.get("adaptor_revision") not in EXECUTION_ADAPTORS:
            raise HTTPException(
                422,
                "Compilation uses an unsupported adaptor revision. 请重新生成该数据集的执行配置。",
            )
        binding = compiled.get("credential_binding") or {}
        if binding.get("target_id") != str(body.target_id):
            raise HTTPException(422, "Compilation belongs to another target")
        if frozen_version_id(binding) != pin.get("target_version_id", str(body.target_id)):
            raise HTTPException(409, "模型服务配置已更新，请重新编译执行配置")
        source_input = await session.get(StandardInputVersion, compilation.input_id)
        if source_input.benchmark != ("GPQA_Diamond" if spec.dataset == "GPQA" else spec.dataset):
            raise HTTPException(422, "Compilation dataset identity mismatch")
        concurrency = spec.concurrency
        if concurrency is None and custom and compiled_config.get("subcommand") == "harbor_agent":
            concurrency = compiled_config["params"]["n_concurrent_trials"]
        if concurrency is not None:
            try:
                compiled = apply_concurrency(compiled, concurrency)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        config = compiled["config"]
        params = config["params"]
        if spec.online_badcase and config["subcommand"] != "llm_accuracy":
            raise HTTPException(422, "在线 badcase 检测仅支持精度测评数据集")
        if config["subcommand"] == "llm_accuracy":
            if params.get("dump_eval_details") is False:
                raise HTTPException(
                    422, "Per-case scoring details are required for report evidence"
                )
            params["dump_eval_details"] = True
            generation_kwargs = params.get("generation_kwargs")
            if spec.online_badcase:
                if generation_kwargs is None:
                    generation_kwargs = {}
                if not isinstance(generation_kwargs, dict):
                    raise HTTPException(
                        422, "generation_kwargs 必须是对象才能启用在线 badcase 检测"
                    )
                params["generation_kwargs"] = generation_kwargs
                existing = generation_kwargs.get("online_badcase")
                # Tag only: aborting a streaming request would fail the case and change scoring.
                generation_kwargs["online_badcase"] = {
                    **(dict(existing) if isinstance(existing, dict) else {}),
                    "abort": False,
                }
            elif isinstance(generation_kwargs, dict) and "online_badcase" in generation_kwargs:
                # The platform owns this switch: a submitted template may preset
                # `abort=true`, which would truncate answers when detection is off.
                generation_kwargs.pop("online_badcase")
                compiled["locked_fields"] = {
                    key: value
                    for key, value in (compiled.get("locked_fields") or {}).items()
                    if not key.startswith("params.generation_kwargs.online_badcase")
                }
        if config["subcommand"] == "llm_accuracy" and len(params.get("datasets", [])) != 1:
            raise HTTPException(422, "Each compilation must select exactly one dataset")
        agent_family = config["subcommand"] in {"harbor_agent", "pier_agent"}
        if (spec.dataset in {"DeepSWE", "AutomationBench"}) != agent_family:
            raise HTTPException(422, "Dataset tool family mismatch")
        from autoeval.planning.planning_transport import select_execution_template

        assignment = select_execution_template(
            settings,
            eligible,
            resource_ids,
            {"dataset": spec.dataset, "compilation": compiled, "tool": profile.contract},
        )
        resolution_error = None
        if assignment is None and (preflight or preview):
            unified = [i for i in eligible if "datasets" in inventory.get(i, {})]
            if not eligible:
                resolution_error = "dataset_resource_mismatch"
                assignment = (None, None)
            elif unified:
                assigned = next(
                    (i for i in unified if spec.dataset in inventory[i]["datasets"]), unified[0]
                )
                resolution_error = (
                    "dataset_mount_missing"
                    if spec.dataset not in inventory[assigned]["datasets"]
                    else "dataset_execution_config_mismatch"
                )
                assignment = assigned, None
        if assignment is None:
            # 平台部署的 Runtime + 数据集资产可直接合成执行模板，不再要求手工登记 SSH 模板
            from autoeval.resources.deployment_templates import deployment_template

            mount_target = (
                (compiled.get("runtime_config") or {}).get("datasets_dir")
                if config["subcommand"] == "llm_accuracy"
                else params.get("path")
            )
            family = (
                "pier"
                if config["subcommand"] == "pier_agent"
                else "harbor"
                if config["subcommand"] == "harbor_agent"
                else "aisbench"
            )
            for candidate in eligible:
                deployed_template = await deployment_template(
                    session,
                    candidate,
                    dataset=spec.dataset,
                    family=family,
                    revision=(profile.contract or {}).get("revision"),
                    mount_target=mount_target,
                    dataset_version=expected_dataset_version,
                    dataset_version_metadata=expected_dataset_version_metadata,
                )
                if deployed_template is not None:
                    assignment = str(candidate), deployed_template
                    break
        if assignment is None:
            raise HTTPException(
                422,
                f"所选 SSH 节点缺少 {spec.dataset} 的执行模板"
                f"（{profile.contract['family']} / {profile.contract['revision'][:12]}）。"
                "请配置节点的工具版本、镜像和数据挂载。模板匹配后，平台会自动创建独立容器。",
            )
        assigned_resource, template = assignment
        if assigned_resource is not None:
            scoped_manifests = await allowed_manifest_ids(
                session,
                dataset_name=spec.dataset,
                compilation_id=spec.compilation_id,
                config=config,
                runtime_config=compiled.get("runtime_config") or {},
                archived_manifest_ids=settings.archived_manifest_ids,
                resource_ids=[assigned_resource],
                pinned_profile=profile if custom else None,
            )
            if str(manifest.id) not in scoped_manifests:
                raise HTTPException(
                    422,
                    "所选样本清单与当前执行镜像关联的数据集版本不匹配，请重新选择样本范围",
                )
        if template is not None:
            if config["subcommand"] in {"harbor_agent", "pier_agent"} and template.get(
                "python_executable"
            ):
                # 镜像默认解释器不含场景工具，工具检查与执行统一用场景解释器
                params["python_executable"] = template["python_executable"]
            if config["subcommand"] == "harbor_agent":
                deps = next(
                    (
                        item
                        for item in template.get("host_assets") or []
                        if item.get("asset_key") == "mini-swe-agent" and item.get("target")
                    ),
                    None,
                )
                if deps:
                    # 部署模型下 Harbor 从节点已部署的离线包目录安装 Agent 依赖
                    params["deps_path"] = deps["target"]
        from autoeval.resources.runtime_selection import (
            preflight_selection,
            selection_from_template,
        )

        # 预检接入场景库存：解析该节点已装 Runtime 与数据集准备状态（库存不可用时为 None）
        runtime_selection = (
            await preflight_selection(
                session,
                assigned_resource,
                scenario=config["subcommand"],
                dataset=spec.dataset,
                dataset_version=expected_dataset_version,
                dataset_version_metadata=expected_dataset_version_metadata,
                settings=settings,
            )
            if assigned_resource is not None
            else None
        )
        if runtime_selection is not None and runtime_selection.get("runtime"):
            blockers = runtime_selection.get("blockers") or []
            if any(
                item["code"] == "full_dataset_asset_not_published"
                for item in blockers
            ):
                resolution_error = "full_dataset_asset_not_published"
            elif (
                any(item["code"] == "dataset_asset_not_prepared" for item in blockers)
                and resolution_error is None
            ):
                resolution_error = "dataset_asset_not_prepared"
        if template is not None:
            if template.get("deployed_runtime"):
                # 模板与冻结身份共用同一次部署解析结果，避免手工模板/默认镜像错配
                runtime_selection = selection_from_template(template, runtime_selection)
            else:
                # 历史手工模板沿用原快照路径，不冻结库存中的默认 Runtime
                runtime_selection = None
        if preview:
            tasks.append(
                {
                    "dataset": spec.dataset,
                    "assigned_resource_id": assigned_resource,
                    "execution_mode": config["subcommand"],
                    "image_id": template["image_id"] if template else None,
                    "readonly_mounts": template["readonly_mounts"] if template else [],
                    "blocking_reasons": [resolution_error] if resolution_error else [],
                    "runtime_selection": runtime_selection,
                }
            )
            continue
        full = await session.get(DatasetManifest, profile.full_manifest_id)
        source = await asyncio.to_thread(read_manifest, settings, full)
        samples = [
            dict(
                sample,
                tool_case_id=str(i)
                if spec.dataset not in {"DeepSWE", "AutomationBench"}
                else sample["sample_id"],
            )
            for i, sample in enumerate(source["samples"])
        ]
        if manifest.scope == "lite":
            lite = await asyncio.to_thread(read_manifest, settings, manifest)
            wanted = {s["sample_id"]: s["sha256"] for s in lite["samples"]}
            if any(
                wanted.get(s["sample_id"]) != s["sha256"]
                for s in samples
                if s["sample_id"] in wanted
            ):
                raise HTTPException(422, "Lite manifest differs from full manifest")
            # Accuracy Lite selections must map to a contiguous tool range.
            positions = [i for i, s in enumerate(samples) if s["sample_id"] in wanted]
            if len(positions) != len(wanted):
                raise HTTPException(422, "Lite samples missing from full manifest")
            if config["subcommand"] == "llm_accuracy":
                if positions != list(range(positions[0], positions[-1] + 1)):
                    raise HTTPException(
                        422,
                        "Non-contiguous accuracy Lite selection is not supported by this adaptor",
                    )
                params["dataset_test_range"] = f"[{positions[0]}:{positions[-1] + 1}]"
            else:
                params["task_names"] = list(wanted)
        chosen = selected_samples(config, samples)
        if custom and (len(chosen) != manifest.sample_count or (
            manifest.scope == "lite" and {s["sample_id"] for s in chosen} != set(wanted)
        )):
            raise HTTPException(422, "工具实际选择的样本与版本固定清单不符")
        if config["subcommand"] == "llm_accuracy":
            # AISBench dataset slicing is authoritative; num_prompts is not consistently
            # honored across supported versions. Freeze the exact effective tool range.
            params["dataset_test_range"] = (
                f"[{chosen[0]['tool_case_id']}:{int(chosen[-1]['tool_case_id']) + 1}]"
            )
        from autoeval.evaluation.tool_dispatch import tool_for

        field = tool_for({"compilation": compiled}).concurrency_field
        attempts = (
            int(params.get("n_attempts", 1))
            if spec.dataset in {"DeepSWE", "AutomationBench"}
            else 1
        )
        concurrency = int(params.get(field, 1))
        if not 1 <= concurrency <= 256 or not 1 <= attempts <= 100:
            raise HTTPException(422, "Invalid concurrency or attempts")
        task = {
            **spec.model_dump(mode="json"),
            "assigned_resource_id": assigned_resource,
            "assigned_resource_kind": body.resource_kind,
            "execution_template": template,
            "runtime_selection": runtime_selection,
            **({"resolution_error": resolution_error} if resolution_error else {}),
            "compilation": compiled,
            "compilation_sha256": compilation.sha256,
            "standard_baseline_source": {
                "source_model": source_input.source_model,
                "revision": source_input.revision,
                "repository": source_input.repository,
                "benchmark": source_input.benchmark,
                "file": copy.deepcopy(source_input.payload.get("files", {}).get("baseline.json")),
            },
            "manifest_sha256": manifest.sha256,
            "profile_sha256": profile.sha256,
            "tool": profile.contract,
            "samples": chosen,
            "dataset_samples": full.sample_count,
            "subset_scope": manifest.scope,
            "attempts": attempts,
            "concurrency": concurrency,
        }
        from autoeval.evaluation.freeze import build_frozen_identity

        task["frozen_identity"] = build_frozen_identity(task)
        tasks.append(task)
    return {
        **body.model_dump(mode="json"),
        **pin,
        "target": target,
        "tasks": tasks,
        "planner_revision": PLANNER_REVISION,
    }


def preflight_task_identity(task):
    # The registered compilation hash precedes runtime concurrency overrides.
    return {
        key: task.get(key)
        for key in (
            "task_id",
            "dataset",
            "compilation_id",
            "compilation_sha256",
            "manifest_id",
            "manifest_sha256",
            "profile_sha256",
            "tool",
            "assigned_resource_id",
            "assigned_resource_kind",
            "execution_template",
        )
    }


def selection_identity(inputs):
    return sorted(
        (preflight_task_identity(task) for task in inputs.get("tasks", [])),
        key=lambda task: task["task_id"],
    )
