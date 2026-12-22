"""Harbor 运行中观测脚本的逐 case 状态测试。"""

import json
import os
import subprocess
import sys

from autoeval.planning.planning_transport import HARBOR_PROGRESS_SCRIPT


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
