"""Supplemental metrics must never replace historical scores or cross versions."""

import hashlib
import io
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from autoeval.catalog.datasets import canonical_manifest
from autoeval.reporting.legacy_process import legacy_harbor, llm_timings, prediction_timings
from autoeval.reporting.process_backfill import Supplements, build, generate, historical_attempts
from autoeval.reporting.process_metrics import project, trial
from autoeval.reporting.process_supplements import reference, with_backfill
from autoeval.reporting.task_reports import checksum


@pytest.fixture
def supplement(monkeypatch):
    settings = SimpleNamespace(environment="development", process_backfill_sha256="a" * 64)
    report = SimpleNamespace(id="report", run_id="run", sha256="c" * 64)
    summary = {"accuracy": 75, "expected_samples": 1}
    task = {"dataset": "A", "samples": [{"sample_id": "zero"}]}
    result = project(
        task,
        summary,
        {"cases": [{"case_id": "zero", "attempt": 1, "status": "success", "input_tokens": 0}]},
    )
    entry = {
        "dataset_key": "A",
        "process_metrics": result["process_metrics"],
        "process_archives": [reference("d" * 64)],
    }
    extra = {"run_id": "run", "report_sha256": report.sha256, "datasets": {"1:A": entry}}

    def read(_, ref):
        assert ref.object_key == f"process-backfill/v2/{ref.sha256}.json"
        if ref.sha256 == "a" * 64:
            return {"report": "b" * 64}
        assert ref.sha256 == "b" * 64
        return extra

    monkeypatch.setattr("autoeval.reporting.process_supplements.read_manifest", read)
    return settings, report, summary, extra


@pytest.mark.parametrize("schema", ["task-report.v2", "gpqa-report.v1", "planned-report.v1"])
def test_verified_local_supplement(supplement, schema):
    settings, report, summary, extra = supplement
    original = {"schema_version": schema, "summary": summary, "validity": "complete"}
    if schema == "task-report.v2":
        original["datasets"] = [
            {
                "dataset_key": "A",
                "repeat_index": index,
                "archive": {"id": str(index)},
                "summary": summary,
            }
            for index in (1, 2)
        ]
    initial = deepcopy(original)
    result = with_backfill(settings, report, original)
    assert original == initial
    assert result["summary"] == summary
    assert result["datasets"][0]["process_metrics"] == extra["datasets"]["1:A"]["process_metrics"]
    if schema == "task-report.v2":
        assert "process_metrics" not in result["datasets"][1]
        original["datasets"][0]["process_metrics"] = {"version": 3}
        assert with_backfill(settings, report, original) == original


@pytest.mark.parametrize(
    "fault",
    [
        "digest",
        "production",
        "disabled",
        "report",
        "run",
        "sha",
        "path",
        "schema",
        "counts",
        "accuracy",
        "dataset",
    ],
)
def test_untrusted_supplement_falls_back(supplement, fault):
    settings, report, summary, extra = supplement
    body = {"schema_version": "gpqa-report.v1", "summary": summary, "validity": "complete"}
    entry = extra["datasets"]["1:A"]
    if fault == "digest":
        settings.process_backfill_sha256 = "../untrusted"
    elif fault == "production":
        settings.environment = "production"
    elif fault == "disabled":
        settings.process_backfill_sha256 = None
    elif fault == "report":
        extra["report_id"] = "wrong"
    elif fault == "run":
        report.run_id = "other"
    elif fault == "sha":
        report.sha256 = "d" * 64
    elif fault == "path":
        entry["process_archives"][0]["object_key"] = "reports/not-a-supplement.json"
    elif fault == "schema":
        del entry["process_metrics"]["selected"]
    elif fault == "counts":
        summary["expected_samples"] = 2
    elif fault == "accuracy":
        summary["accuracy"] = 0
    elif fault == "dataset":
        entry["dataset_key"] = "other"
    assert with_backfill(settings, report, body) is body


async def test_production_refused_before_connecting():
    with pytest.raises(ValueError, match="development"):
        await generate(SimpleNamespace(environment="production"), apply=True)


class Objects:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Key, Body, IfNoneMatch, **kwargs):
        assert Key.startswith("process-backfill/v2/") and IfNoneMatch == "*"
        if Key in self.objects:
            raise ClientError(
                {
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                    "Error": {"Code": "PreconditionFailed"},
                },
                "PutObject",
            )
        self.objects[Key] = Body

    def get_object(self, *, Key, **kwargs):
        return {"Body": io.BytesIO(self.objects[Key])}


def test_preview_apply_replay_and_corruption():
    client = Objects()
    settings = SimpleNamespace(s3_bucket="test")
    raw = canonical_manifest({"cases": []})
    ref = Supplements(settings, client, False).save(raw)
    assert not client.objects
    store = Supplements(settings, client, True)
    assert store.save(raw) == store.save(raw) == ref
    assert store.created == 1
    client.objects[ref["object_key"]] = b"{}"
    with pytest.raises(ValueError, match="integrity"):
        store.save(raw)
    assert client.objects[ref["object_key"]] == b"{}"


def test_original_v1_replay_is_count_only():
    client = Objects()
    store = Supplements(SimpleNamespace(s3_bucket="test"), client, True)
    frozen = {"samples": [{"sample_id": "x"}]}
    summary = {"accuracy": 0, "expected_samples": 1, "executed_attempts": 1}
    snapshot = SimpleNamespace(canonical_body=frozen, sha256=checksum(frozen))
    body = {
        "schema_version": "gpqa-report.v1",
        "summary": summary,
        "validity": "complete",
        "run_id": "run",
        "execution_origin": "real",
        "snapshot_sha256": snapshot.sha256,
        "attempts": [{"sample_id": "x", "attempt_id": "a", "state": "succeeded"}],
    }
    report = SimpleNamespace(**body, object_key="original", sha256=checksum(body))
    evidence = {
        "schema_version": "case-evidence.v1",
        "attempt_id": "a",
        "state": "succeeded",
        "usage": {"input_tokens": 0, "output_tokens": 2},
        "finish_reason": "length",
        "prompt": "private-input",
        "response": "private-output",
    }
    record = SimpleNamespace(
        id="a",
        dataset_key="GPQA",
        repeat_index=1,
        sample_id="x",
        attempt_no=1,
        state="succeeded",
        object_key="case",
        sha256=checksum(evidence),
    )
    client.objects.update(original=canonical_manifest(body), case=canonical_manifest(evidence))
    original = client.objects.copy()
    row = (report, SimpleNamespace(id="run"), snapshot)
    status, entries = build(store, row, [record])
    assert status == "projected"
    metrics = entries["1:GPQA"]["process_metrics"]
    assert metrics["metrics"]["truncated_case_rate"]["value"] == 100
    assert metrics["selected"]["case_token_distribution"]["input"]["value"] == 0
    assert metrics["metrics"]["accuracy"]["value"] == 0
    assert all(client.objects[k] == v for k, v in original.items())
    assert b"private" not in canonical_manifest(entries)
    assert all(b"private" not in client.objects[k] for k in client.objects.keys() - original.keys())
    record.id = "wrong"
    with pytest.raises(ValueError, match="attempt group"):
        build(store, row, [record])
    client.objects["original"] = b"{}"
    assert build(store, row, [record]) == ("invalid", {})


def test_history_ignores_other_repeats_and_later_events():
    task = {"dataset": "A", "repeat_index": 2, "samples": [{"sample_id": "x"}]}
    selected = {
        "case_id": "x",
        "attempt": 2,
        "input_tokens": 800,
        "output_tokens": 0,
        "status": "success",
    }
    raw = {"cases": [selected]}
    old = dict(selected, attempt=1, input_tokens=1000)

    def record(index, n):
        return SimpleNamespace(
            dataset_key="A", repeat_index=index, sample_id="x", attempt_no=n, state="succeeded"
        )

    def read(a):
        assert (a.repeat_index, a.attempt_no) == (2, 1)
        return {
            "schema_version": "unified-case.v1",
            "dataset_key": "A",
            "sample_id": "x",
            "repeat_index": 2,
            "attempt_no": 1,
            "raw": old,
        }

    records = [record(1, 1), record(2, 1), record(2, 2), record(2, 3)]
    prior = historical_attempts(task, raw, records, read)
    result = project(task, {}, raw, prior)["process_cases"][0]
    assert result["selected"]["total"] == 800
    assert result["cumulative"]["total"] == 1800
    with pytest.raises(ValueError, match="Missing historical"):
        historical_attempts(task, raw, [], read)


def test_harbor_native_zero_missing_and_reasoning():
    native = {"task_name": "datacurve/a", "trial_name": "t", "agent_result": {"n_input_tokens": 0}}
    trajectory = {
        "steps": [
            {
                "source": "agent",
                "step_id": 1,
                "metrics": {"extra": {"completion_tokens_details": {"reasoning_tokens": 5}}},
            }
        ],
        "final_metrics": {"total_steps": 1},
    }
    files = {"result.json": json.dumps(native), "agent/trajectory.json": json.dumps(trajectory)}
    case = {
        "case_id": "a",
        "trial_name": "t",
        "attempt": 1,
        "status": "success",
        "input_tokens": 0,
        "output_tokens": 0,
        "harbor_artifact": {"files": files},
    }
    result = trial(legacy_harbor(case, "DeepSWE"), "DeepSWE")
    assert result["iterations"] == 1
    assert result["usage"]["reasoning"] == 5
    assert result["usage"]["input"] == 0
    assert result["usage"]["output"] is None
    assert result["usage"]["total"] is None
    case["trial_name"] = "wrong"
    assert legacy_harbor(case, "DeepSWE")["input_tokens"] is None


def test_prediction_matches_identity_and_timing_only_once():
    artifact = SimpleNamespace(run_id="run")
    start, end = "2026-12-10T00:00:00Z", "2026-12-10T00:00:02Z"
    data = json.dumps(
        {
            "data_abbr": "GPQA_diamond",
            "id": 0,
            "uuid": "id",
            "success": True,
            "prediction": "private",
            "start_time": start,
            "end_time": end,
        }
    )

    def read(_):
        return {
            "run_id": "run",
            "files": [
                {
                    "path": "predictions/x.jsonl",
                    "content": data,
                    "sha256": hashlib.sha256(data.encode()).hexdigest(),
                }
            ],
        }

    task = {"dataset": "GPQA", "samples": [{"sample_id": "x", "tool_case_id": "0"}]}
    raw = {
        "cases": [{"case_id": "x", "started_at": start, "finished_at": end, "status": "success"}]
    }
    timing = prediction_timings([artifact], read)
    assert llm_timings(task, raw, timing)["cases"][0]["process"]["inference_seconds"] == 2
    assert llm_timings(task, raw, prediction_timings([artifact, artifact], read)) == raw
    task["samples"][0]["tool_case_id"] = "1"
    assert llm_timings(task, raw, timing) == raw


@pytest.mark.asyncio
async def test_single_gpqa_freezes_process_evidence_without_an_index(monkeypatch):
    from unittest.mock import AsyncMock

    from autoeval.reporting import task_reports

    task = {"dataset": "GPQA", "task_id": "gpqa", "samples": [{"sample_id": "one"}]}
    frozen = {"inputs": {"tasks": [task]}}
    summary = {"accuracy": 0, "executed_attempts": 1, "expected_samples": 1}
    report = {"schema_version": "planned-report.v1", "validity": "complete", "summary": summary}
    raw = {
        "subcommand": "llm_accuracy",
        "cases": [
            {
                "case_id": "one",
                "attempt": 1,
                "score": 0,
                "status": "success",
                "input_tokens": 164,
                "output_tokens": 520,
            }
        ],
    }
    saved = {}
    row = SimpleNamespace(object_key="original")
    session = SimpleNamespace(scalar=AsyncMock(return_value=row))
    monkeypatch.setattr(task_reports, "write_manifest", lambda _, k, b: saved.update({k: b}))
    monkeypatch.setattr(
        task_reports,
        "read_manifest",
        lambda _, ref: raw if ref is row else json.loads(saved[ref.object_key]),
    )
    original = deepcopy(report)
    await task_reports.attach_single_gpqa_process(session, None, "run", frozen, report)
    assert {k: report[k] for k in original} == original
    view = with_backfill(SimpleNamespace(environment="production"), None, report)
    assert view["supplemental"]
    (section,) = view["datasets"]
    assert section["process_metrics"]["metrics"]["accuracy"]["value"] == 0
    (ref,) = section["process_archives"]
    (item,) = json.loads(saved[ref["object_key"]])["cases"]
    assert item["score"] == 0
    assert item["selected"]["total"] == item["cumulative"]["total"] == 684


def test_replay_planned_gpqa_and_refuse_wrong_dataset():
    from autoeval.reporting.legacy_process import legacy_section

    task = {"dataset": "GPQA", "samples": [{"sample_id": "gpqa_diamond:0"}]}
    frozen = {"inputs": {"tasks": [task]}}
    summary = {"accuracy": 0, "executed_attempts": 1, "expected_samples": 1}
    body = {
        "schema_version": "planned-report.v1",
        "datasets": [{"dataset": "GPQA"}],
        "summary": summary,
    }
    record = SimpleNamespace(
        dataset_key="GPQA",
        sample_id="gpqa_diamond:0",
        attempt_no=1,
        state="succeeded",
        repeat_index=1,
    )
    evidence = {
        "schema_version": "unified-case.v1",
        "dataset_key": "GPQA",
        "sample_id": record.sample_id,
        "attempt_no": 1,
        "raw": {"case_id": record.sample_id, "status": "success", "score": 0},
    }
    [(chosen, summary, raw, history)] = legacy_section(frozen, body, [record], lambda _: evidence)
    assert (
        project(chosen, summary, raw, history)["process_metrics"]["metrics"]["accuracy"]["value"]
        == 0
    )
    body["datasets"][0]["dataset"] = "other"
    with pytest.raises(ValueError, match="Wrong planned dataset"):
        list(legacy_section(frozen, body, [record], lambda _: evidence))


def test_backfill_distinguishes_empty_native_and_repeated_sections():
    from autoeval.reporting.process_backfill import sections

    tasks = [{"dataset": "A", "repeat_index": i} for i in range(1, 5)]
    frozen = {"inputs": {"tasks": tasks}}
    datasets = [
        {"dataset_key": "A", "repeat_index": i, "archive": {"i": i}, "summary": {}}
        for i in range(1, 5)
    ]
    datasets[0]["process_metrics"] = {"version": 2}
    datasets[1]["archive"] = None

    def read(ref):
        assert ref.i in (3, 4)
        return {"cases": [] if ref.i == 3 else [{"case_id": "x"}], "subcommand": "llm_accuracy"}

    body = {"schema_version": "task-report.v2", "datasets": datasets}
    assert [item[0] for item in sections(frozen, body, [], read)] == [tasks[3]]


def test_incomplete_trajectory_cannot_produce_rounds():
    from autoeval.reporting.legacy_process import _trajectory

    step = {"source": "agent", "step_id": 1}
    assert not _trajectory({"steps": [step], "final_metrics": {"total_steps": 2}})
    assert not _trajectory({"steps": [step, step], "final_metrics": {"total_steps": 2}})
    assert not _trajectory(
        {"steps": [step], "complete": False, "final_metrics": {"total_steps": 1}}
    )


def test_planned_report_enrichment_replaces_only_projection(supplement):
    settings, report, summary, extra = supplement
    entry = extra["datasets"]["1:A"]
    embedded = deepcopy(entry)
    embedded["process_archives"] = [reference("e" * 64)]
    original = {
        "schema_version": "planned-report.v1",
        "summary": summary,
        "validity": "complete",
        "process_section": embedded,
        "datasets": [{"dataset": "A"}],
    }
    before = deepcopy(original)
    assert (
        with_backfill(settings, report, original)["datasets"][0]["process_archives"]
        == embedded["process_archives"]
    )
    entry["enrich_existing"] = True
    result = with_backfill(settings, report, original)
    assert result["datasets"][0]["process_archives"] == entry["process_archives"]
    assert original == before and result["summary"] == before["summary"]
    entry["process_metrics"]["metrics"]["accuracy"]["value"] = 0
    assert (
        with_backfill(settings, report, original)["datasets"][0]["process_archives"]
        == embedded["process_archives"]
    )
