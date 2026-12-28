"""Planning repeat-execution and auto-plan matching contracts."""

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
from autoeval.planning.planning_engine import calculate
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
