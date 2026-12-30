import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from autoeval.planning.schemas import AgentXPerformance, PerformanceTask
from autoeval.reporting import performance
from autoeval.reporting.report_view import report_task_type
from autoeval_runtime import performance_adapter as adapter

HISTORICAL_TYPES = [
    ({"inputs": {"tasks": [{"compilation": {"config": None}, "dataset": "GPQA"}]}}, "accuracy"),
    ({"inputs": {"tasks": [{"compilation": {"config": None}}]}}, "other"),
    ({"inputs": {"tasks": [{"compilation": [], "dataset": {}}]}}, "other"),
    ({"task_type": []}, "other"),
    ({"inputs": {"tasks": [{"compilation": {"config": {"subcommand": "agentx"}}}]}}, "performance"),
]


@pytest.mark.parametrize("snapshot,expected", HISTORICAL_TYPES)
def test_historical_report_type(snapshot, expected):
    assert report_task_type(snapshot) == expected


@pytest.mark.parametrize("duration,limit", [(899, None), (900, 1)])
def test_benchmark_rejects_short_or_limited_trace(duration, limit):
    with pytest.raises(ValidationError):
        AgentXPerformance(
            kind="agentx",
            run_mode="benchmark",
            variant="256k",
            concurrency=1,
            duration=duration,
            trace_limit=limit,
        )


class MemoryStore:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def close(self):
        pass

    def upload_fileobj(self, stream, bucket, key, ExtraArgs):
        self.objects[key] = stream.read()
        self.metadata[key] = ExtraArgs["Metadata"]

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objects[Key]), "Metadata": self.metadata[Key]}

    def get_object(self, Bucket, Key):
        return {
            "Body": SimpleNamespace(
                iter_chunks=lambda **kw: iter([self.objects[Key]]), close=lambda: None
            )
        }


@pytest.mark.asyncio
async def test_native_outputs_archive_csv_and_preserve_early_eos(tmp_path, monkeypatch):
    root = tmp_path / "performances/autoeval"
    root.mkdir(parents=True)
    raw = (
        b"Performance Parameters,Stage,Average,P90\r\nOutputTokens,total,7,8\r\n"
        b"InputTokens,total,35,35\r\nTTFT,total,401.25 ms,483.5 ms\r\n"
    )
    (root / "synthetic.csv").write_bytes(raw)
    (root / "synthetic.json").write_text(
        json.dumps(
            {
                "Success Requests": {"total": 2},
                "Total Requests": {"total": 2},
                "Request Throughput": {"total": "1.25 req/s"},
                "Total Generated Tokens": {"total": 14},
            }
        )
    )
    params = {
        "kind": "inference",
        "input_tokens": 32,
        "max_output_tokens": 16,
        "requests": 2,
        "concurrency": 1,
        "url": "https://test.invalid/v1",
        "model": "fixture",
        "tokenizer_path": "/models/test",
    }
    cmd = adapter.arguments(params, tmp_path)
    assert "perf" in cmd and "--num-warmups" in cmd
    assert "ignore_eos=True" not in (tmp_path / "inference.py").read_text()

    async def result(job, kind):
        files = adapter.result_files(tmp_path, kind)
        return tmp_path, {"files": files, **adapter.summarize(tmp_path, kind, files)}

    transport = SimpleNamespace(
        performance_result=result,
        copy_performance_file=lambda output, path, dest: dest.write((output / path).read_bytes()),
    )
    child = SimpleNamespace(
        id=uuid.uuid4(), payload={"compilation": {"config": {"params": params}}}
    )
    store = MemoryStore()
    monkeypatch.setattr(performance, "storage", lambda settings: store)
    settings = SimpleNamespace(s3_bucket="test")
    state, summary = await performance.archive_performance(
        settings,
        transport,
        "job",
        child,
        uuid.uuid4(),
        {"tool_exit_code": 0},
        "succeeded",
        ("fixture-secret",),
    )
    assert state == "succeeded" and summary["validity"] == "complete"
    data = summary["performance"]
    assert ["OutputTokens", "total / Average", 7, "token"] in data["metrics"]
    assert ["InputTokens", "total / Average", 35, "token"] in data["metrics"]
    assert ["TTFT", "total / P90", 483.5, "ms"] in data["metrics"]
    assert ["Request Throughput", "total", 1.25, "req/s"] in data["metrics"]
    assert performance.check_files(settings, data["files"])
    report = SimpleNamespace(summary=summary)
    with performance.verified_csv(settings, report, data["csv_path"]) as stream:
        assert stream.read() == raw
    ref = next(f for f in data["files"] if f["path"] == data["csv_path"])
    assert ref["sha256"] == hashlib.sha256(raw).hexdigest()
    store.objects[ref["object_key"]] = b"x" * len(raw)
    assert not performance.check_files(settings, data["files"], verify_summary_bytes=True)
    with pytest.raises(ValueError, match="integrity"):
        performance.verified_csv(settings, report, data["csv_path"])
    with pytest.raises(KeyError):
        performance.verified_csv(settings, report, "../other.csv")

    (root / "synthetic.csv").write_bytes(raw + b"fixture-secret")
    state, redacted = await performance.archive_performance(
        settings,
        transport,
        "job",
        child,
        uuid.uuid4(),
        {"tool_exit_code": 0},
        "succeeded",
        ("fixture-secret",),
    )
    assert state == "failed" and redacted["performance"]["parse_status"] == "restricted_evidence"
    assert all(not entry["path"].endswith(".csv") for entry in redacted["performance"]["files"])
    assert "fixture-secret" not in json.dumps(redacted)


@pytest.mark.asyncio
async def test_smoke_preserves_native_verdict_and_missing_results(tmp_path, monkeypatch):
    folder = tmp_path / "performances/agentx_256k_batchsize_1"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(
        json.dumps(
            {
                "result": {
                    "status": "completed",
                    "parse_status": "success",
                    "benchmark_valid": False,
                    "data_status": "complete",
                    "comparison_scope": "smoke",
                }
            }
        )
    )
    (folder / "agentx_summary.json").write_text('{"time_to_first_token":{"unit":"s","p90":0.25}}')
    (folder / "agentx_summary.csv").write_text("metric,p90\ntime_to_first_token,0.25\n")
    files = adapter.result_files(tmp_path, "agentx")
    result = adapter.summarize(tmp_path, "agentx", files)
    assert result["comparison_scope"] == "smoke" and result["benchmark_valid"] is False
    assert result["metrics"] == [["time_to_first_token", "p90", 0.25, "s"]]
    (folder / "execution_plan.redacted.json").write_text("{}")
    (folder / "agentx_raw").mkdir()
    (folder / "agentx_raw/profile_export.json").write_text("{}")
    import shutil

    shutil.copytree(folder, folder.with_name("agentx_256k_batchsize_4"))

    async def read(job, kind):
        paths = adapter.result_files(tmp_path, kind)
        return tmp_path, {"files": paths, **adapter.parse_outputs(tmp_path, kind, paths)}

    remote = SimpleNamespace(
        performance_result=read,
        copy_performance_file=lambda output, path, dest: dest.write((output / path).read_bytes()),
    )
    params = {"kind": "agentx", "concurrency": [4, 1], "run_mode": "smoke"}
    child = SimpleNamespace(
        id=uuid.uuid4(), payload={"compilation": {"config": {"params": params}}}
    )
    store = MemoryStore()
    monkeypatch.setattr(performance, "storage", lambda settings: store)

    async def collect():
        return await performance.archive_performance(
            SimpleNamespace(s3_bucket="test"),
            remote,
            "job",
            child,
            uuid.uuid4(),
            {"tool_exit_code": 0},
            "succeeded",
            (),
        )

    state, summary = await collect()
    assert state == "succeeded"
    assert [
        (l["concurrency"], l["comparison_scope"]) for l in summary["performance"]["levels"]
    ] == [(4, "smoke"), (1, "smoke")]
    params["concurrency"].append(8)
    state, summary = await collect()
    assert state == "failed" and summary["performance"]["levels"][-1]["parse_status"] == "missing"
    (folder / "agentx_summary.json").unlink()
    result = adapter.parse_outputs(tmp_path, "agentx", adapter.result_files(tmp_path, "agentx"))[
        "levels"
    ][0]
    assert result["parse_status"] == "invalid" and result["metrics"] == []
    assert report_task_type({"inputs": {"tasks": [{"dataset": "DeepSWE"}]}}) == "accuracy"
    assert report_task_type({}) == "other"
    assert report_task_type({"task_type": "performance"}) == "performance"


@pytest.mark.usefixtures("core_postgres_url")
async def test_performance_submission_and_report_catalog_postgres(tmp_path, monkeypatch):
    import httpx
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from autoeval.catalog.registry import Asset, AssetVersion
    from autoeval.entrypoints.api import create_app
    from autoeval.evaluation import orchestration
    from autoeval.evaluation.inputs import resolve_inputs
    from autoeval.evaluation.models import DatasetExecution, EvaluationReport
    from autoeval.infrastructure.config import get_settings
    from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
    from autoeval.planning.models import PlanningArtifact
    from autoeval.resources.models import TargetBinding

    node = uuid.uuid4()
    settings = get_settings().model_copy(
        update={
            "planning_container_config": str(tmp_path / "nodes.json"),
            "evaluation_origin": "real",
            "allowed_model_hosts": ["fixture.invalid"],
            "enforce_task_budget": False,
        }
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app), app.state.engine.connect() as connection:
        tx = await connection.begin()
        sessions = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        app.state.sessions = sessions
        try:
            from sqlalchemy import cast, literal
            from sqlalchemy.dialects.postgresql import JSONB

            from autoeval.reporting.reports import task_type_expression

            for snapshot, expected in HISTORICAL_TYPES:
                expr = task_type_expression(cast(literal(snapshot, type_=JSONB), JSONB))
                assert await connection.scalar(select(expr)) == expected
            async with sessions() as session, session.begin():
                model = Asset(asset_key=uuid.uuid4().hex, name="test", kind="model")
                session.add(model)
                await session.flush()
                version = AssetVersion(asset_id=model.id, version="test", metadata_json={})
                session.add(version)
                await session.flush()
                target = TargetBinding(
                    model_version_id=version.id,
                    base_url="https://fixture.invalid",
                    remote_model="fixture",
                    credential_ref="0" * 32,
                )
                session.add(target)
                await session.flush()
                body = {
                    "target_id": str(target.id),
                    "ignore_budget": True,
                    "resource_id": str(node),
                    "resource_kind": "customer_ssh",
                    "performance": {
                        "kind": "inference",
                        "input_tokens": 32,
                        "max_output_tokens": 16,
                        "requests": 1,
                        "concurrency": 1,
                    },
                }
                (tmp_path / "nodes.json").write_text(
                    json.dumps(
                        {
                            str(node): {
                                "executors": {
                                    "llm_perf": {
                                        "image_id": "sha256:" + "a" * 64,
                                        "revision": adapter.REVISION,
                                        "targets": {
                                            str(target.id): {
                                                "context_tokens": 65536,
                                                "tokenizer_path": "/models/test",
                                            }
                                        },
                                    }
                                }
                            }
                        }
                    )
                )
                inputs = await resolve_inputs(session, settings, PerformanceTask(**body))
                task = inputs["tasks"][0]
                payload = {
                    **inputs,
                    "supported_datasets": ["Synthetic"],
                    "cpu_cores": 4,
                    "mem_mb": 8192,
                    "disk_gb": 16,
                    "execution_ready": True,
                    "execution_templates": {task["task_id"]: task["execution_template"]},
                }
                session.add(
                    PlanningArtifact(
                        kind="resource",
                        sha256=uuid.uuid4().hex * 2,
                        object_key="unused-fixture",
                        payload=payload,
                    )
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as client:
                endpoint = "/api/autoeval/v1/evaluation-tasks"
                headers = {"Idempotency-Key": str(uuid.uuid4())}
                response = await client.post(endpoint, json=body, headers=headers)
                assert response.status_code == 202, response.text
                run = uuid.UUID(response.json()["data"]["run_id"])
                assert (await client.post(endpoint, json=body, headers=headers)).json()["data"][
                    "run_id"
                ] == str(run)
                changed = {**body, "performance": {**body["performance"], "requests": 2}}
                assert (
                    await client.post(endpoint, json=changed, headers=headers)
                ).status_code == 409
                detail = (await client.get(f"{endpoint}/{run}")).json()["data"]
                assert (
                    not detail["follow_up_enabled"]
                    and detail["datasets"][0]["dataset"] == "Synthetic"
                )
                async with sessions() as session, session.begin():
                    snap = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == run)
                    )
                    child = await session.scalar(
                        select(DatasetExecution).where(DatasetExecution.run_id == run)
                    )
                    child.state = "succeeded"
                    child.summary = {
                        "validity": "complete",
                        "performance": {
                            "parse_status": "success",
                            "metrics": [["TTFT", "P90", 3, "ms"]],
                            "files": [{"path": "synthetic.csv"}],
                        },
                    }
                objects = {}
                monkeypatch.setattr(
                    orchestration, "write_manifest", lambda _, key, raw: objects.update({key: raw})
                )
                monkeypatch.setattr(
                    "autoeval.reporting.report_integrity.read_manifest",
                    lambda _, row, **kwargs: json.loads(objects[row.object_key]),
                )
                monkeypatch.setattr(performance, "check_files", lambda *_, **kwargs: True)
                await orchestration.finish(
                    sessions, settings, run, snap.canonical_body, [child], False
                )
                for kind in ("accuracy", "performance", "other"):
                    response = await client.get(
                        "/api/autoeval/v1/reports", params={"task_type": kind}
                    )
                    assert response.status_code == 200, response.text
                    reports = [r for r in response.json()["data"] if r["run_id"] == str(run)]
                    assert bool(reports) == (kind == "performance")
                    if reports:
                        assert reports[0]["evidence_status"] == "verified"
                        assert reports[0]["summary"]["performance"]["config"] == body["performance"]
                url = "/api/autoeval/v1/reports"
                filters = {"task_type": "performance", "model": "fixture", "query": str(run)[:12]}
                first = (await client.get(url, params=filters)).json()
                assert first["total"] == 1 and first["next_offset"] is None
                state = first["data"][0]["analysis_status"]
                assert "fixture" in first["filters"]["models"]
                assert state in first["filters"]["analysis_statuses"]
                assert "Synthetic" in first["filters"]["datasets"]
                creator_name = first["data"][0]["created_by_name"]
                assert creator_name in first["filters"]["creators"]
                for params, expected in (
                    ({"dataset": "Synthetic"}, 1),
                    ({"creator": creator_name}, 1),
                    ({"dataset": "NoSuchDataset"}, 0),
                    ({"creator": "no-such-user"}, 0),
                ):
                    assert (
                        await client.get(url, params=filters | params)
                    ).json()["total"] == expected
                for extra in ({"analysis_status": "failed"}, {"query": "%"}, {"model": "absent"}):
                    assert (await client.get(url, params=filters | extra)).json()["total"] == 0
                empty = (
                    await client.get(url, params=filters | {"analysis_status": state, "offset": 1})
                ).json()
                assert empty["data"] == [] and empty["total"] == 1

                async with sessions() as session, session.begin():
                    current = await session.scalar(
                        select(EvaluationReport).where(
                            EvaluationReport.run_id == run, EvaluationReport.is_current
                        )
                    )
                    source = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == run)
                    )
                    trigger_scope = await session.scalar(
                        select(EvaluationRun.trigger_scope).where(EvaluationRun.id == run)
                    )
                    other = EvaluationRun(
                        trigger_scope=trigger_scope,
                        idempotency_key="cross-scope-report",
                        request_hash="0" * 64,
                        state="completed",
                        run_mode="exploration",
                        created_by="local:alice:alice",
                    )
                    session.add(other)
                    await session.flush()
                    other_body = json.loads(
                        json.dumps(source.canonical_body).replace("Synthetic", "MMMU-Pro")
                    )
                    other_body["remote_model"] = "fixture-b"
                    other_snapshot = RunSnapshot(
                        run_id=other.id,
                        schema_version=source.schema_version,
                        canonical_body=other_body,
                        sha256=uuid.uuid4().hex * 2,
                    )
                    session.add(other_snapshot)
                    session.add(
                        EvaluationReport(
                            run_id=other.id,
                            validity=current.validity,
                            snapshot_sha256=other_snapshot.sha256,
                            summary=json.loads(
                                json.dumps(current.summary).replace("Synthetic", "MMMU-Pro")
                            ),
                            object_key=current.object_key,
                            sha256=current.sha256,
                            execution_origin=current.execution_origin,
                        )
                    )
                # 选项只来自当前已应用模型、分析状态与搜索条件的范围。
                scoped = (await client.get(url, params={"model": "fixture"})).json()
                assert scoped["total"] == 1
                assert "alice" not in scoped["filters"]["creators"]
                assert "MMMU-Pro" not in scoped["filters"]["datasets"]
                crossed = (await client.get(url, params={"model": "fixture-b"})).json()
                assert crossed["total"] == 1
                assert crossed["filters"]["creators"] == ["alice"]
                assert crossed["filters"]["datasets"] == ["MMMU-Pro"]
                assert (
                    await client.get(url, params={"model": "fixture", "creator": "alice"})
                ).json()["total"] == 0
                narrowed = (await client.get(url, params=filters)).json()
                assert narrowed["filters"]["creators"] == [creator_name]
                assert narrowed["filters"]["datasets"] == ["Synthetic"]

                # 历史单数据集报告：摘要不含 dataset_results 时列表按样本前缀显示 GPQA-Diamond。
                async with sessions() as session, session.begin():
                    legacy_run = EvaluationRun(
                        trigger_scope=trigger_scope,
                        idempotency_key="legacy-diamond-report",
                        request_hash="1" * 64,
                        state="completed",
                        run_mode="exploration",
                        created_by="local:operator:fixture",
                    )
                    session.add(legacy_run)
                    await session.flush()
                    legacy_snapshot = RunSnapshot(
                        run_id=legacy_run.id,
                        schema_version="task-report.v1",
                        canonical_body={
                            "schema_version": "task-report.v1",
                            "remote_model": "fixture",
                            "dataset_key": "GPQA",
                            "task_type": "accuracy",
                            "manifest_sha256": "a" * 64,
                            "tool": {"revision": "fixture-v1"},
                            "parameters": {
                                "output": 1,
                                "concurrency": 1,
                                "temperature": 0,
                                "top_p": 1,
                                "scope": "full",
                            },
                            "samples": [{"sample_id": "gpqa_diamond:0"}],
                            "inputs": {"tasks": []},
                        },
                        sha256=uuid.uuid4().hex * 2,
                    )
                    session.add(legacy_snapshot)
                    session.add(
                        EvaluationReport(
                            run_id=legacy_run.id,
                            validity=current.validity,
                            snapshot_sha256=legacy_snapshot.sha256,
                            summary={
                                k: v
                                for k, v in current.summary.items()
                                if k != "dataset_results"
                            },
                            object_key=current.object_key,
                            sha256=current.sha256,
                            execution_origin=current.execution_origin,
                        )
                    )
                legacy = (await client.get(url, params={"dataset": "GPQA-Diamond"})).json()
                assert legacy["total"] == 1
                assert legacy["data"][0]["run_id"] == str(legacy_run.id)
                assert legacy["data"][0]["dataset_key"] == "GPQA-Diamond"
                assert "GPQA-Diamond" in legacy["filters"]["datasets"]
                assert "GPQA" in legacy["filters"]["datasets"]

                # 创建人按完整登录名等值匹配：三段格式的 team:alice 不应被 alice 命中。
                legacy_summary = {
                    k: v for k, v in current.summary.items() if k != "dataset_results"
                }
                for index, created_by in enumerate(
                    ("alice", "local:alice", "aiclusterhub:42:team:alice")
                ):
                    async with sessions() as session, session.begin():
                        run_row = EvaluationRun(
                            trigger_scope=trigger_scope,
                            idempotency_key=f"creator-format-{index}",
                            request_hash=str(index + 2) * 64,
                            state="completed",
                            run_mode="exploration",
                            created_by=created_by,
                        )
                        session.add(run_row)
                        await session.flush()
                        snapshot_row = RunSnapshot(
                            run_id=run_row.id,
                            schema_version="task-report.v1",
                            canonical_body=legacy_snapshot.canonical_body,
                            sha256=uuid.uuid4().hex * 2,
                        )
                        session.add(snapshot_row)
                        session.add(
                            EvaluationReport(
                                run_id=run_row.id,
                                validity=current.validity,
                                snapshot_sha256=snapshot_row.sha256,
                                summary=legacy_summary,
                                object_key=current.object_key,
                                sha256=current.sha256,
                                execution_origin=current.execution_origin,
                            )
                        )
                alice = (await client.get(url, params={"creator": "alice"})).json()
                assert alice["total"] == 3
                assert {item["created_by_name"] for item in alice["data"]} == {"alice"}
                team = (await client.get(url, params={"creator": "team:alice"})).json()
                assert team["total"] == 1
                assert team["data"][0]["created_by_name"] == "team:alice"
                assert {"alice", "team:alice"} <= set(team["filters"]["creators"])

                from types import SimpleNamespace
                from unittest.mock import AsyncMock

                from autoeval.evaluation.models import ExecutionRound, ExecutionShard

                image = task["execution_template"]["image_id"].encode()
                node_adapter = SimpleNamespace(command=lambda _: image)
                monkeypatch.setattr(
                    "autoeval.evaluation.resume_preview.isolated_transport",
                    AsyncMock(return_value=node_adapter),
                )
                replay = f"{endpoint}/{run}/jobs/{child.id}/retry"
                preview = (await client.get(replay + "-preview")).json()["data"]
                assert preview["sample_count"] == 0 and not preview["blockers"]
                accepted = await client.post(
                    replay,
                    json={k: preview[k] for k in ("scope_sha256", "source_round")},
                    headers={"Idempotency-Key": "replay-perf"},
                )
                assert accepted.status_code == 202, accepted.text
                async with sessions() as session, session.begin():
                    shard = await session.scalar(
                        select(ExecutionShard)
                        .join(ExecutionRound)
                        .where(ExecutionRound.run_id == run)
                    )
                    assert shard.payload == child.payload
                    shard.state = "succeeded"
                    shard.summary = child.summary
                await orchestration.finish(
                    sessions,
                    settings,
                    run,
                    snap.canonical_body,
                    [shard],
                    False,
                    round_id=shard.round_id,
                )
                history = (await client.get(f"{endpoint}/{run}/rounds")).json()["data"]["rounds"]
                assert [r["number"] for r in history] == [1, 2]
                assert history[0]["report_id"] != history[1]["report_id"]
                assert history[1]["operation"] == "job_retry"
                detail = (await client.get(f"{endpoint}/{run}")).json()["data"]
                assert detail["current_round"] == 2 and detail["datasets"][0]["id"] == str(shard.id)
                assert (await client.get(f"{endpoint}/{run}/report")).status_code == 200
        finally:
            await tx.rollback()
