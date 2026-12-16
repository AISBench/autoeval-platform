import json
from types import SimpleNamespace

from autoeval_adaptor.tools.pier.pier_results import collect_pier_results


def _prepared(job_name="pier_deepswe-model"):
    return SimpleNamespace(
        tool="pier",
        subcommand="pier_agent",
        summary={"job_name": job_name},
    )


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _trial(out, name, **payload):
    base = {
        "task_name": name,
        "verifier_result": {"rewards": {"reward": 1.0}},
        "agent_result": {"n_input_tokens": 100, "n_output_tokens": 20},
        "started_at": "2026-12-16T10:00:00Z",
        "finished_at": "2026-12-16T10:05:00Z",
    }
    base.update(payload)
    _write(out / "jobs" / "pier_deepswe-model" / name / "result.json", base)


def test_collect_pier_results_reads_job_and_trial(tmp_path):
    out = tmp_path / "20261216_100000"
    _write(
        out / "jobs" / "pier_deepswe-model" / "result.json",
        {
            "stats": {
                "n_completed_trials": 1,
                "n_errored_trials": 0,
                "evals": {
                    "mini-swe-agent__model__tasks": {
                        "n_trials": 1,
                        "metrics": [{"reward": 0.9}],
                    }
                },
            }
        },
    )
    _trial(out, "abs-module-cache-flags__FEoBW")

    result = collect_pier_results(_prepared(), out)

    assert result["tool"] == "pier"
    assert result["subcommand"] == "pier_agent"
    assert result["case_count"] == 1
    assert result["total_score"] == 0.9
    assert result["score_source"] == "pier_job_result"
    case = result["cases"][0]
    assert case["case_id"] == "abs-module-cache-flags"
    assert case["attempt"] == 1
    assert case["status"] == "success"
    assert case["score"] == 1.0
    assert case["input_tokens"] == 100
    assert case["output_tokens"] == 20
    assert case["duration_sec"] == 300.0


def test_collect_pier_results_falls_back_to_trials(tmp_path):
    out = tmp_path / "20261216_100000"
    _trial(out, "case-a__1", verifier_result={"rewards": {"reward": 1.0}})
    _trial(out, "case-b__2", verifier_result={"rewards": {"reward": 0.0}})

    result = collect_pier_results(_prepared(), out)

    assert result["score_source"] == "trials"
    assert result["total_score"] == 0.5
    assert [case["case_id"] for case in result["cases"]] == ["case-a", "case-b"]


def test_collect_pier_results_marks_exceptions(tmp_path):
    out = tmp_path / "20261216_100000"
    _trial(
        out,
        "case-a__1",
        verifier_result=None,
        exception_info={
            "exception_type": "VerifierTimeoutError",
            "exception_message": "verifier timed out",
        },
    )

    result = collect_pier_results(_prepared(), out)

    case = result["cases"][0]
    assert case["status"] == "failed"
    assert case["score"] is None
    assert case["exception_type"] == "VerifierTimeoutError"
    assert result["total_score"] == 0.0


def test_collect_pier_results_without_job(tmp_path):
    out = tmp_path / "20261216_100000"
    out.mkdir(parents=True)

    result = collect_pier_results(_prepared(), out)

    assert result["case_count"] == 0
    assert result["total_score"] is None
    assert result["score_source"] is None
