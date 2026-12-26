import hashlib
import io
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from autoeval.evaluation import monitor_counts, workspace_archive
from autoeval.evaluation.task_monitor import accept_observation
from autoeval_runtime.agent_stages import agent_stages as aggregate
from autoeval_runtime.agent_stages import trial_phases


def native(name):
    return {
        "id": "id-" + name,
        "task_name": "datacurve/x",
        "trial_name": name,
        "config": {"trial_name": name, "verifier": {"disable": False}},
        "started_at": "2026-12-25T00:00:00Z",
        "finished_at": "2026-12-25T00:00:30Z",
        "agent_execution": {
            "started_at": "2026-12-25T00:00:01Z",
            "finished_at": "2026-12-25T00:00:23Z",
        },
        "agent_result": {"n_output_tokens": 50},
        "verifier_result": {"rewards": {"reward": 0}},
    }


def agent_stages(records, expected, attempts):
    return aggregate((trial_phases(*row) for row in records), expected, attempts)


def test_native_agent_requires_unique_trials_and_explicit_judging_plan():
    first = ("x", "a", native("a"))
    second = ("x", "b", native("b"))
    assert not agent_stages([first, first], {"x"}, 2)
    assert not agent_stages([first, second], {"x"}, 1)
    assert not agent_stages([first], {"y"}, 1)
    second[2]["exception_info"] = {"exception_type": "VerifierTimeoutError"}
    result = agent_stages([first, first, second], {"x"}, 2)
    assert result["inference"]["status"] == "succeeded"
    assert result["judging"]["status"] == "timeout"
    assert result["judging"]["events"] == [{"sample_id": "x", "status": "timeout"}]
    del first[2]["config"]["verifier"]
    first[2]["agent_execution"]["finished_at"] = first[2]["started_at"]
    assert agent_stages([first], {"x"}, 1) == {
        "judging": {"events": [{"sample_id": "x", "status": "succeeded"}]}
    }
    second[2]["id"] = first[2]["id"]
    assert not agent_stages([first, second], {"x"}, 1)


@pytest.mark.parametrize("command", ["llm_accuracy", "pier_agent", "harbor_agent"])
def test_overlay_scoped_by_job_and_sealed_payload(monkeypatch, command):
    run, child = uuid4(), uuid4()
    task = {
        "dataset": "GPQA" if command == "llm_accuracy" else "DeepSWE",
        "samples": [{"sample_id": "sample", "tool_case_id": "x"}],
        "compilation": {"config": {"subcommand": command, "params": {}}},
    }
    job = NS(payload=task, id=child, run_id=run, workspace_sha256="a" * 64)
    binding = NS(run_id=run, identity={"dataset": task["dataset"], "child_id": str(child)})
    path = (
        "output/jobs/pier_test/a/result.json"
        if command == "pier_agent"
        else "output/details/a/result.json"
    )
    record = native("a")
    if command == "llm_accuracy":
        path = "progress.json"
        record = {
            "job_id": str(child),
            "source": "aisbench_native_predictions",
            "snapshot_kind": "final",
            "stages": agent_stages([("x", "a", record)], {"x"}, 1),
        }
    body = json.dumps(record).encode()
    digest = hashlib.sha256(body).hexdigest()
    index = {
        "payload": task,
        "files": {path: {"sha256": digest, "size": len(body), "directory": False}},
    }
    monkeypatch.setattr(workspace_archive, "load_index", lambda *_: index)

    def get_object(Bucket, Key):
        assert Bucket == "test" and Key == f"workspaces/{run}/{child}/{digest}"
        return {"Body": io.BytesIO(body)}

    monkeypatch.setattr(
        monitor_counts, "storage", lambda _: NS(get_object=get_object, close=lambda: None)
    )

    def read(prior=None):
        view = {"task_name": str(child), "datasets": [{"task_name": str(child)}]}
        if prior:
            for item in (view, view["datasets"][0]):
                item["stages"] = prior
        monitor_counts.supplement_stages(NS(s3_bucket="test"), [job], [binding], view)
        assert view.get("stages") == view["datasets"][0].get("stages")
        return view.get("stages")

    phases = read()
    for key in ("inference", "judging"):
        assert phases[key]["finish_count"] == phases[key]["total_count"] == 1
        assert phases[key]["source"] == "workspace-native-v1"
    last = dict(phases["judging"], source="previous", stale=True)
    assert read({"judging": last})["judging"] == phases["judging"]
    for prior in (dict(last, stale=False), dict(last, status="failed"), dict(last, failed_count=1)):
        assert read({"judging": prior})["judging"] == prior
    if command == "llm_accuracy":
        record["stages"]["inference"]["events"].append({"sample_id": "x", "status": "failed"})
        body = json.dumps(record).encode()
        digest = hashlib.sha256(body).hexdigest()
        index["files"][path].update(sha256=digest, size=len(body))
        assert set(read()) == {"judging"}
    binding.identity.update(repeat_index=2)
    assert read() is None
    binding.identity.update(repeat_index=1)
    index["payload"] = dict(task, attempts=2)
    assert read() is None
    index["payload"] = task
    body += b" "
    assert read() is None


def test_native_final_can_replace_a_newer_platform_placeholder_only_once():
    placeholder = {
        "source": "executor_lifecycle",
        "snapshot_kind": "live",
        "observed_at": "2026-12-25T09:00:00Z",
    }
    final = {
        "source": "aisbench_native_predictions",
        "snapshot_kind": "final",
        "observed_at": "2026-12-25T08:59:59Z",
    }
    assert accept_observation(placeholder, final)
    assert not accept_observation(final, placeholder)


def test_live_aisbench_counters_take_priority_over_lifecycle_heartbeats():
    placeholder = {
        "source": "executor_lifecycle",
        "snapshot_kind": "live",
        "observed_at": "2026-12-26T09:08:12Z",
    }
    first = {
        "source": "aisbench_native_predictions",
        "snapshot_kind": "live",
        "observed_at": "2026-12-26T09:08:10Z",
        "total_count": 3,
        "finish_count": 0,
    }
    second = {**first, "finish_count": 1, "observed_at": "2026-12-26T09:08:11Z"}
    assert accept_observation(placeholder, first)
    assert not accept_observation(first, placeholder)
    assert accept_observation(first, second)
    assert not accept_observation(second, first)
    assert not accept_observation(placeholder, {**first, "finish_count": 4})
    assert not accept_observation({**second, "snapshot_kind": "final"}, first)
