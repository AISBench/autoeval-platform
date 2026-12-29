"""规划能力的唯一只读描述源。

只依赖标准库，禁止导入 `autoeval.*`，保证 Planner 包可以单独下发到远端规划容器。
"""

from __future__ import annotations

from dataclasses import dataclass

CAPABILITY_REVISION = "capabilities-1"


@dataclass(frozen=True)
class ConcurrencyPolicy:
    field: str
    write_max_num_workers: bool
    minimum: int = 1
    maximum: int = 256
    override_field: str | None = None


@dataclass(frozen=True)
class ResourceDefaults:
    cpu_base: float
    mem_mb_base: int
    cpu_per_case: float
    mem_mb_per_case: int
    networks_per_case: int
    disk_gb_per_case: float = 0.0
    source: str = "default"


@dataclass(frozen=True)
class ToolCapability:
    tool: str
    subcommand: str
    task_type: str
    workload: str
    parser: str
    selection: str
    concurrency: ConcurrencyPolicy
    resources: ResourceDefaults


_CAPABILITIES: tuple[ToolCapability, ...] = (
    ToolCapability(
        tool="ais_bench",
        subcommand="llm_accuracy",
        task_type="ais_bench/llm_accuracy",
        workload="llm",
        parser="accuracy",
        selection="accuracy_range",
        concurrency=ConcurrencyPolicy(
            field="batch_size",
            write_max_num_workers=True,
        ),
        resources=ResourceDefaults(
            cpu_base=1.0,
            mem_mb_base=1024,
            cpu_per_case=0.02,
            mem_mb_per_case=16,
            networks_per_case=0,
        ),
    ),
    ToolCapability(
        tool="ais_bench",
        subcommand="harbor_agent",
        task_type="ais_bench/harbor_agent",
        workload="agent",
        parser="harbor",
        selection="agent_names",
        concurrency=ConcurrencyPolicy(
            field="n_concurrent_trials",
            write_max_num_workers=True,
        ),
        resources=ResourceDefaults(
            cpu_base=0.5,
            mem_mb_base=256,
            cpu_per_case=2.0,
            mem_mb_per_case=8192,
            networks_per_case=1,
            disk_gb_per_case=20.0,
        ),
    ),
    ToolCapability(
        tool="pier",
        subcommand="pier_agent",
        task_type="pier/pier_agent",
        workload="agent",
        parser="pier",
        selection="agent_names",
        concurrency=ConcurrencyPolicy(
            field="n_concurrent",
            write_max_num_workers=False,
        ),
        resources=ResourceDefaults(
            cpu_base=0.5,
            mem_mb_base=256,
            cpu_per_case=0.75,
            mem_mb_per_case=2048,
            networks_per_case=1,
            disk_gb_per_case=4.0,
        ),
    ),
)


def supported_capabilities() -> tuple[ToolCapability, ...]:
    return _CAPABILITIES


def supported_task_pairs() -> tuple[tuple[str, str], ...]:
    return tuple((capability.tool, capability.subcommand) for capability in _CAPABILITIES)


def capability_for(tool: str | None, subcommand: str | None) -> ToolCapability | None:
    for capability in _CAPABILITIES:
        if capability.tool == tool and capability.subcommand == subcommand:
            return capability
    return None


def capability_for_task_type(task_type: str) -> ToolCapability | None:
    for capability in _CAPABILITIES:
        if capability.task_type == task_type:
            return capability
    return None


def is_agent_task_type(task_type: str) -> bool:
    capability = capability_for_task_type(task_type)
    if capability is not None:
        return capability.workload == "agent"
    # 仅用于读取历史/外部旧 taskset；新工具应登记到注册表。
    return task_type.endswith(("harbor_agent", "pier_agent"))


def concurrency_field_for_task_type(task_type: str) -> str:
    capability = capability_for_task_type(task_type)
    if capability is not None:
        return capability.concurrency.field
    # 兼容旧的未登记 task_type 读取逻辑。
    return "n_concurrent_trials"


def suggested_override_field(task_type: str) -> str:
    capability = capability_for_task_type(task_type)
    if capability is not None:
        return capability.concurrency.override_field or capability.concurrency.field
    # 兼容旧的未登记 task_type 读取逻辑。
    return "batch_size"


def resource_defaults(tool: str, subcommand: str) -> ResourceDefaults | None:
    capability = capability_for(tool, subcommand)
    return capability.resources if capability is not None else None


def history_alias_for(capability: ToolCapability, params: dict, dataset: str) -> str:
    if capability.parser == "accuracy":
        return params["datasets"][0]
    return params.get("dataset_abbr", dataset)
