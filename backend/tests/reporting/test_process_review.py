"""Regression coverage for RFC 14 review findings."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from autoeval.catalog.adaptor_versions import DEEPSWE_ADAPTOR, PROCESS_ADAPTOR
from autoeval.catalog.datasets import canonical_manifest
from autoeval.evaluation.task_monitor import stage_counts
from autoeval.planning.schemas import TaskInput
from autoeval.reporting import follow_up_reports as follow
from autoeval.reporting import reports
from autoeval.reporting.automation_projection import project_for_report
from autoeval.reporting.gates import report_gate
from autoeval.reporting.process_backfill import sections
from autoeval.reporting.process_metrics import project, trial
from autoeval.reporting.reports import case_page, read_case_page
from autoeval.reporting.result_identity import recover_cancelled_harbor_cases
from autoeval.reporting.task_reports import lookup_chunks, process_chunks, scored_summary


def job(command="harbor_agent"):
    return {
        "dataset": "DeepSWE",
        "samples": [{"sample_id": "a", "tool_case_id": "a"}],
        "attempts": 1,
        "manifest_id": "m",
        "manifest_sha256": "s",
        "compilation_id": "c",
        "concurrency": 1,
        "subset_scope": "lite",
        "tool": {},
        "compilation": {
            "adaptor_revision": DEEPSWE_ADAPTOR,
            "config": {"subcommand": command, "params": {}},
        },
    }


def raw(**changes):
    return dict(
        {
            "case_id": "a",
            "attempt": 1,
            "score": 1,
            "status": "success",
            "input_tokens": 100,
            "output_tokens": 80,
        },
        **changes,
    )


def artifact(**changes):
    result = {
        "task_name": "datacurve/a",
        "trial_name": "t",
        "finished_at": "end",
        "verifier_result": {"rewards": {"reward": 1}},
    }
    return {"trial_name": "t", "files": {"result.json": json.dumps(dict(result, **changes))}}


@pytest.mark.asyncio
async def test_live_zero_and_missing_preserve_original():
    task = job()
    case = raw(input_tokens=0, output_tokens=0, trial_name="t", finished_at="end")

    async def check(c, expected, out):
        before = deepcopy(c)
        result = await project_for_report(
            None, None, None, task, {}, {"subcommand": "harbor_agent", "cases": [c]}
        )
        assert c == before
        scope = result["process_cases"][0]["selected"]
        assert (scope["input"], scope["output"]) == (expected, out)
        assert result["process_metrics"]["selected"]["metrics"]["mean_input_tokens_per_case"][
            "observed"
        ] == int(expected is not None)

    await check(case, None, None)
    await check(dict(case, harbor_artifact=artifact(agent_result={"n_input_tokens": 0})), 0, None)
    await check(
        dict(
            case,
            harbor_artifact=artifact(agent_result={"n_input_tokens": 24, "n_output_tokens": 0}),
        ),
        24,
        0,
    )
    await check(
        dict(case, harbor_artifact=artifact(task_name="wrong", agent_result={"n_input_tokens": 0})),
        None,
        None,
    )
    task["compilation"]["adaptor_revision"] = PROCESS_ADAPTOR
    await check(case, 0, 0)


@pytest.mark.asyncio
async def test_pier_cancel_recovery_and_retry(monkeypatch):
    task = job("pier_agent")
    recovery = recover_cancelled_harbor_cases(task, [artifact()])
    assert recovery["tool"] == "pier"
    assert scored_summary(canonical_manifest(recovery), task)["accuracy"] == 100
    writes = {}
    monkeypatch.setattr(
        follow.catalog_datasets, "storage", lambda *a, **kw: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(
        follow, "write_manifest", lambda settings, key, data: writes.update({key: data})
    )
    monkeypatch.setattr(
        follow, "read_manifest", lambda settings, ref, **kw: json.loads(writes[ref.object_key])
    )

    async def evidence(*args):
        return [
            {
                "dataset_key": "DeepSWE",
                "sample_id": "a",
                "attempt_no": 2,
                "raw": raw(input_tokens=70),
            }
        ]

    monkeypatch.setattr(follow, "_load_evidence", evidence)
    record = SimpleNamespace(attempt_no=2, id="r", object_key="key", sha256="s")
    old = SimpleNamespace(
        attempt_no=1,
        id="old",
        dataset_key="DeepSWE",
        sample_id="a",
        object_key="old",
        tool_metadata=raw(),
    )
    report = await follow.build_follow_up_report(
        None, "run", {"inputs": {"tasks": [task]}}, {("DeepSWE", "a"): [record]}, "done", [old]
    )
    row = report["datasets"][0]["process_cases"][0]
    assert json.loads(next(iter(writes.values())))["tool"] == "pier"
    assert report["summary"]["accuracy"] == 100
    assert (row["selected"]["total"], row["cumulative"]["total"]) == (150, 330)


@pytest.mark.parametrize("empty", [True, False])
def test_backfill_empty_retry_keeps_previously_consumed(empty):
    task = job()
    task["samples"].append({"sample_id": "b"})
    records = [
        SimpleNamespace(
            dataset_key="DeepSWE", repeat_index=1, sample_id=k, attempt_no=1, state="succeeded"
        )
        for k in ("a", "b")
    ]
    body = {
        "schema_version": "task-report.v2",
        "datasets": [{"dataset_key": "DeepSWE", "archive": {"kind": "follow_up"}, "summary": {}}],
    }

    def read(ref):
        if hasattr(ref, "kind"):
            return {"subcommand": "harbor_agent", "cases": [] if empty else [raw(case_id="b")]}
        return {
            "schema_version": "unified-case.v1",
            "dataset_key": "DeepSWE",
            "sample_id": ref.sample_id,
            "attempt_no": 1,
            "raw": raw(case_id=ref.sample_id),
        }

    (entry,) = sections({"inputs": {"tasks": [task]}}, body, records, read)
    result = project(*entry)
    assert result["process_cases"][0]["selected"]["total"] is None
    assert (
        result["process_metrics"]["cumulative"]["metrics"]["mean_total_tokens_per_case"][
            "numerator"
        ]
        == 360
    )


def test_conflicting_rounds_are_order_independent():
    first = {"id": "1", "input_tokens": 1, "output_tokens": 4}
    second = dict(first, output_tokens=6)
    for seq in [[first, second], [second, first], [first, second, first]]:
        data = project(
            job(),
            {},
            {
                "subcommand": "harbor_agent",
                "cases": [raw(process={"iterations": seq, "iterations_complete": True})],
            },
        )
        metric = data["process_metrics"]["selected"]["metrics"]["mean_output_tokens_per_iteration"]
        assert (
            metric["value"],
            metric["observed"],
            metric["expected"],
            metric["missing_reason"],
        ) == (None, 0, 1, "conflicting_round")
    assert (
        trial(raw(process={"iterations": [first, first], "iterations_complete": True}), "DeepSWE")[
            "iterations"
        ]
        == 1
    )


@pytest.mark.parametrize("bad", [True, False])
def test_split_conservation_and_native_coverage(bad):
    parts = {"think_tokens": 60 if bad else 50, "content_tokens": 28, "other_tokens": 2}
    case = raw(
        process=dict(
            **parts,
            iterations=[dict(id=1, output_tokens=80, **parts)],
            iterations_complete=True,
            total_tokens=500 if bad else 180,
        )
    )
    data = project(job(), {}, {"subcommand": "harbor_agent", "cases": [case]})
    d = data["process_metrics"]["selected"]["case_token_distribution"]
    assert d["output"]["value"] == 80 and d["input"]["value"] == 100
    assert d["total"]["observed"] == int(not bad)
    assert ("think" in d) == (not bad)
    row = case_page(data["process_cases"], "selected", "total", "desc", None, None)[0]
    assert row["round_coverage"]["observed"] == int(not bad)
    assert row["round_coverage"]["missing"] == ({"mismatch": 1} if bad else {})


def test_stage_conflict_and_immutable_plan():
    events = [{"sample_id": "a", "status": s} for s in ("succeeded", "timeout", "succeeded")]
    for seq in (events, events[::-1], [events[1], events[0]]):
        stage = {"planned_ids": ["a"], "status": "succeeded", "events": seq}
        data = stage_counts({"stages": {"inference": stage, "judging": stage}}, {"a", "b"})
        assert data["inference"]["total_count"] == 2 and data["judging"]["total_count"] == 1
        for part in data.values():
            assert part["finish_count"] == part["failed_count"] == 0 and part["status"] is None


def test_lookup_reads_only_matching_chunks(monkeypatch):
    records = []
    for i in range(1024):
        task = job()
        task["samples"][0]["sample_id"] = str(i)
        records.extend(
            project(task, {}, {"cases": [raw(case_id=str(i), input_tokens=i)]})["process_cases"]
        )
    chunks = list(process_chunks(records))
    lookup = list(lookup_chunks(chunks))
    section = {
        "process_lookup": [{"key": "index"}],
        "process_archives": [{"key": i} for i in range(len(chunks))],
    }
    fetched = []

    def read(settings, ref):
        fetched.append(ref.key)
        return json.loads(lookup[0] if ref.key == "index" else chunks[ref.key])

    monkeypatch.setattr(reports, "read_manifest", read)
    page, total = read_case_page(
        None, section, "cumulative", "input", "asc", 510, 620, "all", 2, 20
    )
    assert total == 110 and [r["value"] for r in page] == list(range(512, 532))
    assert fetched == ["index", 4] and "page" not in page[0]
    assert len(page[0]["usage"]["attempts"]) == 1


def test_required_judging_gate_preserves_grade_and_recovers():
    task = job()
    selection = {
        "dataset": "DeepSWE",
        "task_id": "a",
        "manifest_id": uuid4(),
        "compilation_id": uuid4(),
    }
    assert "required_for_gate" not in TaskInput(**selection).model_dump()
    assert TaskInput(**selection, required_for_gate=True).model_dump()["required_for_gate"]
    for fault in (True, False):
        case = (
            raw(status="failed", score=None, exception_type="VerifierTimeoutError")
            if fault
            else raw(score=0)
        )
        payload = canonical_manifest(
            {
                "schema_version": 1,
                "tool": "ais_bench",
                "subcommand": "harbor_agent",
                "case_count": 1,
                "cases": [case],
            }
        )
        base = scored_summary(payload, task)
        required = dict(task, required_for_gate=True)
        summary = scored_summary(payload, required)
        assert {**summary, "gate_status": base["gate_status"]} == base
        assembled = {"dataset_results": [{"dataset_key": task["dataset"], "summary": summary}]}
        assert report_gate(assembled, {"inputs": {"tasks": [required]}}) == (
            "PENDING" if fault else "not_applicable"
        )
        assert report_gate(assembled, {"inputs": {"tasks": [task]}}) == "not_applicable"


@pytest.mark.parametrize("reason", ["no_tokenizer", "redacted", "model_mismatch", "token_mismatch"])
def test_missing_reason_survives_partial_coverage(reason):
    first = {
        "id": 1,
        "think_verified": 3,
        "content_tokens": 1,
        "content_source": "estimated",
        "other_estimated": 0,
        "output_tokens": 4,
    }
    second = {"id": 2, "split_reason": reason, "output_tokens": 76}
    case = raw(process={"iterations": [first, second], "iterations_complete": True})
    data = project(job(), {}, {"subcommand": "harbor_agent", "cases": [case]})
    for scope in ("selected", "cumulative"):
        metrics = data["process_metrics"][scope]["metrics"]
        m = metrics["mean_content_tokens_per_iteration_estimated"]
        assert (m["value"], m["observed"], m["expected"], m["missing_reason"]) == (1, 1, 2, reason)
        (row,) = case_page(data["process_cases"], scope, "total", "desc", None, None)
        assert row["round_coverage"] == {"observed": 1, "expected": 2, "missing": {reason: 1}}
        assert row["usage"]["content"] is None


def test_required_single_gpqa_and_repeat_gate():
    frozen = {"inputs": {"tasks": [{"dataset": "GPQA", "required_for_gate": True}]}}
    assert report_gate({"gate_status": "not_applicable"}, frozen) == "not_applicable"
    assert report_gate({"gate_status": "PENDING"}, frozen) == "PENDING"
    frozen["inputs"]["tasks"].append(
        {"dataset": "GPQA", "repeat_index": 2, "required_for_gate": True}
    )
    results = [{"dataset_key": "GPQA", "summary": {"gate_status": "not_applicable"}}]
    assert report_gate({"dataset_results": results}, frozen) == "PENDING"
    results.append(dict(results[0], repeat_index=2))
    assert report_gate({"dataset_results": results}, frozen) == "not_applicable"
