"""Recompute #2, #6, #15 and #17 from a second, count-only local CPU run."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from autoeval.evaluation.task_monitor import stage_counts
from autoeval.reporting.process_metrics import project
from autoeval.reporting.unified_outputs import parse_output


@pytest.fixture
def run():
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/process_metrics/qwen_cpu.json").read_bytes()
    )


def replay(run, name, dataset):
    body = run[name]["output"]
    ids = run["plan"][dataset]
    _, summary = parse_output(json.dumps(body).encode(), {dataset: ids}, dataset)
    task = {
        "dataset": dataset,
        "samples": [{"sample_id": key} for key in ids],
        "compilation": {"config": {"params": {"best_of_n": run["policy"]}}},
    }
    return project(task, summary, body)["process_metrics"]


@pytest.mark.parametrize("name,dataset", [("llm", "arithmetic"), ("agent", "readonly")])
def test_judging_counts_follow_actual_evaluator_returns(run, name, dataset):
    planned = run["plan"][dataset]
    returns = [e for e in run["events"] if e.get("dataset") == dataset]
    assert [e["sample_id"] for e in returns] == planned
    snapshots = run[name]["judging"]
    progress = []
    for phase in snapshots:
        assert phase["planned_ids"] == planned
        counts = stage_counts({"stages": {"judging": phase}}, set(planned))["judging"]
        assert counts["total_count"] == len(planned)
        assert [event["sample_id"] for event in phase["events"]] == planned[
            : counts["finish_count"]
        ]
        progress.append((counts["status"], counts["finish_count"]))
    expected = [("waiting", 0)] + [("running", i) for i in range(len(planned))]
    transitions = [v for i, v in enumerate(progress) if not i or v != progress[i - 1]]
    assert transitions == expected + [("succeeded", len(returns))]
    # A completed but incorrect answer still contributes one terminal judging event.
    assert all(e["status"] == "succeeded" for e in snapshots[-1]["events"])
    for case, event in zip(run[name]["output"]["cases"], returns, strict=True):
        assert case["case_id"] == event["sample_id"]
        assert case["process"]["judging_seconds"] == pytest.approx(event["elapsed_ns"] / 1e9)


def test_beam_selection_uses_native_rank_before_correctness(run):
    # Simulate mixed candidate correctness, preserving the recorded native scores.
    groups = run["llm"]["output"]["best_of_n"]["samples"]
    for group in groups.values():
        assert group["selected"] == "0"
        group["candidates"] = {"0": False, "1": True}
    best = replay(run, "llm", "arithmetic")["metrics"]["best_of_n_accuracy"]
    assert best["value"] == 0 and best["observed"] == 2
    groups["0"]["selected"] = "1"
    incomplete = replay(run, "llm", "arithmetic")["metrics"]["best_of_n_accuracy"]
    assert incomplete["value"] is None and incomplete["observed"] == 1


def test_selected_beams_and_token_boundaries(run):
    generated = [e for e in run["events"] if e["event"] == "generated"]
    assert len(generated) == run["budget"]["reserved"] == 6
    assert [e["output"] for e in generated] == [120, 120, 128, 128, 3, 99]
    for event in generated:
        if event["stop"]:
            assert event["output"] == sum(
                event[k] for k in ("reasoning_tokens", "content_tokens", "other_tokens")
            )
        else:
            assert "reasoning_tokens" not in event and "content_tokens" not in event

    llm = replay(run, "llm", "arithmetic")
    samples = run["llm"]["output"]["best_of_n"]["samples"]
    judged = [e for e in run["events"] if e.get("dataset") == "arithmetic"]
    correct = 0
    for event in judged:
        selection = samples[event["sample_id"]]
        scores = selection["sequence_scores"]
        assert len(scores) == run["policy"]["n"] == 2
        assert selection["candidates"] == {
            str(i): value for i, value in enumerate(event["correct"])
        }
        index = scores.index(max(scores))
        assert selection["selected"] == str(index)
        correct += event["correct"][index]
    best = llm["metrics"]["best_of_n_accuracy"]
    assert best["observed"] == best["expected"] == 2
    assert best["value"] == 100 * correct / len(judged) == 50
    think = llm["selected"]["metrics"]["mean_think_tokens_per_attempt"]
    assert (think["observed"], think["expected"]) == (1, 2)
    assert think["value"] == sum(e["reasoning_tokens"] for e in generated[:2]) == 230
    assert llm["selected"]["case_token_distribution"]["output"]["numerator"] == 496

    agent = replay(run, "agent", "readonly")["selected"]
    content = agent["metrics"]["mean_content_tokens_per_iteration"]
    assert content["observed"] == content["expected"] == 2
    assert content["value"] == sum(e["content_tokens"] for e in generated[4:]) / 2 == 2.5
    dist = agent["case_token_distribution"]
    assert [dist[k]["value"] for k in ("think", "content", "other", "output", "total")] == [
        93,
        5,
        4,
        102,
        168,
    ]


@pytest.mark.parametrize(
    "dataset,ids,offset,accuracy",
    [("gpqa_diamond", ["0"], 0, 100), ("arithmetic", ["0", "1"], 1, 0)],
)
def test_remote_cpu_selection_before_grading(dataset, ids, offset, accuracy):
    archive = Path(__file__).parents[1] / "fixtures/process_metrics/remote_beam.json"
    data = json.loads(archive.read_bytes())
    policy = data["plan"]["policy"]
    assert policy["generation"]["do_sample"] is False
    assert policy["generation"]["num_beams"] == policy["generation"]["num_return_sequences"] == 2
    body = data[dataset + "-unified"]
    assert set(body["best_of_n"]["samples"]) == set(ids)
    for index, case in enumerate(body["cases"], offset):
        key = case["case_id"]
        assert data[f"reserved-{index}"] == {"dataset": dataset, "id": key}
        rank = data[f"rank-{index}"]
        scores = rank["sequence_scores"]
        group = body["best_of_n"]["samples"][key]
        assert scores == group["sequence_scores"] and len(scores) == 2
        chosen = str(scores.index(max(scores)))
        assert rank["selected"] == group["selected"] == chosen
        assert case["score"] == int(group["candidates"][chosen])
        assert len(case["process"]["generations"]) == 2
        assert 0 < case["output_tokens"] <= 2 * data["plan"]["limit"]

    def metric(output):
        run = {"policy": policy["best_of_n"], "plan": {dataset: ids}, "llm": {"output": output}}
        return replay(run, "llm", dataset)["metrics"]["best_of_n_accuracy"]

    measured = metric(body)
    assert measured["value"] == accuracy
    assert measured["observed"] == measured["expected"] == len(ids)
    for invalid in ("selected", "candidates", "sequence_scores"):
        changed = deepcopy(body)
        group = changed["best_of_n"]["samples"]["0"]
        if invalid == "selected":
            group["selected"] = "1"
        elif invalid == "candidates":
            del group["candidates"]["1"]
        else:
            del group["sequence_scores"]
        missing = metric(changed)
        assert missing["value"] is None
        assert missing["observed"] == len(ids) - 1
