"""内部可选归一化规划任务的校验与消费。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .capabilities import CAPABILITY_REVISION, capability_for
from .errors import ConfigError

PLANNING_TASK_SPECS_VERSION = 1

_SPEC_KEYS = {
    "task_id",
    "group_id",
    "dataset",
    "task_type",
    "workload",
    "tool",
    "subcommand",
    "dataset_alias",
    "history_alias",
    "case_count",
    "case_limit",
    "attempts",
    "declared_case_concurrency",
    "display_name",
    "case_count_override",
}
_REQUIRED_STR_KEYS = (
    "task_id",
    "group_id",
    "dataset",
    "task_type",
    "workload",
    "tool",
    "subcommand",
    "dataset_alias",
    "history_alias",
    "display_name",
)


@dataclass(frozen=True)
class PlanningTaskSpec:
    task_id: str
    group_id: str
    dataset: str
    task_type: str
    workload: str
    tool: str
    subcommand: str
    dataset_alias: str
    history_alias: str
    case_count: int
    case_limit: int | None
    attempts: int
    declared_case_concurrency: int | None
    display_name: str
    case_count_override: int | None


def parse_planning_task_specs(raw: Any) -> list[PlanningTaskSpec]:
    if not isinstance(raw, dict):
        raise ConfigError("planning_task_specs 必须是 JSON 对象")
    if raw.get("schema_version") != PLANNING_TASK_SPECS_VERSION:
        raise ConfigError(
            f"不支持的 planning_task_specs schema_version: {raw.get('schema_version')!r}"
        )
    if raw.get("capability_revision") != CAPABILITY_REVISION:
        raise ConfigError(
            f"planning_task_specs capability_revision 不匹配: {raw.get('capability_revision')!r}"
        )
    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ConfigError("planning_task_specs.tasks 必须是非空数组")
    return [_parse_spec(item, index) for index, item in enumerate(raw_tasks)]


def _parse_spec(raw: Any, index: int) -> PlanningTaskSpec:
    where = f"planning_task_specs.tasks[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} 必须是 JSON 对象")
    if set(raw) != _SPEC_KEYS:
        missing = sorted(_SPEC_KEYS - set(raw))
        extra = sorted(set(raw) - _SPEC_KEYS)
        raise ConfigError(f"{where} 字段不匹配: missing={missing} extra={extra}")
    for key in _REQUIRED_STR_KEYS:
        if not isinstance(raw[key], str):
            raise ConfigError(f"{where}.{key} 必须是字符串")
    case_count = _positive_int(raw["case_count"], f"{where}.case_count")
    case_limit = _optional_positive_int(raw["case_limit"], f"{where}.case_limit")
    attempts = _positive_int(raw["attempts"], f"{where}.attempts")
    declared = _optional_positive_int(
        raw["declared_case_concurrency"], f"{where}.declared_case_concurrency"
    )
    case_count_override = _optional_positive_int(
        raw["case_count_override"], f"{where}.case_count_override"
    )
    return PlanningTaskSpec(
        task_id=raw["task_id"],
        group_id=raw["group_id"],
        dataset=raw["dataset"],
        task_type=raw["task_type"],
        workload=raw["workload"],
        tool=raw["tool"],
        subcommand=raw["subcommand"],
        dataset_alias=raw["dataset_alias"],
        history_alias=raw["history_alias"],
        case_count=case_count,
        case_limit=case_limit,
        attempts=attempts,
        declared_case_concurrency=declared,
        display_name=raw["display_name"],
        case_count_override=case_count_override,
    )


def _positive_int(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{where} 必须是正整数")
    return value


def _optional_positive_int(value: Any, where: str) -> int | None:
    if value is None:
        return None
    return _positive_int(value, where)


def specs_capability_compatible(specs: list[PlanningTaskSpec]) -> bool:
    for spec in specs:
        capability = capability_for(spec.tool, spec.subcommand)
        if (
            capability is None
            or capability.task_type != spec.task_type
            or capability.workload != spec.workload
        ):
            return False
    return True


def specs_match_inputs(specs: list[PlanningTaskSpec], inputs_tasks: list[dict]) -> bool:
    if len(specs) != len(inputs_tasks):
        return False
    for spec, item in zip(specs, inputs_tasks, strict=True):
        samples = item.get("samples")
        if (
            spec.task_id != item.get("task_id")
            or spec.dataset != item.get("dataset")
            or not isinstance(samples, list)
            or spec.case_count != len(samples)
        ):
            return False
    return True


def planned_tasks_from_specs(specs: list[PlanningTaskSpec], library) -> list:
    from .taskset import PlannedTask

    # 与旧路径保持相同副作用顺序：先写入全部别名，再查询 dataset_key。
    for spec in specs:
        library.add_alias(spec.history_alias, spec.task_type, spec.dataset)
        if spec.dataset_alias != spec.history_alias:
            library.add_alias(spec.dataset_alias, spec.task_type, spec.dataset)
    planned: list[PlannedTask] = []
    for spec in specs:
        planned.append(
            PlannedTask(
                task_id=spec.task_id,
                group_id=spec.group_id,
                config_path=None,
                task_type=spec.task_type,
                dataset_alias=spec.dataset_alias,
                dataset_key=library.lookup_alias(spec.dataset_alias, spec.task_type),
                case_limit=spec.case_limit,
                attempts=spec.attempts,
                declared_case_concurrency=spec.declared_case_concurrency,
                estimate=None,
                display_name=spec.display_name,
                case_count_override=spec.case_count_override,
            )
        )
    return planned
