"""Harbor 运行中观测脚本的逐 case 状态测试。"""

import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from autoeval.planning.planning_transport import HARBOR_PROGRESS_SCRIPT, read_container_progress


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pier", "harbor"])
async def test_agent_waits_for_first_terminal_record(tool, monkeypatch):
    from autoeval.planning import planning_observations as observations

    child = SimpleNamespace(id=uuid4(), payload={"samples": [{}]})
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    session.scalar = AsyncMock(return_value=SimpleNamespace(id=uuid4(), latest=None))
    save = AsyncMock(return_value={})
    monkeypatch.setattr(observations, "save_observation", save)
    for count, kind, expected in (
        (0, "live", "等待首个样本"),
        (0, "final", "未读取到样本"),
        (1, "live", "已写出 1 个样本"),
    ):
        progress = {
            "source": tool + "_result_files",
            "job_id": str(child.id),
            "finish_count": count,
            "snapshot_kind": kind,
            "observed_at": "2026-12-25T00:00:00Z",
        }
        await observations.publish(sessions, None, uuid4(), child, progress)
        assert expected in save.await_args.args[3]["progress_description"]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def run_script(root):
    environment = {key: value for key, value in os.environ.items() if key != "AE_JOB_OUTPUT_DIR"}
    completed = subprocess.run(
        [sys.executable, "-c", HARBOR_PROGRESS_SCRIPT, str(root)],
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    return json.loads(completed.stdout)


@pytest.mark.parametrize("command", ["pier_agent", "harbor_agent"])
def test_scanned_phases_require_every_trial_and_keep_valid_zero(tmp_path, command):
    write_json(
        tmp_path / "spec.json",
        {
            "compilation": {"config": {"subcommand": command, "params": {"n_attempts": 2}}},
            "harbor_dispatch_contract": {"case_ids": ["case-a"]},
        },
    )
    for trial in ("one", "two"):
        write_json(
            tmp_path / "output" / "details" / trial / "result.json",
            {
                "task_name": "case-a",
                "trial_name": trial,
                "config": {"verifier": {"disable": False}},
                "started_at": "2026-12-25T00:00:00Z",
                "finished_at": "2026-12-25T00:01:00Z",
                "agent_execution": {
                    "started_at": "2026-12-25T00:00:02Z",
                    "finished_at": "2026-12-25T00:00:22Z",
                },
                "agent_result": {"n_output_tokens": 31},
                "verifier_result": {"rewards": {"reward": 0}},
            },
        )
        payload = run_script(tmp_path)
        if trial == "one":
            assert "stages" not in payload
    for phase in ("inference", "judging"):
        assert payload["stages"][phase] == {
            "planned_ids": ["case-a"],
            "status": "succeeded",
            "events": [{"sample_id": "case-a", "status": "succeeded"}],
        }


def test_harbor_progress_reports_finished_cases(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "harbor_agent"}},
            "harbor_dispatch_contract": {
                "case_ids": ["case-a", "case-b"],
                "aliases": {"trial-a": "case-a", "trial-b": "case-b"},
            },
        },
    )
    write_json(
        root / "output" / "results" / "trial-a" / "result.json",
        {
            "task_name": "trial-a",
            "finished_at": "2026-12-16T00:00:00Z",
            "agent_execution": {},
            "verifier_result": {},
        },
    )
    write_json(
        root / "output" / "results" / "trial-b" / "result.json",
        {
            "task_name": "trial-b",
            "finished_at": "2026-12-16T00:01:00Z",
            "agent_execution": {},
            "verifier_result": {},
            "exception_info": {"type": "AgentTimeoutError"},
        },
    )
    payload = run_script(root)
    assert payload["finish_count"] == 2
    assert payload["total_count"] == 2
    assert payload["source"] == "harbor_result_files"
    assert payload["cases"] == [
        {"sample_id": "case-a", "state": "succeeded"},
        {"sample_id": "case-b", "state": "failed"},
    ]


@pytest.mark.asyncio
async def test_poll_reads_live_verifier_and_result_files_in_one_command(tmp_path):
    job = SimpleNamespace(submission_key=str(uuid4()))
    root = tmp_path / job.submission_key
    write_json(root / "spec.json", {"compilation": {"config": {"subcommand": "harbor_agent"}}})
    stage = {"planned_ids": ["x"], "events": [], "status": "running"}
    replies = [{"sample": "x", "trial": "trial-x", "attempt": 1, "replies": []}]
    write_json(
        root / "progress.json",
        {
            "job_id": root.name,
            "stage": "tool_running",
            "stages": {"judging": stage},
            "answer_observations": replies,
        },
    )

    def command(argv):
        assert argv[-2].endswith("/" + root.name)
        return subprocess.check_output([sys.executable, "-c", argv[-3], str(root), argv[-1]])

    adapter = SimpleNamespace(command=MagicMock(side_effect=command), container_id="test")
    result = await read_container_progress(adapter, job)
    adapter.command.assert_called_once()
    assert result["source"] == "harbor_result_files"
    assert result["finish_count"] == 0
    assert result["stages"]["judging"] == stage
    assert result["answer_observations"] == replies
    (root / "spec.json").unlink()
    other = {"job_id": root.name, "source": "aisbench_native_predictions", "finish_count": 1}
    write_json(root / "progress.json", other)
    assert await read_container_progress(adapter, job) == other


def test_harbor_progress_passes_through_other_subcommands(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json", {"compilation": {"config": {"subcommand": "llm_accuracy"}}}
    )
    (root / "progress.json").write_text(
        '{"stage": "tool_running", "finish_count": 1}', encoding="utf-8"
    )
    payload = run_script(root)
    assert payload["finish_count"] == 1


def test_harbor_progress_ignores_unfinished_or_foreign_results(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "harbor_agent"}},
            "harbor_dispatch_contract": {"case_ids": ["case-a"]},
        },
    )
    write_json(
        root / "output" / "results" / "x" / "result.json",
        {
            "task_name": "other",
            "finished_at": "t",
            "agent_execution": {},
            "verifier_result": {},
        },
    )
    write_json(
        root / "output" / "results" / "y" / "result.json",
        {"task_name": "case-a", "agent_execution": {}, "verifier_result": {}},
    )
    payload = run_script(root)
    assert payload["finish_count"] == 0
    assert payload["cases"] == []


def _write_pier_spec(root, case_ids, aliases=None):
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "pier_agent"}},
            "harbor_dispatch_contract": {
                "case_ids": case_ids,
                **({"aliases": aliases} if aliases is not None else {}),
            },
        },
    )


def test_pier_progress_reports_finished_trials(tmp_path):
    root = tmp_path / "job"
    _write_pier_spec(
        root,
        ["abs-module-cache-flags", "abs-stepped-slices"],
        {
            "datacurve/abs-module-cache-flags": "abs-module-cache-flags",
            "datacurve/abs-stepped-slices": "abs-stepped-slices",
        },
    )
    job = root / "output" / "20261217_131831" / "jobs" / "pier_deepswe-model"
    # Pier 的 job 级 result.json 没有 task_name，不能计入样本进度。
    write_json(job / "result.json", {"n_total_trials": 2, "stats": {}})
    write_json(
        job / "abs-module-cache-flags__ib6AtdA" / "result.json",
        {
            "task_name": "datacurve/abs-module-cache-flags",
            "started_at": "2026-12-17T13:18:32Z",
            "finished_at": "2026-12-17T13:31:07Z",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1}},
            "agent_status": {"status": "submitted"},
        },
    )
    write_json(
        job / "abs-stepped-slices__qwerty" / "result.json",
        {
            "task_name": "datacurve/abs-stepped-slices",
            "started_at": "2026-12-17T13:18:32Z",
            "finished_at": "2026-12-17T13:35:11Z",
            "exception_info": {"exception_type": "RuntimeError"},
            "verifier_result": None,
            "agent_status": {"status": "failed"},
        },
    )
    write_json(
        job / "running__abc" / "result.json",
        {"task_name": "datacurve/foreign", "started_at": "t", "finished_at": None},
    )
    write_json(
        job / "foreign__xyz" / "result.json",
        {
            "task_name": "datacurve/foreign",
            "started_at": "t",
            "finished_at": "t",
            "exception_info": None,
            "verifier_result": {},
        },
    )
    payload = run_script(root)
    assert payload["source"] == "pier_result_files"
    assert payload["finish_count"] == 2
    assert payload["total_count"] == 2
    assert payload["score_count"] == 1
    assert payload["score_sum"] == 1.0
    assert payload["average_score"] == 1.0
    assert payload["cases"] == [
        {"sample_id": "abs-module-cache-flags", "state": "succeeded", "score": 1.0},
        {"sample_id": "abs-stepped-slices", "state": "failed"},
    ]


def test_pier_progress_maps_truncated_task_names(tmp_path):
    case_id = "fd-deterministic-multi-key-sorting"
    assert len(case_id) > 32
    root = tmp_path / "job"
    _write_pier_spec(root, [case_id])
    short = case_id[:32].rstrip("_-")
    write_json(
        root
        / "output"
        / "20261217_131831"
        / "jobs"
        / "pier_deepswe-model"
        / "trial__x"
        / "result.json",
        {
            "task_name": "datacurve/" + short,
            "started_at": "t",
            "finished_at": "t",
            "exception_info": None,
            "verifier_result": {"rewards": {"reward": 1}},
        },
    )
    payload = run_script(root)
    assert payload["finish_count"] == 1
    assert payload["cases"] == [
        {"sample_id": case_id, "state": "succeeded", "score": 1.0}
    ]


def test_pier_progress_projection_preserves_live_score_and_cases():
    from autoeval.evaluation.task_monitor import normalize

    task = {
        "task_name": "job-1",
        "status": "running",
        "finish_count": 2,
        "total_count": 4,
        "score_count": 2,
        "score_sum": 1.25,
        "average_score": 0.625,
        "cases": [
            {"sample_id": "case-a", "state": "succeeded", "score": 1.0},
            {"sample_id": "case-b", "state": "succeeded", "score": 0.25},
        ],
    }
    projection = normalize(
        task,
        {"task_name": "job-1"},
        "pier_result_files",
        "2026-12-22T00:00:00Z",
    )
    assert projection["score_count"] == 2
    assert projection["score_sum"] == 1.25
    assert projection["average_score"] == 0.625
    assert projection["cases"] == task["cases"]


def test_harbor_progress_reports_fractional_live_score(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "harbor_agent"}},
            "harbor_dispatch_contract": {"case_ids": ["case-a", "case-b"]},
        },
    )
    for name, reward in (("case-a", 1), ("case-b", 0.25)):
        write_json(
            root / "output" / "results" / name / "result.json",
            {
                "task_name": name,
                "finished_at": "2026-12-16T00:00:00Z",
                "agent_execution": {},
                "verifier_result": {"rewards": {"reward": reward}},
            },
        )
    payload = run_script(root)
    assert payload["score_count"] == 2
    assert payload["score_sum"] == 1.25
    assert payload["average_score"] == 0.625
    assert [item.get("score") for item in payload["cases"]] == [1.0, 0.25]


def test_pier_progress_clamps_negative_reward_to_zero(tmp_path):
    root = tmp_path / "job"
    _write_pier_spec(
        root,
        ["case-a"],
        {"trial-a": "case-a", "trial-b": "case-a"},
    )
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "pier_agent"}},
            "harbor_dispatch_contract": {
                "dataset": "DeepSWE",
                "case_ids": ["case-a"],
                "aliases": {"trial-a": "case-a", "trial-b": "case-a"},
            },
        },
    )
    for trial, reward in (("trial-a", -0.5), ("trial-b", 1.0)):
        write_json(
            root / "output" / "jobs" / trial / "result.json",
            {
                "task_name": trial,
                "finished_at": "2026-12-16T00:00:00Z",
                "exception_info": None,
                "verifier_result": {"rewards": {"reward": reward}},
            },
        )
    payload = run_script(root)
    assert payload["score_count"] == 2
    assert payload["score_sum"] == 1.0
    assert payload["average_score"] == 0.5
    assert payload["cases"] == [
        {"sample_id": "case-a", "state": "succeeded", "score": 0.5}
    ]


def test_harbor_progress_reads_automationbench_accuracy(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "harbor_agent"}},
            "harbor_dispatch_contract": {
                "dataset": "AutomationBench",
                "case_ids": ["case-a"],
            },
        },
    )
    write_json(
        root / "output" / "results" / "case-a" / "result.json",
        {
            "task_name": "case-a",
            "finished_at": "2026-12-16T00:00:00Z",
            "agent_execution": {},
            "verifier_result": {"rewards": {"reward": 0.2, "accuracy": 0.75}},
        },
    )
    payload = run_script(root)
    assert payload["score_count"] == 1
    assert payload["score_sum"] == 0.75
    assert payload["average_score"] == 0.75
    assert payload["cases"] == [
        {"sample_id": "case-a", "state": "succeeded", "score": 0.75}
    ]


def test_harbor_progress_aggregates_repeated_trials_stably(tmp_path):
    for index, rewards in enumerate(({"trial-a": 1, "trial-b": 0}, {"trial-a": 0, "trial-b": 1})):
        root = tmp_path / f"job-{index}"
        write_json(
            root / "spec.json",
            {
                "compilation": {"config": {"subcommand": "harbor_agent"}},
                "harbor_dispatch_contract": {
                    "dataset": "DeepSWE",
                    "case_ids": ["case-a"],
                    "aliases": {"trial-a": "case-a", "trial-b": "case-a"},
                },
            },
        )
        for trial, reward in rewards.items():
            write_json(
                root / "output" / "results" / trial / "result.json",
                {
                    "task_name": trial,
                    "finished_at": "2026-12-16T00:00:00Z",
                    "agent_execution": {},
                    "verifier_result": {"rewards": {"reward": reward}},
                },
            )
        payload = run_script(root)
        assert payload["finish_count"] == 1
        assert payload["total_count"] == 1
        assert payload["score_count"] == 2
        assert payload["score_sum"] == 1.0
        assert payload["average_score"] == 0.5
        assert payload["cases"] == [
            {"sample_id": "case-a", "state": "succeeded", "score": 0.5}
        ]


def test_harbor_progress_excludes_apply_failed_and_unscored_verifier(tmp_path):
    root = tmp_path / "job"
    write_json(
        root / "spec.json",
        {
            "compilation": {"config": {"subcommand": "harbor_agent"}},
            "harbor_dispatch_contract": {
                "dataset": "DeepSWE",
                "case_ids": ["case-a", "case-b"],
            },
        },
    )
    write_json(
        root / "output" / "results" / "case-a" / "result.json",
        {
            "task_name": "case-a",
            "finished_at": "2026-12-16T00:00:00Z",
            "agent_execution": {},
            "verifier_result": {"rewards": {"reward": 0, "apply_failed": 1}},
        },
    )
    write_json(
        root / "output" / "results" / "case-b" / "result.json",
        {
            "task_name": "case-b",
            "finished_at": "2026-12-16T00:00:00Z",
            "agent_execution": {},
            "verifier_result": None,
        },
    )
    payload = run_script(root)
    assert payload["finish_count"] == 2
    assert payload["total_count"] == 2
    assert "score_count" not in payload
    assert "average_score" not in payload
    assert payload["cases"] == [
        {"sample_id": "case-a", "state": "failed"},
        {"sample_id": "case-b", "state": "succeeded"},
    ]
