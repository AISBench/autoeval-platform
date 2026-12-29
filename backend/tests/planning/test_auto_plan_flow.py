"""Planning repeat-execution and auto-plan matching contracts."""

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker

from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.planning.artifacts import matching_preflight_jobs
from autoeval.planning.models import PlanningJob
from autoeval.planning.planning_engine import (
    PLANNING_TASK_SPECS_FIELD,
    build_planning_task_specs,
    calculate,
)
from autoeval.planning.schemas import TaskInput


def _inputs():
    return {
        "target": {"base_url": "https://fixture.invalid", "model": "TEST-no-model"},
        "dataset_concurrency": 1,
        "runs": 4,
        "seed": 42,
        "tasks": [
            {
                "task_id": "gpqa",
                "dataset": "GPQA",
                "attempts": 1,
                "concurrency": 2,
                "repeat_count": 3,
                "samples": [{"sample_id": "0"}, {"sample_id": "1"}],
                "compilation": {
                    "config": {
                        "tool": "ais_bench",
                        "subcommand": "llm_accuracy",
                        "params": {"datasets": ["fixture_gpqa"], "batch_size": 2},
                    },
                    "locked_fields": {},
                },
            }
        ],
    }


@pytest.mark.parametrize("recommend", [False, True])
def test_repeat_dataset_report_uses_source_keys_and_expanded_rows(tmp_path, recommend):
    data = _inputs()
    data["dataset_concurrency"] = 2
    report = calculate(
        data, {"decode_tps": 100, "max_concurrency": 4}, None, [], tmp_path, recommend=recommend
    )
    assert report["plan"]["dataset_order"] == ["gpqa"]
    assert "gpqa" in report["plan"]["case_concurrency"]
    assert [row["source_task_id"] for row in report["tasks"]] == ["gpqa", "gpqa", "gpqa"]
    assert [row["repeat_index"] for row in report["tasks"]] == [1, 2, 3]
    assert {row["repeat_count"] for row in report["tasks"]} == {3}
    source_limit = report["plan"]["case_concurrency"]["gpqa"]
    assert {report["plan"]["case_concurrency"][row["task_id"]] for row in report["tasks"]} == {
        source_limit
    }
    assert len({report["plan"]["case_concurrency"][row["task_id"]] for row in report["tasks"]}) == 1
    assert len(report["plan"]["timeline"]) == 3
    if recommend:
        assert 1 <= report["plan"]["dataset_concurrency"] <= 3
    else:
        assert report["plan"]["dataset_concurrency"] == 2


def test_total_concurrency_caps_global_in_flight_across_repeated_tasks(tmp_path):
    data = _inputs()
    data["tasks"][0]["repeat_count"] = 3
    data["tasks"][0]["samples"] = [{"sample_id": str(index)} for index in range(64)]
    curve = {
        "source": "probe",
        "levels": [{"concurrency": 64, "decode_tps": 1000.0, "ttft_sec": 0.1, "error_rate": 0.0}],
    }
    unlimited = calculate(
        {**data, "total_concurrency": None},
        curve,
        None,
        [],
        tmp_path / "unlimited",
        recommend=True,
    )
    assert unlimited["plan"]["dataset_concurrency"] == 3
    assert unlimited["plan"]["case_concurrency"]["gpqa"] == 64

    capped = calculate(
        {**data, "total_concurrency": 64},
        curve,
        None,
        [],
        tmp_path / "capped",
        recommend=True,
    )
    assert capped["plan"]["dataset_concurrency"] == 1
    assert capped["plan"]["case_concurrency"] == {
        "repeat_1_1": 64,
        "repeat_1_2": 64,
        "repeat_1_3": 64,
        "gpqa": 64,
    }

    lowered = calculate(
        {**data, "total_concurrency": 16},
        curve,
        None,
        [],
        tmp_path / "lowered",
        recommend=True,
    )
    assert lowered["plan"]["dataset_concurrency"] == 1
    assert lowered["plan"]["case_concurrency"] == {
        "repeat_1_1": 16,
        "repeat_1_2": 16,
        "repeat_1_3": 16,
        "gpqa": 16,
    }


def test_simulation_runs_respects_case_budget():
    from autoeval.planning.planning_engine import SIMULATION_CASE_BUDGET, simulation_runs

    assert SIMULATION_CASE_BUDGET == 30_000
    assert simulation_runs({"runs": 100, "tasks": []}) == 100
    assert (
        simulation_runs(
            {
                "runs": 100,
                "tasks": [
                    {"samples": [{}] * 1000, "repeat_count": 3, "attempts": 1},
                ],
            }
        )
        == 10
    )
    assert (
        simulation_runs(
            {
                "runs": 4,
                "tasks": [{"samples": [{}] * 1000, "repeat_count": 3, "attempts": 1}],
            }
        )
        == 4
    )
    assert (
        simulation_runs(
            {
                "runs": 100,
                "tasks": [{"samples": [{}] * 100_000, "repeat_count": 3, "attempts": 1}],
            }
        )
        == 1
    )


def test_plan_input_total_concurrency_serialization_and_bounds():
    from autoeval.planning.schemas import PlanInput

    common = {
        "target_id": uuid4(),
        "resource_id": uuid4(),
        "resource_kind": "customer_ssh",
        "tasks": [
            {
                "task_id": "GPQA",
                "dataset": "GPQA",
                "compilation_id": uuid4(),
                "manifest_id": uuid4(),
            }
        ],
    }
    assert "total_concurrency" not in PlanInput(**common).model_dump()
    assert PlanInput(**common, total_concurrency=8).model_dump()["total_concurrency"] == 8
    assert PlanInput(**common, total_concurrency=1).total_concurrency == 1
    assert PlanInput(**common, total_concurrency=1024).total_concurrency == 1024
    for invalid in (0, -1, 1025):
        with pytest.raises(ValidationError):
            PlanInput(**common, total_concurrency=invalid)


def test_task_input_repeat_count_serialization_and_bounds():
    common = {
        "task_id": "GPQA",
        "dataset": "GPQA",
        "compilation_id": uuid4(),
        "manifest_id": uuid4(),
    }
    default = TaskInput(**common)
    assert "repeat_count" not in default.model_dump()
    repeated = TaskInput(**common, repeat_count=2)
    assert repeated.model_dump()["repeat_count"] == 2
    TaskInput(**common, repeat_count=1)
    TaskInput(**common, repeat_count=10)
    for invalid in (0, 11, True, "2"):
        with pytest.raises(ValidationError):
            TaskInput(**common, repeat_count=invalid)


@pytest.mark.asyncio
async def test_matching_preflight_jobs_filters_identity_and_state():
    base = {
        "target_id": "target",
        "resource_id": "resource",
        "resource_kind": "customer_ssh",
        "resource_ids": ["resource"],
        "tasks": [
            {
                "task_id": "GPQA",
                "dataset": "GPQA",
                "compilation_id": "compilation",
                "compilation_sha256": "a" * 64,
                "manifest_id": "manifest",
                "manifest_sha256": "b" * 64,
                "profile_sha256": "c" * 64,
                "assigned_resource_id": "resource",
                "assigned_resource_kind": "customer_ssh",
                "execution_template": {"image_id": "image"},
                "tool": {"revision": "rev"},
            }
        ],
    }
    other = {**base, "target_id": "other"}
    rows = SimpleNamespace(
        all=lambda: [
            SimpleNamespace(id="match", payload=base),
            SimpleNamespace(id="other", payload=other),
        ]
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
    matched = await matching_preflight_jobs(session, {**base, "repeat_count": 3})
    assert [row.id for row in matched] == ["match"]
    query = session.scalars.await_args.args[0]
    assert "planning_job.state" in str(query.whereclause) or query.whereclause is not None
    compiled = str(
        query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "LIMIT" not in compiled.upper()
    for field in ("resource_id", "resource_kind", "target_id"):
        assert f"'{field}'" in compiled


@pytest.mark.asyncio
async def test_matching_preflight_jobs_finds_older_match_after_many_newer_selections(
    core_postgres_url,
):
    base = {
        "target_id": "target",
        "resource_id": "resource",
        "resource_kind": "customer_ssh",
        "resource_ids": ["resource"],
        "tasks": [
            {
                "task_id": "GPQA",
                "dataset": "GPQA",
                "compilation_id": "compilation",
                "compilation_sha256": "a" * 64,
                "manifest_id": "manifest",
                "manifest_sha256": "b" * 64,
                "profile_sha256": "c" * 64,
                "assigned_resource_id": "resource",
                "assigned_resource_kind": "customer_ssh",
                "execution_template": {"image_id": "image"},
                "tool": {"revision": "rev"},
            }
        ],
    }
    settings = Settings(
        _env_file=None,
        environment="test",
        auth_mode="local",
        database_url=core_postgres_url,
    )
    engine, _ = create_database(settings)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            sessions = async_sessionmaker(
                connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            async with sessions() as session:
                now = datetime.now(UTC)
                match = PlanningJob(
                    kind="preflight",
                    state="pending",
                    payload=base,
                    created_at=now - timedelta(minutes=1),
                )
                session.add(match)
                # 同节点同目标下 25 条更新的其它选择预检：旧实现按最近 20 条截断会漏掉 match。
                for index in range(25):
                    session.add(
                        PlanningJob(
                            kind="preflight",
                            state="pending",
                            payload={
                                **base,
                                "tasks": [
                                    {
                                        **base["tasks"][0],
                                        "compilation_id": f"other-{index}",
                                    }
                                ],
                            },
                            created_at=now + timedelta(seconds=index),
                        )
                    )
                await session.flush()
                matched = await matching_preflight_jobs(
                    session,
                    {**base, "repeat_count": 3},
                    states=("pending", "running"),
                )
                assert [str(row.id) for row in matched] == [str(match.id)]
            await transaction.rollback()
    finally:
        await engine.dispose()


def _pier_inputs(task_id="deepswe", count=4):
    return {
        "target": {"base_url": "https://fixture.invalid/v1", "model": "TEST-no-model"},
        "dataset_concurrency": 1,
        "runs": 2,
        "seed": 42,
        "tasks": [
            {
                "task_id": task_id,
                "dataset": "DeepSWE",
                "attempts": 1,
                "concurrency": 1,
                "samples": [{"sample_id": f"sample-{index}"} for index in range(count)],
                "compilation": {
                    "config": {
                        "tool": "pier",
                        "subcommand": "pier_agent",
                        "params": {"path": "/data/deep-swe/tasks", "n_concurrent": 1},
                    },
                    "locked_fields": {},
                },
            }
        ],
    }


def _node_snapshot(*, cpu=16, mem=65536, disk=10, networks=10, node_id="node-b"):
    return {
        "captured_at": "2026-12-28T00:00:00+00:00",
        "cpu_cores": cpu,
        "mem_mb": mem,
        "disk_gb": disk,
        "network_available": networks,
        "node_id": node_id,
    }


def test_pier_planning_matches_execution_resource_demand(tmp_path):
    from autoeval.evaluation.resource_allocation import demand_for, fits

    inputs = _pier_inputs()
    node = _node_snapshot(disk=10, networks=10)
    snapshot = {**node, "task_resources": {"deepswe": node}}
    report = calculate(
        inputs,
        {"decode_tps": 100, "max_concurrency": 4},
        snapshot,
        [],
        tmp_path,
        recommend=True,
    )
    concurrency = report["plan"]["case_concurrency"]["deepswe"]
    assert 1 <= concurrency <= 2
    assert report["conditional"] is False
    item = copy.deepcopy(inputs["tasks"][0])
    item["concurrency"] = concurrency
    assert fits(demand_for(item), {}, node)


def test_agent_resource_cap_above_total_concurrency_keeps_feasible_candidates(tmp_path):
    inputs = _pier_inputs("deepswe", count=64)
    inputs["total_concurrency"] = 8
    node = _node_snapshot(cpu=31, mem=131072, disk=200, networks=10)
    snapshot = {**node, "task_resources": {"deepswe": node}}
    curve = {
        "source": "probe",
        "levels": [{"concurrency": 64, "decode_tps": 1000.0, "ttft_sec": 0.1, "error_rate": 0.0}],
    }
    report = calculate(
        inputs,
        curve,
        snapshot,
        [],
        tmp_path / "agent-total-cap",
        recommend=True,
    )
    assert report["conditional"] is False
    assert 1 <= report["plan"]["case_concurrency"]["deepswe"] <= 8


def test_multi_node_plan_respects_each_assigned_node_capacity(tmp_path):
    from autoeval.evaluation.resource_allocation import demand_for, fits

    inputs = _pier_inputs()
    automation = {
        "task_id": "automationbench",
        "dataset": "AutomationBench",
        "attempts": 1,
        "concurrency": 1,
        "samples": [{"sample_id": "task-a"}, {"sample_id": "task-b"}],
        "compilation": {
            "config": {
                "tool": "ais_bench",
                "subcommand": "harbor_agent",
                "params": {
                    "dataset_abbr": "fixture_automation",
                    "path": "/data/automation/tasks",
                    "n_concurrent_trials": 1,
                },
            },
            "locked_fields": {},
        },
    }
    inputs["tasks"].insert(0, automation)
    inputs["dataset_concurrency"] = 2
    node_a = _node_snapshot(cpu=32, mem=131072, disk=200, networks=10, node_id="node-a")
    node_b = _node_snapshot(cpu=16, mem=65536, disk=10, networks=2, node_id="node-b")
    snapshot = {
        **node_a,
        "task_resources": {"automationbench": node_a, "deepswe": node_b},
    }
    report = calculate(
        inputs,
        {"decode_tps": 100, "max_concurrency": 4},
        snapshot,
        [],
        tmp_path,
        recommend=True,
    )
    pier_concurrency = report["plan"]["case_concurrency"]["deepswe"]
    assert 1 <= pier_concurrency <= 2
    assert report["conditional"] is False
    pier_item = copy.deepcopy(inputs["tasks"][1])
    pier_item["concurrency"] = pier_concurrency
    assert fits(demand_for(pier_item), {}, node_b)


def test_unhealthy_curve_keeps_original_settings_and_warns(tmp_path):
    data = _inputs()
    snapshot = {
        "captured_at": "2026-12-28T00:00:00+00:00",
        "cpu_cores": 16,
        "mem_mb": 65536,
        "disk_gb": 100,
        "network_available": 16,
    }
    curve = {
        "source": "probe",
        "levels": [
            {"concurrency": 1, "decode_tps": 100.0, "error_rate": 0.0},
            {"concurrency": 2, "decode_tps": 50.0, "error_rate": 0.5},
        ],
    }
    report = calculate(data, curve, snapshot, [], tmp_path / "mixed", recommend=True)
    assert report["plan"]["case_concurrency"]["gpqa"] == 1
    assert report["conditional"] is False
    assert any("异常档位" in warning for warning in report["warnings"])

    no_healthy = calculate(
        data,
        {"source": "probe", "levels": [{"concurrency": 1, "decode_tps": 100.0, "error_rate": 0.5}]},
        snapshot,
        [],
        tmp_path / "none",
        recommend=True,
    )
    assert no_healthy["conditional"] is True
    assert any("没有健康档位" in warning for warning in no_healthy["warnings"])


def test_pier_custom_task_id_matches_canonical_history(tmp_path):
    history = [
        {
            "run_id": "r1",
            "dataset": "DeepSWE",
            "sample_id": "sample-0",
            "attempt": 1,
            "state": "succeeded",
            "metadata": {"input_tokens": 100, "output_tokens": 100, "duration_sec": 10},
            "finished_at": "2026-12-28T00:00:00Z",
        }
    ]
    curve = {"decode_tps": 100, "max_concurrency": 4}
    default_report = calculate(
        _pier_inputs("deepswe", count=8), curve, None, history, tmp_path / "default"
    )
    custom_inputs = _pier_inputs("custom", count=8)
    raw_report = calculate(copy.deepcopy(custom_inputs), curve, None, history, tmp_path / "raw")
    specs = build_planning_task_specs(copy.deepcopy(custom_inputs))
    assert specs is not None
    normalized_report = calculate(
        {**copy.deepcopy(custom_inputs), PLANNING_TASK_SPECS_FIELD: specs},
        curve,
        None,
        history,
        tmp_path / "normalized",
    )
    assert default_report["tasks"][0]["source_runs"] == ["r1"]
    assert raw_report["tasks"][0]["source_runs"] == ["r1"]
    assert raw_report["tasks"][0]["data_quality"] == "history"
    assert normalized_report["tasks"][0]["source_runs"] == ["r1"]
    assert (
        raw_report["estimate"]["total_duration_sec"]
        == normalized_report["estimate"]["total_duration_sec"]
    )
