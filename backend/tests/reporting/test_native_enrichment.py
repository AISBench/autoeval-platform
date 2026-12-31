import hashlib
import json
import runpy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.evaluation.output_downloads import structured_file
from autoeval.reporting.backfill_audit import differences
from autoeval.reporting.process_metrics import project
from autoeval.reporting.reports import case_page
from autoeval_runtime.debug_files import redact_json
from autoeval_runtime.mini_events import live_mini, parse_mini
from autoeval_runtime.native_predictions import prediction_process


def test_replay_keeps_pre_redaction_splits_without_spurious_failure():
    from autoeval_runtime.mini_events import combine

    raw, trajectory = sample()
    native = parse_mini(json.dumps(raw).encode(), trajectory, binding())
    raw["messages"][0]["extra"]["response"]["choices"][0]["message"]["reasoning_content"] = (
        "[REDACTED]"
    )
    masked = parse_mini(json.dumps(raw).encode(), trajectory, binding())
    assert masked["iterations"][0]["split_reason"] == "redacted"
    restored = combine({"process": native}, masked)["process"]["iterations"][0]
    assert "split_reason" not in restored
    assert restored["think_verified"] == 3


def test_mini_judging_time_is_independent_of_existing_token_evidence():
    from autoeval.reporting.process_metrics import trial

    times = [f"2026-12-25T01:02:0{i}Z" for i in range(4)]
    native = {
        "trial_name": "trial",
        "task_name": "datacurve/x",
        "started_at": times[0],
        "finished_at": times[3],
        "verifier": {"started_at": times[1], "finished_at": times[2]},
    }
    case = {
        "case_id": "x",
        "trial_name": "trial",
        "attempt": 1,
        "finished_at": times[3],
        "process": {"reasoning_tokens": 12},
    }

    def read():
        case["harbor_artifact"] = {"files": {"result.json": json.dumps(native)}}
        return trial(case, "DeepSWE")["judging"]

    assert read() == 1
    case["process"]["judging_seconds"] = 0
    assert read() == 0
    del case["process"]["judging_seconds"]
    native["task_name"] = "other"
    assert read() is None
    native["task_name"] = "datacurve/x"
    native["verifier"]["finished_at"] = times[0]
    assert read() is None
    native["verifier"]["finished_at"] = times[1]
    assert read() == 0


def test_pier_archive_recovers_only_verified_workspace_pair(monkeypatch):
    from autoeval.evaluation import workspace_archive
    from autoeval.reporting.native_observations import mini_case

    job = SimpleNamespace(
        id="child",
        run_id="run",
        workspace_sha256="f" * 64,
        payload={
            "dataset": "DeepSWE",
            "samples": [{"sample_id": "x"}],
            "compilation": {"config": {"subcommand": "pier_agent"}},
        },
    )
    native = {
        "trial_name": "trial",
        "task_name": "datacurve/x",
        "finished_at": "t",
        "exception_info": {"exception_type": "PermissionError"},
    }
    case = {
        "case_id": "x",
        "dataset": "DeepSWE",
        "trial_name": "trial",
        "attempt": 1,
        "exception_type": "PermissionError",
        "status": "failed",
        "finished_at": "t",
        "harbor_artifact": {"files": {"result.json": json.dumps(native)}},
    }
    blobs, files, entries = {}, {}, []
    for filename, data in zip(
        ("mini-swe-agent.trajectory.json", "trajectory.json"), sample(), strict=True
    ):
        path = "output/job/trial/agent/" + filename
        raw = json.dumps(data).encode()
        sha = hashlib.sha256(raw).hexdigest()
        blobs["workspaces/run/child/" + sha] = raw
        entries.append({"path": path, "size": len(raw), "state": "protected"})
        files[path] = {"size": len(raw), "sha256": sha}
    monkeypatch.setattr(
        workspace_archive, "load_index", lambda *_: {"files": files, "payload": job.payload}
    )
    client = SimpleNamespace(get_object=lambda **kw: {"Body": BytesIO(blobs[kw["Key"]])})
    store = SimpleNamespace(settings=SimpleNamespace(s3_bucket="b"), client=client)
    index = {"trial": [("job-outputs/run/child", entries[0], entries[1:], "a" * 64)]}
    proofs = []

    def read():
        return mini_case(store, case, index, proofs, binding(), workspaces={"child": job})

    result = read()
    assert result["status"] == "failed" and result["process"]["reasoning_tokens"] == 6
    assert proofs[0]["workspace_sha256"] == job.workspace_sha256
    assert "reasoning_content" not in json.dumps(result)
    assert mini_case(store, case, index, [], binding()) is case
    assert read()["process"]["iterations_complete"]
    job.run_id = "different"
    assert read() is case
    job.run_id = "run"
    entries[0]["preview_error"] = "invalid_json"
    assert read() is case
    entries[0].pop("preview_error")
    blobs[next(iter(blobs))] += b"x"
    assert read() is case


from autoeval_runtime.process_observer import attach_timings, observe_completions


def sample(n=2):
    steps = []
    messages = []
    for i in range(n):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 8,
            "completion_tokens_details": {"reasoning_tokens": 3},
        }
        msg = {
            "role": "assistant",
            "content": "ok",
            "reasoning_content": "abc",
            "tool_calls": [{"id": str(i)}],
        }
        response = {
            "id": f"private-{i}",
            "model": "m",
            "duration_ms": 12,
            "usage": usage,
            "choices": [{"message": msg, "finish_reason": "tool_calls"}],
        }
        messages.append({"role": "assistant", "extra": {"response": response}})
        steps.append(
            {
                "source": "agent",
                "message": "ok",
                "step_id": i,
                "tool_calls": [{"tool_call_id": str(i)}],
                "metrics": {**usage, "extra": usage},
            }
        )
    return {"messages": messages}, {
        "steps": steps,
        "agent": {"model_name": "m"},
        "final_metrics": {"total_steps": n},
    }


def binding():
    return (
        "m",
        "sha256-" + "a" * 64,
        SimpleNamespace(encode=lambda s, **kwargs: SimpleNamespace(ids=list(s))),
    )


def test_installed_mini_times_only_the_matched_request(monkeypatch):
    install = runpy.run_path(
        str(Path(__file__).parents[3] / "deploy/executors/deepswe/native/mini_timing.py")
    )["install"]
    raw, trajectory = sample(1)
    response = raw["messages"][0]["extra"]["response"]
    del response["duration_ms"]

    class Model:
        def _query(self):
            return response.copy()

        def query(self, mode="single"):
            copy = self._query()
            if mode == "retry":
                self._query()
            if mode == "wrong":
                copy["id"] = "other"
            return {"role": "assistant", "extra": {"response": copy}}

    clock = iter(range(10))
    monkeypatch.setitem(install.__globals__, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    install(Model)
    install(Model)
    raw["messages"] = [Model().query()]
    proc = parse_mini(json.dumps(raw).encode(), trajectory, binding())
    assert proc["inference_seconds"] == proc["iterations"][0]["inference_seconds"] == 1
    for mode in ("retry", "wrong"):
        assert "duration_ms" not in Model().query(mode)["extra"]["response"]
    response["duration_ms"] = 0
    assert Model().query()["extra"]["response"]["duration_ms"] == 0


def test_mini_gateway_checks_both_request_identities_and_per_turn_counts():
    data, tr = sample()
    route = "openai/provider/route"
    tr["agent"]["model_name"] = route
    pinned = ("provider/route", *binding()[1:])
    with pytest.raises(ValueError):
        parse_mini(json.dumps(data).encode(), tr, pinned)
    data["info"] = {"config": {"model": {"model_name": route}}}
    raw = json.dumps(data).encode()
    assert parse_mini(raw, tr, pinned)["rule_version"] == "mini-route-v1"
    assert parse_mini(raw, tr, pinned)["content_tokens"] == 4
    with pytest.raises(ValueError):
        parse_mini(raw, tr, binding())
    second = data["messages"][1]["extra"]["response"]
    second["choices"][0]["message"]["reasoning_content"] = "longer"
    proc = parse_mini(json.dumps(data).encode(), tr, pinned)
    assert proc["iterations"][1]["split_reason"] == "token_mismatch"
    assert "content_tokens" not in proc
    second["model"] = "another-deployment"
    with pytest.raises(ValueError):
        parse_mini(json.dumps(data).encode(), tr, pinned)


@pytest.mark.parametrize("command", ["harbor_agent", "pier_agent"])
def test_agent_partial_coverage(command, tmp_path):
    data, tr = sample()
    data["messages"][1]["extra"]["response"]["choices"][0]["message"]["reasoning_content"] = (
        "[REDACTED]"
    )
    path = tmp_path / "agent"
    path.mkdir()
    (path / "trajectory.json").write_text(json.dumps(tr))
    (path / "mini-swe-agent.trajectory.json").write_text(json.dumps(data))
    case = {"case_id": "x", "status": "success", "attempt": 1}
    case.update(live_mini(tmp_path, case, binding()))
    task = {"dataset": "DeepSWE", "samples": [{"sample_id": "x"}]}
    view = project(task, {}, {"cases": [case], "subcommand": command})
    m = view["process_metrics"]
    assert m["agent"] and m["metrics"]["truncated_case_rate"]["value"] == 0
    for scope in ("selected", "cumulative"):
        section = m[scope]
        assert "content_estimated" not in section["case_token_distribution"]
        (row,) = case_page(view["process_cases"], scope, "total", "desc", None, None)
        assert row["round_coverage"] == {"observed": 1, "expected": 2, "missing": {"redacted": 1}}
        assert row["usage"]["reasoning"] == 6 and row["usage"]["think"] is None
        for key in (
            "content_tokens_per_iteration_estimated",
            "think_tokens_per_iteration_verified",
            "other_tokens_per_iteration_estimated",
        ):
            metric = section["metrics"]["mean_" + key]
            assert (metric["observed"], metric["expected"]) == (1, 2)


def test_duplicate_or_damaged_recovery():
    data, tr = sample()
    raw = json.dumps(data, indent=2).encode()[:-1] + b"[REDACTED]"
    assert parse_mini(raw, tr, recover=True)["rule_version"] == "mini-recovered-v1"
    with pytest.raises(ValueError):
        parse_mini(raw.replace(b"private-0", b"private-1"), tr, recover=True)
    with pytest.raises(ValueError):
        parse_mini(raw.replace(b'"prompt_tokens": 100', b'"prompt_tokens": 42'), tr, recover=True)


def test_aisbench_channel_separator_requires_independent_content_and_native_count():
    tokenizer = SimpleNamespace(encode=lambda s, **kw: SimpleNamespace(ids=list(s)))
    item = {
        "uuid": "id",
        "data_abbr": "example",
        "success": True,
        "prediction": "abc</think>xy",
        "content": "xy",
        "reasoning_tokens": 3,
        "output_tokens": 6,
    }

    def process(**changes):
        return prediction_process({**item, **changes}, ("m", "sha256-test", tokenizer), "m")

    result = process()
    assert [result[k + "_tokens"] for k in ("think", "content", "other")] == [3, 2, 1]
    assert result["rule_version"] == "channels-v1"
    for change in (
        {"reasoning_tokens": 2},
        {"content": "y"},
        {"content": None},
        {"success": False},
        {"model": "other"},
        {"prediction": "<think>abc</think>xy"},
        {"output_tokens": 4},
        {"prediction": "abc</think>xy</think>xy"},
        {"prediction": "[REDACTED]</think>xy"},
    ):
        assert "content_tokens" not in process(**change)


@pytest.mark.parametrize(
    "text,ok",
    [
        ("<Think>\na</think>b<THINK></think>", True),
        ("<think>a<think>b</think>", False),
        ("<think>broken", False),
        ("<think>x</thinking>", False),
    ],
)
def test_prediction_offsets_and_native_multimodal(text, ok):
    tokenizer = SimpleNamespace(
        encode=lambda t, **kwargs: SimpleNamespace(offsets=[(i, i + 1) for i in range(len(t))])
    )
    item = {
        "uuid": "a",
        "finish_reason": "stop",
        "answer_fragments": [text[:5], text[5:]],
        "output_tokens": len(text),
        "inference_seconds": 0,
    }
    proc = prediction_process(item, ("m", "sha256-test", tokenizer), "m")
    assert ("content_tokens" in proc) == ok
    assert "input_tokens" not in proc and proc["inference_seconds"] == 0
    assert "answer_fragments" not in proc and proc["generations_complete"]
    assert "content_tokens" not in prediction_process(
        item, ("wrong", "sha256-test", tokenizer), "m"
    )


def test_structured_protection():
    payload = {
        "s": 'quoted "nested"\nmessage',
        "x": [{"api_key": "private", "quoted": "literal"}],
        "answer": "Bearer verySecret",
    }
    raw = (json.dumps(payload).replace("api_key", "api\\u005fkey") + "\n").encode()
    saved = structured_file(BytesIO(raw * 2), "events.jsonl", ["literal"])
    assert saved["original_sha256"] == hashlib.sha256(raw * 2).hexdigest()
    with saved["stream"] as f:
        items = f.read().splitlines()
    assert len(items) == 2 and json.loads(items[0])["s"] == payload["s"]
    assert all(secret not in items[0] for secret in (b"literal", b"private", b"verySecret"))
    assert structured_file(BytesIO(raw[:-3]), "bad.json", [])["state"] == "protected"
    with pytest.raises(ValueError):
        redact_json(b'{"x":1,"x":2}', "json")


def test_scoped_request_duration(tmp_path):
    provider = SimpleNamespace(completion=lambda **kwargs: {"id": "private"})
    observe_completions(provider, tmp_path)
    provider.completion()
    step = {"generation_sha256": hashlib.sha256(b"private").hexdigest()}
    proc = {"iterations": [step], "iterations_complete": True}
    attach_timings(tmp_path, {"cases": [{"process": proc}]})
    assert proc["inference_seconds"] == step["inference_seconds"] >= 0
    provider.completion()
    second = {
        "iterations": [{"generation_sha256": step["generation_sha256"]}],
        "iterations_complete": True,
    }
    attach_timings(tmp_path, {"cases": [{"process": second}]})
    assert "inference_seconds" not in second


def test_reject_loss_or_conflict_on_enrichment():
    store = SimpleNamespace(rows=lambda _: {})

    def data(n, value):
        return {
            "process_metrics": {
                "metrics": {"accuracy": {"observed": n, "expected": 2, "value": value}}
            }
        }

    for n, v in [(0, None), (1, 0)]:
        assert differences(store, data(1, 100), data(n, v))[1] == ["accuracy"]
    assert not differences(store, data(1, 100), data(2, 50))[1]


def test_prediction_recovery_requires_unique_frozen_attempt():
    from autoeval.reporting.native_observations import prediction_case, prediction_index

    task = {"dataset": "MMMU-Pro", "samples": [{"sample_id": "s", "tool_case_id": "8"}]}
    case = {
        "case_id": "s",
        "started_at": "2026-02-01T00:00:00Z",
        "finished_at": "2026-02-01T00:00:01Z",
        "status": "success",
        "output_tokens": 8,
    }
    row = {
        "start_time": case["started_at"],
        "end_time": case["finished_at"],
        "success": True,
        "data_abbr": "mmmu_pro",
        "id": "0",
        "uuid": "id",
        "prediction": "answer",
        "finish_reason": "length",
        "input_tokens": 120,
        "output_tokens": 8,
    }
    raw = json.dumps([row])

    def read(_):
        return {
            "run_id": "run",
            "contract": {"slice_index_to_tool_id": {"0": "8"}},
            "files": [
                {
                    "path": "predictions/mmmu_pro.json",
                    "content": raw,
                    "sha256": hashlib.sha256(raw.encode()).hexdigest(),
                }
            ],
        }

    artifact = SimpleNamespace(run_id="run")
    idx = prediction_index([artifact], read, None, None)
    updated = prediction_case(task, case, idx)
    assert updated["input_tokens"] == 120
    assert updated["process"]["generations"][0]["finish_reason"] == "length"
    assert "input_tokens" not in prediction_case(task, dict(case, output_tokens=5), idx)
    assert "input_tokens" not in prediction_case(task, dict(case, finished_at=None), idx)
    duplicate = prediction_index([artifact, artifact], read, None, None)
    assert prediction_case(task, case, duplicate) == case

    # A missing timestamp pair can only be matched by an independent dispatch
    # contract plus the exact request timer and both native token observations.
    row.update(start_time=None, end_time=None, inference_seconds=2.3)
    raw = json.dumps([row])
    task["compilation"] = {"config": {"params": {"abbr": "model"}}}
    case.update(
        attempt=1,
        started_at=None,
        finished_at=None,
        input_tokens=120,
        process={"inference_seconds": 2.3},
    )
    payload = read(artifact)
    payload["contract"].update(
        dataset="MMMU-Pro",
        dataset_abbr="mmmu_pro",
        model_abbr="model",
        case_ids=["8"],
        sample_ids={"8": "s"},
    )
    idx = prediction_index([artifact], lambda _: payload, None, None)
    assert prediction_case(task, case, idx)["process"]["generations_complete"]
    for change in (
        {"input_tokens": 121},
        {"attempt": 2},
        {"process": {"inference_seconds": 2.31}},
    ):
        updated = dict(case, **change)
        assert prediction_case(task, updated, idx) == updated
    duplicate = prediction_index([artifact, artifact], lambda _: payload, None, None)
    assert prediction_case(task, case, duplicate) == case
    payload["contract"]["model_abbr"] = "another"
    assert (
        prediction_case(task, case, prediction_index([artifact], lambda _: payload, None, None))
        == case
    )


def test_audit_is_read_only_until_all_checks_pass(tmp_path):
    from autoeval.reporting.backfill_audit import Staged, export

    store = Staged(None, None)
    ref = store.save(b'{"cases":[{"sample_id":"a"}]}')
    assert list(store.rows({"process_archives": [ref]})) == ["a"]
    assert store.created == 0
    with pytest.raises(ValueError):
        store.rows({"process_archives": [ref, ref]})
    result = {
        "reports": [
            {
                "id": "a",
                "version": 2,
                "groups": {},
                "status": "未执行",
                "sha256": "x",
                "score_sha256": "y",
            }
        ],
        "indexed": 0,
        "sha256": "z",
        "counts": {"未执行": 1},
    }
    export(tmp_path / "audit.json", result)
    for ext in ("json", "csv", "md"):
        assert "未执行" in (tmp_path / ("audit." + ext)).read_text(encoding="utf8")


@pytest.mark.parametrize("command", ["harbor_agent", "pier_agent"])
def test_mini_counts_survive_preview_masking(tmp_path, command, monkeypatch):
    from autoeval.reporting.result_identity import recover_cancelled_harbor_cases
    from autoeval_runtime import automation_events, planning_runtime

    monkeypatch.setattr(automation_events, "configured_tokenizer", binding)
    data, trajectory = sample()
    path = tmp_path / "trial" / "agent"
    path.mkdir(parents=True)
    (path.parent / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "trial",
                "task_name": "x",
                "finished_at": "t",
                "verifier_result": {"rewards": {"reward": 1}},
            }
        )
    )
    (path / "trajectory.json").write_text(json.dumps(trajectory))
    mini = path / "mini-swe-agent.trajectory.json"
    mini.write_text(json.dumps(data))
    case = {"case_id": "x", "trial_dir": "trial", "score": 1}
    result = {"cases": [case], "subcommand": command}
    if command == "harbor_agent":
        case.update(input_tokens=0, output_tokens=0, finished_at="t")
    planning_runtime.attach_harbor_evidence(
        tmp_path, result, 100000, "abc", legacy_counts=command == "harbor_agent"
    )
    if command == "harbor_agent":
        assert case["input_tokens"] is None and case["output_tokens"] is None
        assert case["process"]["iterations"]
    (cancelled,) = planning_runtime.collect_terminal_harbor_trials(tmp_path, "abc")
    assert cancelled["process"] == case["process"]
    task = {
        "dataset": "DeepSWE",
        "samples": [{"tool_case_id": "x", "sample_id": "x"}],
        "attempts": 1,
        "compilation": {"config": {"subcommand": command}},
    }
    recovered = recover_cancelled_harbor_cases(task, [cancelled])
    assert recovered["subcommand"] == command
    assert recovered["cases"][0]["process"] == case["process"]
    raw = mini.read_bytes()
    mini.write_bytes(redact_json(raw, mini.name, ("abc",)))
    assert b"[REDACTED]" in mini.read_bytes()
    proc = case["process"]
    assert proc["events_sha256"] == hashlib.sha256(raw).hexdigest()
    assert "abc" not in json.dumps(proc)
    assert proc["reasoning_is_thinking"] and proc["reasoning_tokens"] == 6
    assert proc["content_tokens"] == 4 and proc["other_tokens"] == 6
    assert all(
        "content_tokens" not in step
        for step in parse_mini(mini.read_bytes(), trajectory, binding())["iterations"]
    )
