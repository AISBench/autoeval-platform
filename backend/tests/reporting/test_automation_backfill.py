"""Offline AutomationBench job-output recovery, including redacted snapshots."""

import hashlib
import io
import json
from copy import deepcopy
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from autoeval.catalog.datasets import canonical_manifest, read_manifest
from autoeval.reporting import process_backfill
from autoeval.reporting.automation_backfill import enrich, trial_files
from autoeval.reporting.legacy_process import legacy_harbor
from autoeval.reporting.process_backfill import Supplements
from autoeval.reporting.process_metrics import project, trial
from autoeval_runtime.automation_events import parse_events, tokenizer_for

DATASET = "AutomationBench"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class Storage(dict):
    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self[Key])}


def encode(text, *, add_special_tokens):
    assert not add_special_tokens
    return NS(ids=text.split())


BINDING = ("model", "sha256-" + "d" * 64, NS(encode=encode))


def test_gateway_deployment_requires_frozen_route_and_consistent_requests(sample):
    model = "provider/model-v4.1"
    binding = (model, *BINDING[1:])
    config = "a" * 64
    start = {"kind": "running", "model": model, "config_sha256": config}
    request, reply, frozen = sample.events
    request["model"] = model
    reply["response"]["model"] = "model-v4-1-261214"
    second = deepcopy(reply)
    second["response"]["id"] = "second"
    events = [start, request, reply, deepcopy(request), second, frozen]
    for i, event in enumerate(events, 1):
        event.update(sequence=i, trial_id="id")
    completion = {
        "trial_id": "id",
        "model": model,
        "last_event_sequence": len(events),
        "config_sha256": config,
    }

    def parse(rows, token_binding=binding):
        raw = b"\n".join(canonical_manifest(row) for row in rows)
        return parse_events(raw, completion, token_binding)[0]

    proc = parse(events)
    assert proc["rule_version"] == "automationbench-route-v1"
    assert proc["content_tokens"] == 4
    for invalid in (None, BINDING):
        with pytest.raises(ValueError):
            parse(events, invalid)
    for index, field in [(0, "config_sha256"), (0, "model"), (1, "model"), (3, "model")]:
        damaged = deepcopy(events)
        del damaged[index][field]
        with pytest.raises(ValueError):
            parse(damaged)
    second["response"]["model"] = "model-v4-1-261215"
    with pytest.raises(ValueError):
        parse(events)
    for row in (reply, second):
        row["response"]["model"] = "unrelated-261214"
    with pytest.raises(ValueError):
        parse(events)


def test_reasoning_only_length_stop_preserves_partial_tool_usage(sample):
    request, reply, frozen = sample.events
    rows = []
    for index in range(7):
        response = deepcopy(reply)
        native = response["response"]
        native["id"] = f"r{index}"
        message = native["message"]
        message["content"] = None
        if index < 6:
            message.update(tool_calls=[{"id": f"tool{index}"}], finish_reason="tool_calls")
        else:
            message.update(
                reasoning_content="word " * 8192, finish_reason="length", is_truncated=True
            )
            native["usage"].update(completion_tokens=8192, reasoning_tokens=8192, total_tokens=8202)
        rows.extend((deepcopy(request), response))
    rows.append(frozen)
    for seq, row in enumerate(rows, 1):
        row["sequence"] = seq
    completion = {"trial_id": "id", "model": "model", "last_event_sequence": len(rows)}
    raw = b"\n".join(canonical_manifest(row) for row in rows)
    process, _ = parse_events(raw, completion, BINDING)
    turns = process["iterations"]
    assert len(turns) == 7
    assert all(row["content_tokens"] == 0 and row["other_estimated"] == 4 for row in turns[:6])
    last = turns[-1]
    assert last["output_tokens"] == last["reasoning_tokens"] == 8192
    assert last["finish_reason"] == process["generations"][-1]["finish_reason"] == "length"
    assert not last.keys() & {"content_tokens", "think_verified", "other_estimated"}
    assert not process.keys() & {"content_tokens", "reasoning_is_thinking", "other_tokens"}


@pytest.fixture
def sample():
    model = "model"
    agent = {
        "role": "assistant",
        "content": "short reply",
        "reasoning_content": "hidden",
        "is_truncated": False,
        "finish_reason": "stop",
    }
    response = {
        "id": "response",
        "message": agent,
        "model": model,
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "reasoning_tokens": 1,
            "total_tokens": 15,
        },
    }
    events = [
        {"kind": "model_request", "time": 1, "model": model, "prompt": "private"},
        {"kind": "model_response", "time": 3, "response": response},
        {"kind": "frozen"},
    ]
    for i, event in enumerate(events, 1):
        event.update(sequence=i, trial_id="id")
    native = {
        "task_name": "automationbench/case",
        "id": "id",
        "trial_name": "trial",
        "started_at": "2025-12-31T23:59:59Z",
        "finished_at": "2026-01-01T00:00:05Z",
        "agent_info": {"name": "automationbench-official"},
        "agent_result": {"n_input_tokens": None, "n_output_tokens": None},
        "verifier": {"started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:04Z"},
    }
    trace = {
        "session_id": "id",
        "agent": {"model_name": model},
        "steps": [{"source": "agent", "message": "short reply", "reasoning_content": "hidden"}],
    }
    case = {
        "case_id": "case",
        "attempt": 2,
        "status": "success",
        "trial_name": "trial",
        "finished_at": native["finished_at"],
        "input_tokens": 0,
        "output_tokens": 0,
        "harbor_artifact": {
            "files": {"result.json": json.dumps(native), "agent/trajectory.json": json.dumps(trace)}
        },
    }
    report = NS(run_id=uuid4(), created_at=2)
    child = str(uuid4())
    return NS(
        report=report,
        child=child,
        case=case,
        events=events,
        rollout={
            "metadata": {"model": model},
            "outputs": [
                {
                    "completion": [deepcopy(agent)],
                    "num_turns": 1,
                    "token_usage": {"input_tokens": 10, "output_tokens": 5},
                    "is_completed": True,
                }
            ],
        },
        store=Supplements(NS(s3_bucket="bucket"), Storage(), False),
    )


def archive(s, *, redacted=False, inline=False, wrong_hash=False):
    prefix = f"job-outputs/{s.report.run_id}/{s.child}"
    folder = "output/results/automationbench/details/trial/agent/"

    def file(name, raw, original_size=None):
        size = original_size or len(raw)
        if inline or name == "completion.json":
            return {"path": folder + name, "size": size, "end": size, "content": raw.decode()}
        sha = digest(raw)
        s.store.client[f"{prefix}/files/{sha}"] = raw
        return {
            "path": folder + name,
            "size": size,
            "state": "stored",
            "file_size": len(raw),
            "file_binary": False,
            "file_sha256": sha,
        }

    original = b"\n".join(canonical_manifest(e) for e in s.events)
    stored = original.replace(b"private", b"[REDACTED]") if redacted else original
    completion = {
        "schema_version": "1.0",
        "trial_id": "id",
        "model": "model",
        "termination": "completed",
        "last_event_sequence": len(s.events),
        "files": {"events.jsonl": "a" * 64 if wrong_hash else digest(original)},
    }
    files = [
        file("events.jsonl", stored, len(original)),
        file("completion.json", canonical_manifest(completion)),
        file("rollout.json", canonical_manifest(s.rollout)),
    ]
    doc = canonical_manifest({"run_id": str(s.report.run_id), "child_id": s.child, "files": files})
    key = f"{prefix}/{digest(doc)}.json"
    s.store.client[key] = doc
    return NS(
        run_id=s.report.run_id,
        created_at=1,
        collection_key="job-outputs:" + s.child,
        sha256=digest(doc),
        object_key=key,
    )


def recover(s, artifacts, binding=BINDING):
    case = legacy_harbor(s.case, DATASET)
    matches = trial_files(
        s.report, artifacts, lambda a: read_manifest(s.store.settings, a, client=s.store.client)
    )
    proofs = []
    enriched = enrich(s.store, case, matches, proofs, binding)
    return enriched, proofs


@pytest.mark.parametrize("redacted,inline", [(False, False), (False, True), (True, False)])
def test_recover_complete_group_without_replacing_scores(sample, redacted, inline):
    original = deepcopy(sample.case)
    row, proofs = recover(sample, [archive(sample, redacted=redacted, inline=inline)])
    assert original == sample.case
    (proof,) = proofs
    assert proof["verification"] == ("redacted" if redacted else "original")
    assert (proof["original_events_sha256"] != proof["events_sha256"]) == redacted
    t = trial(row, DATASET)
    assert t["generated"] == 1 and t["truncated"] == 0 and t["iterations"] == 1
    assert t["judging"] == 4 and t["inference"] == 2
    assert t["usage"]["total"] == 15
    assert (t["usage"]["think"], t["usage"]["content"], t["usage"]["other"]) == (1, 2, 2)
    assert t["sources"] == {"think": "native", "content": "estimated", "other": "estimated"}
    task = {"dataset": DATASET, "samples": [{"sample_id": "case"}]}
    prior = {"case_id": "case", "attempt": 1, "status": "failed"}
    result = project(
        task, {"accuracy": 100}, {"cases": [row], "subcommand": "harbor_agent"}, [prior]
    )
    metrics = result["process_metrics"]
    assert metrics["metrics"]["accuracy"]["value"] == 100
    assert (
        metrics["selected"]["metrics"]["mean_content_tokens_per_iteration_estimated"]["value"] == 2
    )
    assert metrics["cumulative"]["metrics"]["mean_total_tokens_per_case"]["value"] is None
    assert metrics["selected"]["metrics"]["mean_total_tokens_per_case"]["value"] == 15
    for text in ("private", "hidden", "short reply", "[REDACTED]"):
        assert text not in json.dumps([result, proofs])


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_hash",
        "object",
        "manifest",
        "different_run",
        "late",
        "repeated",
        "sequence",
        "missing_request",
        "response_id",
        "missing_freeze",
        "mismatched_trial",
        "model",
        "usage",
        "native_case",
        "redacted_inline",
        "redacted_response",
        "rollout",
        "reply",
        "trace",
        "missing_file",
    ],
)
def test_reject_unverified_logs_keep_independent_observations(sample, fault):
    s = sample
    response = s.events[1]["response"]
    if fault == "sequence":
        s.events[1]["sequence"] = 1
    if fault == "missing_request":
        s.events[0]["kind"] = "tool_result"
    if fault == "response_id":
        s.events[2:2] = deepcopy(s.events[:2])
        for i, event in enumerate(s.events, 1):
            event["sequence"] = i
    if fault == "missing_freeze":
        s.events.pop()
    if fault == "mismatched_trial":
        s.events[1]["trial_id"] = "elsewhere"
    if fault == "model":
        response["model"] = "other"
    if fault == "usage":
        response["usage"]["total_tokens"] = 999
    if fault == "native_case":
        s.case["case_id"] = "other"
    if fault == "rollout":
        s.rollout["outputs"][0]["token_usage"]["output_tokens"] = 6
    if fault == "reply":
        s.rollout["outputs"][0]["completion"][0]["content"] = "changed"
    if fault == "trace":
        s.case["harbor_artifact"]["files"]["agent/trajectory.json"] = "{}"
    if fault == "redacted_response":
        response["message"]["content"] = "private"
    artifact = archive(
        s,
        redacted=fault in ("rollout", "reply", "trace", "redacted_response", "redacted_inline"),
        inline=fault == "redacted_inline",
        wrong_hash=fault == "wrong_hash",
    )
    if fault == "manifest":
        s.store.client[artifact.object_key] += b" "
    if fault == "object":
        s.store.client[next(iter(s.store.client))] += b" "
    if fault == "missing_file":
        s.store.client.pop(next(iter(s.store.client)))
    if fault == "different_run":
        artifact.run_id = uuid4()
    if fault == "late":
        artifact.created_at = 3
    row, proofs = recover(s, [artifact] * (2 if fault == "repeated" else 1))
    assert not proofs and row == legacy_harbor(s.case, DATASET)
    assert row.get("input_tokens") is None


def test_partial_usage_and_unmatched_tokenizer_do_not_invent_counts(sample):
    sample.events[1]["response"]["message"].update(finish_reason="length", is_truncated=True)
    row, _ = recover(sample, [archive(sample)], binding=None)
    t = trial(row, DATASET)
    assert t["truncated"] == 1 and t["usage"]["reasoning"] == 1
    assert t["usage"]["think"] is None and t["usage"]["content"] is None
    assert t["usage"]["total"] == 15
    usage = sample.events[1]["response"]["usage"]
    usage.pop("completion_tokens")
    usage["prompt_tokens"] = 0
    row, _ = recover(sample, [archive(sample)])
    t = trial(row, DATASET)
    assert t["usage"]["input"] == 0 and t["usage"]["total"] is None


def test_wrong_tokenizer_hash_rejected_before_reading_reports(tmp_path):
    path = tmp_path / "tokenizer.json"
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        tokenizer_for("model", "0" * 64, path)


@pytest.mark.parametrize("redacted", [True, False])
@pytest.mark.parametrize("command", ["harbor_agent", "pier_agent"])
def test_build_supplement_only_for_missing_metrics(sample, monkeypatch, redacted, command):
    sample.case["attempt"] = 1
    if command == "pier_agent":
        # Only the legacy Harbor exporter used zero for missing counters.
        sample.case.update(input_tokens=None, output_tokens=None)
    task = {"dataset": DATASET, "samples": [{"sample_id": "case"}]}
    frozen = {"inputs": {"tasks": [task]}}
    snapshot = NS(canonical_body=frozen, sha256=process_backfill.checksum(frozen))
    raw = canonical_manifest({"cases": [sample.case], "subcommand": command})
    sample.store.client["cases"] = raw
    dataset = {
        "dataset_key": DATASET,
        "summary": {"accuracy": 100},
        "archive": {"object_key": "cases", "sha256": digest(raw)},
    }
    body = {"schema_version": "task-report.v2", "datasets": [dataset]}
    monkeypatch.setattr(
        process_backfill, "verify_report_body_sync", lambda *a, **kw: ("verified", body)
    )
    args = sample.store, (sample.report, None, snapshot), [], [archive(sample, redacted=redacted)]
    reason, entries = process_backfill.build(*args, tokenizer=BINDING)
    assert reason == "projected" and sample.store.created == 0
    entry = entries["1:AutomationBench"]
    assert entry["automation_evidence"][0]["verification"] == (
        "redacted" if redacted else "original"
    )
    for scope in ("selected", "cumulative"):
        metrics = entry["process_metrics"][scope]["metrics"]
        assert metrics["mean_total_tokens_per_case"]["value"] == 15
    assert (reason, entries) == process_backfill.build(*args, tokenizer=BINDING)
    dataset["process_metrics"] = {"preserve": True}
    assert process_backfill.build(*args, tokenizer=BINDING) == ("no_eligible_cases", {})


def test_other_model_cannot_supply_split_estimates(sample):
    binding = ("different", *BINDING[1:])
    row, _ = recover(sample, [archive(sample)], binding=binding)
    usage = trial(row, DATASET)["usage"]
    assert usage["total"] == 15 and usage["reasoning"] == 1
    assert all(usage[key] is None for key in ("think", "content", "other"))


def on_disk(sample, root):
    folder = root / "trial"
    agent = folder / "agent"
    agent.mkdir(parents=True)
    native = sample.case["harbor_artifact"]["files"]["result.json"]
    (folder / "result.json").write_text(native)
    artifact = archive(sample, inline=True)
    for entry in json.loads(sample.store.client[artifact.object_key])["files"]:
        (agent / entry["path"].rsplit("/", 1)[-1]).write_bytes(entry["content"].encode())
    return agent


@pytest.mark.parametrize(
    "fault",
    ["none", "hash", "trial", "unsealed", "native", "partial", "flag", "model", "duplicate"],
)
@pytest.mark.parametrize("command", ["harbor_agent", "pier_agent"])
def test_executor_enriches_before_preview_redaction(sample, tmp_path, monkeypatch, fault, command):
    from autoeval_runtime import automation_events, planning_runtime

    monkeypatch.setattr(automation_events, "configured_tokenizer", lambda: BINDING)
    response = sample.events[1]["response"]
    if fault == "partial":
        response["usage"].pop("completion_tokens")
        response["usage"]["prompt_tokens"] = 0
    if fault == "unsealed":
        sample.events.pop()
    if fault == "model":
        response["model"] = "other"
    if fault == "flag":
        response["message"]["is_truncated"] = True
    folder = on_disk(sample, tmp_path)
    case = dict(sample.case, trial_dir="trial", score=1)
    if command == "pier_agent":
        case.update(input_tokens=None, output_tokens=None)
    if fault == "hash":
        (folder / "events.jsonl").write_bytes(b"bad")
    if fault == "duplicate":
        (folder.parent / "completion.json").write_bytes(b"{}")
    if fault == "trial":
        case["trial_name"] = "wrong"
    if fault == "native":
        case["input_tokens"] = 777
    result = {"subcommand": command, "cases": [case]}
    planning_runtime.attach_harbor_evidence(tmp_path, result, 100000, include_trajectories=False)
    assert case["score"] == 1
    if fault == "trial":
        assert not case.get("process")
        return
    t = trial(case, DATASET)
    assert t["judging"] == 4
    assert not any(s in json.dumps(case["process"]) for s in ("private", "hidden", "short reply"))
    if fault in ("none", "flag"):
        assert case["input_tokens"] == 10 and case["output_tokens"] == 5
        assert t["usage"]["content"] == 2 and t["iterations"] == 1 and t["inference"] == 2
        assert t["generated"] == (None if fault == "flag" else 1)
        if fault == "none":
            prior = deepcopy(case)
            planning_runtime.attach_harbor_evidence(tmp_path, result, 100000)
            assert case == prior
            (artifact,) = planning_runtime.collect_terminal_harbor_trials(tmp_path, None)
            assert artifact["process"] == case["process"]
    elif fault == "partial":
        assert (
            case["input_tokens"] == 0
            and case["output_tokens"] is None
            and t["usage"]["total"] is None
        )
    else:
        assert "events_sha256" not in case["process"]
        assert case["input_tokens"] == (777 if fault == "native" else None)
        assert case["output_tokens"] is None


@pytest.mark.parametrize("redacted", [False, True])
@pytest.mark.parametrize("prior", ["none", "verified", "conflict"])
@pytest.mark.parametrize("command", ["harbor_agent", "pier_agent"])
async def test_automatic_publication_without_backfill(
    sample, redacted, prior, monkeypatch, command
):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from autoeval.reporting import automation_projection as ap

    item = archive(sample, redacted=redacted)
    item.created_at = datetime.now(UTC)
    store = sample.store.client
    store.close = lambda: None
    monkeypatch.setattr(ap, "storage", lambda settings: store)
    monkeypatch.setattr(ap, "configured_tokenizer", lambda: BINDING)
    case = sample.case
    if command == "pier_agent":
        case.update(input_tokens=None, output_tokens=None)
    if prior != "none":
        case, _ = recover(sample, [archive(sample)], binding=None)
        case["process"]["inference_seconds"] = 10
        if prior == "conflict":
            case["process"]["events_sha256"] = "0" * 64
    session = NS(scalars=AsyncMock(return_value=[item]))
    body = {"cases": [case], "subcommand": command}
    original = deepcopy(body)
    task = {"dataset": DATASET, "samples": [{"sample_id": "case"}]}
    group = await ap.project_for_report(
        session,
        sample.store.settings,
        sample.report.run_id,
        task,
        {"accuracy": 100},
        body,
        [{"case_id": "case", "attempt": 1, "status": "failed"}],
    )
    assert body == original
    row = group["process_cases"][0]
    assert row["selected"]["total"] == 15 and row["cumulative"]["total"] is None
    assert row["selected"]["content"] == (None if prior == "conflict" else 2)
    attempt = row["selected"]["attempts"][0]
    assert attempt["inference"] == (2 if prior == "none" else 10)
    assert row["iterations"] == 1 and row["truncated"] is False
    assert all(s not in json.dumps(group) for s in ("hidden", "short reply", "private"))


def test_worker_bundle_includes_standalone_reader(tmp_path):
    import subprocess
    import sys

    from autoeval.planning.planning_transport import runtime_files

    files = runtime_files()
    for name in ("automation_events.py", "process_counts.py"):
        (tmp_path / name).write_bytes(files[name])
    subprocess.run(
        [sys.executable, "-c", "from automation_events import live_fields"],
        cwd=tmp_path,
        check=True,
    )


def test_official_observer_does_not_require_candidate_image():
    from autoeval_runtime import planning_runtime as rt

    config = {
        "subcommand": "harbor_agent",
        "params": {
            "agent_import_path": "automationbench_adapter.agent:AutomationBenchOfficialAgent"
        },
    }
    assert rt.observe_process(rt.ADAPTOR_REVISION, config)
    assert rt.observe_process(rt.ADAPTOR_REVISION, dict(config, params={}))
    assert rt.observe_process(rt.PIER_ADAPTOR, dict(config, subcommand="pier_agent"))
    assert all(rt.observe_process(r, dict(config, params={})) for r in rt.PROCESS_ADAPTORS)


async def test_no_job_archive_and_no_tokenizer_keep_real_zero(sample, monkeypatch):
    from unittest.mock import AsyncMock

    from autoeval.reporting import automation_projection as ap

    monkeypatch.setattr(ap, "configured_tokenizer", lambda: None)
    files = sample.case["harbor_artifact"]["files"]
    native = json.loads(files["result.json"])
    native["agent_result"]["n_output_tokens"] = 0
    files["result.json"] = json.dumps(native)
    result = await ap.project_for_report(
        NS(scalars=AsyncMock(return_value=[])),
        None,
        sample.report.run_id,
        {"dataset": DATASET, "samples": [{"sample_id": "case"}]},
        {"accuracy": 100},
        {"cases": [sample.case], "subcommand": "harbor_agent"},
    )
    usage = result["process_cases"][0]["selected"]
    assert usage["input"] is None and usage["output"] == 0 and usage["total"] is None


def test_runtime_without_tokenizer_still_observes_counts(sample, tmp_path, monkeypatch):
    from autoeval_runtime import automation_events as ae
    from autoeval_runtime.planning_runtime import attach_harbor_evidence

    monkeypatch.setenv("AE_PROCESS_TOKENIZER_JSON", str(tmp_path / "missing.json"))
    monkeypatch.setenv("AE_PROCESS_TOKENIZER_MODEL", "model")
    monkeypatch.setenv("AE_PROCESS_TOKENIZER_VERSION", "sha256-" + "a" * 64)
    assert ae.configured_tokenizer() is None
    on_disk(sample, tmp_path)
    case = dict(sample.case, trial_dir="trial")
    attach_harbor_evidence(tmp_path, {"cases": [case]}, 100000)
    t = trial(case, DATASET)
    assert t["usage"]["total"] == 15 and t["usage"]["reasoning"] == 1
    assert t["usage"]["content"] is None and t["generated"] == 1
    assert t["inference"] == 2 and t["judging"] == 4


@pytest.mark.parametrize("state", ["bound", "unavailable", "mismatch", "unbound"])
async def test_managed_projection_does_not_use_executor_or_global_estimates(
    sample, state, monkeypatch
):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from autoeval.reporting import automation_projection as ap

    item = archive(sample)
    item.created_at = datetime.now(UTC)
    store = sample.store.client
    store.close = lambda: None
    monkeypatch.setattr(ap, "storage", lambda settings: store)
    monkeypatch.setattr(ap, "configured_tokenizer", lambda: pytest.fail("global fallback"))
    case, _ = recover(sample, [archive(sample)])
    assert case["process"]["content_tokens"] == 2
    expected = "sha256-" + "b" * 64
    model = "other" if state == "mismatch" else "model"
    binding = None if state == "unavailable" else (model, expected, BINDING[2])
    monkeypatch.setattr(ap, "load_frozen", lambda *_: binding)
    ref = None if state == "unbound" else {"sha256": "b" * 64}
    original = deepcopy(case)
    group = await ap.project_for_report(
        NS(scalars=AsyncMock(return_value=[item])),
        sample.store.settings,
        sample.report.run_id,
        {"dataset": DATASET, "samples": [{"sample_id": "case"}]},
        {"accuracy": 100},
        {"cases": [case], "subcommand": "harbor_agent"},
        frozen={"process_tokenizer": ref},
    )
    assert case == original
    row = group["process_cases"][0]["selected"]
    assert row["total"] == 15
    assert row["content"] == (2 if state == "bound" else None)
    assert row["attempts"][0].get("tokenizer_version") == (expected if state == "bound" else None)
    assert (
        group["process_metrics"].get("tokenizer_status")
        == {
            "bound": "used",
            "unavailable": "unavailable",
            "mismatch": "insufficient_evidence",
            "unbound": None,
        }[state]
    )


def test_retry_ignores_unrelated_estimates_but_preserves_native_usage(sample):
    from autoeval.reporting.automation_projection import _pinned_case, _pinned_history

    case, _ = recover(sample, [archive(sample)])
    old = trial(case, DATASET)
    history = {"archived_trial": old}
    assert _pinned_history(history, BINDING[1]) is history
    clean = _pinned_history(history, None)["archived_trial"]
    assert clean["usage"]["content"] is None and clean["usage"]["other"] is None
    assert clean["usage"]["think"] == old["usage"]["reasoning"]
    assert clean["rounds"][0]["content_estimated"] is None
    assert old["usage"]["content"] == 2
    assert trial(_pinned_case(case, None), DATASET)["usage"] == clean["usage"]


def test_pre_mask_resolves_adapter_observation_without_split(tmp_path, sample, monkeypatch):
    from autoeval_runtime import automation_events, planning_runtime
    from autoeval_runtime.debug_files import redact_json

    folder = on_disk(sample, tmp_path)
    case = dict(sample.case, trial_dir="trial", input_tokens=None, output_tokens=None)
    result = {"cases": [case], "subcommand": "harbor_agent"}
    monkeypatch.setattr(automation_events, "configured_tokenizer", lambda: None)
    planning_runtime.attach_harbor_evidence(tmp_path, result, 100000)
    sha = case["process"]["events_sha256"]
    assert "content_tokens" not in case["process"]
    monkeypatch.setattr(automation_events, "configured_tokenizer", lambda: BINDING)
    planning_runtime.attach_harbor_evidence(tmp_path, result, 100000)
    path = folder / "events.jsonl"
    assert b"[REDACTED]" in redact_json(path.read_bytes(), path.name, ("hidden",))
    proc = case["process"]
    assert proc["events_sha256"] == sha and proc["reasoning_is_thinking"]
    assert proc["content_tokens"] == 2 and proc["other_tokens"] == 2
    assert "hidden" not in json.dumps(proc)


def test_pier_live_zero_is_not_an_absent_counter(sample, tmp_path):
    from autoeval_runtime import planning_runtime

    on_disk(sample, tmp_path)
    case = dict(sample.case, trial_dir="trial", input_tokens=0, output_tokens=None, score=0)
    result = {"subcommand": "pier_agent", "cases": [case]}
    planning_runtime.attach_harbor_evidence(tmp_path, result, 100000)
    assert case["input_tokens"] == 0 and case["score"] == 0
    assert "events_sha256" not in case["process"]
    assert case["process"]["judging_seconds"] == 4


@pytest.mark.parametrize(
    "fault", [None, "audit", "trial", "sequence", "missing", "status", "zero", "duplicate"]
)
def test_pier_budget_failure_preserves_only_audited_usage(sample, tmp_path, monkeypatch, fault):
    from autoeval_runtime import automation_events as ae

    monkeypatch.setattr(ae, "configured_tokenizer", lambda: BINDING)
    directory = tmp_path / "trial"
    folder = directory / "agent"
    folder.mkdir(parents=True)
    native = json.loads(sample.case["harbor_artifact"]["files"]["result.json"])
    native["exception_info"] = {"exception_type": "RuntimeError"}
    native.pop("verifier")
    if fault == "zero":
        native["agent_result"]["n_input_tokens"] = 0
    request, response, _ = sample.events
    events = [
        {"kind": "running", "model": "model"},
        request,
        response,
        dict(request),
        {"kind": "infra_error", "error_type": "RuntimeError"},
    ]
    for i, event in enumerate(events, 1):
        event.update(sequence=i, trial_id="id")
    if fault == "trial":
        events[-1]["trial_id"] = "other"
    if fault == "sequence":
        events[-1]["sequence"] = 9
    audit = [
        {"event": "request", "number": 1, "model": "model"},
        {"event": "response", "number": 1, "status": 500 if fault == "status" else 200},
        {"event": "blocked", "reason": "request_budget" if fault != "audit" else "duplicate"},
    ]
    if fault == "duplicate":
        audit.insert(1, audit[0])
    for name, records in [("events", events), ("budget-audit", audit)]:
        if fault != "missing" or name == "events":
            (folder / (name + ".jsonl")).write_text(chr(10).join(map(json.dumps, records)))
    case = dict(sample.case, status="failed", score=None)
    case.update(ae.live_fields(directory, case, json.dumps(native), legacy_zeros=False))
    assert case["status"] == "failed" and case["score"] is None
    if fault:
        assert case["input_tokens"] == (0 if fault == "zero" else None)
        assert case["output_tokens"] is None
        assert not case.get("process")
    else:
        assert (case["input_tokens"], case["output_tokens"]) == (10, 5)
        assert len(case["process"]["generations"]) == 1
        assert case["process"]["content_tokens"] == 2
        assert not any(
            s in json.dumps(case["process"]) for s in ("private", "hidden", "short reply")
        )
