"""Unified task contracts and isolated real PostgreSQL acceptance; never calls models."""

import asyncio
import copy
import uuid
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, LEGACY_ADAPTOR
from autoeval.catalog.registry import Asset, AssetVersion
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.evaluation_tasks import SubmitTask
from autoeval.evaluation.models import DatasetExecution, DatasetExecutionEnvironment
from autoeval.evaluation.sample_progress import planned_sample_count
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.models import Base, EvaluationRun, Outbox, RunSnapshot
from autoeval.planning import PlanInput, PlanningJob
from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding


def submission(datasets=("GPQA", "MMMU-Pro")):
    return {
        "target_id": str(uuid.uuid4()),
        "resource_id": str(uuid.uuid4()),
        "resource_kind": "customer_ssh",
        "dataset_concurrency": 2,
        "tasks": [
            {
                "task_id": d.replace("-", "_"),
                "dataset": d,
                "compilation_id": str(uuid.uuid4()),
                "manifest_id": str(uuid.uuid4()),
                "concurrency": 2,
            }
            for d in datasets
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [True, False])
async def test_workflow_dispatch_preserves_dataset_isolation_queue(monkeypatch, isolated):
    from unittest.mock import AsyncMock

    from autoeval.entrypoints.worker import role_options
    from autoeval.evaluation import workflows

    queue = workflows.ISOLATED_DATASET_QUEUE
    workflow_queue = queue if isolated else "demo.workflow.v1"
    activity = AsyncMock()
    monkeypatch.setattr(
        workflows.workflow, "info", lambda: SimpleNamespace(task_queue=workflow_queue)
    )
    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    await workflows.PlannedEvaluationWorkflow().run("run-id")
    role = role_options(get_settings())["isolated-execution" if isolated else "planning-execution"]
    assert activity.await_args.kwargs["task_queue"] == role["task_queue"]
    assert role["activities"][0].__name__ == activity.await_args.args[0]


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ({"samples": ["a", "b"]}, 2),
        ({"samples": []}, 0),
        ({"inputs": {"tasks": [{"samples": ["a"]}, {"samples": ["a", "b"]}]}}, 3),
        ({"inputs": {"tasks": [{"samples": ["a"]}, {}]}}, None),
        ({"task_type": "performance", "inputs": {"tasks": [{"samples": []}]}}, None),
        ({"fixture_environment": {"expected_cases": {"dataset": ["0", "1"]}}}, 2),
        ({}, None),
    ],
)
def test_frozen_sample_count(snapshot, expected):
    assert planned_sample_count(snapshot) == expected


@pytest.mark.parametrize("validity", ["partial", "complete"])
async def test_initial_detail_projects_current_native_dataset_summary(validity):
    from unittest.mock import AsyncMock

    from autoeval.evaluation.evaluation_tasks import project_follow_up_detail

    report = SimpleNamespace(
        execution_round=1,
        summary={
            "dataset_results": [
                {
                    "dataset_key": "DeepSWE",
                    "summary": {
                        "accuracy": 69.03,
                        "validity": validity,
                        "observed_cases": 1,
                        "expected_cases": 1,
                    },
                }
            ]
        },
    )
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[None, report]))
    data = {
        "state": "failed",
        "datasets": [
            {
                "task_id": "deep",
                "dataset": "DeepSWE",
                "state": "failed",
                "summary": {"accuracy": None, "diagnostic": "keep failure detail"},
            }
        ],
    }
    tasks = [{"task_id": "deep", "dataset": "DeepSWE", "samples": [{"sample_id": "a"}]}]
    await project_follow_up_detail(session, uuid.uuid4(), data, tasks)
    summary = data["datasets"][0]["summary"]
    assert summary["accuracy"] == 69.03
    assert summary["diagnostic"] == "keep failure detail"
    assert summary["progress"]["finish_count"] == 1
    assert data["datasets"][0]["state"] == "failed"


@pytest.mark.parametrize("observed,total", [(5, 5), (111, 113), (0, 5)])
def test_terminal_progress_uses_archived_samples(observed, total):
    from autoeval.evaluation.sample_progress import with_terminal_progress

    summary = {"observed_cases": observed, "attempt_count": 120, "upstream_total_score": 0}
    live = {"finish_count": 0, "total_count": total, "snapshot_kind": "live"}
    actual = with_terminal_progress(summary, total, live)
    assert actual == {
        **summary,
        "progress": {
            "source": "archived_case_executions",
            "snapshot_kind": "final",
            "finish_count": observed,
            "total_count": total,
        },
    }
    assert with_terminal_progress({}, total, live)["progress"]["snapshot_kind"] == "last_observed"
    assert with_terminal_progress(summary, 0, live) == summary
    assert with_terminal_progress({"observed_cases": total + 1}, total) == {
        "observed_cases": total + 1
    }


def test_repeat_contract_and_independent_jobs():
    from autoeval.evaluation.repetitions import expand_tasks

    body = submission()
    old = copy.deepcopy(body)
    body["tasks"][0]["repeat_count"] = 1
    assert SubmitTask(**body).model_dump(mode="json") == old
    for invalid in (0, -1, 11, True, 1.5, "2", None):
        body["tasks"][0]["repeat_count"] = invalid
        with pytest.raises(ValidationError):
            SubmitTask(**body)
    body["tasks"][0]["repeat_count"] = 10
    body["tasks"][1].update(task_id="repeat_1_1", repeat_count=2)
    jobs = list(expand_tasks(SubmitTask(**body).model_dump(mode="json")["tasks"]))
    assert len({job["task_id"] for job in jobs}) == 12
    assert [job["repeat_index"] for job in jobs] == [*range(1, 11), 1, 2]
    assert [job["dataset"] for job in jobs] == ["GPQA"] * 10 + ["MMMU-Pro"] * 2


def test_submit_contract_has_only_final_parameters():
    body = submission()
    assert len(SubmitTask(**body).tasks) == 2
    for field in ("execution_plan_id", "throughput_profile_id", "recommend"):
        with pytest.raises(ValidationError):
            SubmitTask(**body, **{field: str(uuid.uuid4())})
    with pytest.raises(ValidationError, match="Duplicate"):
        SubmitTask(**{**body, "tasks": [body["tasks"][0]] * 2})
    legacy = copy.deepcopy(body)
    for task in legacy["tasks"]:
        task.pop("concurrency")
    assert SubmitTask(**legacy).model_dump(mode="json") == legacy


@pytest.mark.parametrize(
    ("failure", "status", "detail"),
    [
        ("scoring_lock", 422, "Standard lock conflicts"),
        ("legacy_adaptor", 422, "adaptor revision"),
        ("missing_adaptor", 422, "adaptor revision"),
        ("missing_profile", 422, "登记评分规则"),
        ("missing_manifest", 404, "登记样本清单"),
    ],
)
async def test_final_form_rejects_invalid_execution_inputs(monkeypatch, failure, status, detail):
    from fastapi import HTTPException

    from autoeval.planning import resolve_inputs

    payload = submission(("GPQA",))
    if failure != "scoring_lock":
        payload["tasks"][0].pop("concurrency")
    body = PlanInput(**payload)
    compiled = {
        "input_ready": True,
        "adaptor_revision": CURRENT_ADAPTOR,
        "credential_binding": {"target_id": str(body.target_id)},
        "config": {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {"datasets": ["gpqa"], "batch_size": 1},
        },
        "locked_fields": {"params.batch_size": 1, "params.max_out_len": 100},
    }
    if failure == "legacy_adaptor":
        compiled["adaptor_revision"] = LEGACY_ADAPTOR
    elif failure == "missing_adaptor":
        compiled.pop("adaptor_revision")

    class Session:
        async def get(self, model, key):
            return {
                "StandardInputCompilation": SimpleNamespace(
                    payload=compiled, input_id=uuid.uuid4()
                ),
                "DatasetManifest": None
                if failure == "missing_manifest"
                else SimpleNamespace(id=key, dataset_version_id=uuid.uuid4()),
                "AssetVersion": SimpleNamespace(asset_id=uuid.uuid4()),
                "Asset": SimpleNamespace(asset_key="GPQA"),
                "StandardInputVersion": SimpleNamespace(benchmark="GPQA_Diamond"),
            }[model.__name__]

        async def scalar(self, query):
            return None if failure == "missing_profile" else SimpleNamespace()

    async def target(*args):
        return {"model": "TEST", "base_url": "https://fixture.invalid"}

    monkeypatch.setattr("autoeval.evaluation.inputs.target_data", target)
    with pytest.raises(HTTPException, match=detail) as exc:
        await resolve_inputs(Session(), get_settings(), body)
    assert exc.value.status_code == status
    assert compiled["config"]["params"]["batch_size"] == 1


@pytest.mark.usefixtures("core_postgres_url")
async def test_unified_tasks_isolated_postgres(monkeypatch):
    # Dedicated temporary DB: the running development dispatcher cannot see these intents.
    source = make_url(get_settings().database_url.get_secret_value())
    database = "autoeval_tasks_test_" + uuid.uuid4().hex
    admin = await asyncpg.connect(
        host=source.host,
        port=source.port or 5432,
        user=source.username,
        password=source.password,
        database=source.database,
    )
    await admin.execute(f'CREATE DATABASE "{database}"')
    settings = get_settings().model_copy(
        update={
            "database_url": SecretStr(
                source.set(database=database).render_as_string(hide_password=False)
            ),
            "evaluation_origin": "real",
            "allowed_model_hosts": ["fixture.invalid"],
        }
    )
    app = create_app(settings)
    try:
        setup_engine = create_async_engine(settings.database_url.get_secret_value())
        try:
            async with setup_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await setup_engine.dispose()
        async with app.router.lifespan_context(app):
            async with app.state.sessions() as session, session.begin():
                asset = Asset(asset_key="test-model", kind="model", name="Test model")
                session.add(asset)
                await session.flush()
                version = AssetVersion(asset_id=asset.id, version="test", metadata_json={})
                session.add(version)
                await session.flush()
                target = TargetBinding(
                    model_version_id=version.id,
                    base_url="https://fixture.invalid",
                    remote_model="acceptance-model",
                    credential_ref="0" * 32,
                )
                session.add(target)
                await session.flush()
                target_id = str(target.id)
                provider = ResourceProvider(name="R13 PostgreSQL fixture", kind="customer_ssh")
                session.add(provider)
                await session.flush()
                resource = SSHResourceBinding(
                    provider_id=provider.id,
                    binding_key="r13-fixture",
                    version=1,
                    host="fixture.invalid",
                    port=22,
                    username="tester",
                    fingerprint="SHA256:" + "a" * 43,
                    workdir="/work",
                    auth_kind="private_key",
                    credential_ref="0" * 32,
                )
                session.add(resource)
                await session.flush()
                resource_id = str(resource.id)

            template = {"family": "aisbench", "revision": "test", "image_id": "sha256:" + "a" * 64}

            async def resolve(session, settings, body):
                inputs = body.model_dump(mode="json")
                for t in inputs["tasks"]:
                    t.update(
                        concurrency=t.get("concurrency") or 1,
                        assigned_resource_id=inputs["resource_id"],
                        assigned_resource_kind=inputs["resource_kind"],
                        execution_template={
                            **template,
                            "family": "harbor"
                            if t["dataset"] in {"DeepSWE", "AutomationBench"}
                            else "aisbench",
                        },
                        samples=[{"sample_id": "0", "tool_case_id": "0"}],
                        manifest_sha256="a" * 64,
                        tool={},
                        subset_scope="lite",
                        compilation={
                            "config": {
                                "params": {
                                    "abbr": "fixture",
                                    "batch_size": t.get("concurrency") or 1,
                                }
                            }
                        },
                    )
                return inputs

            async def preflight(session, inputs, **kwargs):
                return SimpleNamespace(
                    sha256="b" * 64,
                    payload={
                        "execution_ready": True,
                        "execution_templates": {
                            task["task_id"]: task["execution_template"] for task in inputs["tasks"]
                        },
                        "planner_ready": False,
                        "supported_datasets": [task["dataset"] for task in inputs["tasks"]],
                        "node_id": "postgres-fixture-node",
                        "network_available": 16,
                        "cpu_cores": 16,
                        "mem_mb": 65536,
                        "disk_gb": 100,
                    },
                )

            monkeypatch.setattr("autoeval.evaluation.submission.resolve_inputs", resolve)
            monkeypatch.setattr("autoeval.evaluation.submission.current_preflight", preflight)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as c:
                body = submission()
                body.update(target_id=target_id, resource_id=resource_id)
                body["dataset_concurrency"] = 2

                async def send(key, value):
                    return await c.post(
                        "/api/autoeval/v1/evaluation-tasks",
                        json=value,
                        headers={"Idempotency-Key": key},
                    )

                # The actual submission path pins the service's model version once per intent.
                from autoeval.catalog import tokenizers

                path = f"/api/autoeval/v1/models/{asset.id}"
                mapping = path + f"/versions/{version.id}/tokenizer"
                monkeypatch.setattr(tokenizers, "_store", lambda *_: None)
                headers = {"Content-Type": "application/octet-stream"}
                raw = b'{"model":{"type":"WordLevel","vocab":{"x":0},"unk_token":"x"}}'

                async def upload(label):
                    return await c.post(
                        path + "/tokenizers?version=" + label, content=raw, headers=headers
                    )

                one = await upload("v1")
                assert one.status_code == 201, one.text
                assert (await upload("v1")).status_code == 409
                first_id = one.json()["data"]["versions"][0]["id"]
                change = {"tokenizer_id": first_id, "expected_revision": 0}
                race = await asyncio.gather(
                    c.put(mapping, json=change), c.put(mapping, json=change)
                )
                assert sorted(r.status_code for r in race) == [200, 409]
                other = await c.post(
                    "/api/autoeval/v1/models",
                    json={"model_id": "another/model", "name": "Another", "version": "1"},
                )
                model = other.json()["data"]
                foreign = f"/api/autoeval/v1/models/{model['id']}/versions/{model['version_id']}"
                assert (await c.put(foreign + "/tokenizer", json=change)).status_code == 404
                assert (
                    await c.put(
                        mapping,
                        json=dict(change, expected_revision=1, tokenizer_id=str(uuid.uuid4())),
                    )
                ).status_code == 404

                a, b = await asyncio.gather(send("same-intent", body), send("same-intent", body))
                assert a.status_code == b.status_code == 202, (a.text, b.text)
                rid = a.json()["data"]["run_id"]
                assert b.json()["data"]["run_id"] == rid
                changed = copy.deepcopy(body)
                changed["tasks"][0]["concurrency"] = 3
                assert (await send("same-intent", changed)).status_code == 409
                versions = (await upload("v2")).json()["data"]["versions"]
                assert [v["version"] for v in versions] == ["v2", "v1"]
                switch = {"tokenizer_id": versions[0]["id"], "expected_revision": 1}
                assert (await c.put(mapping, json=switch)).status_code == 200
                assert (await send("same-intent", body)).json()["data"]["run_id"] == rid
                new_request = await send("new-identical-task", body)
                assert new_request.status_code == 202
                second_run = new_request.json()["data"]["run_id"]
                assert second_run != rid
                async with app.state.sessions() as session:
                    assert (
                        await session.scalar(select(func.count()).select_from(EvaluationRun)) == 2
                    )
                    outbox = list(await session.scalars(select(Outbox)))
                    assert len(outbox) == 2
                    from autoeval.evaluation.workflows import ISOLATED_DATASET_QUEUE

                    assert all(
                        row.payload["workflow_queue"] == ISOLATED_DATASET_QUEUE for row in outbox
                    )
                    assert await session.scalar(select(func.count()).select_from(PlanningJob)) == 0
                    frozen = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == uuid.UUID(rid))
                    )
                    assert frozen.canonical_body["inputs"]["tasks"][0]["concurrency"] == 2
                    assert frozen.canonical_body["estimate"] is None
                    assert frozen.canonical_body["process_tokenizer"]["id"] == first_id
                    newer = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == uuid.UUID(second_run))
                    )
                    assert newer.canonical_body["process_tokenizer"]["id"] == versions[0]["id"]
                    assert newer.canonical_body["process_tokenizer"]["revision"] == 2
                unbind = {"tokenizer_id": None, "expected_revision": 2}
                assert (await c.put(mapping, json=unbind)).status_code == 200
                listing = (await c.get(path + "/tokenizers")).json()["data"]
                assert listing["bindings"][0]["tokenizer_id"] is None
                assert len(listing["versions"]) == 2
                detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{rid}")).json()["data"]
                assert len(detail["datasets"]) == 2
                second_detail = (
                    await c.get(f"/api/autoeval/v1/evaluation-tasks/{second_run}")
                ).json()["data"]
                assert {d["id"] for d in detail["datasets"]}.isdisjoint(
                    d["id"] for d in second_detail["datasets"]
                )
                for child in detail["datasets"] + second_detail["datasets"]:
                    env = child["execution_environment"]
                    assert env["state"] == "waiting_capacity" and env["container_id"] is None
                    assert env["host_output_path"] is None
                    assert env["host"] == "fixture.invalid" and child["selected_cases"] == 1
                assert detail["snapshot"]["dataset_concurrency"] == 2
                assert detail["snapshot"]["process_tokenizer"]["version"] == "v1"
                first = (await c.get("/api/autoeval/v1/evaluation-tasks?limit=1")).json()
                assert first["statistics"]["total"] == 2 and first["next_offset"] == 1
                second = (await c.get("/api/autoeval/v1/evaluation-tasks?limit=1&offset=1")).json()
                assert first["data"][0]["id"] != second["data"][0]["id"]
                assert first["data"][0]["sample_count"] == second["data"][0]["sample_count"] == 2
                assert detail["snapshot"]["sample_count"] == 2
                assert (await c.get("/api/autoeval/v1/evaluation-tasks?state=completed")).json()[
                    "statistics"
                ]["total"] == 0
                async with app.state.sessions() as session, session.begin():
                    children = (
                        await session.scalars(
                            select(DatasetExecution).where(
                                DatasetExecution.run_id == uuid.UUID(rid)
                            )
                        )
                    ).all()
                    for index, child in enumerate(children):
                        session.add(
                            DatasetExecutionEnvironment(
                                dataset_execution_id=child.id,
                                resource_id=uuid.UUID(resource_id),
                                template=template,
                                container_id=str(index + 1) * 64,
                                state="cleanup_pending",
                            )
                        )
                    children[0].state = "succeeded"
                    children[1].state = "failed"
                    children[1].summary = {"reason": "TEST-partial-failure"}
                assert (
                    await c.post(f"/api/autoeval/v1/evaluation-tasks/{rid}/cancel")
                ).status_code == 202
                async with app.state.sessions() as session:
                    assert (await session.get(EvaluationRun, uuid.UUID(rid))).cancel_requested_at
                detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{rid}")).json()["data"]
                environments = [row["execution_environment"] for row in detail["datasets"]]
                assert {row["resource_id"] for row in environments} == {resource_id}
                assert {row["container_id"] for row in environments} == {"1" * 12, "2" * 12}
                assert {row["state"] for row in environments} == {"cleanup_pending"}

                rounds = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{rid}/rounds")).json()
                initial = rounds["data"]["rounds"][0]
                assert initial["outcome"] is None
                assert initial["job_environments"]
                assert all("repeat_index" not in job for job in initial["job_environments"])

                repeated = submission(("GPQA",))
                repeated.update(target_id=target_id, resource_id=resource_id, dataset_concurrency=2)
                repeated["tasks"][0]["repeat_count"] = 3
                a, b = await asyncio.gather(*(send("repeat", repeated) for _ in range(2)))
                assert a.status_code == b.status_code == 202
                run_id = a.json()["data"]["run_id"]
                assert run_id == b.json()["data"]["run_id"]
                repeated["tasks"][0]["repeat_count"] = 2
                assert (await send("repeat", repeated)).status_code == 409
                detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{run_id}")).json()["data"]
                assert [d["repeat_index"] for d in detail["datasets"]] == [1, 2, 3]
                assert len({d["id"] for d in detail["datasets"]}) == 3
                assert detail["snapshot"]["sample_count"] == 3
    finally:
        await admin.execute(f'DROP DATABASE "{database}"')
        await admin.close()
