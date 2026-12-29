"""Budget, capacity and follow-up monitoring at the execution boundary."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from autoeval.evaluation import inputs, monitor_counts, task_monitor
from autoeval.evaluation.models import ExecutionRound, ExecutionShard
from autoeval.evaluation.resource_allocation import acquire, demand_for, release
from autoeval.evaluation.submission import submit_planned_run
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.planning import planning_worker, routes
from autoeval.planning.schemas import PlanInput
from autoeval.reporting.task_reports import checksum


@pytest.mark.parametrize("preflight", [True, False])
async def test_budget_before_dispatch(monkeypatch, preflight, sessions):
    settings = get_settings().model_copy(
        update={"enforce_task_budget": True, "evaluation_origin": "real"}
    )
    body = PlanInput(
        target_id=uuid4(),
        resource_id=uuid4(),
        resource_kind="customer_ssh",
        dataset_concurrency=1,
        tasks=[
            {
                "dataset": "AutomationBench",
                "task_id": "automation",
                "manifest_id": uuid4(),
                "compilation_id": uuid4(),
            }
        ],
    )
    compiled = {
        "config": {"subcommand": "pier_agent", "params": {"api_base": "https://fixture.invalid"}}
    }

    async def catalog(self, model, key):
        return {
            "StandardInputCompilation": NS(payload=compiled),
            "DatasetManifest": NS(id=key, dataset_version_id=uuid4()),
            "AssetVersion": NS(asset_id=uuid4()),
            "Asset": NS(asset_key="AutomationBench"),
        }[model.__name__]

    monkeypatch.setattr(AsyncSession, "get", catalog)
    monkeypatch.setattr(inputs, "target_data", AsyncMock(return_value={"model": "test"}))
    monkeypatch.setattr(inputs, "checked_aliases", AsyncMock(return_value={}))
    profile = AsyncMock(return_value=None)
    monkeypatch.setattr("autoeval.catalog.profiles.resolve_profile", profile)
    key = str(uuid4())
    request = NS(app=NS(state=NS(sessions=sessions, settings=settings)))
    with pytest.raises(HTTPException) as caught:
        if preflight:
            await routes.preflight(body, request)
        else:
            await submit_planned_run(sessions, settings, body, None, key)
    async with sessions() as session:
        assert not await session.scalar(
            select(EvaluationRun).where(EvaluationRun.idempotency_key == key)
        )
    print(
        f"AutomationBench Pier preflight={preflight}, enforced: HTTP {caught.value.status_code} {caught.value.detail}"
    )
    assert caught.value.status_code == 422 and "HTTPS" in caught.value.detail
    profile.assert_not_awaited()
    async with sessions() as session:
        with pytest.raises(HTTPException, match="profile"):
            await inputs.resolve_inputs(
                session,
                settings,
                body.model_copy(update={"ignore_budget": True}),
                preflight=preflight,
            )
    profile.assert_awaited_once()


@pytest.fixture
async def sessions(core_postgres_url):
    engine = create_async_engine(core_postgres_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_beam_capacity_and_leases(sessions):
    item = {
        "task_id": "beam",
        "dataset": "GPQA",
        "concurrency": 1,
        "compilation": {"config": {"params": {}}},
    }
    assert demand_for(item)["mem"] == 1040
    item["compilation"]["config"]["params"]["model_type"] = "transformers_beam_cpu"
    demand = demand_for(item)
    node = {
        "node_id": str(uuid4()),
        "cpu_cores": 2,
        "mem_mb": 2048,
        "disk_gb": 20,
        "execution_ready": True,
    }
    print("Offline Beam demand:", demand)
    planning_worker.check_beam_capacity(node, [item])
    assert not node["execution_ready"]
    large = dict(node, cpu_cores=8, mem_mb=8192, execution_ready=True, blocking_reasons=[])
    planning_worker.check_beam_capacity(large, [item])
    assert large["execution_ready"]
    owner, other = uuid4(), uuid4()
    async with sessions() as session, session.begin():
        assert await acquire(session, owner, large, demand)
        assert not await acquire(session, other, large, demand)
        await release(session, owner)
        assert await acquire(session, other, large, demand)
        await release(session, other)
    print("2-core/2GiB blocked; 8-core/8GiB leases: admitted, blocked, admitted after release")


async def test_retry_stages(sessions, monkeypatch):
    rid, bid, sid, round_id = uuid4(), uuid4(), uuid4(), uuid4()
    task = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "samples": [
            {"sample_id": "a", "tool_case_id": "1"},
            {"sample_id": "b", "tool_case_id": "2"},
        ],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
    }
    payload = dict(task, samples=[{"sample_id": "b", "tool_case_id": "0"}])
    frozen = {"inputs": {"tasks": [task]}}
    digest = checksum(frozen)
    identity = {"child_id": str(sid), "task_name": str(sid), "round": 2, "dataset": "GPQA"}
    async with sessions() as session, session.begin():
        session.add(
            EvaluationRun(
                id=rid,
                trigger_scope="local-operator:orchestration",
                idempotency_key=str(rid),
                request_hash=digest,
                state="completed",
                run_mode="exploration",
                created_by="test",
            )
        )
        await session.flush()
        session.add(
            RunSnapshot(run_id=rid, schema_version="v1", canonical_body=frozen, sha256=digest)
        )
        session.add(
            ExecutionRound(
                id=round_id,
                run_id=rid,
                number=2,
                source_number=1,
                operation="case_retry",
                actor="test",
                snapshot_sha256=digest,
                scope_sha256=digest,
                selection={},
                state="completed",
            )
        )
        session.add(task_monitor.MonitorBinding(id=bid, run_id=rid, attempt=2, identity=identity))
        await session.flush()
        session.add(
            ExecutionShard(
                id=sid,
                round_id=round_id,
                position=0,
                task_id="gpqa",
                payload=payload,
                workspace_sha256=digest,
                state="completed",
            )
        )
    monkeypatch.setattr(task_monitor, "write_manifest", lambda *args: None)
    monkeypatch.setattr(task_monitor, "read_manifest", lambda *args: None)
    phase = {
        "planned_ids": ["0"],
        "events": [{"sample_id": "0", "status": "succeeded"}],
        "status": "succeeded",
    }
    task_view = {
        "task_name": str(sid),
        "status": "completed",
        "finish_count": 1,
        "total_count": 1,
        "stages": {"inference": phase, "judging": phase},
    }
    live = await task_monitor.save_observation(
        sessions, None, bid, task_view, "aisbench_native_predictions", datetime.now(UTC).isoformat()
    )
    print(
        "GPQA case_retry round=2, selected=b, alias=0, live:",
        live.get("stages")
        and [(k, v["finish_count"], v["total_count"]) for k, v in live["stages"].items()],
    )
    assert all(
        live["stages"][k]["finish_count"] == live["stages"][k]["total_count"] == 1
        for k in task_view["stages"]
    )
    async with sessions() as session, session.begin():
        binding = await session.get(task_monitor.MonitorBinding, bid)
        binding.latest = dict(live, stages=None)
        assert not await task_monitor.retry_jobs(session, uuid4(), [sid])

    def phases(settings, job):
        assert job.id == sid and job.payload == payload and job.round_number == 2
        return live["stages"]

    monkeypatch.setattr(monitor_counts, "workspace_phases", phases)
    monkeypatch.setattr(task_monitor, "terminal_counts", lambda *args: ([], {}))
    request = NS(app=NS(state=NS(sessions=sessions, settings=None)), state=NS(request_id="test"))
    terminal = (await task_monitor.latest(rid, request))["data"]
    assert terminal["stages"] == live["stages"]
    async with sessions() as session, session.begin():
        binding = await session.get(task_monitor.MonitorBinding, bid)
        binding.identity = dict(identity, round=3)
    assert not (await task_monitor.latest(rid, request))["data"].get("stages")
    print("Terminal monitor: both phases recovered; foreign run and wrong round rejected")
