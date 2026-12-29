"""Replay archived inputs through score verification, recovery and process drill-down."""

import hashlib
import io
import json
from types import SimpleNamespace as NS

import pytest

from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, PIER_ADAPTOR
from autoeval.catalog.datasets import canonical_manifest
from autoeval.planning.planning_observations import case_contract, terminal_prediction_failures
from autoeval.reporting import reports
from autoeval.reporting.backfill_audit import Staged
from autoeval.reporting.legacy_process import archived_attempt, legacy_harbor
from autoeval.reporting.process_metrics import project, trial
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval.reporting.task_reports import (
    checksum,
    dataset_context,
    lookup_chunks,
    process_chunks,
    scored_summary,
)
from autoeval.reporting.unified_outputs import parse_output
from autoeval_runtime.automation_events import live_fields
from autoeval_runtime.native_predictions import capture_predictions, restore_predictions


class Archive(dict):
    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self[Key])}

    def add(self, name, body):
        self[name] = canonical_manifest(body)
        return {"object_key": name, "sha256": hashlib.sha256(self[name]).hexdigest()}


def task_for(tool="pier", command="pier_agent", attempts=1):
    return {
        "dataset": "DeepSWE",
        "samples": [{"sample_id": "a", "tool_case_id": "a"}],
        "manifest_id": "m",
        "manifest_sha256": "s",
        "compilation_id": "c",
        "concurrency": 1,
        "attempts": attempts,
        "subset_scope": "lite",
        "tool": {},
        "compilation": {
            "adaptor_revision": PIER_ADAPTOR if tool == "pier" else CURRENT_ADAPTOR,
            "config": {"tool": tool, "subcommand": command, "params": {}},
        },
    }


def output(task, cases, **extra):
    config = task["compilation"]["config"]
    return dict(
        schema_version=1,
        tool=config["tool"],
        subcommand=config["subcommand"],
        cases=cases,
        case_count=len(cases),
        **extra,
    )


@pytest.mark.parametrize("follow_up", [False, True])
def test_pier_archive(follow_up):
    store = Archive()
    task = task_for(attempts=1 if follow_up else 2)
    frozen = {"inputs": {"tasks": [task]}}
    snapshot = NS(canonical_body=frozen, sha256=checksum(frozen))
    cases = [
        {"dataset": "DeepSWE", "case_id": "a", "attempt": i, "status": "success", "score": 1}
        for i in range(1, task["attempts"] + 1)
    ]
    raw = output(task, cases, **({} if follow_up else {"score_source": "pier_job_result"}))
    archive = store.add("raw", raw)
    summary = scored_summary(canonical_manifest(raw), task, require_attempt_group=follow_up)
    assert summary["metric_conversion"] == "verified_pier_trial_accuracy"
    old = dict(
        summary,
        adaptor_revision=CURRENT_ADAPTOR,
        metric_conversion="verified_harbor_trial_accuracy",
    )
    section = {
        "dataset_key": "DeepSWE",
        "summary": old,
        "validity": old["validity"],
        "context": dataset_context(frozen, task),
        "archive": archive,
    }
    if follow_up:
        archive["kind"] = "follow_up"
        ref = store.add(
            "attempt",
            {
                "schema_version": "unified-case.v1",
                "dataset_key": "DeepSWE",
                "sample_id": "a",
                "attempt_no": 1,
                "raw": cases[0],
            },
        )
        section["case_index"] = [{"sample_id": "a", "attempts": [dict(ref, id="retry")]}]
    body = {
        "schema_version": "task-report.v2",
        "run_id": "run",
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "real",
        "summary": {"accuracy": 100},
        "validity": "complete",
        "datasets": [section],
    }

    def verify():
        report = NS(
            **store.add("report", body),
            snapshot_sha256=snapshot.sha256,
            execution_origin="real",
            validity="complete",
            summary=body["summary"],
        )
        return verify_report_body_sync(
            NS(s3_bucket="test"), report, NS(id="run"), snapshot, client=store
        )[0]

    original = verify()
    old["accuracy"] = 0
    changed = verify()
    print(
        f"Pier follow_up={follow_up}, trials={len(cases)}: legacy={original}, score changed={changed}"
    )
    assert (original, changed) == ("verified", "invalid")


def test_prediction_recovery():
    task = task_for("ais_bench", "llm_accuracy")
    task.update(dataset="GPQA", samples=[{"sample_id": i, "tool_case_id": i} for i in ("0", "1")])
    task["compilation"]["config"]["params"] = {"abbr": "model"}
    contract = case_contract(task)
    rows = [
        {
            "id": 0,
            "uuid": "a",
            "success": True,
            "prediction": "x",
            "input_tokens": 10,
            "output_tokens": 5,
            "reasoning_tokens": 2,
        },
        {
            "id": 1,
            "uuid": "b",
            "success": False,
            "error_info": {"exception_type": "TimeoutError"},
            "input_tokens": 0,
            "output_tokens": 0,
            "inference_seconds": 3,
        },
    ]
    content = json.dumps([dict(r, data_abbr=contract["dataset_abbr"]) for r in rows])
    digest = hashlib.sha256(content.encode()).hexdigest()
    captured = {"native_files": [{"content": content, "sha256": digest}], "case_contract": contract}
    capture_predictions(captured, task)
    case = {
        "case_id": "0",
        "attempt": 1,
        "status": "success",
        "score": 1,
        "native_prediction_sha256": digest,
    }
    wrong = dict(case, native_prediction_sha256="0" * 64)
    restore_predictions([case, wrong], captured["prediction_counts"])
    assert "input_tokens" not in wrong
    failures = terminal_prediction_failures(task, captured)
    body = output(task, [case, *failures["cases"]])
    summary = scored_summary(canonical_manifest(body), task)
    result = project(task, summary, body)
    rate = result["process_metrics"]["metrics"]["case_timeout_rate"]
    observed = [r["selected"] for r in result["process_cases"]]
    print(
        "GPQA recovery: input, output, total, reasoning =",
        *[observed[0][k] for k in ("input", "output", "total", "reasoning")],
        "timeout =",
        rate["numerator"],
        "/",
        rate["denominator"],
        "accuracy =",
        summary["accuracy"],
    )
    assert [observed[0][k] for k in ("input", "output", "total", "reasoning")] == [10, 5, 15, 2]
    assert observed[1]["total"] == 0 and observed[1]["attempts"][0]["inference"] == 3
    assert rate["value"] == 50 and summary["accuracy"] == 50 and case["score"] == 1


@pytest.mark.parametrize("failure", [1, 2, None])
def test_group_coverage(failure):
    task = task_for("ais_bench", "harbor_agent", 2)
    cases = [
        {
            "case_id": "a",
            "attempt": i,
            "status": "failed" if i == failure else "success",
            "score": None if i == failure else int(bool(failure)),
        }
        for i in (1, 2)
    ]
    body = output(
        task,
        cases,
        total_score=0.5 if failure else 0,
        score_source="ais_bench_results_json",
        summary={
            "n_total_trials": 2,
            "n_errors": int(bool(failure)),
            "reward_distribution": [{"score": 1, "count": 1}],
        },
    )
    scores = {}
    summary = scored_summary(canonical_manifest(body), task, case_scores=scores)
    result = project(task, summary, body)
    metric = result["process_metrics"]["metrics"]["accuracy"]
    rows = reports.case_page(
        result["process_cases"],
        "selected",
        "input",
        "asc",
        None,
        None,
        scores=scores,
        outcome="scored",
    )
    print(
        f"Harbor failure={failure}: native={metric['value']}%, coverage={metric['observed']}, rows={len(rows)}"
    )
    assert metric["observed"] == len(rows) == int(not failure)
    assert metric["value"] == (50 if failure else 0)


def test_apply_failure():
    task = task_for()
    case = {
        "case_id": "a",
        "attempt": 1,
        "status": "success",
        "score": 0,
        "harbor_artifact": {"files": {"verifier/reward.json": json.dumps({"apply_failed": 1})}},
    }
    parsed, _ = parse_output(
        canonical_manifest(output(task, [case])), {"DeepSWE": ["a"]}, "DeepSWE"
    )
    data = dict(parsed[0], schema_version="unified-case.v1")
    record = NS(dataset_key="DeepSWE", sample_id="a", attempt_no=1, state="failed", repeat_index=1)
    restored = archived_attempt(record, lambda _: data)
    assert trial(restored, "DeepSWE")["status"] == "failed"
    with pytest.raises(ValueError, match="identity"):
        archived_attempt(record, lambda _: dict(data, status="success"))
    with pytest.raises(ValueError, match="identity"):
        archived_attempt(record, lambda _: dict(data, raw=dict(case, harbor_artifact={})))
    print("DeepSWE archived attempt: success/0 + apply_failed -> failed; both conflicts rejected")


def test_verify_lookup(monkeypatch):
    task = task_for()
    records = []
    for i in range(129):
        task["samples"][0]["sample_id"] = str(i)
        cases = [
            {"case_id": str(i), "attempt": 1, "status": "success", "score": 1, "input_tokens": i}
        ]
        records.extend(project(task, {}, output(task, cases))["process_cases"])
    chunks = list(process_chunks(records))
    store = Archive()
    audit = Staged(NS(s3_bucket="test"), store)
    entry = {
        "process_archives": [store.add(str(i), json.loads(raw)) for i, raw in enumerate(chunks)]
    }
    lookup = json.loads(next(lookup_chunks(chunks)))
    entry["process_lookup"] = [store.add("lookup", lookup)]
    assert len(audit.rows(entry)) == 129
    monkeypatch.setattr(reports, "read_manifest", lambda _, ref: json.loads(store[ref.object_key]))
    page, total = reports.read_case_page(
        None, entry, "selected", "input", "asc", None, None, "all", 128, 1
    )
    assert total == 129 and page[0]["sample_id"] == "128"
    del store["lookup"]
    with pytest.raises(KeyError):
        audit.rows(entry)
    store["lookup"] = b"{}"
    with pytest.raises(ValueError):
        audit.rows(entry)
    lookup["cases"][-1]["page"] = 0
    entry["process_lookup"] = [store.add("lookup", lookup)]
    with pytest.raises(ValueError):
        audit.rows(entry)
    print(
        "Index: 129 samples, 2 chunks, last sample=128; missing, corrupt and misdirected lookup rejected"
    )


@pytest.mark.parametrize(
    "end,expected", [("00:00:04Z", 3), ("01:00:01Z", None), ("00:00:03", None)]
)
def test_verifier_interval(tmp_path, end, expected):
    native = {
        "agent_info": {"name": "automationbench-official"},
        "trial_name": tmp_path.name,
        "task_name": "automationbench/a",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:05Z",
        "agent_result": {"n_input_tokens": 10},
        "verifier": {"started_at": "2026-01-01T00:00:01Z", "finished_at": "2026-01-01T" + end},
    }
    text = json.dumps(native)
    case = {
        "case_id": "a",
        "attempt": 1,
        "status": "success",
        "score": 1,
        "trial_name": tmp_path.name,
        "finished_at": native["finished_at"],
        "harbor_artifact": {"files": {"result.json": text}},
    }
    live = live_fields(tmp_path, case, text)
    legacy = legacy_harbor(case, "AutomationBench")
    values = [
        live.get("process", {}).get("judging_seconds"),
        trial(legacy, "AutomationBench")["judging"],
        trial(dict(case, process={"judging_seconds": 3600}), "AutomationBench")["judging"],
    ]
    print(f"Trial 5s, verifier end={end}: live / backfill / report seconds = {values}")
    assert values == [expected] * 3
    assert live["input_tokens"] == 10 and legacy["score"] == 1
