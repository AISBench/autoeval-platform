import asyncio
import copy
import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select

from autoeval.evaluation.tool_dispatch import TOOLS, ToolDispatch, unified_tool_for
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun
from autoeval.reporting.case_history import CaseExecutionRecord
from autoeval.reporting.task_reports import scored_summary
from autoeval.reporting.unified_outputs import archive_output, parse_output, read_raw_output

FIXTURES = Path(__file__).parents[1] / "fixtures"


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


@pytest.mark.parametrize("source", ["verifier/reward.json", "result.json"])
def test_deepswe_apply_failure_preserves_native_evidence_and_valid_zero(source):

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


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("AE_INFRA_TEST") != "1", reason="Requires real PostgreSQL and S3")
async def test_local_process_archives():
    """Read both local CPU measurements through S3, including the frozen beam ranking."""
    from types import SimpleNamespace

    from autoeval.catalog.datasets import read_manifest
    from autoeval.reporting.process_metrics import project, selected_policy
    from autoeval.reporting.report_integrity import verify_follow_up_cases
    from autoeval.reporting.task_reports import archive_process_cases

    settings = Settings(environment="test")
    engine, sessions = create_database(settings)
    run_id = uuid.uuid4()
    try:
        async with sessions() as session, session.begin():
            session.add(
                EvaluationRun(
                    id=run_id,
                    trigger_scope="TEST-process",
                    idempotency_key=str(run_id),
                    request_hash="a" * 64,
                    run_mode="exploration",
                    created_by="TEST-process",
                    state="completed",
                )
            )
        for name, dataset, ids in (
            ("llm", "arithmetic", ["0", "1"]),
            ("agent", "readonly", ["read"]),
        ):
            fixture = FIXTURES / "process_metrics" / (name + ".json")
            body = json.loads(fixture.read_bytes())["output"]
            raw = json.dumps(body).encode()
            summary = await archive_output(
                sessions, settings, run_id, name, raw, {dataset: ids}, dataset
            )
            async with sessions() as session:
                rows = list(
                    await session.scalars(
                        select(CaseExecutionRecord)
                        .where(
                            CaseExecutionRecord.run_id == run_id,
                            CaseExecutionRecord.dataset_key == dataset,
                        )
                        .order_by(CaseExecutionRecord.sample_id)
                    )
                )
            assert [row.sample_id for row in rows] == ids
            evidence = [await asyncio.to_thread(read_manifest, settings, row) for row in rows]
            combined = {
                "cases": [{**item["raw"], "dataset": dataset} for item in evidence],
                "subcommand": body["subcommand"],
                **selected_policy(evidence),
            }
            index = [
                {
                    "sample_id": row.sample_id,
                    "attempts": [
                        {"id": str(row.id), "object_key": row.object_key, "sha256": row.sha256}
                    ],
                }
                for row in rows
            ]
            policy = {"n": 2, "selector_version": "transformers-4.57.6-beam-search-lp1"}
            task = {
                "dataset": dataset,
                "samples": index,
                "compilation": {"config": {"params": {"best_of_n": policy}}},
            }
            section = {"case_index": index, **project(task, summary, combined)}
            assert await asyncio.to_thread(
                verify_follow_up_cases,
                lambda ref: read_manifest(settings, ref),
                section,
                task,
                combined,
            )
            await archive_process_cases(settings, run_id, [section])
            (ref,) = section["process_archives"]
            stored = await asyncio.to_thread(read_manifest, settings, SimpleNamespace(**ref))
            cases = stored["cases"]
            if name == "llm":
                assert (
                    cases[0]["selection"]["sequence_scores"]
                    == body["best_of_n"]["samples"]["0"]["sequence_scores"]
                )
                assert [case["selection"]["correct"] for case in cases] == [True, False]
                combined["best_of_n"]["samples"]["0"]["selected"] = "1"
                assert not await asyncio.to_thread(
                    verify_follow_up_cases,
                    lambda ref: read_manifest(settings, ref),
                    section,
                    task,
                    combined,
                )
            else:
                assert cases[0]["selected"]["think"] == 93
                assert cases[0]["selected"]["content"] == 5
    finally:
        await engine.dispose()


def test_pier_unified_output_uses_pier_identity():
    body = {
        "schema_version": 1,
        "tool": "pier",
        "subcommand": "pier_agent",
        "total_score": 1.0,
        "score_source": "pier_job_result",
        "case_count": 1,
        "summary": {"n_completed_trials": 1},
        "cases": [
            {
                "case_id": "abs-module-cache-flags",
                "attempt": 1,
                "status": "success",
                "score": 1.0,
                "started_at": "2026-12-16T10:00:00Z",
                "finished_at": "2026-12-16T10:05:00Z",
                "duration_sec": 300.0,
                "input_tokens": 10,
                "output_tokens": 20,
            }
        ],
    }
    cases, summary = parse_output(
        json.dumps(body).encode(), {"DeepSWE": ["abs-module-cache-flags"]}, "DeepSWE"
    )
    assert cases[0]["dataset_key"] == "DeepSWE"
    assert summary["validity"] == "complete"
    assert summary["upstream_total_score"] == 1.0


def test_pier_subcommand_requires_pier_tool():
    body = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "pier_agent",
        "total_score": None,
        "case_count": 0,
        "cases": [],
    }
    with pytest.raises(ValueError, match="Unsupported unified output contract"):
        parse_output(json.dumps(body).encode(), {"DeepSWE": ["case"]})


@pytest.mark.parametrize(
    ("subcommand", "unified"),
    [
        ("llm_accuracy", "ais_bench"),
        ("harbor_agent", "ais_bench"),
        ("pier_agent", "pier"),
        ("peir", None),
        ("llm_perf", None),
        ("agentx", None),
    ],
)
def test_unified_tool_registry_mapping(subcommand, unified):
    task = {"dataset": "GPQA", "compilation": {"config": {"subcommand": subcommand}}}
    assert unified_tool_for(task) == unified


def test_unified_tool_registry_legacy_subcommand_fallback():
    assert unified_tool_for({"dataset": "DeepSWE", "compilation": {"config": {}}}) == "ais_bench"
    assert unified_tool_for({"dataset": "GPQA", "compilation": {}}) == "ais_bench"


@pytest.mark.parametrize(
    ("tool", "subcommand", "accepted"),
    [
        ("ais_bench", "llm_accuracy", True),
        ("ais_bench", "harbor_agent", True),
        ("pier", "pier_agent", True),
        ("ais_bench", "pier_agent", False),
        ("pier", "harbor_agent", False),
        ("ais_bench", "llm_perf", False),
        ("pier", "llm_accuracy", False),
    ],
)
def test_unified_output_contract_uses_tool_registry(tool, subcommand, accepted):
    body = small()
    body["tool"] = tool
    body["subcommand"] = subcommand
    if accepted:
        cases, _ = parse(body)
        assert len(cases) == 2
    else:
        with pytest.raises(ValueError, match="Unsupported unified output contract"):
            parse(body)


def test_unified_tool_registry_accepts_future_tool(monkeypatch):
    monkeypatch.setitem(
        TOOLS,
        "future_agent",
        ToolDispatch(
            "future", "concurrency", uses_trials=True, unified_tool="future_contract"
        ),
    )
    task = {"dataset": "GPQA", "compilation": {"config": {"subcommand": "future_agent"}}}
    assert unified_tool_for(task) == "future_contract"
    body = small()
    body["tool"] = "future_contract"
    body["subcommand"] = "future_agent"
    cases, _ = parse(body)
    assert len(cases) == 2
