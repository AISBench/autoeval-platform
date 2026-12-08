import asyncio
import copy
import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select

from autoeval.catalog.adaptor_bridge import invocation
from autoeval.catalog.adaptor_versions import (
    CURRENT_ADAPTOR,
    DEEPSWE_ADAPTOR,
    LEGACY_ADAPTOR,
    separate_runtime,
)
from autoeval.catalog.standard_inputs import Bundle, CompileInput, compile_config, discover
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun
from autoeval.reporting.case_history import CaseExecutionRecord
from autoeval.reporting.task_reports import scored_summary
from autoeval.reporting.unified_outputs import archive_output, parse_output, read_raw_output

FIXTURES = Path(__file__).parent / "fixtures"


def small():
    body = json.loads((FIXTURES / "unified_outputs/gpqa.json").read_bytes())
    body["cases"] = body["cases"][:2]
    body["case_count"] = 2
    return body


def parse(body, expected=None):
    return parse_output(json.dumps(body).encode(), expected or {"GPQA_diamond": ["0", "1"]})


@pytest.mark.parametrize("name", ["gpqa", "deepswe"])
def test_fixed_upstream_samples(name):
    raw = (FIXTURES / f"unified_outputs/{name}.json").read_bytes()
    body = json.loads(raw)
    dataset = "DeepSWE"
    expected = {}
    for case in body["cases"]:
        key = case.get("dataset", dataset)
        expected.setdefault(key, [])
        if case["case_id"] not in expected[key]:
            expected[key].append(case["case_id"])
    cases, summary = parse_output(raw, expected, dataset)
    assert len(cases) == body["case_count"]
    assert summary["token_coverage"]["total_attempts"] == len(cases)
    assert summary["metric_conversion"] == "not_verified"


def test_nine_standard_pairs_and_runtime_split():
    original = Bundle.model_validate_json((FIXTURES / "standard_inputs/upstream.json").read_bytes())
    minimax = Bundle.model_validate_json((FIXTURES / "standard_inputs/minimax.json").read_bytes())
    assert len(discover(original)) + len(discover(minimax)) == 9
    for entry in discover(minimax):
        result = compile_config(entry, CompileInput())
        expected = DEEPSWE_ADAPTOR if entry["benchmark"] == "DeepSWE" else CURRENT_ADAPTOR
        assert result["adaptor_revision"] == expected
        assert result["cli_flags"] == []
        assert "execution" not in result["config"]["params"]
        assert "container_name" in result["runtime_config"]
    cfg = {"params": {"execution": "docker", "work_dir": "/a"}}
    legacy, _, flags = separate_runtime(cfg, LEGACY_ADAPTOR)
    assert legacy == cfg and flags == ["--no-template"]


def test_zero_score_success_missing_token_and_time_diagnostics():
    body = small()
    body["cases"][0].update(
        score=0, input_tokens=None, output_tokens=None, finished_at="2020-01-01T00:00:00Z"
    )
    cases, summary = parse(body)
    assert cases[0]["status"] == "success"
    assert "reversed_tool_time" in cases[0]["diagnostics"]
    assert summary["validity"] == "complete"  # timing diagnostics do not rescore
    assert summary["token_coverage"]["known_attempts"] == 1


def test_missing_failed_and_retry_history():
    body = small()
    failed = copy.deepcopy(body["cases"][0])
    failed.update(status="failed", score=None)
    body["cases"][0]["attempt"] = 2
    body["cases"].append(failed)
    body["case_count"] = 3
    cases, summary = parse(body, {"GPQA_diamond": ["0", "1", "missing"]})
    assert len(cases) == 3
    assert summary["missing_cases"] == 1 and summary["failed_cases"] == 0
    assert summary["validity"] == "partial"


def harbor_penalties():
    cases = [
        {
            "case_id": str(i),
            "attempt": 1,
            "status": "failed" if i < 27 else "success",
            "score": -1.0 if i < 16 else 0.0,
        }
        for i in range(113)
    ]
    body = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "case_count": len(cases),
        "total_score": -0.1416,
        "cases": cases,
    }
    return body, {"DeepSWE": [case["case_id"] for case in cases]}


@pytest.mark.parametrize("negative_cases", [True, False])
def test_harbor_penalties_preserve_cases_and_upstream_total(negative_cases):
    body, expected = harbor_penalties()
    if not negative_cases:
        for case in body["cases"]:
            case["score"] = 0.0
    cases, summary = parse_output(json.dumps(body).encode(), expected, "DeepSWE")
    assert summary["observed_cases"] == summary["scored_cases"] == len(cases) == 113
    assert summary["failed_cases"] == 27 and summary["missing_cases"] == 0
    assert summary["validity"] == "partial" and summary["upstream_total_score"] == -0.1416
    assert all(case["score"] == 0 for case in cases)
    for case in cases:
        if case["raw"]["score"] < 0:
            assert case["score_raw"] == -1 and "negative_reward" in case["diagnostics"]
        else:
            assert "score_raw" not in case and "negative_reward" not in case["diagnostics"]


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "duration_sec"])
def test_harbor_penalty_keeps_quantity_validation(field):
    body, expected = harbor_penalties()
    body["cases"][0][field] = -1
    with pytest.raises(ValueError, match=rf"cases\[0\]\.{field}"):
        parse_output(json.dumps(body).encode(), expected, "DeepSWE")


def test_verifier_apply_failure_overrides_penalty_and_retains_raw_reward():
    body, expected = harbor_penalties()
    body["cases"][0]["harbor_artifact"] = {
        "files": {"verifier/reward.json": '{"reward":0,"apply_failed":1}'}
    }
    cases, summary = parse_output(json.dumps(body).encode(), expected, "DeepSWE")
    assert cases[0]["score"] is None and cases[0]["score_raw"] == -1
    assert cases[0]["error_code"] == "DEEPSWE_VERIFIER_APPLY_FAILED"
    assert cases[1]["score"] == 0 and cases[1]["score_raw"] == -1
    assert summary["scored_cases"] == 112 and summary["verifier_apply_failed_attempts"] == 1


def test_penalty_report_counts_failures_separately_from_missing_samples():
    body, expected = harbor_penalties()
    task = {
        "dataset": "DeepSWE",
        "subset_scope": "full",
        "samples": [{"sample_id": s} for s in expected["DeepSWE"]],
    }
    report = scored_summary(json.dumps(body).encode(), task)
    assert (report["successful_samples"], report["failed_samples"], report["missing_samples"]) == (
        86,
        27,
        0,
    )
    assert report["validity"] == "partial" and report["accuracy"] is None


@pytest.mark.parametrize("field", ["score", "total_score"])
def test_accuracy_output_rejects_negative_scores(field):
    body = small()
    row = body["cases"][0] if field == "score" else body
    row[field] = -1
    with pytest.raises(ValueError, match=field):
        parse(body)


@pytest.mark.parametrize("score", [True, float("inf"), float("-inf"), float("nan")])
def test_harbor_reward_requires_finite_number(score):
    body, expected = harbor_penalties()
    body["cases"][0]["score"] = score
    with pytest.raises(ValueError, match="score"):
        parse_output(json.dumps(body).encode(), expected, "DeepSWE")


@pytest.mark.parametrize("change", ["schema", "duplicate", "count", "tokens", "foreign"])
def test_invalid_contract(change):
    body = small()
    if change == "schema":
        body["schema_version"] = 2
    if change == "duplicate":
        body["cases"][1] = body["cases"][0]
    if change == "count":
        body["case_count"] = 1
    if change == "tokens":
        body["cases"][0]["input_tokens"] = True
    if change == "foreign":
        body["cases"][0]["case_id"] = "foreign"
    with pytest.raises(ValueError):
        parse(body)


@pytest.mark.parametrize("source", ["verifier/reward.json", "result.json"])
def test_deepswe_apply_failure_preserves_native_evidence_and_valid_zero(source):
    from autoeval.reporting.task_reports import scored_summary

    reward = {"reward": 0, "apply_failed": 1}
    document = {"verifier_result": {"rewards": reward}} if source == "result.json" else reward
    invalid = {
        "case_id": "a",
        "attempt": 1,
        "status": "success",
        "score": 0,
        "harbor_artifact": {"trial_name": "trial-a", "files": {source: json.dumps(document)}},
    }
    valid = {
        "case_id": "b",
        "attempt": 1,
        "status": "success",
        "score": 0,
        "harbor_artifact": {
            "trial_name": "trial-b",
            "files": {"verifier/reward.json": '{"reward":0}'},
        },
    }
    raw = json.dumps(
        {
            "schema_version": 1,
            "tool": "ais_bench",
            "subcommand": "harbor_agent",
            "case_count": 2,
            "cases": [invalid, valid],
            "total_score": 0,
        }
    ).encode()
    expected = {"DeepSWE": ["a", "b"]}
    (bad, good), summary = parse_output(raw, expected, "DeepSWE")
    assert bad["raw"] == invalid
    assert (bad["status"], bad["score"], bad["error_code"]) == (
        "failed",
        None,
        "DEEPSWE_VERIFIER_APPLY_FAILED",
    )
    assert (good["status"], good["score"]) == ("success", 0)
    assert summary["scored_cases"] == 1 and summary["missing_cases"] == 0
    task = {
        "dataset": "DeepSWE",
        "attempts": 1,
        "subset_scope": "full",
        "compilation": {"config": {"subcommand": "harbor_agent"}},
        "samples": [{"sample_id": name} for name in expected["DeepSWE"]],
    }
    for follow_up in (False, True):
        report = scored_summary(raw, task, require_attempt_group=follow_up)
        assert report["validity"] == "partial" and report["accuracy"] is None
        assert report["verifier_apply_failed_attempts"] == 1
        assert report["successful_samples"] == report["failed_samples"] == 1
    legacy = scored_summary(raw, task, legacy_deepswe_scores=True)
    assert legacy["validity"] == "complete" and legacy["accuracy"] == 0
    assert "verifier_apply_failed_attempts" not in legacy
    (other, _), _ = parse_output(raw, {"AutomationBench": ["a", "b"]}, "AutomationBench")
    assert other["status"] == "success" and other["score"] == 0


def test_explicit_owned_collection_and_unique_execution_directory():
    config = {
        "adaptor_revision": CURRENT_ADAPTOR,
        "input_ready": True,
        "config": {"params": {"work_dir": "/preview"}},
    }
    key = str(uuid.uuid4())
    plan = invocation(config, key, "/owned", "a" * 40)
    assert plan["config"]["params"]["work_dir"] == f"/owned/jobs/{key}/output"
    collected = invocation(
        config, key, "/owned", "a" * 40, f"/owned/jobs/{key}/output/20260101_000000"
    )
    assert "--collect-results" in collected["command"]
    with pytest.raises(ValueError):
        invocation(config, key, "/owned", "a" * 40, "/foreign")


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("AE_INFRA_TEST") != "1", reason="Requires real PostgreSQL and S3")
async def test_archive_idempotency_conflict_and_original_bytes():
    settings = Settings(environment="test")
    engine, sessions = create_database(settings)
    run_id = uuid.uuid4()
    try:
        async with sessions() as session, session.begin():
            session.add(
                EvaluationRun(
                    id=run_id,
                    trigger_scope="TEST-unified",
                    idempotency_key=str(run_id),
                    request_hash="a" * 64,
                    run_mode="exploration",
                    created_by="TEST-unified",
                    state="completed",
                )
            )
        body, expected = harbor_penalties()
        raw = json.dumps(body, indent=2).encode()
        first, duplicate = await asyncio.gather(
            archive_output(sessions, settings, run_id, "test", raw, expected, "DeepSWE"),
            archive_output(sessions, settings, run_id, "test", raw, expected, "DeepSWE"),
        )
        assert first == duplicate
        async with sessions() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(CaseExecutionRecord)
                    .where(CaseExecutionRecord.run_id == run_id)
                )
                == 113
            )
            penalty = await session.scalar(
                select(CaseExecutionRecord).where(
                    CaseExecutionRecord.run_id == run_id, CaseExecutionRecord.sample_id == "0"
                )
            )
            assert penalty.state == "failed" and penalty.tool_metadata["score"] == 0
            assert penalty.tool_metadata["score_raw"] == -1
        artifact = {
            "object_key": f"unified-results/{run_id}/{hashlib.sha256(raw).hexdigest()}.json",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        assert await asyncio.to_thread(read_raw_output, settings, artifact) == raw
        body["cases"][0]["score"] = 0
        with pytest.raises(ValueError):
            await archive_output(
                sessions, settings, run_id, "test", json.dumps(body).encode(), expected, "DeepSWE"
            )
        with pytest.raises(ValueError):
            await archive_output(
                sessions,
                settings,
                run_id,
                "different",
                json.dumps(body).encode(),
                expected,
                "DeepSWE",
            )
    finally:
        await engine.dispose()
