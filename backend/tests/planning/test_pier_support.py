"""Pier agent task planning support."""

import json
from pathlib import Path

from autoeval.planning.planning_engine import (
    apply_concurrency,
    concurrency_field,
    planning_task_type,
)
from autoeval_planner.config import (
    ResourceSpec,
    SimulationSpec,
    Target,
    TaskSet,
    TaskSpec,
    ThroughputSpec,
)
from autoeval_planner.library.db import Library
from autoeval_planner.taskset import plan_tasks


def test_plan_pier_config_reads_n_concurrent(tmp_path: Path):
    library = Library(tmp_path / "lib.sqlite3")
    library.add_alias("DeepSWE", "pier/pier_agent", "DeepSWE")
    config = tmp_path / "pier.json"
    config.write_text(
        json.dumps(
            {
                "tool": "pier",
                "subcommand": "pier_agent",
                "params": {
                    "abbr": "asset-id",
                    "path": "/home/demo/assets/pier_agent/deepswe/tasks",
                    "n_attempts": 1,
                    "n_concurrent": 2,
                },
            }
        ),
        encoding="utf-8",
    )
    taskset = TaskSet(
        path=tmp_path / "tasks.json",
        base_dir=tmp_path,
        target=Target(base_url="https://model.example.invalid/v1", model="m"),
        throughput=ThroughputSpec(mode="inline", inline={"decode_tps": 100, "max_concurrency": 4}),
        resources=ResourceSpec(),
        tasks=(TaskSpec(task_id="DeepSWE", config_path="pier.json", case_count=2),),
        simulation=SimulationSpec(runs=3, seed=1),
    )
    (planned,) = plan_tasks(taskset, library)
    library.close()
    assert planned.task_type == "pier/pier_agent"
    assert planned.dataset_alias == "DeepSWE"
    assert planned.dataset_key == "DeepSWE"
    assert planned.declared_case_concurrency == 2
    assert planned.attempts == 1


def test_pier_concurrency_field_and_apply(monkeypatch):
    from autoeval.planning import planning_engine

    monkeypatch.setattr(planning_engine, "validate_config", lambda config: None)
    config = {
        "tool": "pier",
        "subcommand": "pier_agent",
        "params": {"path": "/tmp/tasks", "n_concurrent": 1, "timeout": 60},
    }
    assert planning_task_type(config) == "pier/pier_agent"
    assert concurrency_field(config) == "n_concurrent"
    compilation = {
        "config": config,
        "locked_fields": {"tool": "pier", "subcommand": "pier_agent", "params.timeout": 60},
    }
    result = apply_concurrency(compilation, 3)
    params = result["config"]["params"]
    assert params["n_concurrent"] == 3
    assert "n_concurrent_trials" not in params
    assert "max_num_workers" not in params
    assert result["locked_fields"] == compilation["locked_fields"]
