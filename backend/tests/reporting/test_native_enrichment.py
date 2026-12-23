import hashlib
import json
from io import BytesIO
from types import SimpleNamespace

import pytest

from autoeval.evaluation.output_downloads import structured_file
from autoeval.reporting.backfill_audit import differences
from autoeval.reporting.process_metrics import project
from autoeval.reporting.reports import case_page
from autoeval_runtime.debug_files import redact_json
from autoeval_runtime.mini_events import live_mini, parse_mini
from autoeval_runtime.native_predictions import prediction_process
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
    planning_runtime.attach_harbor_evidence(tmp_path, result, 100000, "abc")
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
