import asyncio
import copy
import json
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autoeval.catalog.datasets import canonical_manifest
from autoeval.reporting import report_integrity
from autoeval.reporting import task_reports as tr
from autoeval.reporting.report_integrity import report_evidence_status


def stub_integrity_storage(monkeypatch):
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )


def inputs():
    task = {
        "task_id": "AutomationBench",
        "dataset": "AutomationBench",
        "samples": [{"sample_id": "a", "tool_case_id": "a"}],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 12,
        "dataset_samples": 1,
    }
    case = {
        "case_id": "automationbench/a",
        "attempt": 1,
        "trial_name": "t",
        "trial_dir": "t",
        "status": "success",
        "score": None,
        "finished_at": "2026-11-18T00:00:00Z",
        "input_tokens": 0,
        "output_tokens": 0,
    }
    original = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "case_count": 1,
        "cases": [case],
    }
    native = {
        "t": {
            "result.json": json.dumps(
                {
                    "task_name": "automationbench/a",
                    "trial_name": "t",
                    "finished_at": case["finished_at"],
                    "verifier_result": {"rewards": {"accuracy": 1}},
                    "exception_info": None,
                }
            ),
            "verifier/reward.json": '{"accuracy":1}',
        }
    }
    return task, original, native


def deep_swe():
    body = json.loads(
        (Path(__file__).parents[1] / "fixtures/unified_outputs/deepswe.json").read_bytes()
    )
    task = {
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "samples": [{"sample_id": case["case_id"]} for case in body["cases"]],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 12,
        "dataset_samples": 113,
        "attempts": 1,
    }
    return body, task


def llm_partial(dataset="GPQA"):
    body = json.loads(
        (Path(__file__).parents[1] / "fixtures/unified_outputs/gpqa.json").read_bytes()
    )
    body["cases"] = body["cases"][:3]
    for index, case in enumerate(body["cases"]):
        case.update(
            case_id=str(index),
            dataset=dataset,
            status="failed" if index == 2 else "success",
            score=None if index == 2 else float(1 - index),
        )
    body.update(case_count=3, total_score=0.3333)
    body["summary"]["datasets"] = [
        {
            "dataset": dataset,
            "raw_accuracy": 100 / 3,
            "total_count": 3,
            "case_count": 3,
            "failed_count": 1,
        }
    ]
    task = {
        "task_id": dataset,
        "dataset": dataset,
        "samples": [{"sample_id": str(index)} for index in range(3)],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "lite",
        "concurrency": 1,
        "dataset_samples": 198,
        "attempts": 1,
    }
    return body, task


def partial_agent():
    task = {
        "task_id": "AutomationBench",
        "dataset": "AutomationBench",
        "samples": [{"sample_id": name} for name in ("a", "b", "c", "d")],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 4,
        "attempts": 1,
    }
    cases = [
        {"case_id": "a", "attempt": 1, "status": "success", "score": 1.0},
        {"case_id": "b", "attempt": 1, "status": "success", "score": 0.5},
        {"case_id": "c", "attempt": 1, "status": "failed", "score": None},
        {"case_id": "d", "attempt": 1, "status": "failed", "score": None},
    ]
    body = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "score_source": "ais_bench_results_json",
        "case_count": len(cases),
        "total_score": 0.375,
        "cases": cases,
    }
    return body, task


def test_observed_failed_cases_count_as_zero_only_for_complete_manifest():
    body, task = partial_agent()
    summary = tr.scored_summary(canonical_manifest(body), task)
    assert summary["validity"] == "partial"
    assert summary["scoring_status"] == "succeeded"
    assert summary["accuracy"] == pytest.approx((1.0 + 0.5) / 4 * 100)
    assert summary["metric_conversion"] == "failed_as_zero_case_accuracy"
    assert summary["failed_samples_scored_zero"] is True
    assert summary["failed_samples"] == 2 and summary["successful_samples"] == 2
    assert summary["expected_samples"] == 4 and summary["missing_samples"] == 0
    assert summary["upstream_total_score"] == 0.375

    missing = copy.deepcopy(body)
    missing["cases"] = missing["cases"][:3]
    missing["case_count"] = 3
    missing_summary = tr.scored_summary(canonical_manifest(missing), task)
    assert missing_summary["missing_samples"] == 1
    assert missing_summary["accuracy"] is None
    assert missing_summary["scoring_status"] == "failed"
    assert missing_summary["metric_conversion"] == "not_verified"

    multi_trial = copy.deepcopy(task)
    multi_trial["attempts"] = 2
    multi_trial_summary = tr.scored_summary(canonical_manifest(body), multi_trial)
    assert multi_trial_summary["accuracy"] is None
    assert multi_trial_summary["metric_conversion"] == "not_verified"

    all_failed = copy.deepcopy(body)
    for case in all_failed["cases"]:
        case.update(status="failed", score=None)
    all_failed["total_score"] = 0
    all_failed_summary = tr.scored_summary(canonical_manifest(all_failed), task)
    assert all_failed_summary["validity"] == "failed"
    assert all_failed_summary["accuracy"] == 0
    assert all_failed_summary["scoring_status"] == "succeeded"
    assert all_failed_summary["metric_conversion"] == "failed_as_zero_case_accuracy"
    assert all_failed_summary["failed_samples"] == 4
    assert all_failed_summary["missing_samples"] == 0

    llm = copy.deepcopy(body)
    llm["subcommand"] = "llm_accuracy"
    llm["tool"] = "ais_bench"
    llm["cases"] = [
        {"case_id": "a", "attempt": 1, "status": "success", "score": 1},
        {"case_id": "a", "attempt": 2, "status": "failed", "score": None},
        {"case_id": "b", "attempt": 1, "status": "success", "score": 1},
        {"case_id": "c", "attempt": 1, "status": "success", "score": 0},
        {"case_id": "d", "attempt": 1, "status": "success", "score": 1},
    ]
    llm["case_count"] = 5
    llm_summary = tr.scored_summary(
        canonical_manifest(llm),
        {**task, "compilation": {"config": {"subcommand": "llm_accuracy"}}},
    )
    assert llm_summary["accuracy"] is None
    assert llm_summary["metric_conversion"] == "not_verified"
    assert llm_summary["attempt_count"] == 5 and llm_summary["failed_cases"] == 1


def test_deepswe_execution_failure_uses_failed_as_zero_for_mounted_recovery():
    body, task = deep_swe()
    target = next(
        case for case in body["cases"] if case["status"] == "success" and case["score"] == 1
    )
    target.update(status="failed", score=None)
    summary = tr.scored_summary(canonical_manifest(body), task)
    assert summary["validity"] == "partial"
    assert summary["failed_samples"] == 2 and summary["missing_samples"] == 0
    assert summary["accuracy"] == pytest.approx(78 / 113 * 100)
    assert summary["metric_conversion"] == "failed_as_zero_case_accuracy"
    assert summary["failed_samples_scored_zero"] is True
    assert (
        tr.scored_summary(canonical_manifest(body), task, allow_failed_as_zero=False)["accuracy"]
        is None
    )


async def test_multi_repeat_report_outputs_weighted_total_and_verifies(monkeypatch):
    _, first_task = partial_agent()
    first_task.update(
        task_id="job-1",
        repeat_index=1,
        repeat_count=3,
        samples=[{"sample_id": name} for name in ("a", "b")],
    )
    second_task = {
        **first_task,
        "task_id": "job-2",
        "repeat_index": 2,
        "samples": first_task["samples"]
        + [{"sample_id": "c"}, {"sample_id": "d"}],
    }
    third_task = {**second_task, "task_id": "job-3", "repeat_index": 3}
    first_body = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "case_count": 2,
        "cases": [
            {"case_id": "a", "attempt": 1, "status": "success", "score": 1},
            {"case_id": "b", "attempt": 1, "status": "success", "score": 1},
        ],
    }
    second_body = {
        **first_body,
        "case_count": 4,
        "cases": [
            {"case_id": "a", "attempt": 1, "status": "success", "score": 1},
            {"case_id": "b", "attempt": 1, "status": "success", "score": 1},
            {"case_id": "c", "attempt": 1, "status": "failed", "score": None},
            {"case_id": "d", "attempt": 1, "status": "failed", "score": None},
        ],
    }
    third_body = {
        **second_body,
        "cases": [
            {"case_id": name, "attempt": 1, "status": "failed", "score": None}
            for name in ("a", "b", "c", "d")
        ],
    }
    run = SimpleNamespace(id=uuid.uuid4(), state="completed")
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [first_task, second_task, third_task]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    payloads = {"first": first_body, "second": second_body, "third": third_body}
    rows = [
        SimpleNamespace(id=uuid.uuid4(), object_key=key, sha256=tr.checksum(value), provenance=None)
        for key, value in payloads.items()
    ]
    objects = dict(payloads)
    added = []
    monkeypatch.setattr(
        tr, "read_manifest", lambda settings, row, **kwargs: objects[row.object_key]
    )
    monkeypatch.setattr(
        tr, "write_manifest", lambda settings, key, raw: objects.__setitem__(key, json.loads(raw))
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, None, *rows]),
        scalars=AsyncMock(return_value=[]),
        add=added.append,
        flush=AsyncMock(),
    )
    report = await tr.publish_task_report(session, None, run.id)
    body = objects[report.object_key]
    assert [d["summary"]["accuracy"] for d in body["datasets"]] == [100, 50, 0]
    assert [d["validity"] for d in body["datasets"]] == ["complete", "partial", "failed"]
    assert body["validity"] == "partial"
    assert body["summary"]["accuracy"] == pytest.approx(40)
    assert body["summary"]["scoring_status"] == "partial"
    assert body["summary"]["metric_scope"] == "selected_manifest"
    assert body["summary"]["failed_samples_scored_zero"] is True
    assert body["summary"]["expected_samples"] == 10
    assert body["summary"]["failed_samples"] == 6
    assert body["summary"]["successful_samples"] == 4
    assert body["datasets"][1]["summary"]["metric_conversion"] == "failed_as_zero_case_accuracy"
    assert body["datasets"][2]["summary"]["metric_conversion"] == "failed_as_zero_case_accuracy"

    monkeypatch.setattr("autoeval.reporting.report_integrity.read_manifest", tr.read_manifest)
    stub_integrity_storage(monkeypatch)
    assert await report_evidence_status(None, report, run, snap) == "verified"

    original_body = copy.deepcopy(body)
    original_summary = copy.deepcopy(report.summary)

    def reset():
        objects[report.object_key].clear()
        objects[report.object_key].update(copy.deepcopy(original_body))
        report.summary.clear()
        report.summary.update(copy.deepcopy(original_summary))

    body = objects[report.object_key]
    report.summary["accuracy"] = body["summary"]["accuracy"] = 99
    assert await report_evidence_status(None, report, run, snap) == "invalid"
    reset()

    body = objects[report.object_key]
    body["summary"].pop("failed_samples_scored_zero")
    report.summary.pop("failed_samples_scored_zero")
    assert await report_evidence_status(None, report, run, snap) == "invalid"
    reset()

    body = objects[report.object_key]
    body["summary"]["accuracy"] = None
    report.summary["accuracy"] = None
    assert await report_evidence_status(None, report, run, snap) == "invalid"
    reset()

    body = objects[report.object_key]
    body["datasets"][1].pop("archive")
    body["datasets"][1]["summary"]["accuracy"] = 25
    body["summary"]["dataset_results"][1]["summary"] = body["datasets"][1]["summary"]
    body["summary"]["accuracy"] = 30
    report.summary["dataset_results"][1]["summary"] = body["datasets"][1]["summary"]
    report.summary["accuracy"] = 30
    assert await report_evidence_status(None, report, run, snap) == "invalid"


async def test_legacy_report_republish_is_idempotent(monkeypatch):
    raw_body, task = partial_agent()
    for index, case in enumerate(raw_body["cases"]):
        case.update(status="success", score=1 if index % 2 == 0 else 0)
    raw_body["total_score"] = 0.5
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    section_summary = tr.scored_summary(
        canonical_manifest(raw_body), task, allow_failed_as_zero=False
    )
    archive = {
        "id": str(uuid.uuid4()),
        "object_key": "raw",
        "sha256": tr.checksum(raw_body),
        "kind": "original",
    }
    section = {
        "dataset_key": task["dataset"],
        "summary": section_summary,
        "validity": "complete",
        "context": tr.dataset_context(frozen, task),
        "archive": archive,
        "provenance": None,
    }
    old_summary = {
        "accuracy": None,
        "dataset_count": 1,
        "scoring_status": "succeeded",
        "dataset_results": [{"dataset_key": task["dataset"], "summary": section_summary}],
        **{
            key: section_summary[key]
            for key in (
                "expected_samples",
                "executed_attempts",
                "successful_samples",
                "failed_samples",
                "missing_samples",
            )
        },
    }
    run = SimpleNamespace(id=uuid.uuid4(), state="completed")
    old_body = {
        "schema_version": "task-report.v2",
        "run_id": str(run.id),
        "snapshot_sha256": snap.sha256,
        "execution_origin": "real",
        "validity": "complete",
        "summary": old_summary,
        "datasets": [section],
        "historical_task_state": "completed",
    }
    row = SimpleNamespace(
        id=uuid.UUID(archive["id"]), object_key="raw", sha256=archive["sha256"], provenance=None
    )
    old = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        execution_round=1,
        is_current=True,
        validity="complete",
        snapshot_sha256=snap.sha256,
        summary=old_summary,
        object_key="old",
        sha256=tr.checksum(old_body),
        execution_origin="real",
        execution_outcome=None,
    )
    objects = {"raw": raw_body, "old": old_body}
    writes, added = [], []
    monkeypatch.setattr(
        tr, "read_manifest", lambda settings, item, **kwargs: objects[item.object_key]
    )
    monkeypatch.setattr(
        tr,
        "write_manifest",
        lambda settings, key, data: (
            writes.append(key) or objects.__setitem__(key, json.loads(data))
        ),
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, old, row]),
        add=added.append,
        flush=AsyncMock(),
    )
    assert await tr.publish_task_report(session, None, run.id) is old
    assert not writes and not added
    monkeypatch.setattr("autoeval.reporting.report_integrity.read_manifest", tr.read_manifest)
    stub_integrity_storage(monkeypatch)
    assert await report_evidence_status(None, old, run, snap) == "verified"


@pytest.mark.parametrize("runner", ["harbor", "pier"])
def test_automationbench_named_score_uses_actual_runner(runner):
    from autoeval.catalog.adaptor_versions import PIER_ADAPTOR
    from autoeval.reporting.result_identity import recover_cancelled_harbor_cases

    task, original, native = inputs()
    task["attempts"] = 1
    if runner == "pier":
        original.update(tool="pier", subcommand="pier_agent")
        task["compilation"]["config"]["subcommand"] = "pier_agent"
        task["compilation"]["adaptor_revision"] = PIER_ADAPTOR
    recovered, _ = tr.restore_native_scores(original, task, native)
    trial = recovered["cases"][0]
    assert trial["score_source"] == f"{runner}_native_verifier"
    terminal = recover_cancelled_harbor_cases(task, [trial["harbor_artifact"]])
    for output in (recovered, terminal):
        assert output["score_source"] == f"{runner}_native_verifier_accuracy"
        assert output["cases"][0]["score"] == 1
        summary = tr.scored_summary(canonical_manifest(output), task, require_attempt_group=True)
        assert summary["metric_conversion"] == f"verified_{runner}_trial_accuracy"
        assert summary["accuracy"] == 100
        if runner == "pier":
            assert summary["adaptor_revision"] == PIER_ADAPTOR


def test_follow_up_requires_all_frozen_attempts():
    task, original, native = inputs()
    task["attempts"] = 2
    recovered, _ = tr.restore_native_scores(original, task, native)
    scores = {}
    partial = tr.scored_summary(
        canonical_manifest(recovered), task, require_attempt_group=True, case_scores=scores
    )
    assert scores == {}
    assert partial["validity"] == "partial"
    assert partial["incomplete_attempt_groups"] == 1
    assert partial["accuracy"] is None
    recovered["cases"].append({**recovered["cases"][0], "attempt": 2, "score": 0})
    recovered["case_count"] = 2
    complete = tr.scored_summary(
        canonical_manifest(recovered), task, require_attempt_group=True, case_scores=scores
    )
    assert scores == {"a": 0.5}
    assert complete["validity"] == "complete"
    assert complete["accuracy"] == 50
    assert complete["metric_conversion"] == "verified_harbor_trial_accuracy"


async def test_one_report_multiple_datasets_idempotent_and_integrity(monkeypatch):
    task, original, native = inputs()
    abody, _ = tr.restore_native_scores(original, task, native)
    gpqa = {
        **task,
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": "gpqa_diamond:0", "tool_case_id": "0"}],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
    }
    gbody = copy.deepcopy(abody)
    gbody["subcommand"] = "llm_accuracy"
    gbody["cases"][0].update(dataset="GPQA", case_id="gpqa_diamond:0", score=0)
    run = SimpleNamespace(id=uuid.uuid4(), state="failed")
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [task, gpqa]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    a = SimpleNamespace(id=uuid.uuid4(), object_key="a", sha256=tr.checksum(abody))
    g = SimpleNamespace(id=uuid.uuid4(), object_key="g", sha256=tr.checksum(gbody))
    objects = {"a": abody, "g": gbody}
    added = []
    reader = lambda settings, row, **kwargs: objects[row.object_key]
    monkeypatch.setattr(tr, "read_manifest", reader)
    monkeypatch.setattr(
        tr, "write_manifest", lambda settings, key, raw: objects.__setitem__(key, json.loads(raw))
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, None, a, g]),
        scalars=AsyncMock(return_value=[]),
        add=added.append,
        flush=AsyncMock(),
    )
    report = await tr.publish_task_report(session, None, run.id)
    body = objects[report.object_key]
    assert len(added) == 1 and body["summary"]["accuracy"] is None
    assert [d["summary"]["accuracy"] for d in body["datasets"]] == [100, 0]
    assert run.state == "failed"
    session.scalar = AsyncMock(side_effect=[snap, report, a, g])
    assert await tr.publish_task_report(session, None, run.id) is report
    session.scalars.assert_awaited_once()
    monkeypatch.setattr("autoeval.reporting.report_integrity.read_manifest", reader)
    stub_integrity_storage(monkeypatch)
    assert await report_evidence_status(None, report, run, snap) == "verified"
    objects["a"]["cases"][0]["score"] = 0
    report_integrity._REPORT_BODY_CACHE.clear()
    assert await report_evidence_status(None, report, run, snap) == "invalid"


@pytest.mark.parametrize("dataset", ["GPQA", "MMMU-Pro"])
def test_llm_partial_uses_native_full_manifest_denominator(dataset):
    body, task = llm_partial(dataset)
    raw = canonical_manifest(body)
    summary = tr.scored_summary(raw, task)
    assert summary["accuracy"] == pytest.approx(100 / 3)
    assert summary["metric_conversion"] == "verified_native_summary"
    assert summary["failed_samples"] == 1
    fallback = tr.scored_summary(raw, task, allow_partial_native=False)
    assert fallback["accuracy"] == pytest.approx(100 / 3)
    assert fallback["metric_conversion"] == "failed_as_zero_case_accuracy"
    assert fallback["failed_samples_scored_zero"] is True
    assert (
        tr.scored_summary(raw, task, allow_partial_native=False, allow_failed_as_zero=False)[
            "accuracy"
        ]
        is None
    )

    zero = copy.deepcopy(body)
    zero["cases"][0]["score"] = 0
    zero["cases"][1]["score"] = 0
    zero["total_score"] = 0
    zero["summary"]["datasets"][0]["raw_accuracy"] = 0
    assert tr.scored_summary(canonical_manifest(zero), task)["accuracy"] == 0


async def test_native_summary_republish_preserves_history_rounds_and_integrity(monkeypatch):
    from unittest.mock import MagicMock

    from autoeval.evaluation import resume_finish
    from autoeval.reporting import follow_up_reports

    body, task = deep_swe()
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [task]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    archive = {
        "id": str(uuid.uuid4()),
        "object_key": "deep",
        "sha256": tr.checksum(body),
        "kind": "original",
    }

    def report_body(summary):
        section = {
            "dataset_key": task["dataset"],
            "summary": summary,
            "validity": summary["validity"],
            "context": tr.dataset_context(frozen, task),
            "archive": archive,
            "provenance": None,
        }
        aggregate = {
            "accuracy": None,
            "dataset_count": 1,
            "scoring_status": "partial",
            "dataset_results": [{"dataset_key": task["dataset"], "summary": summary}],
        }
        for key in (
            "expected_samples",
            "executed_attempts",
            "successful_samples",
            "failed_samples",
            "missing_samples",
        ):
            aggregate[key] = summary[key]
        return {
            "schema_version": "task-report.v2",
            "run_id": str(run.id),
            "snapshot_sha256": snap.sha256,
            "execution_origin": "real",
            "validity": "partial",
            "summary": aggregate,
            "datasets": [section],
            "historical_task_state": "failed",
        }

    run = SimpleNamespace(id=uuid.uuid4(), state="failed")
    old_body = report_body(
        tr.scored_summary(
            canonical_manifest(body),
            task,
            allow_partial_native=False,
            allow_failed_as_zero=False,
        )
    )
    source = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        execution_round=1,
        is_current=True,
        validity="partial",
        snapshot_sha256=snap.sha256,
        summary=old_body["summary"],
        object_key="legacy",
        execution_outcome=None,
        sha256=tr.checksum(old_body),
        execution_origin="real",
    )
    objects = {"legacy": old_body, "deep": body}
    reports = [source]
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        get_one=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, None]),
        scalars=AsyncMock(side_effect=[reports, reports]),
        add=reports.append,
        flush=AsyncMock(),
    )
    monkeypatch.setattr(tr, "read_manifest", lambda settings, row, **kwargs: objects[row.object_key])
    monkeypatch.setattr(
        tr,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    previous, report = await tr.republish_native_summary(
        session,
        None,
        run.id,
        expected_report_sha256=source.sha256,
        reason="Read the pinned AISBench native summary",
    )
    assert previous is source and not source.is_current and report.is_current
    assert report.version == 2 and report.execution_round == 1
    assert report.summary["accuracy"] == pytest.approx(69.91)
    assert report.summary["metric_scope"] == "selected_manifest"
    assert report.summary["dataset_results"][0]["summary"]["accuracy"] == pytest.approx(69.91)
    assert report.summary["failed_samples"] == 1 and run.state == "failed"
    assert len(body["cases"]) == body["case_count"] == 113
    assert next(case for case in body["cases"] if case["status"] == "failed")["score"] is None

    monkeypatch.setattr(
        "autoeval.reporting.report_integrity.read_manifest",
        lambda settings, row, **kwargs: objects[row.object_key],
    )
    stub_integrity_storage(monkeypatch)
    assert await report_evidence_status(None, source, run, snap) == "verified"
    assert await report_evidence_status(None, report, run, snap) == "verified"

    session.scalar = AsyncMock(side_effect=[snap, None])
    session.scalars = AsyncMock(return_value=reports)
    previous_again, again = await tr.republish_native_summary(
        session,
        None,
        run.id,
        expected_report_sha256=source.sha256,
        reason="Read the pinned AISBench native summary",
    )
    assert previous_again is source and again is report and len(reports) == 2

    # Run the ordinary case-retry finalizer against the republished first round.
    shard_id = uuid.uuid4()
    records = []

    def add_record(case, attempt, collection=None):
        key = f"case/{case['case_id']}/{attempt}"
        evidence = {
            "schema_version": "unified-case.v1",
            "dataset_key": task["dataset"],
            "sample_id": case["case_id"],
            "attempt_no": attempt,
            "raw": case,
        }
        objects[key] = evidence
        records.append(
            SimpleNamespace(
                id=uuid.uuid4(),
                dataset_key=task["dataset"],
                sample_id=case["case_id"],
                attempt_no=attempt,
                state="succeeded" if case["status"] == "success" else "failed",
                object_key=key,
                sha256=tr.checksum(evidence),
                tool_metadata={"execution_collection_key": collection, "native_attempt_no": 1},
            )
        )

    for case in body["cases"]:
        add_record(case, 1)
    failed = next(case for case in body["cases"] if case["status"] == "failed")
    add_record({**failed, "status": "success", "score": 1}, 2, f"round-shard:{shard_id}")
    child = SimpleNamespace(
        id=shard_id,
        state="succeeded",
        summary={"validity": "complete"},
        payload={"dataset": task["dataset"], "samples": [{"sample_id": failed["case_id"]}]},
    )
    retry = SimpleNamespace(
        id=uuid.uuid4(),
        number=2,
        operation="case_retry",
        state="running",
        selection={"source_state": "failed"},
    )
    snap.run_id = run.id
    original_job = SimpleNamespace(id=uuid.uuid4(), state="succeeded", payload=task, summary={})
    run.cancel_requested_at = None
    db = MagicMock()
    db.__aenter__.return_value = db
    db.get_one = AsyncMock(return_value=run)
    db.scalar = AsyncMock(side_effect=[retry, snap, report])
    db.scalars = AsyncMock(side_effect=[records, [original_job], [], reports])
    db.flush = AsyncMock()
    db.add.side_effect = reports.append
    monkeypatch.setattr(follow_up_reports, "read_manifest", tr.read_manifest)
    monkeypatch.setattr("autoeval.evaluation.outcome_backfill.read_manifest", tr.read_manifest)
    monkeypatch.setattr(follow_up_reports, "write_manifest", tr.write_manifest)
    monkeypatch.setattr(resume_finish, "advance_run", AsyncMock())
    await resume_finish.finish_round(lambda: db, None, run.id, retry.id, frozen, [child], False)
    later = reports[-1]
    assert retry.state == "completed"
    assert later.version == 3 and later.execution_round == 2
    assert later.is_current and not report.is_current
    index = objects[later.object_key]["datasets"][0]["case_index"]
    inherited = {entry["sample_id"]: entry["attempts"][0]["id"] for entry in index}
    assert inherited == {record.sample_id: str(record.id) for record in records}
    assert all(len(entry["attempts"]) == 1 for entry in index)
    assert await report_evidence_status(None, later, run, snap) == "verified"


@pytest.mark.parametrize("score", [0.0, 1.0])
def test_mmmu_overview_uses_verified_cases_when_native_accuracy_absent(score):
    from autoeval.evaluation.orchestration import gpqa_report_summary

    body, task = llm_partial("MMMU-Pro")
    body["cases"] = body["cases"][:1]
    body["cases"][0]["score"] = score
    body.update(case_count=1, total_score=score)
    task["samples"] = task["samples"][:1]
    native = body["summary"]["datasets"][0]
    native.update(raw_accuracy=None, case_count=1, total_count=1, failed_count=0)
    summary = {"validity": "complete", "expected_cases": 1}
    result = gpqa_report_summary(summary, body, task)
    assert result["accuracy"] == score * 100
    assert result["metric_conversion"] == "verified_case_accuracy"
    native["raw_accuracy"] = (1 - score) * 100
    assert gpqa_report_summary(summary, body, task)["accuracy"] is None
    native["raw_accuracy"] = None
    task["samples"].append({"sample_id": "missing"})
    assert gpqa_report_summary(summary, body, task)["accuracy"] is None


async def test_follow_up_mean_only_for_matching_native_collection(monkeypatch):
    from autoeval.reporting import follow_up_reports as follow
    from autoeval.reporting.unified_outputs import parse_output

    body, task = llm_partial()
    policy = {"n": 2, "selector_version": "native"}
    task["compilation"]["config"]["params"]["best_of_n"] = policy
    body["best_of_n"] = {
        **policy,
        "samples": {
            str(i): {"candidates": {"a": i == 0, "b": False}, "selected": "a"} for i in range(3)
        },
    }
    run_id = uuid.uuid4()
    sha = tr.checksum(body)
    objects = {f"unified-results/{run_id}/{sha}.json": body}
    frozen = {"inputs": {"tasks": [task]}}
    cases, _ = parse_output(canonical_manifest(body), {"GPQA": ["0", "1", "2"]}, "GPQA")
    selected = {}
    for case in cases:
        case = {"schema_version": "unified-case.v1", **case}
        key = case["sample_id"]
        objects[key] = case
        selected[("GPQA", key)] = [
            SimpleNamespace(
                id=uuid.uuid4(),
                object_key=key,
                sha256=tr.checksum(case),
                attempt_no=1,
                tool_metadata={"native_summary_sha256": sha},
            )
        ]
    stub_integrity_storage(monkeypatch)
    monkeypatch.setattr(follow, "read_manifest", lambda settings, row, **kw: objects[row.object_key])
    monkeypatch.setattr(
        follow,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )

    async def check():
        report = await follow.build_follow_up_report(None, run_id, frozen, selected, "completed")
        section = report["datasets"][0]
        assert section["summary"]["accuracy"] is None
        assert section["summary"]["validity"] == "partial"
        metrics = section["process_metrics"]["metrics"]
        assert metrics["best_of_n_accuracy"]["value"] == pytest.approx(100 / 3)
        combined = copy.deepcopy(objects[section["archive"]["object_key"]])

        def verify_choices():
            return report_integrity.verify_follow_up_cases(
                lambda ref: objects[ref.object_key], section, task, combined, deep=False
            )

        assert verify_choices()
        combined["best_of_n"]["samples"]["0"]["selected"] = "b"
        assert not verify_choices()
        return metrics["mean_score"]

    original = await check()
    assert original["value"] == 0.3333 and original["collection_sha256"] == sha
    selected[("GPQA", "0")][0].tool_metadata["native_summary_sha256"] = "b" * 64
    assert (await check())["value"] is None


def test_aggregate_weighted_accuracy_across_datasets():
    datasets = [
        {
            "dataset_key": "GPQA",
            "archive": {"kind": "follow_up"},
            "summary": {"accuracy": 90.0, "expected_samples": 100},
        },
        {
            "dataset_key": "MMMU-Pro",
            "archive": {"kind": "follow_up"},
            "summary": {"accuracy": 60.0, "expected_samples": 300},
        },
    ]
    assert tr.aggregate_accuracy(datasets) is None
    assert tr.aggregate_weighted_accuracy(datasets) == pytest.approx(67.5)
    assert tr.aggregate_weighted_accuracy([]) is None
    assert tr.aggregate_weighted_accuracy([{**datasets[0], "archive": None}]) is None
    assert (
        tr.aggregate_weighted_accuracy(
            [{**datasets[0], "summary": {"accuracy": None, "expected_samples": 100}}]
        )
        is None
    )
    assert (
        tr.aggregate_weighted_accuracy(
            [{**datasets[0], "summary": {"accuracy": 90.0, "expected_samples": 0}}]
        )
        is None
    )
    assert (
        tr.aggregate_weighted_accuracy(
            [{**datasets[0], "summary": {"accuracy": float("nan"), "expected_samples": 100}}]
        )
        is None
    )


async def test_large_multi_dataset_follow_up_weighted_total_cache_and_parallel_verification(
    monkeypatch,
):
    from autoeval.reporting import follow_up_reports

    specs = [
        ("job-gpqa-1", "GPQA", 1, 2, 6000, 5550),
        ("job-gpqa-2", "GPQA", 2, 2, 6000, 5360),
        ("job-mmmu", "MMMU-Pro", 1, 1, 6000, 4890),
        ("job-deepswe", "DeepSWE", 1, 1, 4390, 3570),
    ]
    tasks = []
    for task_id, dataset, repeat_index, repeat_count, count, correct in specs:
        task = {
            "task_id": task_id,
            "dataset": dataset,
            "samples": [{"sample_id": f"{dataset}-{index}"} for index in range(count)],
            "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
            "manifest_id": "m",
            "manifest_sha256": "a" * 64,
            "compilation_id": "c",
            "tool": {"revision": "pinned"},
            "subset_scope": "full",
            "concurrency": 12,
            "dataset_samples": count,
            "attempts": 1,
        }
        if repeat_count > 1:
            task.update(repeat_index=repeat_index, repeat_count=repeat_count)
        tasks.append((task, count, correct))

    run_id = uuid.uuid4()
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [task for task, _, _ in tasks]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    run = SimpleNamespace(id=run_id, state="completed")
    settings = SimpleNamespace(s3_endpoint="http://fixture-s3", s3_bucket="fixture-bucket")
    objects = {}
    case_evidence = {}
    for task, count, correct in tasks:
        section = tr.section_key(task)
        for index in range(count):
            sample_id = task["samples"][index]["sample_id"]
            evidence = {
                "schema_version": "unified-case.v1",
                "dataset_key": task["dataset"],
                "repeat_index": task.get("repeat_index", 1),
                "sample_id": sample_id,
                "attempt_no": 1,
                "raw": {
                    "case_id": sample_id,
                    "attempt": 1,
                    "status": "success",
                    "score": 1.0 if index < correct else 0.0,
                },
            }
            object_key = f"case/{task['task_id']}/{sample_id}.json"
            objects[object_key] = evidence
            case_evidence[(section, sample_id)] = [
                SimpleNamespace(
                    id=uuid.uuid4(),
                    object_key=object_key,
                    sha256=tr.checksum(evidence),
                    attempt_no=1,
                )
            ]

    lock = threading.Lock()
    state = {"reads": [], "active": 0, "max_active": 0, "delay": 0.0}

    def fake_read(settings, row, **kwargs):
        with lock:
            state["reads"].append(row.object_key)
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            if state["delay"] and row.object_key.startswith("case/"):
                time.sleep(state["delay"])
            value = objects[row.object_key]
            if getattr(row, "sha256", None) is not None and row.sha256 != tr.checksum(value):
                raise ValueError("Manifest integrity mismatch")
            return value
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(follow_up_reports, "read_manifest", fake_read)
    monkeypatch.setattr(
        follow_up_reports,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    monkeypatch.setattr(report_integrity, "read_manifest", fake_read)
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )

    state["delay"] = 0.0
    built = await follow_up_reports.build_follow_up_report(
        settings, run_id, frozen, case_evidence, "completed"
    )
    state["delay"] = 0.0
    assert sum(key.startswith("case/") for key in state["reads"]) == 22390
    body = {
        **built,
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snap.sha256,
        "execution_origin": "real",
        "round": 1,
    }
    assert [d["summary"]["expected_samples"] for d in body["datasets"]] == [6000, 6000, 6000, 4390]
    assert sum(d["summary"]["expected_samples"] for d in body["datasets"]) == 22390
    expected_weighted = (
        sum(d["summary"]["accuracy"] * d["summary"]["expected_samples"] for d in body["datasets"])
        / 22390
    )
    assert body["summary"]["accuracy"] == pytest.approx(expected_weighted)
    assert body["summary"]["metric_scope"] == "selected_manifest"

    objects["report"] = body
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256=tr.checksum(body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=body["summary"],
        validity=body["validity"],
        execution_round=1,
    )

    report_integrity._REPORT_BODY_CACHE.clear()
    state["reads"].clear()
    state["max_active"] = 0
    state["delay"] = 0.001
    started = time.perf_counter()
    assert (
        await report_evidence_status(settings, report, run, snap, verify_case_evidence=True)
        == "verified"
    )
    elapsed = time.perf_counter() - started
    state["delay"] = 0.0
    assert len(state["reads"]) == 1 + 4 + 22390
    assert sum(key.startswith("case/") for key in state["reads"]) == 22390
    assert state["max_active"] >= 2
    assert elapsed < 8.0

    state["reads"].clear()
    assert (
        await report_evidence_status(settings, report, run, snap, verify_case_evidence=False)
        == "verified"
    )
    shallow_reads = list(state["reads"])
    assert len(shallow_reads) == 5
    assert not any(key.startswith("case/") for key in shallow_reads)

    state["reads"].clear()
    assert (
        await report_evidence_status(settings, report, run, snap, verify_case_evidence=False)
        == "verified"
    )
    assert state["reads"] == []

    assert (
        await report_evidence_status(settings, report, run, snap, verify_case_evidence=True)
        == "verified"
    )
    assert state["reads"] == []

    state["reads"].clear()
    client = SimpleNamespace(close=lambda: None)
    assert report_integrity.verify_report_body_sync(
        settings, report, run, snap, client=client, verify_case_evidence=False
    ) == ("verified", body)
    assert len(state["reads"]) == 5

    legacy_body = copy.deepcopy(body)
    legacy_body["summary"].pop("metric_scope")
    legacy_body["summary"]["accuracy"] = None
    objects["legacy"] = legacy_body
    legacy_report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="legacy",
        sha256=tr.checksum(legacy_body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=legacy_body["summary"],
        validity=legacy_body["validity"],
        execution_round=1,
    )
    state["reads"].clear()
    assert (
        await report_evidence_status(settings, legacy_report, run, snap, verify_case_evidence=False)
        == "verified"
    )
    assert len(state["reads"]) == 5

    wrong_body = copy.deepcopy(body)
    wrong_body["summary"]["accuracy"] = 99.0
    objects["wrong"] = wrong_body
    wrong_report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="wrong",
        sha256=tr.checksum(wrong_body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=wrong_body["summary"],
        validity=wrong_body["validity"],
        execution_round=1,
    )
    assert (
        await report_evidence_status(settings, wrong_report, run, snap, verify_case_evidence=False)
        == "invalid"
    )

    tampered_body = copy.deepcopy(body)
    reference = tampered_body["datasets"][0]["case_index"][0]["attempts"][0]
    flipped = copy.deepcopy(objects[reference["object_key"]])
    flipped["raw"]["score"] = 1.0 - flipped["raw"]["score"]
    tampered_key = "case/tampered/flipped.json"
    objects[tampered_key] = flipped
    reference["object_key"] = tampered_key
    reference["sha256"] = tr.checksum(flipped)
    objects["tampered"] = tampered_body
    tampered_report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="tampered",
        sha256=tr.checksum(tampered_body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=tampered_body["summary"],
        validity=tampered_body["validity"],
        execution_round=1,
    )
    state["reads"].clear()
    assert (
        await report_evidence_status(
            settings, tampered_report, run, snap, verify_case_evidence=False
        )
        == "verified"
    )
    assert len(state["reads"]) == 5
    state["reads"].clear()
    assert (
        await report_evidence_status(
            settings, tampered_report, run, snap, verify_case_evidence=True
        )
        == "invalid"
    )
    assert len(state["reads"]) == 1 + 1 + 6000


async def test_single_dataset_metric_scope_follow_up_keeps_exact_accuracy(monkeypatch):
    from autoeval.reporting import follow_up_reports

    task = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": f"s{i}"} for i in range(7)],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 7,
        "attempts": 1,
    }
    run_id = uuid.uuid4()
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    run = SimpleNamespace(id=run_id, state="completed")
    settings = SimpleNamespace(s3_endpoint="http://fixture-s3", s3_bucket="fixture-bucket")
    objects = {}
    case_evidence = {}
    for index in range(7):
        sample_id = f"s{index}"
        evidence = {
            "schema_version": "unified-case.v1",
            "dataset_key": "GPQA",
            "repeat_index": 1,
            "sample_id": sample_id,
            "attempt_no": 1,
            "raw": {
                "case_id": sample_id,
                "attempt": 1,
                "status": "success",
                "score": 1.0 if index == 0 else 0.0,
            },
        }
        key = f"case/{sample_id}.json"
        objects[key] = evidence
        case_evidence[(tr.section_key(task), sample_id)] = [
            SimpleNamespace(
                id=uuid.uuid4(),
                object_key=key,
                sha256=tr.checksum(evidence),
                attempt_no=1,
            )
        ]

    def fake_read(settings, row, **kwargs):
        value = objects[row.object_key]
        if getattr(row, "sha256", None) is not None and row.sha256 != tr.checksum(value):
            raise ValueError("Manifest integrity mismatch")
        return value

    monkeypatch.setattr(follow_up_reports, "read_manifest", fake_read)
    monkeypatch.setattr(
        follow_up_reports,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(report_integrity, "read_manifest", fake_read)

    built = await follow_up_reports.build_follow_up_report(
        settings, run_id, frozen, case_evidence, "completed"
    )
    accuracy = built["datasets"][0]["summary"]["accuracy"]
    assert accuracy == sum([1.0] + [0.0] * 6) / 7 * 100
    assert built["summary"]["accuracy"] == accuracy
    assert built["summary"]["metric_scope"] == "selected_manifest"
    body = {
        **built,
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snap.sha256,
        "execution_origin": "real",
        "round": 1,
    }
    objects["report"] = body
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256=tr.checksum(body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=body["summary"],
        validity=body["validity"],
        execution_round=1,
    )
    assert await report_evidence_status(settings, report, run, snap, verify_case_evidence=True) == "verified"
    status, scored = await report_integrity.verified_report_body(
        settings, report, run, snap, include_scores=True
    )
    assert status == "verified"
    assert scored["datasets"][0]["_case_scores"] == {f"s{i}": float(i == 0) for i in range(7)}

    def no_repeat(*args, **kwargs):
        raise AssertionError("Page change repeated original evidence verification")

    monkeypatch.setattr(report_integrity, "read_manifest", no_repeat)
    assert await report_integrity.verified_report_body(
        settings, report, run, snap, include_scores=True
    ) == ("verified", scored)
    cached = report_integrity.cached_verified_report_body(settings, report, run, snap)
    assert "_case_scores" not in cached["datasets"][0]
    assert tr.checksum(body) == report.sha256


class _TrackingS3Client:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.closed = False
        self.closed_while_active = False
        self.reads = []

    def close(self):
        with self.lock:
            self.closed = True
            if self.active:
                self.closed_while_active = True


def _load_evidence_task(count=100):
    task = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": f"s{i}"} for i in range(count)],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": count,
        "attempts": 1,
    }
    case_evidence = {
        (tr.section_key(task), f"s{i}"): [
            SimpleNamespace(
                id=uuid.uuid4(),
                object_key=f"case/{i}",
                sha256="a" * 64,
                attempt_no=1,
            )
        ]
        for i in range(count)
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    return frozen, case_evidence


async def test_build_follow_up_stops_dispatch_and_waits_for_inflight_reads(monkeypatch):
    from autoeval.reporting import follow_up_reports

    client = _TrackingS3Client()
    second_started = threading.Event()
    release_failure = threading.Event()
    release_others = threading.Event()

    def fake_read(settings, record, *, client):
        with client.lock:
            if client.closed:
                raise AssertionError("read after client close")
            client.active += 1
            client.reads.append(record.object_key)
        try:
            if record.object_key == "case/0":
                second_started.wait(3)
                release_failure.wait(3)
                raise ValueError("first archive unreadable")
            second_started.set()
            release_others.wait(3)
            return {
                "dataset_key": "GPQA",
                "sample_id": record.object_key,
                "attempt_no": 1,
                "raw": {},
            }
        finally:
            with client.lock:
                client.active -= 1

    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage", lambda settings, **kwargs: client
    )
    monkeypatch.setattr(follow_up_reports, "read_manifest", fake_read)
    frozen, case_evidence = _load_evidence_task()
    build_task = asyncio.create_task(
        follow_up_reports.build_follow_up_report(
            None, uuid.uuid4(), frozen, case_evidence, "completed"
        )
    )
    assert await asyncio.to_thread(second_started.wait, 3)
    release_failure.set()
    await asyncio.sleep(0.05)
    release_others.set()
    with pytest.raises(ValueError, match="first archive unreadable"):
        await build_task
    assert client.closed and not client.closed_while_active
    assert client.active == 0
    assert len(client.reads) <= 32


async def test_build_follow_up_cancellation_waits_for_inflight_reads_before_close(monkeypatch):
    from autoeval.reporting import follow_up_reports

    client = _TrackingS3Client()
    started = threading.Event()
    release = threading.Event()

    def fake_read(settings, record, *, client):
        with client.lock:
            if client.closed:
                raise AssertionError("read after client close")
            client.active += 1
            client.reads.append(record.object_key)
        try:
            started.set()
            release.wait(3)
            return {
                "dataset_key": "GPQA",
                "sample_id": record.object_key,
                "attempt_no": 1,
                "raw": {},
            }
        finally:
            with client.lock:
                client.active -= 1

    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage", lambda settings, **kwargs: client
    )
    monkeypatch.setattr(follow_up_reports, "read_manifest", fake_read)
    frozen, case_evidence = _load_evidence_task(count=10)
    build_task = asyncio.create_task(
        follow_up_reports.build_follow_up_report(
            None, uuid.uuid4(), frozen, case_evidence, "completed"
        )
    )
    assert await asyncio.to_thread(started.wait, 3)
    build_task.cancel()
    await asyncio.sleep(0.05)
    assert not build_task.done()
    assert not client.closed
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await build_task
    assert client.closed and not client.closed_while_active
    assert client.active == 0


async def test_follow_up_report_uses_registry_tool_for_pier(monkeypatch):
    from autoeval.reporting import follow_up_reports

    task = {
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "samples": [{"sample_id": "d0"}, {"sample_id": "d1"}],
        "compilation": {"config": {"subcommand": "pier_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 2,
        "attempts": 1,
    }
    run_id = uuid.uuid4()
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    run = SimpleNamespace(id=run_id, state="completed")
    settings = SimpleNamespace(s3_endpoint="http://fixture-s3", s3_bucket="fixture-bucket")
    objects = {}
    case_evidence = {}
    for index in range(2):
        sample_id = f"d{index}"
        evidence = {
            "schema_version": "unified-case.v1",
            "dataset_key": "DeepSWE",
            "repeat_index": 1,
            "sample_id": sample_id,
            "attempt_no": 1,
            "raw": {
                "case_id": sample_id,
                "attempt": 1,
                "status": "success",
                "score": 1.0 if index == 0 else 0.0,
            },
        }
        key = f"case/{sample_id}.json"
        objects[key] = evidence
        case_evidence[(tr.section_key(task), sample_id)] = [
            SimpleNamespace(
                id=uuid.uuid4(),
                object_key=key,
                sha256=tr.checksum(evidence),
                attempt_no=1,
            )
        ]

    def fake_read(settings, row, **kwargs):
        return objects[row.object_key]

    monkeypatch.setattr(follow_up_reports, "read_manifest", fake_read)
    monkeypatch.setattr(
        follow_up_reports,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(report_integrity, "read_manifest", fake_read)

    built = await follow_up_reports.build_follow_up_report(
        settings, run_id, frozen, case_evidence, "completed"
    )
    archive = objects[built["datasets"][0]["archive"]["object_key"]]
    assert archive["tool"] == "pier"
    assert archive["subcommand"] == "pier_agent"
    assert built["summary"]["accuracy"] == 50
    body = {
        **built,
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snap.sha256,
        "execution_origin": "real",
        "round": 1,
    }
    objects["report"] = body
    report = SimpleNamespace(
        id=uuid.uuid4(),
        object_key="report",
        sha256=tr.checksum(body),
        snapshot_sha256=snap.sha256,
        execution_origin="real",
        summary=body["summary"],
        validity=body["validity"],
        execution_round=1,
    )
    assert await report_evidence_status(settings, report, run, snap, verify_case_evidence=True) == "verified"


async def test_follow_up_report_rejects_non_unified_subcommand(monkeypatch):
    from autoeval.reporting import follow_up_reports

    task = {
        "task_id": "perf",
        "dataset": "GPQA",
        "samples": [{"sample_id": "s0"}],
        "compilation": {"config": {"subcommand": "llm_perf", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 1,
        "attempts": 1,
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    record = SimpleNamespace(
        id=uuid.uuid4(), object_key="case/s0.json", sha256="a" * 64, attempt_no=1
    )
    evidence = {
        "dataset_key": "GPQA",
        "repeat_index": 1,
        "sample_id": "s0",
        "attempt_no": 1,
        "raw": {"case_id": "s0", "attempt": 1, "status": "success", "score": 1.0},
    }
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        follow_up_reports, "read_manifest", lambda settings, row, **kwargs: evidence
    )
    with pytest.raises(
        ValueError, match="Subcommand 'llm_perf' has no unified output contract tool"
    ):
        await follow_up_reports.build_follow_up_report(
            None,
            uuid.uuid4(),
            frozen,
            {(tr.section_key(task), "s0"): [record]},
            "completed",
        )


async def test_case_retry_marks_untouched_successful_samples_reusable(monkeypatch):
    from unittest.mock import MagicMock

    from autoeval.evaluation import resume_finish

    gpqa_task = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "repeat_index": 2,
        "repeat_count": 2,
        "samples": [{"sample_id": "q1"}, {"sample_id": "q2"}],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 2,
        "attempts": 1,
    }
    deep_task = {
        **gpqa_task,
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "samples": [{"sample_id": "d1"}],
        "dataset_samples": 1,
    }
    deep_task.pop("repeat_index")
    deep_task.pop("repeat_count")
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [gpqa_task, deep_task]},
    }
    run_id = uuid.uuid4()
    shard_id = uuid.uuid4()

    def record(dataset, repeat_index, sample_id, state="succeeded", collection=None):
        return SimpleNamespace(
            id=uuid.uuid4(),
            dataset_key=dataset,
            repeat_index=repeat_index,
            sample_id=sample_id,
            attempt_no=1,
            state=state,
            tool_metadata={"execution_collection_key": collection},
        )

    q1 = record("GPQA", 2, "q1")
    q2 = record("GPQA", 2, "q2")
    deep_old = record("DeepSWE", 1, "d1", state="failed")
    deep_new = record("DeepSWE", 1, "d1", collection=f"round-shard:{shard_id}")
    records = [q1, q2, deep_old, deep_new]
    previous_outcome = {
        "datasets": {
            "GPQA#2": {"blocked": ["q1", "q2"], "errors": {}, "diagnostic": "blocked"},
            "DeepSWE": {
                "blocked": ["d1"],
                "errors": {"d1": str(deep_old.id)},
                "diagnostic": "failed",
            },
        }
    }
    previous_body = {
        "datasets": [
            {
                "dataset_key": "GPQA",
                "repeat_index": 2,
                "repeat_count": 2,
                "case_index": [
                    {"sample_id": "q1", "attempts": [{"id": str(q1.id)}]},
                    {"sample_id": "q2", "attempts": [{"id": str(q2.id)}]},
                ],
            },
            {
                "dataset_key": "DeepSWE",
                "case_index": [{"sample_id": "d1", "attempts": [{"id": str(deep_old.id)}]}],
            },
        ]
    }
    previous = SimpleNamespace(
        id=uuid.uuid4(),
        execution_round=4,
        execution_outcome=previous_outcome,
        object_key="prev",
    )
    run = SimpleNamespace(id=run_id, state="running", cancel_requested_at=None)
    current = SimpleNamespace(
        id=uuid.uuid4(),
        number=5,
        state="running",
        operation="case_retry",
        selection={"samples": [], "source_state": "failed"},
    )
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    child = SimpleNamespace(
        id=shard_id, payload=deep_task, state="succeeded", summary={"validity": "complete"}
    )
    published = SimpleNamespace(id=uuid.uuid4())
    advance = AsyncMock()
    monkeypatch.setattr(resume_finish, "read_manifest", lambda settings, row: previous_body)
    monkeypatch.setattr(
        resume_finish,
        "build_follow_up_report",
        AsyncMock(return_value={"summary": {}, "datasets": [], "validity": "complete"}),
    )
    monkeypatch.setattr(
        resume_finish, "publish_follow_up_report", AsyncMock(return_value=published)
    )
    monkeypatch.setattr(resume_finish, "advance_run", advance)
    db = MagicMock()
    db.__aenter__.return_value = db
    db.get_one = AsyncMock(return_value=run)
    db.scalar = AsyncMock(side_effect=[current, snap, previous])
    db.scalars = AsyncMock(return_value=records)
    db.flush = AsyncMock()
    await resume_finish.finish_round(
        lambda: db, None, run_id, current.id, frozen, [child], False
    )
    outcome = published.execution_outcome
    assert outcome["task"]["state"] == "completed"
    assert outcome["datasets"]["GPQA#2"]["blocked"] == []
    assert outcome["datasets"]["GPQA#2"]["state"] == "succeeded"
    assert outcome["datasets"]["DeepSWE"]["blocked"] == []
    assert outcome["datasets"]["DeepSWE"]["state"] == "succeeded"
    assert advance.call_args.args[2] == "completed"


def _stub_follow_up_storage(monkeypatch, task, sample_attempts):
    from autoeval.reporting import follow_up_reports

    objects = {}
    case_evidence = {}
    for sample_id, attempts in sample_attempts.items():
        records = []
        for attempt_no, score in attempts:
            evidence = {
                "schema_version": "unified-case.v1",
                "dataset_key": task["dataset"],
                "repeat_index": task.get("repeat_index", 1),
                "sample_id": sample_id,
                "attempt_no": attempt_no,
                "raw": {
                    "case_id": sample_id,
                    "attempt": attempt_no,
                    "status": "success",
                    "score": score,
                },
            }
            key = f"case/{sample_id}/{attempt_no}.json"
            objects[key] = evidence
            records.append(
                SimpleNamespace(
                    id=uuid.uuid4(),
                    object_key=key,
                    sha256=tr.checksum(evidence),
                    attempt_no=attempt_no,
                )
            )
        case_evidence[(tr.section_key(task), sample_id)] = records
    monkeypatch.setattr(
        follow_up_reports, "read_manifest", lambda settings, row, **kwargs: objects[row.object_key]
    )
    monkeypatch.setattr(
        follow_up_reports,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    monkeypatch.setattr(
        "autoeval.catalog.datasets.storage",
        lambda settings, **kwargs: SimpleNamespace(close=lambda: None),
    )
    return objects, case_evidence


@pytest.mark.parametrize(
    ("dataset", "expected_subcommand"),
    [("DeepSWE", "harbor_agent"), ("GPQA", "llm_accuracy")],
)
async def test_follow_up_report_legacy_snapshot_resolves_effective_subcommand(
    monkeypatch, dataset, expected_subcommand
):
    from autoeval.reporting import follow_up_reports

    task = {
        "task_id": dataset,
        "dataset": dataset,
        "samples": [{"sample_id": "s0"}],
        "compilation": {"config": {"params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 1,
        "attempts": 1,
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    objects, case_evidence = _stub_follow_up_storage(monkeypatch, task, {"s0": [(1, 1.0)]})
    built = await follow_up_reports.build_follow_up_report(
        None, uuid.uuid4(), frozen, case_evidence, "completed"
    )
    archive = objects[built["datasets"][0]["archive"]["object_key"]]
    assert archive["tool"] == "ais_bench"
    assert archive["subcommand"] == expected_subcommand
    assert built["summary"]["accuracy"] == 100


async def test_follow_up_report_future_multi_trial_tool_aggregates_all_trials(monkeypatch):
    from autoeval.evaluation.tool_dispatch import TOOLS, ToolDispatch
    from autoeval.reporting import follow_up_reports

    monkeypatch.setitem(
        TOOLS,
        "future_agent",
        ToolDispatch(
            "future", "concurrency", uses_trials=True, unified_tool="future_contract"
        ),
    )
    task = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": "s0"}],
        "compilation": {"config": {"subcommand": "future_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 1,
        "attempts": 2,
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    objects, case_evidence = _stub_follow_up_storage(
        monkeypatch, task, {"s0": [(1, 0.0), (2, 1.0)]}
    )
    built = await follow_up_reports.build_follow_up_report(
        None, uuid.uuid4(), frozen, case_evidence, "completed"
    )
    archive = objects[built["datasets"][0]["archive"]["object_key"]]
    assert archive["tool"] == "future_contract"
    assert archive["subcommand"] == "future_agent"
    assert built["summary"]["accuracy"] == 50
    assert built["datasets"][0]["summary"]["validity"] == "complete"
    assert built["datasets"][0]["summary"]["metric_conversion"] == (
        "verified_harbor_trial_accuracy"
    )


@pytest.mark.parametrize("a_attempts", ["missing_attempt", "native_gap"])
async def test_case_retry_keeps_incomplete_attempt_group_blocked(monkeypatch, a_attempts):
    from unittest.mock import MagicMock

    from autoeval.evaluation import resume_finish

    task = {
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "samples": [{"sample_id": "a"}, {"sample_id": "b"}],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 2,
        "attempts": 2,
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    run_id = uuid.uuid4()
    shard_id = uuid.uuid4()

    def record(sample_id, attempt_no, native_attempt_no, collection=None):
        return SimpleNamespace(
            id=uuid.uuid4(),
            dataset_key="DeepSWE",
            repeat_index=1,
            sample_id=sample_id,
            attempt_no=attempt_no,
            state="succeeded",
            tool_metadata={
                "execution_collection_key": collection,
                "native_attempt_no": native_attempt_no,
            },
        )

    a_records = [record("a", 1, 1)]
    if a_attempts == "native_gap":
        a_records.append(record("a", 2, 3))
    b_old = [record("b", 1, 1), record("b", 2, 2)]
    b_new = [
        record("b", 3, 1, collection=f"round-shard:{shard_id}"),
        record("b", 4, 2, collection=f"round-shard:{shard_id}"),
    ]
    records = a_records + b_old + b_new
    previous_outcome = {
        "datasets": {
            "DeepSWE": {"blocked": ["a", "b"], "errors": {}, "diagnostic": "blocked"}
        }
    }
    previous_body = {
        "datasets": [
            {
                "dataset_key": "DeepSWE",
                "case_index": [
                    {
                        "sample_id": "a",
                        "attempts": [{"id": str(record.id)} for record in a_records],
                    },
                    {
                        "sample_id": "b",
                        "attempts": [{"id": str(record.id)} for record in b_old],
                    },
                ],
            }
        ]
    }
    previous = SimpleNamespace(
        id=uuid.uuid4(),
        execution_round=2,
        execution_outcome=previous_outcome,
        object_key="prev",
    )
    run = SimpleNamespace(id=run_id, state="running", cancel_requested_at=None)
    current = SimpleNamespace(
        id=uuid.uuid4(),
        number=3,
        state="running",
        operation="case_retry",
        selection={"samples": [], "source_state": "failed"},
    )
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    child = SimpleNamespace(
        id=shard_id,
        payload={**task, "samples": [{"sample_id": "b"}]},
        state="succeeded",
        summary={"validity": "complete"},
    )
    published = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(resume_finish, "read_manifest", lambda settings, row: previous_body)
    monkeypatch.setattr(
        resume_finish,
        "build_follow_up_report",
        AsyncMock(return_value={"summary": {}, "datasets": [], "validity": "complete"}),
    )
    monkeypatch.setattr(
        resume_finish, "publish_follow_up_report", AsyncMock(return_value=published)
    )
    monkeypatch.setattr(resume_finish, "advance_run", AsyncMock())
    db = MagicMock()
    db.__aenter__.return_value = db
    db.get_one = AsyncMock(return_value=run)
    db.scalar = AsyncMock(side_effect=[current, snap, previous])
    db.scalars = AsyncMock(return_value=records)
    db.flush = AsyncMock()
    await resume_finish.finish_round(
        lambda: db, None, run_id, current.id, frozen, [child], False
    )
    outcome = published.execution_outcome
    assert outcome["datasets"]["DeepSWE"]["blocked"] == ["a"]
    assert outcome["datasets"]["DeepSWE"]["state"] == "failed"
    assert outcome["task"]["state"] == "failed"


async def test_online_finish_and_backfill_agree_on_retry_reuse(monkeypatch):
    from unittest.mock import MagicMock

    from autoeval.evaluation import outcome_backfill, resume_finish
    from autoeval.evaluation.execution_outcomes import execution_projection

    task = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": "a"}, {"sample_id": "b"}],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 1,
        "dataset_samples": 2,
        "attempts": 1,
    }
    frozen = {"remote_model": "model", "execution_origin": "real", "inputs": {"tasks": [task]}}
    run_id = uuid.uuid4()
    shard_id = uuid.uuid4()
    future_shard_id = uuid.uuid4()

    def record(sample_id, attempt_no, collection=None):
        return SimpleNamespace(
            id=uuid.uuid4(),
            dataset_key="GPQA",
            repeat_index=1,
            sample_id=sample_id,
            attempt_no=attempt_no,
            state="succeeded",
            tool_metadata={
                "execution_collection_key": collection,
                "native_attempt_no": 1,
            },
        )

    a_original = record("a", 1)
    b_retry = record("b", 1, collection=f"round-shard:{shard_id}")
    a_future = record("a", 2, collection=f"round-shard:{future_shard_id}")
    records = [a_original, b_retry, a_future]
    original_job = SimpleNamespace(
        id=uuid.uuid4(), state="failed", payload=task, summary={"reason": "failed"}
    )
    retry_payload = {**task, "samples": [{"sample_id": "b"}]}
    shard = SimpleNamespace(
        id=shard_id,
        payload=retry_payload,
        state="succeeded",
        summary={"validity": "complete"},
    )
    previous_outcome = execution_projection([task], [original_job], records, round_number=1)
    snap = SimpleNamespace(
        canonical_body=frozen, sha256=tr.checksum(frozen), run_id=run_id
    )
    previous = SimpleNamespace(
        id=uuid.uuid4(),
        execution_round=1,
        execution_outcome=previous_outcome,
        object_key="prev",
    )
    run = SimpleNamespace(id=run_id, state="running", cancel_requested_at=None)
    current = SimpleNamespace(
        id=uuid.uuid4(),
        number=2,
        state="running",
        operation="case_retry",
        selection={"samples": [], "source_state": "failed"},
    )
    published = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        resume_finish,
        "build_follow_up_report",
        AsyncMock(return_value={"summary": {}, "datasets": [], "validity": "complete"}),
    )
    monkeypatch.setattr(
        resume_finish, "publish_follow_up_report", AsyncMock(return_value=published)
    )
    monkeypatch.setattr(resume_finish, "advance_run", AsyncMock())
    db = MagicMock()
    db.__aenter__.return_value = db
    db.get_one = AsyncMock(return_value=run)
    db.scalar = AsyncMock(side_effect=[current, snap, previous])
    db.scalars = AsyncMock(return_value=records)
    db.flush = AsyncMock()
    await resume_finish.finish_round(
        lambda: db, None, run_id, current.id, frozen, [shard], False
    )
    online = published.execution_outcome
    assert online["task"]["state"] == "completed"
    assert online["datasets"]["GPQA"]["blocked"] == []

    round_row = SimpleNamespace(
        id=uuid.uuid4(),
        number=2,
        operation="case_retry",
        selection={"source_state": "failed"},
        state="completed",
    )
    report = SimpleNamespace(
        snapshot_sha256=snap.sha256, execution_round=2, id=uuid.uuid4()
    )
    body = {
        "run_id": str(run_id),
        "snapshot_sha256": snap.sha256,
        "historical_task_state": "failed",
    }
    monkeypatch.setattr(outcome_backfill, "read_manifest", lambda settings, row: body)
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[original_job], [round_row], [shard]])
    )
    rebuilt = await outcome_backfill.rebuild_through(
        session, None, snap, report, records
    )
    assert rebuilt == online
