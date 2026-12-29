"""把适配器配置纯函数地提取为规划意图，不访问数据库或平台模块。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .capabilities import ToolCapability
from .errors import ConfigError

TEST_RANGE = re.compile(r"^\[\s*(\d+)\s*:\s*(\d+)\s*\]$")


@dataclass(frozen=True)
class TaskIntent:
    task_id: str
    group_id: str
    dataset_alias: str
    case_limit: int | None
    attempts: int
    declared_case_concurrency: int | None
    display_name: str
    case_count_override: int | None


def describe_task(
    capability: ToolCapability,
    spec_task_id: str,
    params: dict[str, Any],
    *,
    spec_case_count: int | None = None,
) -> list[TaskIntent]:
    if capability.parser == "accuracy":
        return _describe_accuracy(capability, spec_task_id, params, spec_case_count)
    if capability.parser == "harbor":
        return [_describe_harbor(capability, spec_task_id, params, spec_case_count)]
    if capability.parser == "pier":
        return [_describe_pier(capability, spec_task_id, params, spec_case_count)]
    raise ConfigError(f"task {spec_task_id}: 未知规划解析器 {capability.parser!r}")


def _describe_accuracy(
    capability: ToolCapability,
    spec_task_id: str,
    params: dict[str, Any],
    spec_case_count: int | None,
) -> list[TaskIntent]:
    datasets = params.get("datasets")
    if not isinstance(datasets, list) or not datasets or not all(
        isinstance(item, str) and item for item in datasets
    ):
        raise ConfigError(f"task {spec_task_id}: params.datasets 必须是非空字符串数组")

    case_limit = case_limit_for(params, spec_task_id)
    declared = positive_int(
        params.get(capability.concurrency.field),
        f"task {spec_task_id} 的 params.{capability.concurrency.field}",
    )
    multiple = len(datasets) > 1
    return [
        TaskIntent(
            task_id=f"{spec_task_id}:{alias}" if multiple else spec_task_id,
            group_id=spec_task_id,
            dataset_alias=alias,
            case_limit=case_limit,
            attempts=1,
            declared_case_concurrency=declared,
            display_name=alias,
            case_count_override=spec_case_count,
        )
        for alias in datasets
    ]


def _describe_harbor(
    capability: ToolCapability,
    spec_task_id: str,
    params: dict[str, Any],
    spec_case_count: int | None,
) -> TaskIntent:
    alias = params.get("dataset_abbr")
    if not isinstance(alias, str) or not alias.strip():
        path = params.get("path")
        if isinstance(path, str) and path.strip():
            alias = Path(path.rstrip("/\\")).name
        else:
            raise ConfigError(
                f"task {spec_task_id}: harbor_agent 需要 params.dataset_abbr 或 params.path"
            )
    alias = alias.strip()
    attempts = positive_int(
        params.get("n_attempts"), f"task {spec_task_id} 的 params.n_attempts"
    ) or 1
    case_limit = positive_int(
        params.get("n_tasks"), f"task {spec_task_id} 的 params.n_tasks"
    )
    declared = positive_int(
        params.get(capability.concurrency.field),
        f"task {spec_task_id} 的 params.{capability.concurrency.field}",
    )
    return TaskIntent(
        task_id=spec_task_id,
        group_id=spec_task_id,
        dataset_alias=alias,
        case_limit=case_limit,
        attempts=attempts,
        declared_case_concurrency=declared,
        display_name=alias,
        case_count_override=spec_case_count,
    )


def _describe_pier(
    capability: ToolCapability,
    spec_task_id: str,
    params: dict[str, Any],
    spec_case_count: int | None,
) -> TaskIntent:
    alias = params.get("dataset_abbr")
    if not isinstance(alias, str) or not alias.strip():
        # Platform pier configs use an environment abbr/path and pass the dataset as task_id.
        alias = spec_task_id
    alias = alias.strip()
    attempts = positive_int(
        params.get("n_attempts"), f"task {spec_task_id} 的 params.n_attempts"
    ) or 1
    case_limit = positive_int(
        params.get("n_tasks"), f"task {spec_task_id} 的 params.n_tasks"
    )
    declared = positive_int(
        params.get(capability.concurrency.field),
        f"task {spec_task_id} 的 params.{capability.concurrency.field}",
    )
    return TaskIntent(
        task_id=spec_task_id,
        group_id=spec_task_id,
        dataset_alias=alias,
        case_limit=case_limit,
        attempts=attempts,
        declared_case_concurrency=declared,
        display_name=alias,
        case_count_override=spec_case_count,
    )


def case_limit_for(params: dict[str, Any], task_id: str) -> int | None:
    num_prompts = positive_int(
        params.get("num_prompts"), f"task {task_id} 的 params.num_prompts"
    )
    if num_prompts is not None:
        return num_prompts

    test_range = params.get("dataset_test_range")
    if test_range is None:
        return None
    if not isinstance(test_range, str):
        raise ConfigError(f"task {task_id}: params.dataset_test_range 必须是字符串")
    match = TEST_RANGE.match(test_range.strip())
    if match is None:
        raise ConfigError(
            f"task {task_id}: 无法解析 dataset_test_range={test_range!r}，期望形如 \"[0:100]\""
        )
    start, end = int(match.group(1)), int(match.group(2))
    if end <= start:
        raise ConfigError(f"task {task_id}: dataset_test_range 的结束位置必须大于起始位置")
    return end - start


def positive_int(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{where} 必须是整数")
    if value <= 0:
        raise ConfigError(f"{where} 必须大于 0")
    return value
