"""Custom compilation, planning and reply recovery on disposable PostgreSQL."""

import json
import uuid
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_custom_config_versions import PARAMS, seed, seed_dataset

from autoeval.catalog.datasets import canonical_manifest
from autoeval.catalog.standard_compilation import digest
from autoeval.catalog.standard_inputs import StandardInputCompilation
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.models import DatasetExecution
from autoeval.evaluation.reply_quality import merge_observations, overview, quality_rows
from autoeval.evaluation.submission import create_run
from autoeval.evaluation.task_monitor import MonitorBinding
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.planning.models import PlanningArtifact, PlanningJob
from autoeval.planning.planning_engine import calculate
from autoeval.planning.schemas import PlanInput
from autoeval.reporting.unified_outputs import archive_output
from autoeval_runtime.answer_quality import live_trials
from autoeval_runtime.trial_replies import record_completion

PREFIX = "/api/autoeval/v1"


@pytest.fixture
def configured(core_postgres_url, monkeypatch):
    settings = Settings(
        environment="test",
        auth_mode="local",
        database_url=core_postgres_url,
        evaluation_origin="real",
        allowed_model_hosts=["fixture.invalid"],
    )
    app = create_app(settings)
    monkeypatch.setattr(
        "autoeval.resources.runtime_selection.preflight_selection", AsyncMock(return_value=None)
    )
    objects = {}
    monkeypatch.setattr(
        "autoeval.planning.artifacts.write_manifest",
        lambda _, key, data: objects.update({key: data}),
    )
    monkeypatch.setattr(
        "autoeval.planning.planning_transport.select_execution_template",
        lambda settings, candidates, supported, task: (
            str(candidates[0]),
            {"image_id": "fixture", "readonly_mounts": []},
        ),
    )
    monkeypatch.setattr(
        "autoeval.evaluation.inputs.read_manifest",
        lambda settings, m: {
            "samples": [
                {"sample_id": f"id-{i}", "sha256": digest(i)} for i in range(m.sample_count)
            ]
        },
    )
    with TestClient(app) as client:
        yield app.state.sessions, settings, client


def resolve(client, model, target, sources):
    name = uuid.uuid4().hex
    saved = client.post(
        PREFIX + "/test-configs",
        json={
            "config_key": name,
            "display_name": "Review",
            "version_label": "v1",
            "expected_version": 0,
            "model_asset_id": model,
            "standard_inputs": {d: s[0] for d, s in sources.items()},
            "profile_bindings": {d: s[1][0][0] for d, s in sources.items()},
            "items": {d: s[2] for d, s in sources.items()},
        },
    )
    assert saved.status_code == 201, saved.text
    response = client.post(
        PREFIX + "/planning/resolve-custom-config",
        json={"target_id": target, "config_version_id": saved.json()["data"]["id"]},
    )
    assert response.status_code == 200, response.text
    rows = response.json()["data"]
    assert all(r["compilation_id"] and not r["blocking_reasons"] for r in rows), rows
    return PlanInput(
        target_id=target,
        resource_kind="customer_ssh",
        resource_id=uuid.uuid4(),
        tasks=[
            {
                "task_id": r["dataset"],
                "dataset": r["dataset"],
                "manifest_id": r["manifest_id"],
                "compilation_id": r["compilation_id"],
            }
            for r in rows
        ],
    )


def test_harbor_default_submission(configured, monkeypatch):
    sessions, settings, client = configured
    model, source, targets, rules = client.portal.call(partial(seed, sessions, dataset="DeepSWE"))
    plan = resolve(
        client,
        model,
        targets[0],
        {"DeepSWE": (source, rules, dict(PARAMS, temperature=1, top_p=1))},
    )

    async def preflight(db, inputs):
        return SimpleNamespace(
            sha256="f" * 64,
            payload={
                "execution_ready": True,
                "supported_datasets": ["DeepSWE"],
                "execution_templates": {
                    t["task_id"]: t["execution_template"] for t in inputs["tasks"]
                },
                "cpu_cores": 64,
                "mem_mb": 131072,
                "disk_gb": 256,
                "network_available": 10,
            },
        )

    monkeypatch.setattr("autoeval.evaluation.submission.current_preflight", preflight)

    async def submit(value):
        async with sessions() as db:
            plan.tasks[0].concurrency = value
            response = await create_run(db, settings, plan, None, str(uuid.uuid4()))
            assert response["state"] == "accepted"
            snapshot = await db.scalar(
                select(RunSnapshot).where(RunSnapshot.run_id == uuid.UUID(response["run_id"]))
            )
            task = snapshot.canonical_body["inputs"]["tasks"][0]
            original = await db.get(StandardInputCompilation, plan.tasks[0].compilation_id)
            assert original.payload["config"]["params"]["max_num_workers"] == 3
            params = task["compilation"]["config"]["params"]
            print(
                "Harbor concurrency",
                value,
                "run",
                response["run_id"],
                "accepted, workers",
                params["max_num_workers"],
            )
            assert task["concurrency"] == 2 and params["max_num_workers"] == 1
            return task["compilation"]

    assert client.portal.call(submit, None) == client.portal.call(submit, 2)


@pytest.mark.parametrize("mixed", [False, True])
def test_custom_pier_plan(configured, tmp_path, mixed):
    sessions, _, client = configured
    model, source, targets, rules = client.portal.call(
        partial(seed, sessions, dataset="DeepSWE", pier=True, scoped=True)
    )
    sources = {"DeepSWE": (source, rules, {"scope": "Lite", "concurrency": 2})}
    if mixed:

        async def model_name():
            from autoeval.catalog.models import Asset

            async with sessions() as db:
                return (await db.get(Asset, uuid.UUID(model))).name

        gpqa, profiles = client.portal.call(
            partial(
                seed_dataset,
                sessions,
                client.portal.call(model_name),
                "GPQA",
                None,
                None,
                built_in=True,
            )
        )
        sources["GPQA"] = (gpqa, profiles, PARAMS)
    plan = resolve(client, model, targets[0], sources)
    curve = {
        "target_id": targets[0],
        "resource_id": str(plan.resource_id),
        "resource_kind": "customer_ssh",
        "decode_tps": 100,
        "max_concurrency": 4,
    }

    async def bind():
        async with sessions.begin() as db:
            item = PlanningArtifact(
                kind="throughput", sha256=digest(curve), payload=curve, object_key="fixture"
            )
            db.add(item)
            await db.flush()
            return item.id

    plan.throughput_profile_id = client.portal.call(bind)
    response = client.post(PREFIX + "/planning/plans", json=plan.model_dump(mode="json"))
    assert response.status_code == 202, response.text

    async def read():
        async with sessions() as db:
            return (await db.get(PlanningJob, uuid.UUID(response.json()["data"]["id"]))).payload

    payload = client.portal.call(read)
    node = {
        "node_id": "test",
        "cpu_cores": 32,
        "mem_mb": 65536,
        "disk_gb": 150,
        "network_available": 8,
        "captured_at": "2026-12-28T00:00:00Z",
    }
    report = calculate(payload, curve, node, [], tmp_path, recommend=True)
    values = report["plan"]["case_concurrency"]
    print("Custom Pier /planning/plans", response.status_code, "planned:", values)
    assert set(values) == set(sources)


@pytest.mark.parametrize("mode", ["total", "trajectory", "cancel", "unmatched"])
async def test_pier_archive_reply_recovery(core_postgres_url, tmp_path, monkeypatch, mode):
    settings = Settings(environment="test", database_url=core_postgres_url)
    engine, sessions = create_database(settings)
    run_id, child_id = uuid.uuid4(), uuid.uuid4()
    run = EvaluationRun(
        id=run_id,
        trigger_scope="local-operator:orchestration",
        idempotency_key=str(run_id),
        request_hash="a" * 64,
        state="cancelled",
        run_mode="exploration",
        created_by="fixture",
    )
    case = {
        "case_id": "a",
        "attempt": 1,
        "status": "success",
        "score": 1,
        "output_tokens": 12,
        "trial_name": "t",
    }
    steps = [
        {"source": "agent", "response_id": "first", "output_tokens": 8, "message": "A"},
        {"source": "agent", "response_id": "second", "output_tokens": 4, "message": "B"},
    ]
    observations = []
    if mode in ("cancel", "unmatched"):
        steps[1].update(output_tokens=0, message="")
        case["output_tokens"] = 8
        journal = tmp_path / "sample-dispatch"
        journal.mkdir()
        (journal / "marker").write_text(json.dumps({"trial_name": "t", "tool_case_id": "id"}))
        stamp = datetime.now(UTC)
        record_completion(
            journal,
            "t",
            "call2",
            {
                "id": "second" if mode == "cancel" else "other",
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"completion_tokens": 0},
            },
            stamp,
        )
        observations = merge_observations(
            [], live_trials(tmp_path, journal, {"sample_ids": {"id": "a"}}), stamp.isoformat()
        )
    if mode != "total":
        case["harbor_artifact"] = {"files": {"agent/trajectory.json": json.dumps({"steps": steps})}}
    objects = {}
    monkeypatch.setattr(
        "autoeval.reporting.unified_outputs.write_manifest",
        lambda _, key, data: objects.update({key: data}),
    )
    try:
        async with sessions.begin() as db:
            db.add(run)
            await db.flush()
            db.add(
                DatasetExecution(
                    id=child_id,
                    run_id=run_id,
                    task_id="pier",
                    state="cancelled",
                    payload={"dataset": "DeepSWE"},
                )
            )
            db.add(
                MonitorBinding(
                    run_id=run_id,
                    attempt=1,
                    identity={"child_id": str(child_id)},
                    latest={"answer_observations": observations},
                )
            )
        raw = canonical_manifest(
            {
                "schema_version": 1,
                "tool": "pier",
                "subcommand": "pier_agent",
                "case_count": 1,
                "cases": [case],
            }
        )
        await archive_output(sessions, settings, run_id, "pier", raw, {"DeepSWE": ["a"]}, "DeepSWE")
        async with sessions() as db:
            rows = await quality_rows(db, settings, run, "latest")
        counts = overview(rows).total
        print(
            "Pier",
            mode,
            "attempt",
            rows[0].attempt_tokens,
            "replies",
            counts.replies,
            "mean/max",
            counts.average,
            counts.maximum,
            "reasons",
            [r.reason for r in rows],
        )
        assert rows[0].attempt_tokens == case["output_tokens"]
        if mode == "total":
            assert counts.replies == 0 and counts.average is None
        elif mode == "trajectory":
            assert (counts.replies, counts.average, counts.maximum) == (2, 6, 8)
        else:
            assert [r.tokens for r in rows] == [8, 0]
            assert [r.reason for r in rows] == [None, "length" if mode == "cancel" else None]
    finally:
        await engine.dispose()
