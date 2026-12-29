"""历史报告兼容与多子任务 badcase 对比回归。"""

import hashlib
import json
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from autoeval.reporting import badcase_export as export
from autoeval.reporting import badcases

STANDARD_IDENTITY = {
    "standard_config_sha256": "005d34d266799d13f9ab7e364bd4f9f0a43d50fba2d0a141fb4deeb9ba21bc27",
    "source_model": "DeepSeek-V4.1-Flash-1017",
    "benchmark": "DeepSWE",
}


def task(dataset, *, output=2048, temperature=0.0, manifest="b" * 64,
         repeat_index=None, repeat_count=None):
    value = {
        "task_id": dataset,
        "dataset": dataset,
        "manifest_sha256": manifest,
        "subset_scope": "lite",
        "concurrency": 1,
        "samples": [{"sample_id": "s1", "sha256": "a" * 64}],
        "tool": {"revision": "tool-rev"},
        "compilation": {
            "config": {
                "subcommand": "llm_accuracy",
                "params": {
                    "max_out_len": output,
                    "generation_kwargs": {"temperature": temperature, "top_p": 1.0},
                },
            }
        },
    }
    if repeat_index is not None:
        value["repeat_index"] = repeat_index
        value["repeat_count"] = repeat_count or 2
    return value


def context(dataset="GPQA", **kwargs):
    task_value = task(dataset, **kwargs)
    return {
        "schema_version": "planned-run.v1",
        "dataset_key": dataset,
        "remote_model": "deepseek-flash",
        "target_id": "target-1",
        "manifest_sha256": task_value["manifest_sha256"],
        "samples": task_value["samples"],
        "tool": task_value["tool"],
        "execution_origin": "real",
        "inputs": {"tasks": [task_value]},
    }


def report(report_id=None, *, status="pending", summary=None, validity="complete"):
    return NS(
        id=report_id or uuid.uuid4(),
        run_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
        execution_origin="real",
        validity=validity,
        review_status=status,
        summary=summary or {},
        is_current=True,
    )


def current_case(score=0.0):
    return {
        "score": score,
        "state": "succeeded",
        "attempt_no": 1,
        "error_code": None,
        "has_evidence": True,
        "evidence_status": "available",
        "score_status": "scored",
        "missing": False,
        "trace_status": "supported",
        "input_tokens": 1,
        "output_tokens": 2,
        "duration_sec": 1.0,
        "tool_started_at": None,
        "tool_finished_at": None,
        "status": "success",
    }


def test_legacy_multi_subtask_report_splits_sections_and_configs():
    gpqa, mmmu = task("GPQA"), task("MMMU-Pro", temperature=1.0)
    frozen = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "target-1",
        "inputs": {"tasks": [gpqa, mmmu]},
    }
    legacy_report = report(
        summary={
            "dataset_results": [
                {"dataset_key": "GPQA", "summary": {"accuracy": 100.0, "validity": "complete"}},
                {"dataset_key": "MMMU-Pro", "summary": {"accuracy": 50.0, "validity": "partial"}},
            ]
        }
    )
    snapshot = NS(canonical_body=frozen)
    sections = badcases.report_sections(
        legacy_report, snapshot, {"schema_version": "planned-report.v1"}
    )
    assert [section["dataset_key"] for section in sections] == ["GPQA-Diamond", "MMMU-Pro"]
    assert sections[0]["summary"]["accuracy"] == 100.0
    assert sections[1]["summary"]["accuracy"] == 50.0
    assert sections[0]["context"]["inputs"]["tasks"][0]["dataset"] == "GPQA"
    assert sections[1]["context"]["inputs"]["tasks"][0]["dataset"] == "MMMU-Pro"
    assert badcases.section_samples(sections[0]["context"]) == ["s1"]
    assert badcases.config_view(sections[1]["context"])["temperature"] == 1.0


def test_legacy_multi_subtask_repeat_index_without_repeat_count_matches_summary():
    first, second = task("GPQA", repeat_index=1), task("GPQA", repeat_index=2)
    first.pop("repeat_count", None)
    second.pop("repeat_count", None)
    frozen = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "target-1",
        "inputs": {"tasks": [first, second]},
    }
    legacy_report = report(
        summary={
            "dataset_results": [
                {
                    "dataset_key": "GPQA",
                    "repeat_index": 1,
                    "summary": {"accuracy": 100.0, "validity": "complete"},
                },
                {
                    "dataset_key": "GPQA",
                    "repeat_index": 2,
                    "summary": {"accuracy": 0.0, "validity": "partial"},
                },
            ]
        }
    )
    sections = badcases.report_sections(
        legacy_report, NS(canonical_body=frozen), {"schema_version": "planned-report.v1"}
    )
    assert [
        (
            section["dataset_key"],
            (badcases.section_task(section["context"]) or {}).get("repeat_index"),
            section["summary"]["accuracy"],
        )
        for section in sections
    ] == [("GPQA-Diamond", 1, 100.0), ("GPQA-Diamond", 2, 0.0)]
    assert [section["validity"] for section in sections] == ["complete", "partial"]


def test_legacy_task_context_only_copies_task_and_reuses_dataset_key(monkeypatch):
    first, second = task("GPQA"), task("MMMU-Pro")
    frozen = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "target-1",
        "inputs": {"tasks": [first, second]},
        "shared": {"marker": ["x"]},
    }
    first_context = badcases.legacy_task_context(frozen, first)
    assert first_context["shared"] is frozen["shared"]
    assert first_context["inputs"] is not frozen["inputs"]
    assert first_context["inputs"]["tasks"][0] is not first
    assert len(frozen["inputs"]["tasks"]) == 2

    legacy_report = report(
        summary={
            "dataset_results": [
                {"dataset_key": "GPQA", "summary": {"accuracy": 100.0, "validity": "complete"}},
            ]
        }
    )

    def fail_projection(*args, **kwargs):
        raise AssertionError("已传入 dataset_key 时不应再次投影整份快照")

    monkeypatch.setattr(badcases, "legacy_task_context", fail_projection)
    summary = badcases.legacy_task_summary(
        legacy_report, frozen, first, "GPQA-Diamond"
    )
    assert summary["accuracy"] == 100.0


def test_legacy_single_subtask_without_dataset_key_identifies_dataset():
    mmmu = task("MMMU-Pro")
    frozen = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "target-1",
        "inputs": {"tasks": [mmmu]},
    }
    legacy_report = report(summary={"accuracy": 80.0, "validity": "complete"})
    sections = badcases.report_sections(
        legacy_report, NS(canonical_body=frozen), {"schema_version": "planned-report.v1"}
    )
    assert len(sections) == 1
    assert sections[0]["dataset_key"] == "MMMU-Pro"
    assert sections[0]["summary"]["accuracy"] == 80.0
    assert badcases.section_samples(sections[0]["context"]) == ["s1"]


def test_legacy_snapshot_config_matches_current_task_context():
    legacy = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "another-target",
        "manifest_sha256": "b" * 64,
        "tool": {"revision": "tool-rev"},
        "parameters": {
            "output": 2048,
            "concurrency": 4,
            "temperature": 0.0,
            "top_p": 1.0,
            "scope": "lite",
        },
    }
    assert badcases.same_config(
        badcases.config_view(legacy), badcases.config_view(context("GPQA"))
    )
    legacy["parameters"]["temperature"] = 1.0
    assert not badcases.same_config(
        badcases.config_view(legacy), badcases.config_view(context("GPQA"))
    )


@pytest.mark.asyncio
async def test_approved_legacy_history_uses_standard_identity_and_db_records(monkeypatch):
    current = report(summary={"accuracy": 0.0, "validity": "complete"})
    old = report(status="approved", summary={"accuracy": 100.0, "validity": "complete"})
    current_context = context("GPQA")
    current_body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {
                "dataset_key": "GPQA",
                "summary": {"accuracy": 0.0, "validity": "complete"},
                "validity": "complete",
                "context": current_context,
                "archive": {"index": 1},
            }
        ],
    }
    legacy_context = {
        "schema_version": "planned-run.v1",
        "remote_model": "deepseek-flash",
        "target_id": "another-target",
        "manifest_sha256": "b" * 64,
        "tool": {"revision": "tool-rev"},
        "parameters": {
            "output": 2048,
            "concurrency": 4,
            "temperature": 0.0,
            "top_p": 1.0,
            "scope": "lite",
        },
    }
    old_snapshot = NS(canonical_body=legacy_context, sha256="legacy-snapshot")
    snapshot = NS(canonical_body={"remote_model": "deepseek-flash"})
    run = NS(id=current.run_id)
    session = AsyncMock()
    session.get.return_value = run
    session.scalar.return_value = snapshot
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(old, NS(id=old.run_id), old_snapshot)]

    async def verified(settings, selected, selected_run, selected_snapshot, **kwargs):
        if selected is current:
            return "verified", current_body
        assert selected is old
        return "verified", {"schema_version": "planned-report.v1", "summary": old.summary}

    async def available_cases(session_arg, settings, run_id, ctx, archive, dataset_key):
        assert dataset_key == "GPQA-Diamond"
        return {"s1": current_case(score=0.0)}, True

    async def history_cases(session_arg, run_id, ctx, dataset_key, repeat):
        assert run_id == old.run_id
        assert dataset_key == "GPQA-Diamond"
        return {"s1": current_case(score=1.0)}

    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(badcases, "selected_report", AsyncMock(return_value=current))
    monkeypatch.setattr(badcases, "verified_report_body", verified)
    monkeypatch.setattr(badcases, "dataset_cases", available_cases)
    monkeypatch.setattr(badcases, "_history_record_cases", history_cases)
    data = await badcases.comparison(session, None, current.run_id, current.id)
    query = str(session.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    params = session.execute.call_args.args[0].compile(dialect=postgresql.dialect()).params
    assert "evaluation_report.is_current IS true" in query
    where_clause = query.split("WHERE", 1)[-1]
    assert "evaluation_report.review_status" not in where_clause
    assert any(
        "local-operator:orchestration" in str(value) for value in params.values()
    )
    dataset = data["datasets"][0]
    assert dataset["report_summary"]["accuracy"] == 0.0
    assert dataset["history"] == {
        "approved_reports": 1,
        "approved_report_ids": [str(old.id)],
        "pending_reports": 0,
        "pending_report_ids": [],
        "total_reports": 1,
        "report_ids": [str(old.id)],
    }
    history = dataset["cases"][0]["history"]
    assert history["n"] == 1 and history["mean"] == 1.0
    assert history["scores"][0]["review_status"] == "approved"
    assert dataset["history_coverage"] == 1.0
    assert data["history_policy"]["review_statuses"] == ["approved"]
    assert data["history_policy"]["excluded_review_statuses"] == ["pending", "revoked"]


@pytest.mark.asyncio
async def test_pending_history_is_excluded_without_reading_scores(monkeypatch):
    old = report(status="pending")
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": [task("GPQA")]},
        },
        sha256="pending-snapshot",
    )
    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    fallback = AsyncMock()
    monkeypatch.setattr(badcases, "_fallback_cases", fallback)
    result = await badcases.comparable_history(
        AsyncMock(),
        None,
        [(old, NS(id=old.run_id), old_snapshot)],
        "GPQA-Diamond",
        STANDARD_IDENTITY,
    )
    assert result["total_reports"] == 0
    assert result["scores"] == {}
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_subtask_comparison_keeps_repeat_metadata_and_summaries(monkeypatch):
    current = report()
    snapshot = NS(canonical_body={"remote_model": "deepseek-flash"})
    gpqa = context("GPQA")
    mmmu = context("MMMU-Pro", repeat_index=2, repeat_count=2)
    body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {
                "dataset_key": "GPQA",
                "summary": {"accuracy": 100.0, "validity": "complete"},
                "validity": "complete",
                "context": gpqa,
                "archive": {"index": 1},
            },
            {
                "dataset_key": "MMMU-Pro",
                "summary": {"accuracy": 50.0, "validity": "partial"},
                "validity": "partial",
                "repeat_index": 2,
                "repeat_count": 2,
                "context": mmmu,
                "archive": {"index": 2},
            },
        ],
    }
    session = AsyncMock()
    session.get.return_value = NS(id=current.run_id)
    session.scalar.return_value = snapshot
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = []

    async def dataset_cases(session_arg, settings, run_id, ctx, archive, dataset_key):
        return {"s1": current_case(score=0.5)}, True

    monkeypatch.setattr(badcases, "selected_report", AsyncMock(return_value=current))
    monkeypatch.setattr(badcases, "verified_report_body", AsyncMock(return_value=("verified", body)))
    monkeypatch.setattr(badcases, "dataset_cases", dataset_cases)
    data = await badcases.comparison(session, None, current.run_id, current.id)
    assert [(d["dataset_key"], d.get("repeat_index"), d.get("repeat_count")) for d in data["datasets"]] == [
        ("GPQA-Diamond", None, None),
        ("MMMU-Pro", 2, 2),
    ]
    assert [d["report_summary"]["accuracy"] for d in data["datasets"]] == [100.0, 50.0]
    assert all(d["history"]["total_reports"] == 0 for d in data["datasets"])


@pytest.mark.asyncio
async def test_report_case_falls_back_to_case_records_for_legacy_report(monkeypatch):
    current = report()
    legacy_context = context("GPQA")
    legacy_context.pop("dataset_key")
    legacy_context.pop("samples")
    legacy_context.pop("tool")
    snapshot = NS(canonical_body=legacy_context)
    session = AsyncMock()
    session.get.return_value = NS(id=current.run_id)
    session.scalar.return_value = snapshot
    monkeypatch.setattr(badcases, "selected_report", AsyncMock(return_value=current))
    monkeypatch.setattr(
        badcases,
        "verified_report_body",
        AsyncMock(return_value=("verified", {"schema_version": "planned-report.v1"})),
    )
    monkeypatch.setattr(badcases, "_section_cases_async", AsyncMock(return_value=({}, False)))
    monkeypatch.setattr(
        badcases,
        "_fallback_cases",
        AsyncMock(return_value=({"s1": current_case(score=1.0)}, False)),
    )
    case = await badcases.report_case(
        session,
        None,
        current.run_id,
        "GPQA-Diamond",
        "s1",
        repeat_index=1,
        report_id=current.id,
    )
    assert case is not None and case["score"] == 1.0


@pytest.mark.asyncio
async def test_history_reads_subtask_review_status_over_report_level(monkeypatch):
    old = report(status="pending")
    old.subtask_reviews = {
        "GPQA-Diamond::1": {
            "review_status": "approved",
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 1,
        },
        "MMMU-Pro::1": {
            "review_status": "revoked",
            "dataset_key": "MMMU-Pro",
            "repeat_index": 1,
        },
    }
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": [task("GPQA"), task("MMMU-Pro")]},
        },
        sha256="subtask-snapshot",
    )

    async def history_cases(session_arg, run_id, ctx, dataset_key, repeat):
        return {"s1": current_case(score=1.0)}

    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("missing", None))
    )
    monkeypatch.setattr(badcases, "_history_record_cases", history_cases)
    rows = [(old, NS(id=old.run_id), old_snapshot)]
    gpqa = await badcases.comparable_history(
        AsyncMock(), None, rows, "GPQA-Diamond", STANDARD_IDENTITY
    )
    assert gpqa["total_reports"] == 1
    assert gpqa["approved_reports"] == 1
    assert gpqa["scores"]["s1"][0]["review_status"] == "approved"
    mmmu = await badcases.comparable_history(
        AsyncMock(), None, rows, "MMMU-Pro", STANDARD_IDENTITY
    )
    assert mmmu["total_reports"] == 0
    assert mmmu["scores"] == {}


@pytest.mark.asyncio
async def test_history_counts_approved_repeats_as_separate_measurements(monkeypatch):
    old = report(status="approved")
    snapshot_tasks = [
        task("GPQA", repeat_index=1, repeat_count=2),
        task("GPQA", repeat_index=2, repeat_count=2),
    ]
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": snapshot_tasks},
        },
        sha256="repeat-snapshot",
    )
    old_body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {
                "dataset_key": "GPQA-Diamond",
                "repeat_index": index,
                "repeat_count": 2,
                "context": context("GPQA", repeat_index=index, repeat_count=2),
                "archive": {"index": index},
            }
            for index in (1, 2)
        ],
    }

    async def archive_cases(settings, ctx, archive):
        repeat = (badcases.section_task(ctx) or {}).get("repeat_index", 1)
        return {"s1": {"score": float(repeat - 1), "attempt_no": repeat}}, True

    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("verified", old_body))
    )
    monkeypatch.setattr(badcases, "_section_cases_async", archive_cases)
    monkeypatch.setattr(
        badcases,
        "_history_record_cases",
        AsyncMock(side_effect=AssertionError("有归档时不应回退首轮记录")),
    )
    rows = [(old, NS(id=old.run_id), old_snapshot)]
    result = await badcases.comparable_history(
        AsyncMock(), None, rows, "GPQA-Diamond", STANDARD_IDENTITY
    )
    assert result["total_reports"] == 1
    assert result["approved_reports"] == 1
    assert [entry["repeat_index"] for entry in result["scores"]["s1"]] == [1, 2]
    assert [entry["score"] for entry in result["scores"]["s1"]] == [0.0, 1.0]
    mismatch = await badcases.comparable_history(
        AsyncMock(),
        None,
        rows,
        "GPQA-Diamond",
        {**STANDARD_IDENTITY, "standard_config_sha256": "another-standard-config"},
    )
    assert mismatch["total_reports"] == 0
    assert mismatch["scores"] == {}

    old.subtask_reviews = {
        "GPQA-Diamond::1": {
            "review_status": "revoked",
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 1,
        },
        "GPQA-Diamond::2": {
            "review_status": "pending",
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 2,
        },
    }
    excluded = await badcases.comparable_history(
        AsyncMock(), None, rows, "GPQA-Diamond", STANDARD_IDENTITY
    )
    assert excluded["total_reports"] == 0
    assert excluded["scores"] == {}


@pytest.mark.asyncio
async def test_approved_history_prefers_archive_score_and_attempt(monkeypatch):
    old = report(status="approved")
    old_snapshot = NS(
        canonical_body={
            "remote_model": "serving-green",
            "inputs": {"tasks": [task("GPQA", repeat_index=2)]},
        },
        sha256="retry-snapshot",
    )
    old_body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {
                "dataset_key": "GPQA-Diamond",
                "context": context("GPQA", repeat_index=2),
                "archive": {"kind": "follow_up", "sha256": "archive-sha"},
                "case_index": [{"sample_id": "s1", "attempts": []}],
            }
        ],
    }

    async def archive_cases(settings, ctx, archive):
        return {"s1": {"score": 1.0, "attempt_no": 2}}, True

    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("verified", old_body))
    )
    monkeypatch.setattr(badcases, "_section_cases_async", archive_cases)
    monkeypatch.setattr(
        badcases,
        "_history_record_cases",
        AsyncMock(side_effect=AssertionError("归档可用时不应读取首轮记录")),
    )
    result = await badcases.comparable_history(
        AsyncMock(),
        None,
        [(old, NS(id=old.run_id), old_snapshot)],
        "GPQA-Diamond",
        STANDARD_IDENTITY,
    )
    entry = result["scores"]["s1"][0]
    assert entry["score"] == 1.0
    assert entry["attempt_no"] == 2
    assert entry["repeat_index"] == 2
    assert entry["remote_model"] == "serving-green"


@pytest.mark.asyncio
async def test_approved_history_falls_back_when_archive_unavailable(monkeypatch):
    old = report(status="approved")
    old_snapshot = NS(
        canonical_body={
            "remote_model": "serving-green",
            "inputs": {"tasks": [task("GPQA")]},
        },
        sha256="missing-archive-snapshot",
    )
    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("missing", None))
    )
    monkeypatch.setattr(
        badcases,
        "_history_record_cases",
        AsyncMock(return_value={"s1": current_case(score=0.0)}),
    )
    result = await badcases.comparable_history(
        AsyncMock(),
        None,
        [(old, NS(id=old.run_id), old_snapshot)],
        "GPQA-Diamond",
        STANDARD_IDENTITY,
    )
    assert result["total_reports"] == 1
    assert result["scores"]["s1"][0]["score"] == 0.0


@pytest.mark.asyncio
async def test_old_snapshot_repeat_without_repeat_count_keeps_repeat_index(monkeypatch):
    old = report(status="approved")
    old_task = task("GPQA", repeat_index=2)
    old_task.pop("repeat_count", None)
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": [old_task]},
        },
        sha256="repeat-no-count-snapshot",
    )
    old.subtask_reviews = {
        "GPQA-Diamond::1": {
            "review_status": "revoked",
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 1,
        },
        "GPQA-Diamond::2": {
            "review_status": "approved",
            "dataset_key": "GPQA-Diamond",
            "repeat_index": 2,
        },
    }
    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("missing", None))
    )
    monkeypatch.setattr(
        badcases,
        "_history_record_cases",
        AsyncMock(return_value={"s1": current_case(score=1.0)}),
    )
    result = await badcases.comparable_history(
        AsyncMock(),
        None,
        [(old, NS(id=old.run_id), old_snapshot)],
        "GPQA-Diamond",
        STANDARD_IDENTITY,
    )
    assert result["total_reports"] == 1
    entry = result["scores"]["s1"][0]
    assert entry["repeat_index"] == 2
    assert "repeat_count" not in entry


@pytest.mark.asyncio
async def test_standard_identity_reads_standard_config_and_caches():
    input_id = str(uuid.uuid4())
    row = NS(
        source_model="DeepSeek-V4.1-Flash-1017",
        benchmark="DeepSWE",
        payload={"files": {"standard_config.json": {"sha256": "std-sha"}}},
    )
    session = AsyncMock()
    session.get = AsyncMock(return_value=row)
    ctx = context("DeepSWE")
    ctx["inputs"]["tasks"][0]["compilation"]["input_id"] = input_id
    badcases._STANDARD_IDENTITY_CACHE.clear()
    try:
        first = await badcases._standard_identity(session, ctx)
        second = await badcases._standard_identity(session, ctx)
        assert first == {
            "standard_config_sha256": "std-sha",
            "source_model": "DeepSeek-V4.1-Flash-1017",
            "benchmark": "DeepSWE",
        }
        assert second == first
        assert session.get.await_count == 1
    finally:
        badcases._STANDARD_IDENTITY_CACHE.clear()


@pytest.mark.asyncio
async def test_standard_identity_raw_only_standard_config_hashes_content():
    first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
    first_raw = '{"subcommand":"llm_accuracy","params":{"temperature":0.0}}'
    second_raw = '{"subcommand":"llm_accuracy","params":{"temperature":1.0}}'
    rows = {
        first_id: NS(
            source_model="DeepSeek-V4.1-Flash-1017",
            benchmark="AutomationBench",
            payload={"files": {"standard_config.json": {"path": "m/AutomationBench/standard_config.json", "raw": first_raw}}},
        ),
        second_id: NS(
            source_model="DeepSeek-V4.1-Flash-1017",
            benchmark="AutomationBench",
            payload={"files": {"standard_config.json": {"path": "m/AutomationBench/standard_config.json", "raw": second_raw}}},
        ),
    }
    session = AsyncMock()
    session.get = AsyncMock(side_effect=lambda model, uid: rows.get(str(uid)))
    first_ctx = context("AutomationBench")
    second_ctx = context("AutomationBench")
    first_ctx["inputs"]["tasks"][0]["compilation"]["input_id"] = first_id
    second_ctx["inputs"]["tasks"][0]["compilation"]["input_id"] = second_id
    badcases._STANDARD_IDENTITY_CACHE.clear()
    try:
        first = await badcases._standard_identity(session, first_ctx)
        second = await badcases._standard_identity(session, second_ctx)
        assert first["standard_config_sha256"] == hashlib.sha256(first_raw.encode()).hexdigest()
        assert second["standard_config_sha256"] == hashlib.sha256(second_raw.encode()).hexdigest()
        assert first != second
        badcases._STANDARD_IDENTITY_CACHE.clear()
        missing = await badcases._standard_identity(
            AsyncMock(get=AsyncMock(return_value=NS(
                source_model="m", benchmark="b",
                payload={"files": {"standard_config.json": {"path": "m/b/standard_config.json"}}},
            ))),
            first_ctx,
        )
        assert missing is None
    finally:
        badcases._STANDARD_IDENTITY_CACHE.clear()


@pytest.mark.asyncio
async def test_history_entries_prefilters_dataset_review_and_batches_identities():
    first_id, second_id, third_id = (str(uuid.uuid4()) for _ in range(3))
    first, second, third = (
        task("GPQA", repeat_index=1, repeat_count=2),
        task("GPQA", repeat_index=2, repeat_count=2),
        task("MMMU-Pro"),
    )
    first["compilation"]["input_id"] = first_id
    second["compilation"]["input_id"] = second_id
    third["compilation"]["input_id"] = third_id
    old = report(status="pending")
    old.subtask_reviews = {
        "GPQA-Diamond::1": {"review_status": "approved", "dataset_key": "GPQA-Diamond", "repeat_index": 1},
        "GPQA-Diamond::2": {"review_status": "pending", "dataset_key": "GPQA-Diamond", "repeat_index": 2},
        "MMMU-Pro::1": {"review_status": "approved", "dataset_key": "MMMU-Pro", "repeat_index": 1},
    }
    snapshot = NS(
        canonical_body={"inputs": {"tasks": [first, second, third]}},
        sha256="prefilter-snapshot",
    )
    row = NS(
        id=uuid.UUID(first_id),
        source_model="m",
        benchmark="b",
        payload={"files": {"standard_config.json": {"sha256": "sha"}}},
    )
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=NS(all=lambda: [row]))
    session.get = AsyncMock()
    badcases._STANDARD_IDENTITY_CACHE.clear()
    badcases._HISTORY_SECTIONS_CACHE.clear()
    try:
        entries = await badcases._history_entries(
            session,
            None,
            [(old, NS(id=old.run_id), snapshot)],
            datasets={"GPQA-Diamond"},
        )
        assert len(entries) == 1
        assert [section["dataset_key"] for section in entries[0][3]] == ["GPQA-Diamond"]
        assert [section["context"]["inputs"]["tasks"][0]["repeat_index"] for section in entries[0][3]] == [1]
        assert session.scalars.await_count == 1
        query = session.scalars.await_args.args[0]
        params = query.compile().params
        assert len(params) == 1
        bind_value = next(iter(params.values()))
        assert str(bind_value[0]) == first_id
        assert session.get.await_count == 0
    finally:
        badcases._STANDARD_IDENTITY_CACHE.clear()
        badcases._HISTORY_SECTIONS_CACHE.clear()


@pytest.mark.asyncio
async def test_section_cases_cache_reuses_archive_reads(monkeypatch):
    calls = []

    def fake_section_cases(context, archive, settings):
        calls.append(archive)
        return {"s1": {"score": 1.0, "attempt_no": 1}}, True

    monkeypatch.setattr(badcases, "section_cases", fake_section_cases)
    badcases._SECTION_CASES_CACHE.clear()
    try:
        archive = {"sha256": "cache-sha", "object_key": "cache-key"}
        first = await badcases._section_cases_async(None, context("GPQA"), archive)
        second = await badcases._section_cases_async(None, context("GPQA"), archive)
        assert first == second == ({"s1": {"score": 1.0, "attempt_no": 1}}, True)
        assert len(calls) == 1
    finally:
        badcases._SECTION_CASES_CACHE.clear()


@pytest.mark.asyncio
async def test_history_section_cache_reuses_snapshot_projection(monkeypatch):
    old = report(status="approved")
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": [task("GPQA")]},
        },
        sha256="history-cache-snapshot",
    )
    calls = []
    original = badcases._history_sections_from_snapshot

    def counting(snapshot):
        calls.append(snapshot)
        return original(snapshot)

    monkeypatch.setattr(badcases, "_history_sections_from_snapshot", counting)
    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    badcases._HISTORY_SECTIONS_CACHE.clear()
    try:
        rows = [(old, NS(id=old.run_id), old_snapshot)]
        first = await badcases._history_entries(AsyncMock(), None, rows)
        second = await badcases._history_entries(AsyncMock(), None, rows)
        assert len(first) == len(second) == 1
        assert len(calls) == 1
    finally:
        badcases._HISTORY_SECTIONS_CACHE.clear()


@pytest.mark.asyncio
async def test_section_cases_cache_strips_raw_and_skips_oversized(monkeypatch):
    def fake_section_cases(context, archive, settings):
        return {
            "s1": {
                "score": 1.0,
                "attempt_no": 1,
                "raw": {"prediction": "x" * 4096},
            }
        }, True

    monkeypatch.setattr(badcases, "section_cases", fake_section_cases)
    badcases._SECTION_CASES_CACHE.clear()
    badcases._SECTION_CASES_CACHE_SIZES.clear()
    try:
        archive = {"sha256": "light-sha", "object_key": "light-key"}
        cases, _ = await badcases._section_cases_async(None, context("GPQA"), archive)
        assert "raw" not in cases["s1"]
        assert badcases._SECTION_CASES_CACHE
        assert all(
            "raw" not in value
            for row in badcases._SECTION_CASES_CACHE.values()
            for value in row.values()
        )
        monkeypatch.setattr(badcases, "_SECTION_CASES_MAX_ENTRY_BYTES", 1)
        oversized = {"sha256": "oversize-sha", "object_key": "oversize-key"}
        await badcases._section_cases_async(None, context("GPQA"), oversized)
        assert ("oversize-sha", "oversize-key", "GPQA") not in badcases._SECTION_CASES_CACHE
    finally:
        badcases._SECTION_CASES_CACHE.clear()
        badcases._SECTION_CASES_CACHE_SIZES.clear()


@pytest.mark.asyncio
async def test_report_case_reads_full_raw_payload(monkeypatch):
    current = report()
    section_context = context("GPQA")
    body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {
                "dataset_key": "GPQA",
                "context": section_context,
                "archive": {"object_key": "archive-key", "sha256": "archive-sha"},
            }
        ],
    }
    session = AsyncMock()
    session.get.return_value = NS(id=current.run_id)
    session.scalar.return_value = NS(canonical_body=section_context)

    def full_cases(ctx, archive, settings):
        return {"s1": {"score": 1.0, "attempt_no": 1, "raw": {"prediction": "hello"}}}, True

    monkeypatch.setattr(badcases, "selected_report", AsyncMock(return_value=current))
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("verified", body))
    )
    monkeypatch.setattr(badcases, "section_cases", full_cases)
    badcases._SECTION_CASES_CACHE.clear()
    try:
        case = await badcases.report_case(
            session,
            None,
            current.run_id,
            "GPQA-Diamond",
            "s1",
            repeat_index=1,
            report_id=current.id,
        )
        assert case["raw"]["prediction"] == "hello"
        assert not badcases._SECTION_CASES_CACHE
    finally:
        badcases._SECTION_CASES_CACHE.clear()


@pytest.mark.asyncio
async def test_history_reused_across_current_repeats_without_trace_queries(monkeypatch):
    current = report()
    old = report(status="approved")
    current_sections = [
        {
            "dataset_key": "GPQA",
            "repeat_index": index,
            "repeat_count": 10,
            "context": context("GPQA", repeat_index=index, repeat_count=10),
            "archive": {"index": index},
        }
        for index in range(1, 11)
    ]
    current_body = {"schema_version": "task-report.v2", "datasets": current_sections}
    old_tasks = [
        task("GPQA", repeat_index=index, repeat_count=10)
        for index in range(1, 11)
    ]
    old_snapshot = NS(
        canonical_body={
            "remote_model": "deepseek-flash",
            "inputs": {"tasks": old_tasks},
        },
        sha256="repeat-query-snapshot",
    )
    session = AsyncMock()
    session.get.return_value = NS(id=current.run_id)
    session.scalar.return_value = NS(canonical_body={"remote_model": "deepseek-flash"})
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [
        (old, NS(id=old.run_id), old_snapshot)
    ]
    record = NS(
        sample_id="s1",
        attempt_no=1,
        state="succeeded",
        error_code=None,
        sha256="a" * 64,
        tool_metadata={"score": 1.0},
    )
    session.scalars = AsyncMock(return_value=NS(all=lambda: [record]))

    async def verified(settings, selected, selected_run, selected_snapshot, **kwargs):
        if selected is current:
            return "verified", current_body
        return "missing", None

    monkeypatch.setattr(badcases, "selected_report", AsyncMock(return_value=current))
    monkeypatch.setattr(badcases, "verified_report_body", verified)
    monkeypatch.setattr(
        badcases,
        "dataset_cases",
        AsyncMock(return_value=({"s1": current_case(score=0.0)}, True)),
    )
    monkeypatch.setattr(
        badcases, "_standard_identity", AsyncMock(return_value=STANDARD_IDENTITY)
    )
    data = await badcases.comparison(session, None, current.run_id, current.id)
    by_repeat = {dataset["repeat_index"]: dataset for dataset in data["datasets"]}
    assert set(by_repeat) == set(range(1, 11))
    for dataset in data["datasets"]:
        assert dataset["history"]["total_reports"] == 1
        assert dataset["cases"][0]["history"]["n"] == 10
    assert session.scalars.await_count == 10
    queries = [
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.scalars.await_args_list
    ]
    assert all("case_execution_record" in query for query in queries)


@pytest.mark.asyncio
async def test_review_rejects_partial_multi_target_and_preserves_sibling_status(monkeypatch):
    from autoeval.reporting import reports
    from autoeval.reporting.subtask_reviews import subtask_review_status

    report_row = NS(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        execution_origin="real",
        validity="complete",
        review_status="approved",
        reviewed_by="local:operator",
        reviewed_at=datetime.now(UTC),
        review_note=None,
        subtask_reviews={},
        summary={
            "dataset_results": [
                {"dataset_key": "GPQA", "repeat_index": 1, "summary": {}},
                {"dataset_key": "GPQA", "repeat_index": 2, "summary": {}},
            ]
        },
    )
    run = NS(id=report_row.run_id, state="completed")
    snapshot = NS(canonical_body={"inputs": {"tasks": []}})

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def begin(self):
            return self

        async def get(self, model, identifier, **kwargs):
            return report_row if model.__name__ == "EvaluationReport" else run

        async def scalar(self, statement):
            return snapshot

    request = NS(
        app=NS(state=NS(sessions=Session, settings=None)),
        state=NS(request_id="fixture"),
    )
    monkeypatch.setattr(reports, "record_audit", lambda *args, **kwargs: None)
    principal = NS(provider="local", login="operator")
    with pytest.raises(Exception) as exc:
        await reports.review(
            report_row.id,
            reports.ReviewInput(decision="revoke", repeat_index=2),
            request,
            principal,
        )
    assert getattr(exc.value, "status_code", None) == 409
    assert report_row.subtask_reviews == {}
    assert report_row.review_status == "approved"

    result = await reports.review(
        report_row.id,
        reports.ReviewInput(
            decision="revoke", dataset_key="GPQA-Diamond", repeat_index=2
        ),
        request,
        principal,
    )
    assert result["data"]["subtask"]["review_status"] == "revoked"
    assert report_row.subtask_reviews["GPQA-Diamond::1"]["review_status"] == "approved"
    assert report_row.subtask_reviews["GPQA-Diamond::2"]["review_status"] == "revoked"
    assert report_row.review_status == "pending"
    assert subtask_review_status(report_row, "GPQA-Diamond", 1) == "approved"
    assert subtask_review_status(report_row, "GPQA-Diamond", 2) == "revoked"


@pytest.mark.asyncio
async def test_multi_subtask_review_requires_target_and_aggregates(monkeypatch):
    from autoeval.reporting import reports

    report_row = NS(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        execution_origin="real",
        validity="complete",
        review_status="pending",
        reviewed_by=None,
        reviewed_at=None,
        review_note=None,
        subtask_reviews={},
        summary={
            "dataset_results": [
                {"dataset_key": "GPQA", "repeat_index": 1, "summary": {}},
                {"dataset_key": "MMMU-Pro", "repeat_index": 1, "summary": {}},
            ]
        },
    )
    run = NS(id=report_row.run_id, state="completed")
    snapshot = NS(canonical_body={"inputs": {"tasks": []}})
    body = {
        "schema_version": "task-report.v2",
        "datasets": [
            {"dataset_key": "GPQA", "context": {}},
            {"dataset_key": "MMMU-Pro", "context": {}},
        ],
    }

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def begin(self):
            return self

        async def get(self, model, identifier, **kwargs):
            return report_row if model.__name__ == "EvaluationReport" else run

        async def scalar(self, statement):
            return snapshot

    request = NS(
        app=NS(state=NS(sessions=Session, settings=None)),
        state=NS(request_id="fixture"),
    )
    monkeypatch.setattr(reports, "record_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        reports, "verified_report_body", AsyncMock(return_value=("verified", body))
    )
    principal = NS(provider="local", login="operator")
    with pytest.raises(Exception) as exc:
        await reports.review(
            report_row.id, reports.ReviewInput(decision="revoke"), request, principal
        )
    assert getattr(exc.value, "status_code", None) == 409

    revoked = await reports.review(
        report_row.id,
        reports.ReviewInput(decision="revoke", dataset_key="MMMU-Pro", repeat_index=1),
        request,
        principal,
    )
    assert revoked["data"]["subtask"]["review_status"] == "revoked"
    assert revoked["data"]["review_status"] == "pending"
    assert report_row.subtask_reviews["GPQA-Diamond::1"]["review_status"] == "pending"
    assert report_row.subtask_reviews["MMMU-Pro::1"]["review_status"] == "revoked"

    approved = await reports.review(
        report_row.id,
        reports.ReviewInput(
            decision="approve", dataset_key="GPQA-Diamond", repeat_index=1
        ),
        request,
        principal,
    )
    assert approved["data"]["subtask"]["review_status"] == "approved"
    assert report_row.subtask_reviews["GPQA-Diamond::1"]["review_status"] == "approved"
    assert report_row.subtask_reviews["MMMU-Pro::1"]["review_status"] == "revoked"
    assert report_row.review_status == "pending"


@pytest.mark.asyncio
async def test_review_endpoint_can_exclude_pending_history_report(monkeypatch):
    from autoeval.reporting import reports

    report_row = NS(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        execution_origin="real",
        validity="complete",
        review_status="pending",
        reviewed_by=None,
        reviewed_at=None,
        review_note=None,
    )
    run = NS(id=report_row.run_id, state="completed")
    snapshot = NS(canonical_body={"inputs": {"tasks": [{"dataset": "GPQA"}]}})

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def begin(self):
            return self

        async def get(self, model, identifier, **kwargs):
            return report_row if model.__name__ == "EvaluationReport" else run

        async def scalar(self, statement):
            return snapshot

    request = NS(
        app=NS(state=NS(sessions=Session, settings=None)),
        state=NS(request_id="fixture"),
    )
    monkeypatch.setattr(reports, "record_audit", lambda *args, **kwargs: None)
    principal = NS(provider="local", login="operator")
    result = await reports.review(
        report_row.id, reports.ReviewInput(decision="revoke"), request, principal
    )
    assert result["data"]["review_status"] == "revoked"
    assert report_row.reviewed_by == "local:operator"
    assert report_row.reviewed_at is not None


@pytest.mark.asyncio
async def test_export_package_separates_multi_subtask_case_directories(monkeypatch, tmp_path):
    run_id, report_id = uuid.uuid4(), uuid.uuid4()
    verdict = {
        "is_badcase": False,
        "band": "non_badcase",
        "suspicion": 0.0,
        "method": "pass",
        "confidence": "pass",
        "p_hat": None,
        "hard_signals": [],
        "soft_signals": [],
        "multiplier": 1.0,
        "why_not_badcase": None,
        "reasons": ["本次通过"],
    }
    data = {
        "run_id": str(run_id),
        "report_id": str(report_id),
        "generated_at": datetime.now(UTC).isoformat(),
        "algorithm": {"name": "beta-binomial-t1"},
        "history_policy": {
            "review_statuses": ["approved"],
            "excluded_review_statuses": ["pending", "revoked"],
        },
        "report": {"remote_model": "deepseek-flash"},
        "datasets": [
            {
                "dataset_key": dataset,
                "report_summary": {"accuracy": 100.0, "validity": "complete"},
                "history": {
                    "approved_reports": 0,
                    "pending_reports": 0,
                    "total_reports": 0,
                    "report_ids": [],
                },
                "summary": {"total": 1, "high": 0, "low": 0, "non_badcase": 1, "missing": 0},
                "cases": [
                    {
                        "sample_id": "s",
                        "current": current_case(score=1.0),
                        "history": {"n": 0, "k": 0, "mean": None, "scores": []},
                        "delta": None,
                        "verdict": verdict,
                    }
                ],
            }
            for dataset in ("GPQA", "MMMU-Pro")
        ],
    }
    monkeypatch.setattr(export, "comparison", AsyncMock(return_value=data))
    monkeypatch.setattr(export, "report_case", AsyncMock(return_value=None))
    monkeypatch.setattr(export, "latest_record", AsyncMock(return_value=None))
    body = export.ExportInput(scope="all", include_traces=False)
    path, _ = await export.build_package(AsyncMock(), None, run_id, body)
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            assert len(names) == len(set(names))
            assert "cases/GPQA-s/case.json" in names
            assert "cases/MMMU-Pro-s/case.json" in names
            manifest = json.loads(archive.read("manifest.json"))
            assert [item["dataset_key"] for item in manifest["subtasks"]] == [
                "GPQA",
                "MMMU-Pro",
            ]
            gpqa = json.loads(archive.read("cases/GPQA-s/case.json"))
            mmmu = json.loads(archive.read("cases/MMMU-Pro-s/case.json"))
            assert gpqa["dataset_key"] == "GPQA" and mmmu["dataset_key"] == "MMMU-Pro"
            readme = archive.read("README.md").decode()
            assert "GPQA、MMMU-Pro" in readme
            assert "标准配置（standard_config.json 摘要、来源模型与数据集）一致且已审核的完整真实历史报告" in readme
            assert "待审核需先确认有效历史，已撤销报告不参与" in readme
    finally:
        Path(path).unlink()
