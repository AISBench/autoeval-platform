import json
from pathlib import Path

import pytest

from autoeval.evaluation.task_monitor import stage_counts
from autoeval.reporting.process_metrics import project
from autoeval.reporting.reports import case_page
from autoeval.reporting.task_reports import scored_summary


@pytest.mark.parametrize(
    "dataset,total,inputs,outputs,percentiles,failures",
    [
        ("GPQA", 198, 53823, 2785651, (7472, 37949, 54645), 0),
        ("DeepSWE", 113, 4425989075, 23969259, (35052581, 64264952, 79851011), 1),
    ],
)
def test_process_fixture(dataset, total, inputs, outputs, percentiles, failures):
    path = Path(__file__).parents[1] / "fixtures" / "unified_outputs" / (dataset.lower() + ".json")
    body = json.loads(path.read_bytes())
    for case in body["cases"]:
        case["dataset"] = dataset
    task = {
        "dataset": dataset,
        "samples": [{"sample_id": c["case_id"]} for c in body["cases"]],
        "subset_scope": "full",
        "compilation": {"config": {"subcommand": body["subcommand"]}},
    }
    summary = scored_summary(json.dumps(body).encode(), task)
    data = project(task, summary, body)
    metrics = data["process_metrics"]["metrics"]
    assert metrics["accuracy"]["value"] == summary["accuracy"]
    assert metrics["mean_score"]["value"] == body["total_score"]
    for field in ("case_failure_rate", "case_timeout_rate", "attempt_error_rate"):
        assert metrics[field]["numerator"] == failures
        assert metrics[field]["denominator"] == total
    values = data["process_metrics"]["selected"]["case_token_distribution"]
    assert values["input"]["numerator"] == inputs
    assert values["output"]["numerator"] == outputs
    tokens = data["process_metrics"]["selected"]["metrics"]
    for field, value in (("input", inputs), ("output", outputs)):
        assert tokens[f"mean_{field}_tokens_per_attempt"]["value"] == pytest.approx(value / total)
        assert tokens[f"mean_{field}_tokens_per_case"]["value"] == pytest.approx(value / total)
    assert tokens["mean_total_tokens_per_case"]["value"] == pytest.approx(
        (inputs + outputs) / total
    )
    dist = values["total"]
    assert tuple(dist[k] for k in ("p50", "p90", "p95")) == percentiles
    assert sum(item["count"] for item in dist["bins"]) == total
    if dataset == "GPQA":
        assert dist["bins"][0] == {"lower": 0, "upper": 20000, "count": 155}
        matches = case_page(data["process_cases"], "selected", "total", "desc", 0, 20000)
        assert len({r["sample_id"] for r in matches}) == 155
    else:
        failed = [r for r in data["process_cases"] if r["failed"]]
        assert failed[0]["selected"]["total"] == 38575548


def test_retry_usage_and_coverage():
    task = {"dataset": "GPQA", "samples": [{"sample_id": "a"}, {"sample_id": "b"}]}
    failed = {
        "case_id": "a",
        "attempt": 1,
        "status": "failed",
        "input_tokens": 500,
        "output_tokens": 500,
    }
    partial = {"case_id": "b", "attempt": 1, "status": "success", "input_tokens": 0}
    retry = {**failed, "attempt": 2, "status": "success", "output_tokens": 300}
    old = project(task, {}, {"cases": [failed, partial]})
    new = project(task, {}, {"cases": [retry, partial]}, [failed, failed, retry])
    for projection, scope, count in (
        (old, "selected", 1000),
        (new, "selected", 800),
        (new, "cumulative", 1800),
    ):
        stats = projection["process_metrics"][scope]["case_token_distribution"]
        assert stats["total"]["value"] == count
        assert stats["total"]["observed"] == 1
        assert stats["input"]["observed"] == 2
        assert stats["input"]["p50"] == 0
    assert new["process_metrics"]["metrics"]["case_failure_rate"]["value"] == 0


def test_generations_and_rounds():
    task = {"dataset": "DeepSWE", "samples": [{"sample_id": "a"}, {"sample_id": "b"}]}
    cases = []
    for i, key in enumerate(("a", "b")):
        process = {
            "iterations": [
                {"id": j, "output_tokens": 100, "reasoning_tokens": 10, "input_tokens": 42}
                for j in range(i + 2)
            ],
            "iterations_complete": True,
            "generations_complete": True,
            "judging_seconds": 0,
            "generations": [
                {"id": j, "finish_reason": "length" if i == j == 0 else "stop"}
                for j in range(1 if i else 4)
            ],
        }
        cases.append({"case_id": key, "attempt": 1, "status": "success", "process": process})
    result = project(task, {}, {"subcommand": "harbor_agent", "cases": cases})["process_metrics"]
    metrics = result["metrics"]
    assert metrics["truncated_case_rate"]["value"] == 50
    assert metrics["mean_case_truncation_rate"]["value"] == 12.5
    assert metrics["mean_judging_seconds"]["value"] == 0
    assert metrics["mean_inference_seconds"]["value"] is None
    assert [metrics[k + "_iterations_per_case"]["value"] for k in ("min", "mean", "max")] == [
        2,
        2.5,
        3,
    ]
    tokens = result["selected"]["metrics"]
    assert tokens["mean_output_tokens_per_iteration"]["value"] == 100
    assert tokens["mean_first_prompt_tokens_per_case"]["value"] == 42
    assert tokens["mean_reasoning_tokens_per_case"]["value"] == 25


def test_stage_deduplication():
    events = [{"sample_id": k, "status": "timeout"} for k in ("a", "a", "outside")]
    result = stage_counts(
        {"stages": {"judging": {"events": events}, "inference": {"events": events}}}, {"a", "b"}
    )
    assert result["judging"]["finish_count"] == 1
    assert result["judging"]["total_count"] is None
    assert result["inference"]["total_count"] == 2
    assert result["inference"]["timeout_count"] == 1


def test_selection_requires_frozen_policy_and_supports_zero():
    policy = {"n": 2, "selector_version": "v1"}
    group = {"candidates": {"a": True, "b": False}, "selected": "b"}
    case = {
        "case_id": "x",
        "attempt": 1,
        "status": "success",
        "process": {
            "think_tokens": 50,
            "content_tokens": 28,
            "other_tokens": 2,
            "source": "estimated",
            "rule_version": "think-v1",
            "tokenizer_version": "fixture-v1",
        },
        "input_tokens": 100,
        "output_tokens": 80,
    }
    task = {"dataset": "GPQA", "samples": [{"sample_id": "x"}]}
    body = {"cases": [case], "best_of_n": {**policy, "samples": {"x": group}}}
    assert "best_of_n_accuracy" not in project(task, {}, body)["process_metrics"]["metrics"]
    task["compilation"] = {"config": {"params": {"best_of_n": policy}}}
    data = project(task, {}, body)["process_metrics"]
    assert data["metrics"]["best_of_n_accuracy"]["value"] == 0
    distributions = data["selected"]["case_token_distribution"]
    assert distributions["total"]["value"] == 180
    assert distributions["think_estimated"]["value"] == 50 and "think" not in distributions
    body["best_of_n"]["n"] = 3
    assert (
        project(task, {}, body)["process_metrics"]["metrics"]["best_of_n_accuracy"]["value"] is None
    )


def test_per_attempt_and_per_case_are_separate():
    task = {"dataset": "DeepSWE", "samples": [{"sample_id": "x"}], "attempts": 2}
    case = {
        "case_id": "x",
        "attempt": 1,
        "status": "success",
        "input_tokens": 100,
        "output_tokens": 80,
    }
    body = {
        "cases": [case, {**case, "attempt": 2, "output_tokens": 0}],
        "subcommand": "harbor_agent",
    }
    stats = project(task, {}, body)["process_metrics"]["selected"]["metrics"]
    assert stats["mean_output_tokens_per_attempt"]["value"] == 40
    assert stats["mean_output_tokens_per_case"]["value"] == 80
    assert stats["mean_total_tokens_per_case"]["value"] == 280


def test_measurement_policy_and_invalid_n():
    from autoeval.catalog.standard_compilation import validate_config

    config = {
        "tool": "ais_bench",
        "subcommand": "llm_accuracy",
        "params": {"best_of_n": {"n": 2, "selector_version": "rule1"}},
    }
    assert validate_config(config) == config
    for n in (0, True, 1.5, "2"):
        config["params"]["best_of_n"]["n"] = n
        with pytest.raises(ValueError, match="best_of_n"):
            validate_config(config)


def test_incomplete_generations_and_native_estimated_rounds():
    task = {"dataset": "DeepSWE", "samples": [{"sample_id": x} for x in ("1", "2")]}
    cases = []
    for i in (1, 2):
        process = {
            "inference_seconds": i,
            "judging_seconds": i + 1,
            "iterations_complete": True,
            "iterations": [
                {
                    "id": 1,
                    "content_tokens": i,
                    "content_source": "estimated" if i == 1 else "native",
                }
            ],
            "generations_complete": True,
            "generations": [
                {"id": 1, "finish_reason": "length" if i == 1 else "stop"},
                {"id": 1, "finish_reason": "stop"},
            ],
        }
        cases.append(
            {
                "case_id": str(i),
                "attempt": 1,
                "status": "success",
                "duration_sec": 99,
                "process": process,
            }
        )
    report = project(task, {}, {"subcommand": "harbor_agent", "cases": cases})["process_metrics"]
    assert report["metrics"]["mean_inference_seconds"]["value"] == 1.5
    assert report["metrics"]["mean_judging_seconds"]["value"] == 2.5
    assert report["metrics"]["truncated_case_rate"]["value"] == 50
    assert report["metrics"]["mean_case_truncation_rate"]["observed"] == 1
    assert report["metrics"]["mean_case_truncation_rate"]["value"] == 0
    metrics = report["selected"]["metrics"]
    assert metrics["mean_content_tokens_per_iteration_estimated"]["value"] == 1
    assert metrics["mean_content_tokens_per_iteration"]["value"] == 2


@pytest.mark.parametrize(
    "status", ["waiting", "running", "succeeded", "failed", "cancelled", "timeout"]
)
def test_stage_event_contract(status):
    event = {"sample_id": "tool1", "status": status}
    result = stage_counts(
        {
            "stages": {
                "inference": {"status": status, "events": [event]},
                "judging": {"status": "waiting", "planned_ids": ["tool1"], "events": []},
            }
        },
        {"one", "two"},
        {"tool1": "one"},
    )
    assert result["inference"]["status"] == status
    assert result["inference"]["total_count"] == 2
    assert result["inference"]["finish_count"] == int(status not in ("waiting", "running"))
    assert result["judging"]["status"] == "waiting"
    assert result["judging"]["total_count"] == 1
    assert result["judging"]["finish_count"] == 0
