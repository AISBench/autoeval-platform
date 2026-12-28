"""Replay count-only measurements. The tests never load weights or contact a model."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.evaluation.task_monitor import stage_counts
from autoeval.reporting.process_metrics import project, selected_policy
from autoeval.reporting.reports import case_page
from autoeval.reporting.unified_outputs import parse_output
from autoeval_runtime import process_observer as observer
from autoeval_runtime.sample_dispatch import is_inline_harbor

FIXTURES = Path(__file__).parents[1] / "fixtures/process_metrics"
POLICY = {"n": 2, "selector_version": "transformers-4.57.6-beam-search-lp1"}


@pytest.mark.parametrize(
    "name,dataset,ids", [("llm", "arithmetic", ["0", "1"]), ("agent", "readonly", ["read"])]
)
def test_local_model_measurements(name, dataset, ids):
    fixture = json.loads((FIXTURES / (name + ".json")).read_bytes())
    body = fixture["output"]
    records, summary = parse_output(json.dumps(body).encode(), {dataset: ids}, dataset)
    task = {
        "dataset": dataset,
        "samples": [{"sample_id": key} for key in ids],
        "compilation": {"config": {"params": {"best_of_n": POLICY}}},
    }
    result = project(task, summary, body)
    report = result["process_metrics"]
    metrics = report["metrics"]
    distributions = report["selected"]["case_token_distribution"]
    for phase in ("inference", "judging"):
        snapshots = [stage_counts({"stages": v}, set(ids))[phase] for v in fixture["stages"]]
        assert {s["status"] for s in snapshots} == {"waiting", "running", "succeeded"}
        assert all(s["total_count"] == len(ids) for s in snapshots)
        assert snapshots[-1]["finish_count"] == len(ids)
        assert metrics[f"mean_{phase}_seconds"]["observed"] == len(ids)
    if name == "llm":
        assert selected_policy(records)["best_of_n"] == body["best_of_n"]
        partial = selected_policy([records[0], {"sample_id": "1"}])
        assert list(partial["best_of_n"]["samples"]) == ["0"]
        assert metrics["mean_judging_seconds"]["value"] == pytest.approx(0.0000103500206)
        assert metrics["mean_inference_seconds"]["value"] == pytest.approx(13.77825145)
        for key in ("truncated_case_rate", "mean_case_truncation_rate", "best_of_n_accuracy"):
            assert metrics[key]["value"] == 50
        assert distributions["think"]["observed"] == 1
        assert distributions["think"]["p95"] == distributions["reasoning"]["p95"] == 230
        assert distributions["content"]["p50"] == 4
        assert distributions["other"]["p50"] == 6
        page = case_page(result["process_cases"], "selected", "think", "desc", 0, None)
        assert len(page) == 1 and page[0]["selection"]["correct"]
        attempt = page[0]["usage"]["attempts"][0]
        assert attempt["rule_version"] == "qwen3-token-ids-v1"
        assert attempt["generated"] == 2 and not attempt["truncated"]
        body["best_of_n"]["samples"]["0"]["sequence_scores"].reverse()
        partial = project(task, summary, body)["process_metrics"]["metrics"]["best_of_n_accuracy"]
        assert partial["observed"] == 1 and partial["value"] is None
    else:
        assert metrics["mean_inference_seconds"]["value"] == pytest.approx(14.6698464)
        assert metrics["mean_iterations_per_case"]["value"] == 2
        assert report["selected"]["metrics"]["mean_content_tokens_per_iteration"]["value"] == 2.5
        assert [distributions[k]["value"] for k in ("think", "content", "other", "output")] == [
            93,
            5,
            4,
            102,
        ]
        assert metrics["mean_case_truncation_rate"]["value"] == 0


def test_independent_split_sources_and_v1_lookup():
    task = {"samples": [{"sample_id": "a"}], "dataset": "AutomationBench"}
    case = {
        "case_id": "a",
        "attempt": 1,
        "status": "success",
        "output_tokens": 80,
        "process": {
            "reasoning_tokens": 50,
            "reasoning_is_thinking": True,
            "estimated_fields": ["content", "other"],
            "content_tokens": 28,
            "other_tokens": 2,
            "events_sha256": "invalid",
        },
    }
    result = project(task, {}, {"subcommand": "harbor_agent", "cases": [case]})
    rows = result["process_cases"]
    assert "events_sha256" not in rows[0]["selected"]["attempts"][0]

    def lookup(key):
        return case_page(rows, "selected", key, "asc", 0, None)

    assert lookup("think")[0]["value"] == 50 and not lookup("think_estimated")
    assert lookup("content_estimated")[0]["value"] == 28 and not lookup("content")
    rows[0]["selected"].pop("sources")
    rows[0]["selected"]["source"] = "estimated"
    assert lookup("think_estimated")[0]["value"] == 50


def test_single_harbor_job_is_observed_inside_the_pinned_cli(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    args = ["python", "-m", "ais_bench.benchmark.cli.main", "/out/ais_bench_harbor_agent_123.py"]
    command = [*args, "-m", "agent", "--work-dir", "/out"]
    monkeypatch.setattr("sys.orig_argv", command)
    assert is_inline_harbor(tmp_path)
    assert not is_inline_harbor(tmp_path.parent)
    assert not is_inline_harbor(tmp_path, [*args, "-m", "eval"])
    assert not is_inline_harbor(tmp_path, [*args[:3], "other.py", "-m", "agent"])
    assert not is_inline_harbor(tmp_path, ["python", "-c", "pass"])


def test_harbor_uses_all_trials_and_keeps_timeouts(tmp_path):
    class Trial:
        task = SimpleNamespace(name="full/x")
        config = SimpleNamespace(trial_name="first", verifier=SimpleNamespace(disable=False))

        async def _run_agent_phase(self):
            return "ok"

        async def _run_shared_verifier(self):
            raise TimeoutError()

    observer.observe_harbor(Trial, tmp_path, {"full/x": "x"})
    trial = Trial()
    for i, trial_name in enumerate(("first", "second")):
        trial.config.trial_name = trial_name
        assert asyncio.run(trial._run_agent_phase()) == "ok"
        with pytest.raises(TimeoutError):
            asyncio.run(trial._run_shared_verifier())
        phases = observer.harbor_stages(tmp_path, ["x"], 2)
        assert phases["judging"]["planned_ids"] == ["x"]
        assert len(phases["inference"]["events"]) == i
        assert len(phases["judging"]["events"]) == i
    assert phases["inference"]["status"] == "succeeded"
    assert phases["judging"]["status"] == "timeout"
    assert observer.harbor_stages(tmp_path, ["other"], 1) == {}


def test_pier_observes_the_single_task_agent_and_verifier_separately(tmp_path):
    def stages():
        return observer.harbor_stages(tmp_path, ["x"], 1)

    class Trial:
        config = SimpleNamespace(trial_name="x-abc", verifier=SimpleNamespace(disable=False))
        _task = SimpleNamespace(name="datacurve/x", has_steps=False)

        async def _execute_agent(self):
            assert stages()["inference"]["status"] == "running"
            assert stages()["judging"]["status"] == "waiting"

        async def _run_verification(self):
            assert stages()["inference"]["status"] == "succeeded"
            assert stages()["judging"]["status"] == "running"
            raise asyncio.CancelledError()

    observer.observe_harbor(Trial, tmp_path, {"datacurve/x": "x"}, pier=True)
    trial = Trial()
    asyncio.run(trial._execute_agent())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(trial._run_verification())
    from autoeval.evaluation.task_monitor import stage_counts

    final = stage_counts({"stages": stages()}, {"x"})
    for phase in ("inference", "judging"):
        assert final[phase]["started_at"] <= final[phase]["finished_at"]
    assert final["judging"]["cancelled_count"] == 1
    assert stages()["judging"]["events"] == [{"sample_id": "x", "status": "cancelled"}]
    assert stages()["inference"]["events"] == [{"sample_id": "x", "status": "succeeded"}]


def test_batch_judging_never_invents_per_case_time(tmp_path):
    class Evaluator:
        def evaluate(self, k, n, original_dataset, **kwargs):
            return 42

    observer.observe_evaluator(Evaluator, tmp_path, 2)
    assert Evaluator().evaluate(1, 1, [1, 2], predictions=[1, 2]) == 42
    ids = ["0", "1"]
    stages = {"inference": {"planned_ids": ids, "events": []}}
    observer.llm_stages(tmp_path, stages, {k: ({"success": True}, None) for k in ids})
    assert stages["judging"]["planned_ids"] == ids and not stages["judging"]["events"]
    result = {"cases": [{"case_id": "0"}]}
    observer.singleton_timing(tmp_path, result, stages)
    assert "process" not in result["cases"][0]


def test_singleton_cancelled_and_matched_timing(tmp_path):
    class Evaluator:
        def evaluate(self, k, n, original_dataset, **kwargs):
            if not k:
                raise asyncio.CancelledError()
            return k

    observer.observe_evaluator(Evaluator, tmp_path, 1)
    with pytest.raises(asyncio.CancelledError):
        Evaluator().evaluate(0, 1, [1], predictions=[1])
    event = {"sample_id": "5", "status": "succeeded"}
    stages = {"inference": {"planned_ids": ["5"], "events": [event]}}
    found = {"5": ({"success": True}, None)}
    observer.llm_stages(tmp_path, stages, found)
    assert stages["judging"]["events"][0]["status"] == "cancelled"
    assert Evaluator().evaluate(1, 1, [1], predictions=[1]) == 1
    stages["judging"] = {"events": [event]}
    observer.llm_stages(tmp_path, stages, found)
    result = {"cases": [{"case_id": "5"}]}
    observer.singleton_timing(tmp_path, result, stages)
    assert result["cases"][0]["process"]["judging_seconds"] >= 0


def test_streamed_usage_and_conflicts(tmp_path):
    class Model:
        async def _parse_usage(self, json_content, output):
            return 2

        async def generate(self, input_data, max_out_len, output):
            return True

    class Handler:
        def get_prediction_result(self, output):
            return {"uuid": "request", "success": True, "output_tokens": 10}

    observer.observe_predictions(Model, Handler, Model)
    model = Model()
    output = SimpleNamespace()
    assert asyncio.run(model.generate(None, 10, output))
    for part in (
        {"choices": [{"finish_reason": "length"}]},
        {"usage": {"completion_tokens_details": {"reasoning_tokens": 0}}},
    ):
        assert asyncio.run(model._parse_usage({"id": "a", **part}, output)) == 2
    row = Handler().get_prediction_result(output)
    assert row["reasoning_tokens"] == 0 and row["inference_seconds"] >= 0
    stages = {"inference": {"planned_ids": ["a"], "events": [{"status": "succeeded"}]}}
    observer.llm_stages(tmp_path, stages, {"a": (row, None)})
    assert stages["inference"]["started_at"] <= stages["inference"]["finished_at"]
    assert row["finish_reason"] == "length" and row["generation_id"] == "request"
    asyncio.run(model._parse_usage({"id": "b"}, output))
    row = Handler().get_prediction_result(output)
    assert "finish_reason" not in row and "reasoning_tokens" not in row


@pytest.mark.parametrize("fault", [False, True])
def test_pier_progress_published_before_first_tool_result(tmp_path, monkeypatch, fault):
    from autoeval_runtime import planning_runtime as runtime

    monkeypatch.syspath_prepend(str(Path(runtime.__file__).parent))
    monkeypatch.setattr(runtime, "validate_spec", lambda spec: None)
    monkeypatch.setattr(runtime, "package_available", lambda name: True)
    monkeypatch.setattr(runtime, "tool_available", lambda spec: ("fixture", [], []))
    monkeypatch.setattr(runtime, "tool_identity", lambda *args: {})
    monkeypatch.setattr(runtime, "configured_adaptor", lambda path: ["fixture"])
    monkeypatch.setattr(runtime, "uses_scenario_python", lambda spec: False)
    monkeypatch.setattr(runtime, "scope_harbor_compose", lambda *args: None)
    monkeypatch.setattr(runtime, "job_outputs", lambda *args: {})
    monkeypatch.setattr(runtime.performance_adapter, "job_output_dir", lambda f: f / "output")
    fake = SimpleNamespace(pid=123, poll=lambda: None)
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *args, **kw: fake)

    if fault:
        import process_observer

        def unavailable(*args):
            raise RuntimeError("observer unavailable")

        monkeypatch.setattr(process_observer, "harbor_stages", unavailable)

    class Published(Exception):
        pass

    def stop_after_publish(seconds):
        progress = json.loads((tmp_path / "progress.json").read_bytes())
        if fault:
            assert progress["collection_error"] == "phase_observation_failed"
        else:
            assert progress["snapshot_kind"] == "live"
            assert progress["stages"]["inference"]["status"] == "running"
        raise Published

    monkeypatch.setattr("time.sleep", stop_after_publish)
    (tmp_path / "credential.json").write_text('{"value":""}')
    folder = tmp_path / "phase-progress"
    folder.mkdir()
    (folder / ("a" * 64)).write_text(
        json.dumps(
            {
                "sample_id": "x",
                "phase": "inference",
                "trial": "1",
                "status": "running",
            }
        )
    )
    with pytest.raises(Published):
        runtime.execute(
            tmp_path,
            {
                "kind": "evaluation",
                "compilation": {
                    "adaptor_revision": runtime.PIER_ADAPTOR,
                    "config": {"subcommand": "pier_agent", "params": {}},
                },
                "harbor_dispatch_contract": {"aliases": {"x": "x"}, "case_ids": ["x"]},
            },
        )


def test_selection_outcome_does_not_use_formal_score_or_missing_values():
    rows = [
        {"sample_id": str(i), "score": 1, "selection": choice, "selected": {"total": i}}
        for i, choice in enumerate([None, {"correct": False}, {"correct": True}, {"correct": 0}])
    ]
    for outcome, expected in [
        ("selection_verified", ["2", "1"]),
        ("selection_correct", ["2"]),
        ("selection_wrong", ["1"]),
    ]:
        matches = case_page(rows, "selected", "total", "desc", None, None, outcome=outcome)
        assert [r["sample_id"] for r in matches] == expected


def test_partial_native_selection_survives_slice_and_dataset_identity_mapping():
    from autoeval.reporting.result_identity import normalize_result_identities
    from autoeval_runtime.planning_runtime import restore_accuracy_indices

    body = json.loads((FIXTURES / "llm.json").read_bytes())["output"]
    groups = body["best_of_n"]["samples"]
    del groups["1"]
    restore_accuracy_indices(body, {"slice_index_to_tool_id": {"0": "7", "1": "9"}})
    samples = [
        {"tool_case_id": key, "sample_id": f"item-{key}"} for key in ("7", "9")
    ]
    config = {"subcommand": "llm_accuracy", "params": {"best_of_n": POLICY}}
    task = {"dataset": "arithmetic", "samples": samples, "compilation": {"config": config}}
    normalized = normalize_result_identities(body, "arithmetic", config, samples)
    ids = [s["sample_id"] for s in samples]
    records, summary = parse_output(json.dumps(normalized).encode(), {"arithmetic": ids})
    assert list(selected_policy(records)["best_of_n"]["samples"]) == ["item-7"]
    projection = project(task, summary, normalized)
    metric = projection["process_metrics"]["metrics"]["best_of_n_accuracy"]
    assert (metric["observed"], metric["expected"], metric["value"]) == (1, 2, None)
    assert metric["missing_reason"] == "incomplete_selection"
    rows = projection["process_cases"]
    verified = case_page(rows, "selected", "total", "desc", None, None, outcome="selection_verified")
    assert [row["sample_id"] for row in verified] == ["item-7"]
    assert [case["score"] for case in normalized["cases"]] == [1, 0]

    for extra in ("item-7", "unplanned"):
        groups = body["best_of_n"]["samples"]
        groups[extra] = groups["7"]
        rejected = normalize_result_identities(body, "arithmetic", config, samples)
        assert "best_of_n" not in rejected
        del groups[extra]
