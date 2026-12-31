"""Offline invariants of the single-sample GPQA executor."""

import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autoeval.evaluation import monitor_counts, workspace_archive
from autoeval.evaluation.orchestration import gpqa_report_summary
from autoeval.evaluation.task_monitor import stage_counts
from autoeval.planning.planning_observations import case_contract
from autoeval.planning.planning_transport import container_network_args, runtime_files
from autoeval_runtime import beam_cpu as beam
from autoeval_runtime import planning_runtime as runtime
from autoeval_runtime import process_observer
from autoeval_runtime.native_predictions import prediction_stages


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(beam, "ROOT", tmp_path)
    question = {"answer": "D"}
    digest = hashlib.sha256(b'{"answer":"D"}').hexdigest()
    sample = {
        "sample_id": "gpqa_diamond:0",
        "tool_case_id": "0",
        "sha256": digest,
        "native_sample": question,
    }
    (tmp_path / "sample.json").write_text(json.dumps(sample))
    params = {
        "abbr": "local",
        "url": beam.ENDPOINT,
        "model": beam.MODEL,
        "model_type": beam.MODE,
        "best_of_n": dict(beam.SELECTOR),
        "datasets": ["gpqa_gen_0_shot_cot_chat_prompt"],
        "max_out_len": 128,
        "batch_size": 1,
        "max_num_workers": 1,
        "retry": 1,
    }
    task = {
        "dataset": "GPQA",
        "samples": [sample],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": params}},
    }
    return params, case_contract(task)


def test_beam_is_explicit_disconnected_and_bound_to_snapshot(frozen, tmp_path):
    params, contract = frozen
    beam.validate(params, contract)
    assert runtime._beam_module({"subcommand": "llm_accuracy", "params": params}) is beam
    assert runtime.model_endpoint(params) == ""
    assert container_network_args({"offline_beam": True, "dns_servers": ["1.1.1.1"]}) == [
        "--network=none"
    ]
    assert {"beam_cpu.py", "process_observer.py"} <= runtime_files().keys()
    assert beam.sample_for(contract) == {"answer": "D"}
    path = tmp_path / "sample.json"
    path.write_text(path.read_text().replace('"D"', '"C"'))
    with pytest.raises(ValueError, match="manifest"):
        beam.sample_for(contract)
    beam.reserve(tmp_path)
    with pytest.raises(FileExistsError):
        beam.reserve(tmp_path)


def test_chat_with_selection_does_not_enable_local_model():
    params = {"url": "https://example.invalid", "best_of_n": beam.SELECTOR}
    assert runtime._beam_module({"subcommand": "llm_accuracy", "params": params}) is None
    assert runtime.model_endpoint(params) == params["url"]


@pytest.mark.parametrize(
    "change",
    [
        {"model_type": "openai"},
        {"url": "https://other.invalid"},
        {"retry": True},
        {"max_out_len": 129},
        {"best_of_n": {**beam.SELECTOR, "n": 2.0}},
        {"generation_kwargs": {"do_sample": True}},
        {"abbr": ".."},
    ],
)
def test_changed_beam_parameters_are_rejected(frozen, change):
    params, contract = frozen
    with pytest.raises(ValueError):
        beam.validate({**params, **change}, contract)


@pytest.mark.parametrize("scores", [[0], [0, 1], [1, False], [1, float("nan")]])
def test_invalid_native_ranking(scores):
    with pytest.raises(ValueError):
        beam.rank(scores)


@pytest.mark.parametrize("correct", [True, False])
def test_official_accuracy_is_selected_grade_not_mean_of_candidates(correct, tmp_path, frozen):
    reference = "D" if correct else "C"
    evaluator = Mock()
    evaluator.return_value.score.side_effect = [
        {"accuracy": 50, "details": [{"correct": correct}, {"correct": not correct}]},
        {"accuracy": 100 * correct},
    ]
    scores = [-0.24, -0.25]
    selection = {"selected": beam.rank(scores), "sequence_scores": scores}
    _, contract = frozen
    row = {"prediction": "D", "origin_prompt": "digest", "success": True}
    found = {"0": (row, None)}

    def observe():
        stages = prediction_stages(tmp_path, contract, found)
        process_observer.llm_stages(tmp_path, stages, found)
        return stage_counts({"stages": stages}, {"0"})["judging"]

    def create():
        current = observe()
        assert current["status"] == "running"
        assert current["finish_count"] == 0 and current["total_count"] == 1
        return evaluator.return_value

    result = beam.grade(create, ["D", "C"], reference, selection, row, folder=tmp_path)
    path = tmp_path / "results" / "local" / "GPQA_diamond.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(result))
    final = observe()
    assert final["status"] == "succeeded"
    assert final["finish_count"] == final["total_count"] == 1
    assert final["started_at"] <= final["finished_at"]
    assert evaluator.return_value.score.call_count == 2
    evaluator.return_value.score.assert_called_with(["D"], [reference])
    assert result["best_of_n"]["samples"]["0"]["selected"] == "0"
    assert result["details"]["0"]["correct"] is correct
    assert result["accuracy"] == 100 * correct
    unified = {
        "summary": {"datasets": [{"raw_accuracy": result["accuracy"]}]},
        "cases": [{"score": int(correct)}],
    }
    summary = gpqa_report_summary(
        {"validity": "complete"}, unified, {"dataset": "GPQA", "samples": [{}]}
    )
    assert summary["scoring_status"] == "succeeded"
    assert summary["accuracy"] == 100 * correct


def test_inconsistent_selected_score_rejected():
    evaluator = Mock()
    evaluator.score.return_value = {"accuracy": 50}
    with pytest.raises(ValueError, match="Inconsistent"):
        beam.score_selected(evaluator, "D", "D", True)


@pytest.mark.parametrize(
    "error,status",
    [(TimeoutError, "timeout"), (ValueError, "failed"), (asyncio.CancelledError, "cancelled")],
)
def test_beam_selected_judging_error_is_one_terminal_event(tmp_path, error, status):
    evaluator = Mock()
    evaluator.return_value.score.side_effect = [
        {"details": [{"correct": False}, {"correct": True}]},
        error(),
    ]
    with pytest.raises(error):
        beam.grade(
            evaluator, ["D", "C"], "C", {"selected": "0"}, {"prediction": "D"}, folder=tmp_path
        )
    stages = {"inference": {"planned_ids": ["0"], "events": []}}
    process_observer.llm_stages(tmp_path, stages, {"0": ({"success": True}, None)})
    assert stages["judging"]["events"] == [{"sample_id": "0", "status": status}]
    assert stages["judging"]["status"] == status
    assert stages["judging"]["planned_ids"] == ["0"]


def test_archived_beam_uses_matching_terminal_evidence_only(frozen, monkeypatch):
    params, contract = frozen
    task = {
        "dataset": "GPQA",
        "samples": [
            {
                "tool_case_id": "0",
                "sample_id": "gpqa_diamond:0",
                "sha256": contract["sample_sha256"],
            }
        ],
        "attempts": 1,
        "execution_template": {"offline_beam": True},
        "compilation": {
            "config": {"subcommand": "llm_accuracy", "params": params},
            "adaptor_revision": runtime.PROCESS_ADAPTOR,
        },
    }
    job = SimpleNamespace(id="child", run_id="run", payload=task, workspace_sha256="a" * 64)
    binding = SimpleNamespace(run_id="run", identity={"child_id": "child", "dataset": "GPQA"})
    events = [{"sample_id": "0", "status": "succeeded"}]
    inference = {"planned_ids": ["0"], "events": events, "status": "succeeded"}
    judging = {"events": events}
    progress = {
        "job_id": "child",
        "source": "aisbench_native_predictions",
        "tool_exit_code": 0,
        "snapshot_kind": "final",
        "stages": {"inference": inference, "judging": judging},
    }
    prompt = contract["sample_sha256"]
    row = {
        "uuid": "child",
        "origin_prompt": prompt,
        "prediction": "D",
        "id": "0",
        "data_abbr": "GPQA_diamond",
        "success": True,
    }
    detail = {"origin_prediction": "D", "prompt": prompt, "correct": False}
    result = {"details": {"0": detail}, "best_of_n": dict(beam.SELECTOR)}
    files = {
        "progress.json": progress,
        "output/predictions/local/GPQA_diamond.jsonl": row,
        "output/results/local/GPQA_diamond.json": result,
    }
    index = {"payload": task, "files": {}}
    objects = {}
    monkeypatch.setattr(workspace_archive, "load_index", lambda *_: index)

    def get_object(Bucket, Key):
        return {"Body": io.BytesIO(objects[Key])}

    monkeypatch.setattr(
        monitor_counts,
        "storage",
        lambda _: SimpleNamespace(get_object=get_object, close=lambda: None),
    )

    def read():
        for path, doc in files.items():
            data = json.dumps(doc).encode()
            sha = hashlib.sha256(data).hexdigest()
            index["files"][path] = {"sha256": sha, "size": len(data), "directory": False}
            objects["workspaces/run/child/" + sha] = data
        prior = {"judging": {"status": None, "total_count": None, "finish_count": 1}}
        item = {"task_name": "child", "stages": prior}
        view = {**item, "datasets": [item]}
        monitor_counts.supplement_stages(SimpleNamespace(s3_bucket="test"), [job], [binding], view)
        assert view["stages"] == item["stages"]
        return view["stages"]["judging"]

    recovered = read()
    assert recovered["finish_count"] == recovered["total_count"] == 1
    assert recovered["status"] == "succeeded"
    assert recovered["source"] == "workspace-native-v1"
    assert judging == {"events": events}
    for obj, key, replacement in [
        (params, "model_type", "chat"),
        (task, "attempts", 2),
        (task["execution_template"], "offline_beam", False),
        (row, "uuid", "other"),
        (row, "origin_prompt", "different"),
        (detail, "origin_prediction", "B"),
        (detail, "correct", None),
        (detail, "correct", [True]),
        (progress, "tool_exit_code", 1),
        (progress, "snapshot_kind", "live"),
        (judging, "events", []),
        (judging, "events", events * 2),
        (judging, "status", "timeout"),
        (inference, "status", "failed"),
        (result["best_of_n"], "selector_version", "other"),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(obj, key, replacement)
            assert read()["total_count"] is None

    # An incomplete archive still has independent, verified inference evidence.
    del files["output/results/local/GPQA_diamond.json"]
    index["files"].clear()
    assert read()["total_count"] is None
    phases = monitor_counts.workspace_phases(SimpleNamespace(s3_bucket="test"), job)
    assert set(phases) == {"inference"}
    assert phases["inference"]["status"] == "succeeded"
