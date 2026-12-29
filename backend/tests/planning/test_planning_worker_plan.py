"""Plan worker lifecycle, cancellation and preflight-wait regressions."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autoeval.planning import planning_worker
from autoeval.planning.models import PlanningArtifact, PlanningJob


class _Session:
    def __init__(self, job, curve, *, artifact=None, artifacts=None, observations=()):
        self.job = job
        self.curve = curve
        self.artifact = artifact
        self.artifacts = artifacts or {}
        self.observations = observations

    def begin(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, model, identifier):
        if model is PlanningJob:
            return self.job
        if model is PlanningArtifact:
            if identifier in self.artifacts:
                return self.artifacts[identifier]
            if str(identifier) in self.artifacts:
                return self.artifacts[str(identifier)]
            return self.artifact if self.artifact is not None else self.curve
        return None

    async def execute(self, _statement):
        return SimpleNamespace(all=lambda: list(self.observations))


def _sessions(session):
    return lambda: session


def _inputs():
    return {"throughput_profile_id": "curve-id", "tasks": []}


def _snapshot():
    return SimpleNamespace(
        payload={"planner_ready": True, "execution_ready": True}, sha256="a" * 64
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "observed", "expected_state", "expect_cleanup"),
    [
        ("running", SimpleNamespace(state="cancelled", reason="cancelled"), "cancelled", True),
        ("unresolved", SimpleNamespace(state="unknown", reason=None), "unresolved", False),
    ],
)
async def test_plan_cancel_after_submit_uses_remote_cancel_and_verification(
    monkeypatch, previous, observed, expected_state, expect_cleanup
):
    identifier = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state=previous,
        kind="plan",
        cancel_requested=True,
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    session = _Session(job, curve)
    adapter = SimpleNamespace(
        submit=AsyncMock(),
        cancel=AsyncMock(return_value=observed),
        status=AsyncMock(),
        collect=AsyncMock(),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(planning_worker, "current_preflight", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(planning_worker, "artifact", AsyncMock())

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    adapter.submit.assert_not_awaited()
    adapter.cancel.assert_awaited_once()
    assert adapter.cancel.await_args.args[0].external_job_id == str(identifier)
    assert any(call.kwargs.get("state") == expected_state for call in set_job.await_args_list)
    if expect_cleanup:
        adapter.cleanup.assert_awaited_once()
    else:
        adapter.cleanup.assert_not_awaited()


@pytest.mark.asyncio
async def test_plan_wait_rereads_snapshot_completed_between_queries(monkeypatch):
    identifier = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state="pending",
        kind="plan",
        cancel_requested=False,
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    session = _Session(job, curve)
    adapter = SimpleNamespace(
        submit=AsyncMock(
            return_value=SimpleNamespace(external_job_id="job", submission_key=str(identifier))
        ),
        cancel=AsyncMock(),
        status=AsyncMock(return_value=SimpleNamespace(state="succeeded", reason=None)),
        collect=AsyncMock(return_value={"result": {"report": {"plan": {}}}}),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(
        planning_worker, "current_preflight", AsyncMock(side_effect=[None, _snapshot()])
    )
    monkeypatch.setattr(
        "autoeval.planning.artifacts.matching_preflight_jobs", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(
        planning_worker, "artifact", AsyncMock(return_value=SimpleNamespace(id="artifact-id"))
    )
    calls = []

    def calculate(*args, **kwargs):
        calls.append(args)
        return {"plan": {}}

    monkeypatch.setattr("autoeval.planning.planning_engine.calculate", calculate)

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    assert len(calls) == 1
    adapter.submit.assert_not_awaited()
    assert any(call.kwargs.get("state") == "completed" for call in set_job.await_args_list)
    assert not any(
        (call.kwargs.get("result") or {}).get("error_code") == "plan_preflight_required"
        for call in set_job.await_args_list
    )


@pytest.mark.asyncio
async def test_plan_wait_verifies_completed_preflight_snapshot_id(monkeypatch):
    identifier = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state="pending",
        kind="plan",
        cancel_requested=False,
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    artifact = SimpleNamespace(
        payload={"planner_ready": True, "execution_ready": True}, sha256="a" * 64
    )
    completed = SimpleNamespace(
        state="completed",
        result={
            "resource_snapshot_id": str(snapshot_id),
            "execution_ready": True,
            "planner_ready": True,
        },
    )
    session = _Session(job, curve, artifacts={snapshot_id: artifact})
    adapter = SimpleNamespace(
        submit=AsyncMock(
            return_value=SimpleNamespace(external_job_id="job", submission_key=str(identifier))
        ),
        cancel=AsyncMock(),
        status=AsyncMock(return_value=SimpleNamespace(state="succeeded", reason=None)),
        collect=AsyncMock(return_value={"result": {"report": {"plan": {}}}}),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(planning_worker, "current_preflight", AsyncMock(return_value=None))
    matching = AsyncMock(side_effect=[[], [completed]])
    monkeypatch.setattr("autoeval.planning.artifacts.matching_preflight_jobs", matching)
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(
        planning_worker, "artifact", AsyncMock(return_value=SimpleNamespace(id="artifact-id"))
    )
    calls = []

    def calculate(*args, **kwargs):
        calls.append(args)
        return {"plan": {}}

    monkeypatch.setattr("autoeval.planning.planning_engine.calculate", calculate)

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    assert len(calls) == 1
    adapter.submit.assert_not_awaited()
    assert any(call.kwargs.get("state") == "completed" for call in set_job.await_args_list)


@pytest.mark.asyncio
async def test_plan_local_running_restart_reuses_local_execution_without_remote_status(monkeypatch):
    identifier = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state="running",
        kind="plan",
        cancel_requested=False,
        result={"execution_mode": "local"},
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    session = _Session(job, curve)
    adapter = SimpleNamespace(
        submit=AsyncMock(),
        cancel=AsyncMock(),
        status=AsyncMock(),
        collect=AsyncMock(),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(planning_worker, "current_preflight", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(
        planning_worker, "artifact", AsyncMock(return_value=SimpleNamespace(id="artifact-id"))
    )
    calls = []

    def calculate(*args, **kwargs):
        calls.append(args)
        return {"plan": {}}

    monkeypatch.setattr("autoeval.planning.planning_engine.calculate", calculate)

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    assert len(calls) == 1
    adapter.status.assert_not_awaited()
    adapter.cleanup.assert_not_awaited()
    assert any(call.kwargs.get("state") == "completed" for call in set_job.await_args_list)
    assert any(
        (call.kwargs.get("result") or {}).get("execution_mode") == "local"
        for call in set_job.await_args_list
    )


@pytest.mark.asyncio
async def test_plan_local_running_restart_cancel_skips_calculate_and_remote(monkeypatch):
    identifier = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state="running",
        kind="plan",
        cancel_requested=True,
        result={"execution_mode": "local"},
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    session = _Session(job, curve)
    adapter = SimpleNamespace(
        submit=AsyncMock(),
        cancel=AsyncMock(),
        status=AsyncMock(),
        collect=AsyncMock(),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(planning_worker, "current_preflight", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(
        planning_worker, "artifact", AsyncMock(return_value=SimpleNamespace(id="artifact-id"))
    )
    calculate = AsyncMock()
    monkeypatch.setattr("autoeval.planning.planning_engine.calculate", calculate)

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    calculate.assert_not_awaited()
    adapter.status.assert_not_awaited()
    adapter.cancel.assert_not_awaited()
    assert any(call.kwargs.get("state") == "cancelled" for call in set_job.await_args_list)


@pytest.mark.asyncio
async def test_plan_history_query_reads_only_needed_columns_and_filters_real_runs(monkeypatch):
    from datetime import UTC, datetime

    from sqlalchemy.dialects import postgresql

    identifier = uuid.uuid4()
    job = SimpleNamespace(
        payload=_inputs(),
        state="pending",
        kind="plan",
        cancel_requested=False,
    )
    curve = SimpleNamespace(payload={"curve": {"decode_tps": 100, "max_concurrency": 4}})
    row = SimpleNamespace(
        run_id=uuid.uuid4(),
        repeat_index=1,
        dataset_key="GPQA",
        sample_id="gpqa_diamond:0",
        attempt_no=2,
        state="succeeded",
        tool_metadata={"input_tokens": 10, "output_tokens": 5},
        finished_at=datetime(2026, 12, 28, tzinfo=UTC),
    )

    class HistorySession(_Session):
        def __init__(self):
            super().__init__(job, curve, observations=[row])
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)
            return SimpleNamespace(all=lambda: list(self.observations))

    session = HistorySession()
    adapter = SimpleNamespace(
        submit=AsyncMock(
            return_value=SimpleNamespace(external_job_id="job", submission_key=str(identifier))
        ),
        cancel=AsyncMock(),
        status=AsyncMock(return_value=SimpleNamespace(state="succeeded", reason=None)),
        collect=AsyncMock(return_value={"result": {"report": {"plan": {}}}}),
        cleanup=AsyncMock(),
    )
    set_job = AsyncMock()
    monkeypatch.setattr(planning_worker, "transport", AsyncMock(return_value=adapter))
    monkeypatch.setattr(planning_worker, "current_preflight", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(planning_worker, "set_job", set_job)
    monkeypatch.setattr(
        planning_worker, "artifact", AsyncMock(return_value=SimpleNamespace(id="artifact-id"))
    )
    captured = {}

    def calculate(*args, **kwargs):
        captured["history"] = args[3]
        return {"plan": {}}

    monkeypatch.setattr("autoeval.planning.planning_engine.calculate", calculate)

    await planning_worker.execute_job(_sessions(session), SimpleNamespace(), identifier)

    statement = session.statements[-1]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    select_part = sql.split("FROM", 1)[0]
    assert "canonical_body" not in select_part
    assert "run_snapshot.canonical_body ->>" in sql
    adapter.submit.assert_not_awaited()
    assert captured["history"] == [
        {
            "run_id": str(row.run_id),
            "repeat_index": 1,
            "dataset": "GPQA",
            "sample_id": "gpqa_diamond:0",
            "attempt": 2,
            "state": "succeeded",
            "metadata": {"input_tokens": 10, "output_tokens": 5},
            "finished_at": "2026-12-28T00:00:00+00:00",
        }
    ]
