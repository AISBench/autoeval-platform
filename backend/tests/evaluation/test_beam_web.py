"""Offline invariants of the single-sample GPQA executor."""

import hashlib
import json
from unittest.mock import Mock

import pytest

from autoeval.evaluation.orchestration import gpqa_report_summary
from autoeval.planning.planning_observations import case_contract
from autoeval.planning.planning_transport import container_network_args, runtime_files
from autoeval_runtime import beam_cpu as beam
from autoeval_runtime import planning_runtime as runtime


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
    assert "beam_cpu.py" in runtime_files()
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
def test_official_accuracy_is_selected_grade_not_mean_of_candidates(correct):
    reference = "D" if correct else "C"
    evaluator = Mock()
    evaluator.return_value.score.side_effect = [
        {"accuracy": 50, "details": [{"correct": correct}, {"correct": not correct}]},
        {"accuracy": 100 * correct},
    ]
    scores = [-0.24, -0.25]
    selection = {"selected": beam.rank(scores), "sequence_scores": scores}
    result = beam.grade(
        evaluator, ["D", "C"], reference, selection, {"prediction": "D", "origin_prompt": "digest"}
    )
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
