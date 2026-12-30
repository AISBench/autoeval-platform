"""Read-only projections must not cross report, measurement or attempt boundaries."""

import json
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from autoeval.reporting import badcase_export as export
from autoeval.reporting import badcases, recover_results
from autoeval.reporting import task_reports as reports


def section(index):
    fields = {"repeat_index": index, "repeat_count": 2}
    task = {"dataset": "AutomationBench", "task_id": f"job_{index}", **fields}
    return {
        "dataset_key": "AutomationBench",
        **fields,
        "context": {
            "dataset_key": "AutomationBench",
            "inputs": {"tasks": [task]},
            "samples": [{"sample_id": "s"}],
            "target_id": "fixture",
        },
        "archive": {"index": index},
    }


def test_recovery_targets_one_frozen_job():
    jobs = [section(i)["context"]["inputs"]["tasks"][0] for i in (1, 2)]
    snapshot = {"inputs": {"tasks": jobs}}
    with pytest.raises(ValueError, match="repeat-index"):
        recover_results.automation_task(snapshot, None)
    with pytest.raises(ValueError, match="repeat-index"):
        recover_results.automation_task(snapshot, 3)
    assert recover_results.automation_task(snapshot, 2)["task_id"] == "job_2"
    legacy = {"dataset": "AutomationBench", "task_id": "legacy"}
    assert recover_results.automation_task({"inputs": {"tasks": [legacy]}}, None) == legacy


async def test_report_selection_filters_run_and_version():
    run_id, report_id = uuid.uuid4(), uuid.uuid4()
    session = AsyncMock()
    session.scalar.return_value = None
    assert await badcases.selected_report(session, run_id) is None
    query = session.scalar.call_args.args[0]
    assert "evaluation_report.is_current" in str(query.whereclause)
    with pytest.raises(HTTPException) as error:
        await badcases.selected_report(session, run_id, report_id)
    assert error.value.status_code == 404
    query = session.scalar.call_args.args[0]
    assert set(query.compile().params.values()) == {run_id, report_id}


async def test_record_selection_tracks_archive_and_legacy_attempts():
    rows = [
        NS(
            sample_id="s",
            attempt_no=n,
            tool_metadata={"execution_collection_key": "retry"} if n > 1 else {},
        )
        for n in (1, 2, 3)
    ]
    session = AsyncMock()
    session.scalars.return_value = MagicMock()
    session.scalars.return_value.all.return_value = rows
    selected = await badcases.latest_records(
        session, uuid.uuid4(), ["s"], repeat_index=2, archived_cases={"s": {"attempt_no": 2}}
    )
    assert selected == {"s": rows[1]}
    assert await badcases.latest_records(session, uuid.uuid4(), ["s"], original_only=True) == {
        "s": rows[0]
    }
    assert not await badcases.latest_records(session, uuid.uuid4(), ["s"], archived_cases={})


async def test_comparison_and_zip_preserve_both_history_measurements(monkeypatch):
    def report():
        return NS(
            id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            created_at=datetime.now(UTC),
            execution_origin="real",
            validity="complete",
            review_status="approved",
        )

    current, old = report(), report()
    history_tasks = []
    for index in (1, 2):
        task = section(index)["context"]["inputs"]["tasks"][0]
        history_tasks.append({**task, "samples": [{"sample_id": "s"}]})
    old_snapshot = NS(
        canonical_body={
            "remote_model": "serving-green",
            "inputs": {"tasks": history_tasks},
        },
        sha256="repeat-history-snapshot",
    )
    session = AsyncMock()
    session.scalar.return_value = NS(canonical_body={})
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(old, NS(id=old.run_id), old_snapshot)]
    selected = AsyncMock(return_value=current)
    monkeypatch.setattr(badcases, "selected_report", selected)
    body = {"schema_version": "task-report.v2", "datasets": [section(1), section(2)]}
    monkeypatch.setattr(
        badcases, "verified_report_body", AsyncMock(return_value=("verified", body))
    )
    monkeypatch.setattr(
        badcases,
        "_standard_identity",
        AsyncMock(
            return_value={
                "standard_config_sha256": "std-sha",
                "source_model": "deepseek-flash",
                "benchmark": "AutomationBench",
            }
        ),
    )

    async def archive_cases(settings, ctx, archive):
        index = archive["index"]
        return {"s": {"score": index - 1, "attempt_no": index + 2}}, True

    monkeypatch.setattr(badcases, "_section_cases_async", archive_cases)
    sample = {
        **badcases.missing_case(),
        "state": "succeeded",
        "status": "success",
        "missing": False,
        "score": 1,
        "attempt_no": 1,
    }
    monkeypatch.setattr(badcases, "dataset_cases", AsyncMock(return_value=({"s": sample}, True)))
    data = await badcases.comparison(session, None, current.run_id, current.id)
    selected.assert_awaited_once_with(session, current.run_id, current.id)
    by_repeat = {dataset["repeat_index"]: dataset for dataset in data["datasets"]}
    assert set(by_repeat) == {1, 2}
    for dataset in data["datasets"]:
        assert dataset["history"]["approved_reports"] == 1
    history1 = by_repeat[1]["cases"][0]["history"]
    history2 = by_repeat[2]["cases"][0]["history"]
    assert (history1["n"], history1["mean"]) == (2, 0.5)
    assert [(e["repeat_index"], e["score"]) for e in history1["scores"]] == [(1, 0), (2, 1)]
    assert (history2["n"], history2["mean"]) == (2, 0.5)
    assert [(e["repeat_index"], e["score"]) for e in history2["scores"]] == [(1, 0), (2, 1)]
    assert [e["remote_model"] for e in history1["scores"]] == ["serving-green", "serving-green"]
    monkeypatch.setattr(export, "comparison", AsyncMock(return_value=data))
    raw = AsyncMock(return_value=None)
    monkeypatch.setattr(export, "report_case", raw)
    monkeypatch.setattr(export, "latest_record", AsyncMock(return_value=None))
    request = export.ExportInput(
        report_id=current.id, scope="all", repeat_index=2, include_traces=False
    )
    path, _ = await export.build_package(session, None, current.run_id, request)
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            assert len(names) == len(set(names))
            assert any(
                n.endswith(f"/history/{old.id}-repeat-2/inference.json") for n in names
            )
            assert any(
                n.endswith(f"/history/{old.id}-repeat-1/inference.json") for n in names
            )
            history_inference = json.loads(
                archive.read(f"cases/AutomationBench-2-s/history/{old.id}-repeat-2/inference.json")
            )
            assert history_inference["model"] == "serving-green"
    finally:
        Path(path).unlink()
    assert [(c.kwargs["report_id"], c.kwargs["repeat_index"]) for c in raw.await_args_list] == [
        (current.id, 2),
        (old.id, 1),
        (old.id, 2),
    ]
    assert [c.kwargs["attempt_no"] for c in raw.await_args_list[1:]] == [3, 4]


async def test_recover_second_measurement_preserves_prior_report_and_first_section(monkeypatch):
    first, second = section(1), section(2)
    for item in [first, second]:
        item.update(validity="partial", summary={"validity": "partial", "accuracy": None})
        item["archive"] = {"id": str(uuid.uuid4()), "kind": "original"}
    tasks = [d["context"]["inputs"]["tasks"][0] for d in [first, second]]
    frozen = {"inputs": {"tasks": tasks}, "execution_origin": "real"}
    snapshot = NS(canonical_body=frozen, sha256=reports.checksum(frozen))
    run = NS(id=uuid.uuid4(), state="completed")
    old_body = {"datasets": [first, second]}
    old = NS(
        id=uuid.uuid4(),
        version=1,
        execution_round=1,
        is_current=True,
        object_key="old",
        sha256=reports.checksum(old_body),
        execution_outcome=None,
    )
    revision = NS(
        id=uuid.uuid4(),
        dataset_key="AutomationBench",
        repeat_index=2,
        run_id=run.id,
        object_key="recovered",
        sha256="a" * 64,
        provenance={"reason": "test"},
    )
    objects = {"old": old_body, "recovered": {}}
    versions = [old]
    monkeypatch.setattr(reports, "read_manifest", lambda settings, row: objects[row.object_key])
    monkeypatch.setattr(
        reports,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    monkeypatch.setattr(reports, "attach_measurement_times", AsyncMock())
    monkeypatch.setattr(reports, "dataset_context", lambda data, task: second["context"])
    monkeypatch.setattr(
        reports, "scored_summary", lambda *a, **kw: {"accuracy": 0, "validity": "complete"}
    )

    async def publish(sha):
        session = NS(
            get=AsyncMock(side_effect=[run, revision]),
            get_one=AsyncMock(return_value=run),
            scalar=AsyncMock(side_effect=[snapshot, versions[-1]]),
            scalars=AsyncMock(return_value=versions),
            add=versions.append,
            flush=AsyncMock(),
        )
        return await reports.publish_task_report(
            session, None, run.id, revision_ids=[revision.id], expected_report_sha256=sha
        )

    with pytest.raises(ValueError, match="expected SHA"):
        await publish("0" * 64)
    with pytest.raises(ValueError, match="expected-report-sha256"):
        await publish(None)
    new = await publish(old.sha256)
    updated = objects[new.object_key]["datasets"]
    assert new.version == 2 and new.is_current and not old.is_current
    assert reports.checksum(objects["old"]) == old.sha256
    assert updated[0] == first
    assert updated[1]["archive"]["id"] == str(revision.id)
    assert updated[1]["summary"]["accuracy"] == 0
    assert await publish(old.sha256) is new
    assert await publish(new.sha256) is new
    assert len(versions) == 2
