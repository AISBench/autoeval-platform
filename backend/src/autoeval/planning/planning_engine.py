"""Pinned Planner integration; pure calculations never contact a model endpoint."""

import copy
import logging
import re
from dataclasses import replace
from pathlib import Path

from autoeval.catalog.standard_inputs import digest, validate_config
from autoeval_planner import PLANNER_REVISION
from autoeval_planner.adapters import describe_task
from autoeval_planner.capabilities import (
    CAPABILITY_REVISION,
    capability_for,
    history_alias_for,
)
from autoeval_planner.capabilities import (
    is_agent_task_type as planner_is_agent_task_type,
)
from autoeval_planner.planning_input import (
    PLANNING_TASK_SPECS_VERSION,
    parse_planning_task_specs,
    planned_tasks_from_specs,
    specs_capability_compatible,
    specs_match_inputs,
)

DATASETS = {"GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"}
PLANNING_TASK_SPECS_FIELD = "planning_task_specs"
PLANNING_INTERNAL_FIELDS = (PLANNING_TASK_SPECS_FIELD,)


def planning_task_type(config):
    capability = capability_for(config.get("tool"), config.get("subcommand"))
    if capability is not None:
        return capability.task_type
    subcommand = config.get("subcommand")
    if subcommand == "llm_accuracy":
        return "ais_bench/llm_accuracy"
    if subcommand == "pier_agent":
        return "pier/pier_agent"
    return "ais_bench/harbor_agent"


def concurrency_field(config):
    capability = capability_for(config.get("tool"), config.get("subcommand"))
    if capability is not None:
        return capability.concurrency.field
    subcommand = config.get("subcommand")
    if subcommand == "llm_accuracy":
        return "batch_size"
    if subcommand == "pier_agent":
        return "n_concurrent"
    return "n_concurrent_trials"


def is_agent_task_type(task_type):
    return planner_is_agent_task_type(task_type)


def planning_payload_digest(inputs):
    """摘要忽略内部可选归一化字段，保证旧作业与新作业摘要兼容。"""
    return digest({k: v for k, v in inputs.items() if k != PLANNING_TASK_SPECS_FIELD})


def strip_planning_internal_fields(payload):
    return {k: v for k, v in payload.items() if k not in PLANNING_INTERNAL_FIELDS}


def planning_idempotency_payload(payload):
    return {
        k: v for k, v in payload.items() if k != "intent_key" and k not in PLANNING_INTERNAL_FIELDS
    }


def build_planning_task_specs(inputs):
    """仅由已 resolve 的 inputs 确定性生成；失败返回 None，保持旧路径不变。"""
    try:
        tasks = []
        recommend = bool(inputs.get("recommend", True))
        for item in inputs["tasks"]:
            config = copy.deepcopy(item["compilation"]["config"])
            capability = capability_for(config.get("tool"), config.get("subcommand"))
            if capability is None:
                return None
            params = config["params"]
            history_alias = history_alias_for(capability, params, item["dataset"])
            if recommend:
                params.pop(capability.concurrency.field, None)
            intents = describe_task(
                capability,
                item["task_id"],
                params,
                spec_case_count=len(item["samples"]),
            )
            if len(intents) != 1:
                return None
            intent = intents[0]
            tasks.append(
                {
                    "task_id": intent.task_id,
                    "group_id": intent.group_id,
                    "dataset": item["dataset"],
                    "task_type": capability.task_type,
                    "workload": capability.workload,
                    "tool": capability.tool,
                    "subcommand": capability.subcommand,
                    "dataset_alias": intent.dataset_alias,
                    "history_alias": history_alias,
                    "case_count": len(item["samples"]),
                    "case_limit": intent.case_limit,
                    "attempts": intent.attempts,
                    "declared_case_concurrency": intent.declared_case_concurrency,
                    "display_name": intent.display_name,
                    "case_count_override": intent.case_count_override,
                }
            )
        return {
            "schema_version": PLANNING_TASK_SPECS_VERSION,
            "capability_revision": CAPABILITY_REVISION,
            "tasks": tasks,
        }
    except Exception:  # noqa: BLE001 -- 归一化失败必须回退旧解析路径
        return None


def selected_samples(config, samples):
    """Use the same ordered selection for simulation and actual tool inputs."""
    params = config["params"]
    ids = [s["sample_id"] for s in samples]
    if len(ids) != len(set(ids)) or not ids:
        raise ValueError("Nonempty unique sample manifest required")
    capability = capability_for(config.get("tool"), config.get("subcommand"))
    selection = (
        capability.selection
        if capability is not None
        else ("accuracy_range" if config.get("subcommand") == "llm_accuracy" else "agent_names")
    )
    if selection == "accuracy_range":
        start, end = 0, len(ids)
        if params.get("dataset_test_range"):
            match = re.fullmatch(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", params["dataset_test_range"])
            if not match:
                raise ValueError("Only contiguous dataset_test_range is supported")
            start, end = map(int, match.groups())
            if not 0 <= start < end <= len(ids):
                raise ValueError("Sample range exceeds manifest")
        if params.get("num_prompts"):
            end = min(end, start + int(params["num_prompts"]))
        selected = samples[start:end]
    else:
        included = set(params.get("task_names") or ids)
        excluded = set(params.get("exclude_task_names") or [])
        if included - set(ids):
            raise ValueError("Unknown Harbor task names")
        selected = [s for s in samples if s["sample_id"] in included - excluded]
        if params.get("n_tasks"):
            selected = selected[: int(params["n_tasks"])]
    if not selected:
        raise ValueError("Selection contains no samples")
    return selected


def apply_concurrency(compilation, concurrency):
    capability = capability_for(
        compilation.get("config", {}).get("tool"),
        compilation.get("config", {}).get("subcommand"),
    )
    policy = capability.concurrency if capability is not None else None
    minimum = policy.minimum if policy is not None else 1
    maximum = policy.maximum if policy is not None else 256
    if (
        isinstance(concurrency, bool)
        or not isinstance(concurrency, int)
        or not minimum <= concurrency <= maximum
    ):
        raise ValueError(f"Concurrency must be an integer between {minimum} and {maximum}")
    result = copy.deepcopy(compilation)
    config = result["config"]
    field = policy.field if policy is not None else concurrency_field(config)
    config["params"][field] = concurrency
    # Each isolated child owns exactly one dataset; the platform owns outer concurrency.
    # Pier 不消费 AISBench 的工作进程参数。
    runtime_fields = {f"params.{field}": concurrency}
    write_max_num_workers = (
        policy.write_max_num_workers
        if policy is not None
        else config.get("subcommand") != "pier_agent"
    )
    if write_max_num_workers:
        config["params"]["max_num_workers"] = 1
        runtime_fields["params.max_num_workers"] = 1
    for key, value in runtime_fields.items():
        if key in result.get("locked_fields", {}):
            result["locked_fields"][key] = value
    from autoeval.catalog.standard_compilation import compilation_fields

    fields = compilation_fields(result)
    conflicts = [
        key
        for key, value in result.get("locked_fields", {}).items()
        if fields.get(key) != value
    ]
    if conflicts:
        raise ValueError("Standard lock conflicts: " + ", ".join(conflicts))
    validate_config(config)
    return result


class _TotalConcurrencyProvider:
    """Expose planner capacity with a global in-flight case/request ceiling."""

    def __init__(self, provider, limit: int) -> None:
        self._provider = provider
        self._limit = max(1, int(limit))

    def capacity(self):
        return replace(
            self._provider.capacity(),
            max_case_concurrency=min(
                self._provider.capacity().max_case_concurrency, self._limit
            ),
        )

    def capacity_for(self, task_id):
        capacity = self._provider.capacity_for(task_id)
        return replace(
            capacity,
            max_case_concurrency=min(capacity.max_case_concurrency, self._limit),
        )

    def case_resources(self, task_id):
        return self._provider.case_resources(task_id)



def import_history(library, observations):
    """Only known token observations enter Planner; unknown tokens stay unknown upstream."""
    from collections import defaultdict

    from autoeval_planner.library.db import CaseRecord

    runs = set()
    datasets = set()
    cases_by_run = defaultdict(list)
    library.begin_bulk()
    try:
        for observation in observations:
            meta = observation["metadata"]
            if meta.get("input_tokens") is None or meta.get("output_tokens") is None:
                continue
            dataset = observation["dataset"]
            task_type = "ais_bench/" + (
                "harbor_agent" if dataset in {"DeepSWE", "AutomationBench"} else "llm_accuracy"
            )
            run_id = observation["run_id"]
            # The pinned Planner keys cases by (text run ID, dataset, sample, attempt).
            if observation.get("repeat_index", 1) > 1:
                run_id = f"{run_id}#{observation['repeat_index']}"
            if run_id not in runs:
                library.upsert_run(
                    run_id=run_id,
                    source_type="autoeval",
                    source_uri="run:" + run_id,
                    model_name=None,
                    task_type=task_type,
                    observed_concurrency=None,
                    imported_at=observation["finished_at"],
                    notes="Archived real case evidence",
                )
                runs.add(run_id)
            if dataset not in datasets:
                library.upsert_dataset(
                    dataset_key=dataset,
                    task_type=task_type,
                    display_name=dataset,
                    created_at=observation["finished_at"],
                )
                datasets.add(dataset)
            cases_by_run[(run_id, dataset)].append(
                CaseRecord(
                    case_id=observation["sample_id"],
                    attempt=observation["attempt"],
                    input_tokens=meta["input_tokens"],
                    output_tokens=meta["output_tokens"],
                    duration_sec=meta.get("duration_sec"),
                    overhead_sec=meta.get("overhead_sec") or 0,
                    status="success" if observation["state"] == "succeeded" else "failed",
                )
            )
        for (run_id, dataset), cases in cases_by_run.items():
            library.add_cases(run_id, dataset, cases, commit=False)
        library.end_bulk()
    except BaseException:
        library.end_bulk(commit=False)
        raise


# Planning must stay interactive. Monte Carlo cost grows with the number of
# repeated cases, so cap simulated case-events instead of letting a repeat=3
# MMMU/DeepSWE plan spend tens of seconds in the simulator.
SIMULATION_CASE_BUDGET = 30_000


def simulation_runs(inputs) -> int:
    requested = int(inputs.get("runs", 100))
    workload = 0
    for item in inputs.get("tasks") or []:
        case_count = len(item.get("samples") or [])
        repeat_count = int(item.get("repeat_count", 1) or 1)
        attempts = int(item.get("attempts", 1) or 1)
        workload += case_count * repeat_count * attempts
    if workload <= 0:
        return requested
    budgeted = max(1, SIMULATION_CASE_BUDGET // workload)
    return max(1, min(requested, budgeted))


def calculate(inputs, curve, snapshot, history, directory, *, recommend=True):
    """Build a private SQLite snapshot per job; database advisory lock owns cache writes."""
    from autoeval_planner.config import parse_taskset
    from autoeval_planner.library.db import Library, ServerSnapshot
    from autoeval_planner.library.profile import profile_from_rows
    from autoeval_planner.optimize import OptimizationResult, _monte_carlo, optimize
    from autoeval_planner.report import build_report
    from autoeval_planner.resources import (
        build_provider,
        capacity_for,
        capacity_from_resource_dict,
        dataset_cap,
    )
    from autoeval_planner.simulate import Plan, percentile, simulate
    from autoeval_planner.taskset import build_task_models, plan_tasks
    from autoeval_planner.throughput import ThroughputProfile

    directory = Path(directory)
    library = Library(directory / "history.sqlite3")
    try:
        import_history(library, history)
        planned = None
        raw_specs = inputs.get(PLANNING_TASK_SPECS_FIELD)
        if raw_specs is not None:
            try:
                specs = parse_planning_task_specs(raw_specs)
                if specs_capability_compatible(specs) and specs_match_inputs(
                    specs, inputs["tasks"]
                ):
                    planned = planned_tasks_from_specs(specs, library)
            except Exception:
                logging.getLogger(__name__).debug(
                    "planning_task_specs invalid; falling back to raw parser", exc_info=True
                )
                planned = None
        task_specs = []
        for item in inputs["tasks"]:
            config = copy.deepcopy(item["compilation"]["config"])
            params = config["params"]
            capability = capability_for(config.get("tool"), config.get("subcommand"))
            if planned is None:
                alias = (
                    history_alias_for(capability, params, item["dataset"])
                    if capability is not None
                    else (
                        params["datasets"][0]
                        if config.get("subcommand") == "llm_accuracy"
                        else params.get("dataset_abbr", item["dataset"])
                    )
                )
                task_type = (
                    capability.task_type if capability is not None else planning_task_type(config)
                )
                library.add_alias(alias, task_type, item["dataset"])
                if capability is not None:
                    # Pier 未配置 dataset_abbr 时解析别名默认取 task_id；与规范数据集名
                    # 同时登记别名，保证自定义 task_id 也能命中同一份历史。
                    try:
                        intents = describe_task(
                            capability,
                            item["task_id"],
                            params,
                            spec_case_count=len(item["samples"]),
                        )
                    except Exception:  # noqa: BLE001 -- 非法配置留给 plan_tasks 报错
                        intents = []
                    for intent in intents:
                        library.add_alias(intent.dataset_alias, task_type, item["dataset"])
            if recommend:
                # User setting is an upper bound; standard locks remain enforced on apply.
                field = (
                    capability.concurrency.field
                    if capability is not None
                    else concurrency_field(config)
                )
                params.pop(field, None)
            task_specs.append(
                {
                    "task_id": item["task_id"],
                    "config_object": config,
                    "case_count": len(item["samples"]),
                }
            )
        resource_spec = {"mode": "infinite"}
        task_capacities = None
        if snapshot:
            library.upsert_server(
                ServerSnapshot(
                    name="selected",
                    cpu_cores=snapshot["cpu_cores"],
                    mem_mb=snapshot["mem_mb"],
                    disk_gb=snapshot["disk_gb"],
                    network_available=snapshot.get("network_available"),
                    network_pool=None,
                    docker_networks=None,
                    captured_at=snapshot["captured_at"],
                    source="autoeval-preflight",
                )
            )
            resource_spec = {"mode": "server", "server": "selected", "headroom": 0.2}
            task_resources = snapshot.get("task_resources")
            if isinstance(task_resources, dict) and task_resources:
                by_node = {}
                task_capacities = {}
                for item in inputs["tasks"]:
                    data = task_resources.get(item["task_id"], snapshot)
                    node = data.get("node_id") or "selected"
                    if node not in by_node:
                        by_node[node] = capacity_from_resource_dict(data, headroom=0.2, name=node)
                    task_capacities[item["task_id"]] = by_node[node]

        def _model_capacities(models):
            if not task_capacities:
                return None
            mapped = {}
            for model in models:
                capacity = task_capacities.get(model.task_id) or task_capacities.get(
                    getattr(model, "group_id", model.task_id)
                )
                if capacity is not None:
                    mapped[model.task_id] = capacity
            return mapped or None

        simulation_count = simulation_runs(inputs)
        taskset = parse_taskset(
            {
                "target": inputs["target"],
                "throughput": {"mode": "inline", "inline": curve},
                "resources": resource_spec,
                "tasks": task_specs,
                "simulation": {
                    "runs": simulation_count,
                    "seed": inputs.get("seed", 20261111),
                    "throughput_cv": 0.1,
                },
            }
        )
        if planned is None:
            planned = plan_tasks(taskset, library)
        models, warnings = build_task_models(
            planned, library, seed=taskset.simulation.seed, strict=False
        )
        # Match history by selected sample identity instead of silently taking the first N rows.
        for model, item in zip(models, inputs["tasks"], strict=True):
            rows = library.load_cases(item["dataset"])
            wanted = {s["sample_id"] for s in item["samples"]}
            matching = [row for row in rows if str(row["case_id"]) in wanted]
            matched_ids = {str(row["case_id"]) for row in matching}
            if matching and matched_ids == wanted:
                source_runs = sorted(
                    {
                        str(observation["run_id"])
                        for observation in history
                        if observation["dataset"] == item["dataset"]
                        and observation["sample_id"] in wanted
                        and observation["metadata"].get("input_tokens") is not None
                        and observation["metadata"].get("output_tokens") is not None
                    }
                )
                profile = profile_from_rows(item["dataset"], model.task_type, matching, source_runs)
                count = len(item["samples"]) * item["attempts"]
                model.cases = profile.cases * item["attempts"]
                model.pool = list(model.cases)
                assert len(model.cases) == count
            elif rows:
                warnings.append(
                    item["task_id"]
                    + ": selected sample history incomplete; using sampled distribution"
                )
        provider = build_provider(
            taskset.resources, library, models, task_capacities=_model_capacities(models)
        )
        total_concurrency = inputs.get("total_concurrency")
        if isinstance(total_concurrency, int) and not isinstance(total_concurrency, bool):
            if total_concurrency < 1:
                raise ValueError("total_concurrency must be a positive integer")
            provider = _TotalConcurrencyProvider(provider, total_concurrency)
        throughput = ThroughputProfile.from_dict(curve)
        result = optimize(
            models,
            throughput,
            provider,
            runs=taskset.simulation.runs,
            seed=taskset.simulation.seed,
            throughput_cv=0.1,
        )
        # Search once per dataset, then simulate each execution with the same settings.
        # Optimizing independent Harbor copies would multiply the search space.
        repeat = any(item.get("repeat_count", 1) > 1 for item in inputs["tasks"])
        if repeat:
            from autoeval.evaluation.repetitions import expand_tasks

            by_id = {m.task_id: m for m in models}
            chosen = result.best.plan
            source_order = chosen.order if recommend else list(by_id)
            source_concurrency = (
                chosen.case_concurrency
                if recommend
                else {item["task_id"]: item["concurrency"] for item in inputs["tasks"]}
            )
            expanded = list(expand_tasks(inputs["tasks"]))
            source = {t["task_id"]: t.get("source_task_id", t["task_id"]) for t in expanded}
            expanded.sort(key=lambda t: source_order.index(source[t["task_id"]]))
            models = [replace(by_id[source[t["task_id"]]], task_id=t["task_id"]) for t in expanded]
            provider = build_provider(
                taskset.resources,
                library,
                models,
                task_capacities=_model_capacities(models),
            )
            if isinstance(total_concurrency, int) and not isinstance(total_concurrency, bool):
                provider = _TotalConcurrencyProvider(provider, total_concurrency)
        if not recommend or repeat:
            order = [m.task_id for m in models]
            case_limits = (
                {key: source_concurrency[source[key]] for key in order}
                if repeat
                else {
                    m.task_id: item["concurrency"]
                    for m, item in zip(models, inputs["tasks"], strict=True)
                }
            )
            agent_ids = {m.task_id for m in models if is_agent_task_type(m.task_type)}
            if recommend:
                # Keep the shared case limits, but evaluate outer parallelism on all jobs.
                maximum = min(4, len(order), dataset_cap(models, provider))
                slots = sorted(case_limits.values(), reverse=True)
                cases = {m.task_id: m.cases for m in models}
                candidates = (
                    Plan(order, n, case_limits)
                    for n in range(1, maximum + 1)
                    if sum(slots[:n]) <= provider.capacity().max_case_concurrency
                )
                plan = min(
                    candidates,
                    key=lambda candidate: (
                        simulate(
                            cases, candidate, throughput, provider, ignore_input_prefill=agent_ids
                        ).makespan_sec
                    ),
                )
            else:
                plan = Plan(order, inputs["dataset_concurrency"], case_limits)
            simulations = _monte_carlo(
                models,
                plan,
                throughput,
                provider,
                runs=taskset.simulation.runs,
                seed=taskset.simulation.seed,
                throughput_cv=0.1,
                ignore_input_prefill=agent_ids,
            )
            values = [s[0].makespan_sec for s in simulations]
            p50 = percentile(values, 0.5)
            representative, sampled, scaled = min(
                simulations, key=lambda s: abs(s[0].makespan_sec - p50)
            )
            standalone = {
                m.task_id: simulate(
                    {m.task_id: sampled[m.task_id]},
                    Plan([m.task_id], 1, {m.task_id: plan.case_concurrency[m.task_id]}),
                    scaled,
                    provider,
                    ignore_input_prefill=agent_ids,
                ).makespan_sec
                for m in models
            }
            candidate = replace(
                result.best,
                plan=plan,
                p10_sec=percentile(values, 0.1),
                p50_sec=p50,
                p90_sec=percentile(values, 0.9),
                timeline=representative.timeline_dict(),
                standalone_durations=standalone,
                resource_peaks=representative.resource_peaks,
                utilization=representative.utilization,
            )
            result = OptimizationResult(candidate, [], 1, 1, taskset.simulation.runs)
        report = build_report(
            taskset=taskset,
            throughput=throughput,
            tasks=models,
            result=result,
            warnings=warnings,
            provider=provider,
        )
        if any(
            o["dataset"] in {"DeepSWE", "AutomationBench"}
            and o["metadata"].get("overhead_sec") is None
            for o in history
        ):
            report["warnings"].append(
                "Harbor historical non-LLM overhead is unknown; duration may be underestimated"
            )
            report["confidence"] = "low"
        if repeat:
            report["plan"]["dataset_order"] = source_order
            report["plan"]["case_concurrency"].update(source_concurrency)
            for row, item in zip(report["tasks"], expanded, strict=True):
                row["source_task_id"] = source[row["task_id"]]
                row["repeat_index"] = item.get("repeat_index", 1)
                row["repeat_count"] = item.get("repeat_count", 1)
        report["planner_revision"] = PLANNER_REVISION
        report["input_sha256"] = planning_payload_digest(inputs)
        report["representative_duration_sec"] = max(
            t["end_sec"] for t in report["plan"]["timeline"]
        )
        plan_fits_nodes = True
        if snapshot and isinstance(snapshot.get("task_resources"), dict):
            model_by_id = {model.task_id: model for model in models}
            for task_id, value in report["plan"]["case_concurrency"].items():
                model = model_by_id.get(task_id)
                if model is None or not isinstance(value, int):
                    continue
                case = provider.case_resources(task_id)
                capacity = capacity_for(provider, task_id)
                demand = {
                    "cpu": case.cpu_base + value * case.cpu,
                    "mem": case.mem_mb_base + value * case.mem_mb,
                    "disk": value * case.disk_gb,
                    "networks": value * case.network,
                }
                limits = {
                    "cpu": capacity.cpu_cores,
                    "mem": capacity.mem_mb,
                    "disk": capacity.disk_gb,
                    "networks": capacity.networks,
                }
                if any(demand[key] > limits[key] + 1e-9 for key in demand):
                    plan_fits_nodes = False
                    report["warnings"].append(
                        f"{getattr(model, 'group_id', task_id)}: 推荐并发 {value} 超出节点资源约束，已保留当前参数"
                    )
                    break
        report["conditional"] = (
            snapshot is None or throughput.healthy_max_concurrency is None or not plan_fits_nodes
        )
        return report
    finally:
        library.close()
