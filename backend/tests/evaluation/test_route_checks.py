"""Route checks with mock inference, disposable PostgreSQL and optional durable S3."""

import asyncio
import io
import json
import os
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from autoeval.catalog.datasets import storage
from autoeval.entrypoints.api import create_app
from autoeval.evaluation import route_checks as route
from autoeval.evaluation.models import DatasetExecution, ExecutionRound, ExecutionShard
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.models import EvaluationRun
from autoeval.reporting.models import UnifiedArtifact
from autoeval_runtime import route_observer as observer

FROZEN = {"remote_model": "example/chat", "target_id": "service-A"}
SECRET = "sk-dummy-observer-secret"
URL = "https://protected.invalid/runs/mock/v1"
ABBR = {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro"}


def task(dataset="GPQA", repeat=1):
    return {
        "dataset": dataset,
        "concurrency": 8,
        "repeat_index": repeat,
        "repeat_count": 3,
        "manifest_id": "fixture",
        "compilation_id": "frozen",
        "samples": [{}, {}],
        "compilation": {
            "custom_version": {"id": "v1", "profile_id": "profile", "secret": SECRET},
            "config": {
                "subcommand": "llm_accuracy",
                "params": {
                    "url": URL,
                    "max_out_len": 4096,
                    "generation_kwargs": {"temperature": 0.6, "top_p": "0.9"},
                },
            },
        },
    }


def evidence(dataset="GPQA"):
    return {
        "groups": [
            {
                "first": "2026-11-30T10:20:30+00:00",
                "indices": [0, 1],
                "requests": 2,
                "errors": 0,
                "values": {
                    "model": "example/chat",
                    "dataset": ABBR[dataset],
                    "max_tokens": "4096",
                    "temperature": "0.60",
                    "top_p": 0.9,
                    "service": True,
                    "headers": SECRET,
                },
            }
        ],
        "failed": False,
        "final": True,
        "allocation": {"concurrency": 8, "workers": [4, 4], "dataset": ABBR[dataset]},
    }


@pytest.mark.parametrize("dataset", ["GPQA", "MMMU-Pro"])
def test_compare_all_requests_and_missing_evidence(dataset):
    payload = task(dataset)
    sent = route.expected(payload, FROZEN, payload["compilation"])
    data = route.sanitize(evidence(dataset), 2)
    assert SECRET not in json.dumps(data)
    assert route.compare(payload, sent, data, "live").status == "matched"
    data["groups"][0]["indices"] = [0]
    assert route.compare(payload, sent, data).status == "pending"
    later = evidence(dataset)["groups"][0]
    later["first"] = "2026-11-30T10:20:31+00:00"
    later["values"].update(service=False, temperature=0, top_p=None, max_tokens=1024)
    data["groups"].extend([later, later])
    result = route.compare(payload, sent, data)
    assert result.affected_samples == 2 and result.status == "mismatch"
    assert result.first_difference.second == 31
    statuses = {row.field: row.status for row in result.fields}
    assert statuses["temperature"] == statuses["service"] == statuses["max_tokens"] == "mismatch"
    assert statuses["top_p"] == "pending"
    assert route.compare(payload, sent, {}).status == "pending"
    assert route.compare(task("DeepSWE"), sent, {}).status == "not_applicable"
    with pytest.raises(ValueError):
        route.sanitize(data, 1)


@pytest.fixture
def chat_hooks(tmp_path):
    class BaseTask:
        def __init__(self):
            self.concurrency = 8
            self.dataset_cfgs = [{"abbr": "GPQA_diamond"}]

    class OpenICLApiInferTask(BaseTask):
        def _deliver_concurrency_for_workers(self):
            return [4, 4]

    calls = []

    class Chat:
        url = URL + "/chat/completions"

        async def text_infer(self, request_body, output):
            calls.append(request_body)
            await asyncio.sleep(0)
            if output == "raise":
                raise RuntimeError("native error")
            if hasattr(output, "status"):
                output.success = output.status == 200
            return request_body

        stream_infer = text_infer

    class Infer:
        async def do_request(self, data):
            send = Chat().stream_infer if data.get("stream", True) else Chat().text_infer
            return await send(data["body"], data.get("output", SimpleNamespace(status=200)))

        async def warmup(self, data):
            return await self.do_request(data)

    contract = {"case_ids": ["20", "22"], "slice_index_to_tool_id": {"0": "20", "1": "22"}}
    observer.patch(BaseTask, Infer, Chat, tmp_path, contract, observer.target_id(URL, base=True))
    assert OpenICLApiInferTask()._deliver_concurrency_for_workers() == [4, 4]
    infer = Infer()
    body = {
        "model": "example/chat",
        "messages": ["image:data", SECRET],
        "max_tokens": 4096,
        "temperature": 0.6,
        "top_p": 0.9,
        "api_key": SECRET,
    }
    sample = {"index": 0, "data_abbr": "GPQA_diamond", "body": body}
    return infer, Chat, calls, sample


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("status", [200, 402, None])
async def test_route_requires_explicit_send_success(tmp_path, chat_hooks, stream, status):
    infer, _, calls, sample = chat_hooks
    output = SimpleNamespace(status=status) if status else SimpleNamespace()
    assert await infer.do_request({**sample, "stream": stream, "output": output}) is sample["body"]
    assert calls == [sample["body"]]
    payload = task()
    payload["samples"] = [{}]
    sent = route.expected(payload, FROZEN, payload["compilation"])
    data = route.sanitize(observer.snapshot(tmp_path, 1, final=True), 1)
    result = route.compare(payload, sent, data, "archive")
    assert result.requests == 1 and result.affected_samples == 0
    assert result.send_errors == (0 if status == 200 else 1)
    assert result.status == ("matched" if status == 200 else "pending")


@pytest.mark.asyncio
async def test_task_hooks_preserve_warmup_requests_errors_and_dispatch(tmp_path, chat_hooks):
    infer, Chat, calls, sample = chat_hooks
    body = sample["body"]
    assert await infer.warmup(sample) is body
    assert not observer.snapshot(tmp_path, 2)["groups"]
    result = await asyncio.gather(
        infer.do_request(sample), infer.do_request({**sample, "index": 1})
    )
    assert result[0] is body and result[1] is body
    Chat.url = "https://other.invalid"
    with pytest.raises(RuntimeError, match="native error"):
        await infer.do_request({**sample, "output": "raise", "body": {**body, "temperature": 0}})
    log = io.BytesIO()
    data = observer.publish(tmp_path, 2, True, log, set())
    assert len(calls) == 4
    assert data["allocation"]["workers"] == [4, 4]
    assert [g["requests"] for g in data["groups"]] == [2, 1]
    assert [g["values"]["service"] for g in data["groups"]] == [True, False]
    assert [g["errors"] for g in data["groups"]] == [0, 1]
    all_text = log.getvalue().decode() + "".join(p.read_text() for p in tmp_path.glob("*.jsonl"))
    assert not any(secret in all_text for secret in [SECRET, "image:data", "invalid", "messages"])
    assert all_text.count("[AISBench route]") == 2
    for file in tmp_path.glob("*.jsonl"):
        file.write_text("broken" + chr(10))
    assert observer.publish(tmp_path, 2, True, log, set())["failed"]
    assert await infer.do_request(sample) is body
    assert len(calls) == 5


def test_bad_data_and_disabled_observation():
    assert (
        route.observation_options(SimpleNamespace(route_observation_enabled=False), True, {}, {})
        == {}
    )
    assert route.observation_options(SimpleNamespace(), True, {}, {"base_url": URL}) == {
        "route_target": observer.target_id(URL + "/chat/completions")
    }
    for invalid in [SECRET, URL, "Bearer protected", "127.0.0.1", "message body"]:
        assert observer.label(invalid) is None
    for invalid in [True, "nan", "inf", None, {}]:
        assert observer.numeric(invalid) is None
    assert observer.numeric("0") == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_missing_terminal_evidence_uses_dispatch_setting(core_postgres_url, enabled):
    settings = Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    app = create_app(settings)
    run_id, job_id = uuid4(), uuid4()
    payload = task()

    async def finish():
        sessions = app.state.sessions
        async with sessions() as session, session.begin():
            session.add(
                EvaluationRun(
                    id=run_id,
                    state="running",
                    created_by="fixture",
                    trigger_scope="local-operator:orchestration",
                    idempotency_key=str(run_id),
                    request_hash="c" * 64,
                    run_mode="exploration",
                )
            )
            await session.flush()
            job = DatasetExecution(
                id=job_id, run_id=run_id, task_id=str(job_id), state="succeeded", payload=payload
            )
            session.add(job)
            sent = route.expected(payload, FROZEN, payload["compilation"])
            await route.append(session, run_id, job_id, "routed", {**sent, "observed": enabled})
        # The worker may have restarted with a different setting after dispatch.
        settings.route_observation_enabled = not enabled
        await route.observe(sessions, settings, run_id, job, {"job_id": str(job_id)}, terminal=True)

    with TestClient(app) as client:
        client.portal.call(finish)
        base = f"/api/autoeval/v1/evaluation-tasks/{run_id}"
        events = client.get(base + f"/route-events?job_id={job_id}").json()["data"]
        check = client.get(base + f"/jobs/{job_id}/route-check").json()["data"]
        assert check["status"] == "pending"
        assert check["observation_failed"] is enabled
        assert [e["kind"] for e in events] == (
            ["routed", "observation_failed"] if enabled else ["routed"]
        )


def test_job_events_and_archive(core_postgres_url, monkeypatch):
    settings = Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    durable = os.getenv("AE_ROUTE_STORAGE_TEST") == "1"
    objects = {}
    if durable:
        from urllib.parse import urlsplit

        assert settings.s3_bucket.startswith("ae-route-test-")
        assert urlsplit(settings.s3_endpoint).hostname in {"localhost", "127.0.0.1"}
        with closing(storage(settings)) as s3:
            s3.create_bucket(Bucket=settings.s3_bucket)
    else:
        monkeypatch.setattr(
            route, "write_manifest", lambda settings, key, raw: objects.update({key: raw})
        )
        monkeypatch.setattr(
            route, "read_manifest", lambda settings, row: json.loads(objects[row.object_key])
        )

    app = create_app(settings)
    run_id, other_run = uuid4(), uuid4()
    jobs = [uuid4() for _ in range(4)]
    base = f"/api/autoeval/v1/evaluation-tasks/{run_id}"

    async def seed():
        sessions = app.state.sessions
        async with sessions() as session, session.begin():
            for identifier in (run_id, other_run):
                session.add(
                    EvaluationRun(
                        id=identifier,
                        state="running",
                        created_by="fixture",
                        trigger_scope="local-operator:orchestration",
                        idempotency_key=str(identifier),
                        request_hash="c" * 64,
                        run_mode="exploration",
                    )
                )
            await session.flush()
            follow = ExecutionRound(
                run_id=run_id,
                number=2,
                source_number=1,
                operation="case_retry",
                actor="fixture",
                snapshot_sha256="d" * 64,
                scope_sha256="e" * 64,
                selection={},
            )
            session.add(follow)
            await session.flush()
            for i, job in enumerate(jobs):
                payload = task(repeat=i % 3 + 1)
                if i == 1:
                    payload["compilation"].pop("custom_version")
                args = {
                    "id": job,
                    "task_id": str(job),
                    "payload": payload,
                    "launch_sha256": "a" * 64,
                    "state": "running",
                }
                if i == 3:
                    session.add(ExecutionShard(round_id=follow.id, position=0, **args))
                else:
                    session.add(DatasetExecution(run_id=run_id, **args))
                await route.freeze(session, run_id, job, payload, FROZEN, 2 if i == 3 else 1)

        async def dispatch():
            async with sessions() as session, session.begin():
                payload = task()
                await route.append(
                    session,
                    run_id,
                    jobs[0],
                    "routed",
                    route.expected(payload, FROZEN, payload["compilation"]),
                )

        await asyncio.gather(dispatch(), dispatch(), dispatch())
        async with sessions() as session, session.begin():
            child = await session.get(DatasetExecution, jobs[0])
            progress = {"job_id": str(child.id), "route_observation": evidence()}
            await route.observe(sessions, settings, run_id, child, progress)
            child.summary = {"progress": progress}

    async def finish():
        async with app.state.sessions() as session, session.begin():
            child = await session.get(DatasetExecution, jobs[0])
            child.state = "succeeded"
            for _ in range(2):
                await route.observe(
                    app.state.sessions,
                    settings,
                    run_id,
                    child,
                    {"job_id": str(child.id), "route_observation": evidence()},
                    terminal=True,
                )

    async def verify_archive():
        async with app.state.sessions() as session, session.begin():
            row = await session.scalar(select(UnifiedArtifact).filter_by(run_id=run_id))
            assert SECRET not in json.dumps(row.manifest)
            assert row.sha256

    with TestClient(app) as client:
        client.portal.call(seed)
        result = client.get(base + "/route-events")
        assert result.status_code == 200, result.text
        assert SECRET not in result.text and URL not in result.text
        events = result.json()["data"]
        assert len(events) == 9 and events[2]["details"]["source"] == "standard"
        assert events[6]["details"]["round"] == 2
        assert (
            client.get(base + "/route-events?after=" + str(events[7]["seq"])).json()["data"]
            == events[8:]
        )
        for i, job in enumerate(jobs):
            rows = client.get(base + f"/route-events?job_id={job}").json()["data"]
            assert len(rows) == (3 if i == 0 else 2)
            check = client.get(base + f"/jobs/{job}/route-check").json()["data"]
            assert check["status"] == ("matched" if i == 0 else "pending")
        path = base + f"/jobs/{jobs[0]}/route-check"
        assert client.get(path.replace(str(run_id), str(other_run))).status_code == 404
        assert client.get(base + f"/route-events?job_id={uuid4()}").status_code == 404
        client.portal.call(finish)
        result = client.get(path).json()["data"]
        assert result["source"] == "archive" and result["status"] == "matched", result
        assert result["sha256"]
        if durable:
            print("Durable archive verified", run_id, jobs[0], result["sha256"])
        client.portal.call(verify_archive)

        def unavailable(settings, row):
            raise ValueError("Manifest integrity mismatch")

        monkeypatch.setattr(route, "read_manifest", unavailable)
        result = client.get(path).json()["data"]
        assert result["source"] == "unverified" and result["status"] == "pending"


def test_executor_browsing_excludes_private_route_and_tokenizer_files():
    from autoeval_runtime.debug_files import permitted

    assert permitted("tool.log")
    for name in ("route-observation", "config-compatibility", ".process-tokenizer.json"):
        assert not permitted(name)


def test_native_diagnostics_are_redacted_across_chunks():
    from autoeval_runtime.planning_runtime import SafeToolLog

    log = io.BytesIO()
    writer = SafeToolLog(log)
    for part in (
        b"ready\nRequest bo",
        b"dy: {'messages':['hidden prompt']}\nUsing custom URL: ht",
        b"tps://protected.invalid/v1\napi_key=fixture-key\n",
        b"finished",
    ):
        writer.write(part)
    writer.finish()
    content = log.getvalue().decode()
    assert "ready" in content and "finished" in content
    assert all(
        word not in content for word in ("fixture-key", "protected.invalid", "hidden prompt")
    )


def test_incompatible_transport_keeps_original_methods(tmp_path):
    class Task:
        pass

    class Infer:
        async def do_request(self, data):
            return data

        async def warmup(self):
            pass

    class Model:
        async def text_infer(self, altered_signature):
            return altered_signature

        stream_infer = text_infer

    original = (Task.__init__, Infer.do_request, Infer.warmup, Model.text_infer)
    with pytest.raises(TypeError, match="Unsupported chat transport"):
        observer.patch(Task, Infer, Model, tmp_path, {"case_ids": ["0"]}, None)
    assert original == (Task.__init__, Infer.do_request, Infer.warmup, Model.text_infer)


def test_process_journal_replay_and_inflight_progress(tmp_path):
    (tmp_path / "installed").touch()
    for index in (0, 1):
        value = {
            "values": {"model": "example/chat", "max_tokens": 10, "service": True},
            "index": index,
            "at": f"2026-11-30T10:20:3{1 - index}+00:00",
            "sequence": 0,
        }
        path = tmp_path / f"{index}.jsonl"
        path.write_text(json.dumps(value) + chr(10))
    (group,) = observer.snapshot(tmp_path, 2)["groups"]
    assert group["sending"] == 2
    assert group["first_index"] == 1
    assert group["indices"] == [0, 1]
    for file in tmp_path.glob("*.jsonl"):
        with file.open("a") as stream:
            stream.write(json.dumps({"completion": 0, "returned": True}) + chr(10))
    (group,) = observer.snapshot(tmp_path, 2, True)["groups"]
    assert group["requests"] == 2 and group["sending"] == group["errors"] == 0
