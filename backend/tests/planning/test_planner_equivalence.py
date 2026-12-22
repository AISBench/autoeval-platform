"""重构前黄金报告与工具配置等价性测试。"""

import copy
import json
import re
from pathlib import Path

import pytest

from autoeval.planning.planning_engine import apply_concurrency, selected_samples

FIXTURE = Path(__file__).parent / "fixtures" / "planner_golden.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]


AGE_WARNING = re.compile(r"服务器资源快照已 [\d.]+ 天未更新")


def _normalize_warnings(report):
    result = {key: value for key, value in report.items() if key != "generated_at"}
    result["warnings"] = [
        AGE_WARNING.sub("服务器资源快照已 <age> 天未更新", warning)
        for warning in result.get("warnings", [])
    ]
    return result


def _stable(report):
    return _normalize_warnings(report)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_calculate_matches_pre_refactor_golden(tmp_path, case):
    from autoeval.planning.planning_engine import calculate

    report = calculate(
        copy.deepcopy(case["inputs"]),
        case["curve"],
        case["resource"],
        case["history"],
        tmp_path,
        recommend=case["recommend"],
    )
    assert _stable(report) == _stable(case["report"])


def test_apply_concurrency_output_matches_byte_level_expectation():
    llm = {
        "config": {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {"datasets": ["gpqa"], "batch_size": 1},
        },
        "locked_fields": {"params.batch_size": 1},
    }
    llm_result = apply_concurrency(llm, 5)
    assert list(llm_result["config"]["params"]) == ["datasets", "batch_size", "max_num_workers"]
    assert llm_result["config"]["params"] == {
        "datasets": ["gpqa"],
        "batch_size": 5,
        "max_num_workers": 1,
    }
    assert llm_result["locked_fields"] == {"params.batch_size": 5}
    assert json.dumps(llm_result, ensure_ascii=False, separators=(",", ":")) == (
        '{"config":{"tool":"ais_bench","subcommand":"llm_accuracy",'
        '"params":{"datasets":["gpqa"],"batch_size":5,"max_num_workers":1}},'
        '"locked_fields":{"params.batch_size":5}}'
    )

    harbor = {
        "config": {
            "tool": "ais_bench",
            "subcommand": "harbor_agent",
            "params": {"dataset_abbr": "deepswe", "n_concurrent_trials": 1},
        },
        "locked_fields": {},
    }
    harbor_result = apply_concurrency(harbor, 3)
    assert list(harbor_result["config"]["params"]) == [
        "dataset_abbr",
        "n_concurrent_trials",
        "max_num_workers",
    ]
    assert harbor_result["config"]["params"]["n_concurrent_trials"] == 3
    assert harbor_result["config"]["params"]["max_num_workers"] == 1


def test_apply_concurrency_invalid_values_and_lock_conflicts():
    compilation = {
        "config": {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {"datasets": ["gpqa"], "batch_size": 1},
        },
        "locked_fields": {"params.batch_size": 1},
    }
    for invalid in (0, 257, True, "2"):
        with pytest.raises(ValueError, match="Concurrency must be an integer between 1 and 256"):
            apply_concurrency(compilation, invalid)
    conflicted = copy.deepcopy(compilation)
    conflicted["locked_fields"]["params.datasets"] = ["other"]
    with pytest.raises(ValueError, match="Standard lock conflicts: params.datasets"):
        apply_concurrency(conflicted, 2)


def test_selected_samples_accuracy_and_agent_paths():
    samples = [{"sample_id": str(i)} for i in range(6)]
    accuracy = {
        "tool": "ais_bench",
        "subcommand": "llm_accuracy",
        "params": {"datasets": ["gpqa"], "dataset_test_range": "[1:4]", "num_prompts": 2},
    }
    assert [s["sample_id"] for s in selected_samples(accuracy, samples)] == ["1", "2"]
    agent = {
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "params": {"task_names": ["1", "3", "5"], "exclude_task_names": ["3"], "n_tasks": 1},
    }
    assert [s["sample_id"] for s in selected_samples(agent, samples)] == ["1"]
    pier = {
        "tool": "pier",
        "subcommand": "pier_agent",
        "params": {"task_names": ["0", "2"], "n_tasks": 2},
    }
    assert [s["sample_id"] for s in selected_samples(pier, samples)] == ["0", "2"]
