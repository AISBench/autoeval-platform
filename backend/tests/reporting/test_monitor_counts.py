"""Only verified per-run evidence may supply archived phase and report counts."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from autoeval.evaluation.monitor_counts import archived_phases, report_quality, terminal_counts


def native(path, data):
    raw = json.dumps(data)
    return {"path": path, "content": raw, "sha256": hashlib.sha256(raw.encode()).hexdigest()}


@pytest.fixture
def cli():
    identity = {"task_name": "model/GPQA_diamond"}
    frozen = {
        "monitor_identity": identity,
        "model_abbr": "model",
        "samples": [{"sample_id": "gpqa_diamond:0"}, {"sample_id": "gpqa_diamond:1"}],
    }
    event = {
        "id": 0,
        "uuid": "a",
        "data_abbr": "GPQA_diamond",
        "origin_prompt": "private",
        "prediction": "answer",
        "success": True,
    }
    details = {"0": {"correct": False, "prompt": "private", "origin_prediction": "answer"}}
    data = {
        "run_id": "run",
        "files": [
            native("monitor-final.json", {"tasks": [{**identity, "status": "finish"}]}),
            native("monitor-final.json.evaluation", {"tasks": [{**identity, "status": "failed"}]}),
            native("job/predictions/model/GPQA_diamond.jsonl", [event, event, dict(event, id=99)]),
            native("job/results/model/GPQA_diamond.json", {"details": details}),
        ],
    }
    return data, frozen


def test_independent_terminal_files_and_unknown_judging_plan(cli):
    data, frozen = cli
    result = archived_phases(data, frozen, "run")
    assert result["inference"]["status"] == "succeeded"
    assert result["inference"]["finish_count"] == 1
    assert result["inference"]["total_count"] == 2
    assert result["judging"]["status"] == "failed"
    assert result["judging"]["finish_count"] == 1
    assert result["judging"]["total_count"] is None
    assert "private" not in str(result)
    data["files"].pop(1)
    assert archived_phases(data, frozen, "run")["judging"]["status"] is None


def test_cross_job_mismatch_or_unverified_file(cli):
    data, frozen = cli
    assert archived_phases(data, frozen, "other") is None
    data["files"][-1] = native(
        "job/results/model/GPQA_diamond.json",
        {"details": {"0": {"correct": True, "prompt": "wrong", "origin_prediction": "answer"}}},
    )
    assert archived_phases(data, frozen, "run")["judging"]["finish_count"] is None
    data["files"][0]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="digest"):
        archived_phases(data, frozen, "run")


def test_quality_zero_missing_repeat_and_trial_denominator():
    body = {
        "datasets": [
            {
                "dataset_key": "A",
                "repeat_index": 2,
                "repeat_count": 3,
                "process_metrics": {
                    "metrics": {
                        "case_failure_rate": {"numerator": 0, "observed": 4, "expected": 5},
                        "case_timeout_rate": {"numerator": None, "observed": 0, "expected": 5},
                        "attempt_error_rate": {"numerator": 2, "observed": 9, "expected": 10},
                        "accuracy": {"numerator": 2, "observed": 5, "expected": 5},
                    }
                },
            },
            {"dataset_key": "B"},
        ]
    }
    (item,) = report_quality(SimpleNamespace(id="report"), body)
    assert item.repeat_index == 2 and item.repeat_count == 3
    assert item.counts["case_failure_rate"].hits == 0
    assert item.counts["case_timeout_rate"].hits is None
    assert item.counts["attempt_error_rate"].observed == 9
    assert "accuracy" not in item.counts
    assert terminal_counts(
        None, None, None, SimpleNamespace(canonical_body={}, sha256="invalid"), None
    ) == ([], None)
