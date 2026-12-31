"""Input-only contracts: no model calls and no Docker creation."""

import asyncio
import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from autoeval.catalog.adaptor_bridge import invocation
from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, DEEPSWE_ADAPTOR, PROCESS_ADAPTOR
from autoeval.catalog.standard_inputs import (
    Bundle,
    CompileInput,
    compile_config,
    digest,
    discover,
)
from autoeval.entrypoints.api import create_app
from autoeval.infrastructure.config import Settings

FIXTURE = Path(__file__).parents[1] / "fixtures/standard_inputs/upstream.json"


def bundle():
    return Bundle.model_validate_json(FIXTURE.read_bytes())


def alpha5_bundle():
    raw = (FIXTURE.parent / "deepseek_flash_deepswe_alpha5.json").read_bytes().decode()
    return Bundle(
        revision="87ce00512fd838cc6e6cd279d6e3a8fe45401463",
        files={"DeepSeek-V4.1-Flash-1017/DeepSWE/standard_config.json": raw},
    )


def target():
    return SimpleNamespace(
        id=uuid.uuid4(), remote_model="fixture-model", base_url="https://example.com/v1"
    )


@pytest.mark.parametrize("index", range(6))
def test_compile_full_inputs_without_activating_execution(index):
    entry = discover(bundle())[index]
    result = compile_config(
        entry,
        CompileInput(
            model_id=uuid.uuid4(),
            template={"params": {"max_num_workers": 1}},
            tool_root="/benchmark",
            datasets_dir="/data",
            task_path="/data/deep-swe/tasks" if entry["benchmark"] == "DeepSWE" else None,
        ),
        target(),
    )
    assert result["input_ready"]
    assert not result["execution_enabled"]
    assert result["approval_status"] == "not_required"
    assert result["cli_flags"] == []
    assert "api_key" not in result["config"]["params"]
    assert result["runtime_config"]["execution"] == "docker"
    if entry["benchmark"] == "DeepSWE":
        assert result["adaptor_revision"] == DEEPSWE_ADAPTOR
    else:
        assert result["adaptor_revision"] == CURRENT_ADAPTOR


@pytest.mark.parametrize("benchmark", ["GPQA_Diamond", "DeepSWE"])
def test_opt_in_process_adaptor(benchmark):
    entry = next(row for row in discover(bundle()) if row["benchmark"] == benchmark)
    policy = {"n": 2, "selector_version": "selector-v1"}
    body = CompileInput(
        input_policy="repository",
        model_id=uuid.uuid4(),
        tool_root="/benchmark",
        datasets_dir="/data",
        task_path="/data/deep-swe/tasks" if benchmark == "DeepSWE" else None,
        adjustments={} if benchmark == "DeepSWE" else {"params": {"best_of_n": policy}},
        adaptor_revision=PROCESS_ADAPTOR,
    )
    result = compile_config(entry, body, target())
    assert result["adaptor_revision"] == PROCESS_ADAPTOR
    plan = invocation(result, str(uuid.uuid4()), "/work", "a" * 40)
    assert "--local" in plan["command"]
    if benchmark == "DeepSWE":
        assert result["config"]["params"]["deps_path"] == "/opt/autoeval/mini-swe-agent.tar.gz"
    else:
        assert result["config"]["params"]["best_of_n"] == policy
        automatic = CompileInput(**body.model_dump(exclude={"adaptor_revision"}))
        assert compile_config(entry, automatic, target())["adaptor_revision"] == PROCESS_ADAPTOR
        old = body.model_copy(update={"adaptor_revision": CURRENT_ADAPTOR})
        with pytest.raises(ValueError, match="best_of_n"):
            compile_config(entry, old, target())


def test_recompiling_after_key_rotation_freezes_new_version_with_same_service_id():
    from autoeval.resources.models import TargetBinding

    service, successor = uuid.uuid4(), uuid.uuid4()
    entry = discover(bundle())[0]
    body = CompileInput(target_id=service)
    endpoint = {"base_url": "https://fixture.invalid", "remote_model": "fixture"}
    old = compile_config(entry, body, TargetBinding(id=service, **endpoint))
    new = compile_config(entry, body, TargetBinding(id=successor, service_id=service, **endpoint))
    assert old["credential_binding"] == {"target_id": str(service), "injection": "runtime-only"}
    assert new["credential_binding"] == {**old["credential_binding"], "target_version_id": str(successor)}
    assert new["sha256"] != old["sha256"]


def test_compile_freezes_allowed_ssh_resources():
    entry = discover(bundle())[0]
    first, second = uuid.uuid4(), uuid.uuid4()
    body = CompileInput(resource_ids=[first, second])
    compiled = compile_config(entry, body)
    assert compiled["runtime_config"]["resource_ids"] == [str(first), str(second)]
    assert "resource_ids" not in compiled["config"]["params"]
    assert compiled["sha256"] != compile_config(entry, CompileInput())["sha256"]

    legacy_body = CompileInput(tool_root="/benchmark", adaptor_revision=CURRENT_ADAPTOR)
    legacy_hash = digest(
        {"entry": entry, "body": legacy_body.model_dump(mode="json", exclude={"resource_ids"})}
    )[:32]
    legacy = compile_config(entry, legacy_body)
    assert legacy["config"]["params"]["work_dir"] == f"/work/autoeval/inputs/{legacy_hash}"


@pytest.mark.parametrize(
    ("base_url", "hostname"),
    [
        ("http://10.10.22.22:1234/v1", "10.10.22.22"),
        ("https://api.deepseek.com/v1", "api.deepseek.com"),
    ],
)
def test_execution_config_allowlist_follows_registered_target(base_url, hostname):
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    endpoint = target()
    endpoint.base_url = base_url
    result = compile_config(entry, CompileInput(), endpoint)
    assert result["config"]["params"]["extra_allowed_hosts"] == [hostname]


def test_accuracy_url_strips_registered_v1_suffix():
    from autoeval.catalog.standard_compilation import BENCHMARKS

    entry = next(
        row for row in discover(bundle()) if BENCHMARKS[row["benchmark"]][2] == "llm_accuracy"
    )
    endpoint = target()
    endpoint.base_url = "https://api.deepseek.com/v1"
    result = compile_config(entry, CompileInput(), endpoint)
    # AISBench 自行拼接 v1/chat/completions，登记地址的 /v1 不能重复
    assert result["config"]["params"]["url"] == "https://api.deepseek.com"


def test_selected_server_overrides_locked_task_path_and_records_override():
    entry = next(row for row in discover(bundle()) if row["benchmark"] == "DeepSWE")
    body = CompileInput(task_path="/different", tool_root="/benchmark", resource_ids=[uuid.uuid4()])
    result = compile_config(entry, body)
    assert "environment_conflicts_with_standard:path" not in result["blocking_reasons"]
    assert "standard_lock_conflict:params.path" not in result["blocking_reasons"]
    assert result["config"]["params"]["path"] == "/different"
    assert "params.path" not in result["locked_fields"]
    assert result["field_sources"]["params.path"] == "platform-environment"
    override = next(item for item in result["overrides"] if item["field"] == "params.path")
    assert override["before"] == "/data/deep-swe/tasks"
    assert override["after"] == "/different"


def test_selected_shared_image_uses_registered_tool_root_and_mount(tmp_path, monkeypatch):
    from autoeval.catalog.standard_environment import repository_environment

    entry = discover(alpha5_bundle())[0]
    node = uuid.uuid4()
    tool_root, task_path = "/server-benchmark", "/data/server-tasks"
    image = {
        "version": "fixture",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "1" * 40,
        "harbor_revision": "2" * 40,
        "tool_root": tool_root,
    }
    mount = {"source": "/host/tasks", "target": task_path}
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps({"aisbench_runtime": image, str(node): {"datasets": {"DeepSWE": [mount]}}})
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(path))
    body = CompileInput(input_policy="repository", resource_ids=[node])
    result = repository_environment(entry, body, SimpleNamespace(), [node])
    assert result.tool_root == tool_root
    assert result.task_path == task_path


@pytest.mark.parametrize("mode", ["docker", "local"])
def test_manual_execution_uses_history_for_selected_mode(tmp_path, monkeypatch, mode):
    from autoeval.catalog.standard_environment import repository_environment

    entry = next(row for row in discover(bundle()) if row["benchmark"] == "GPQA_Diamond")
    node = str(uuid.uuid4())
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps({node: {"executors": {"aisbench": {"image_id": "sha256:" + "a" * 64}}}})
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(path))
    history = [
        {
            "runtime_config": {"resource_ids": [node], "execution": execution},
            "config": {"params": {"ais_bench_root": f"/{execution}-benchmark"}},
        }
        for execution in ("local", "docker")
    ]
    body = CompileInput(input_policy="repository", execution=mode)
    result = repository_environment(entry, body, SimpleNamespace(), [node], history)
    assert result.execution == mode
    assert result.tool_root == f"/{mode}-benchmark"


@pytest.mark.parametrize("index", range(6))
def test_missing_startup_requires_platform_template(index):
    entry = discover(bundle())[index]
    result = compile_config(
        entry,
        CompileInput(
            model_id=uuid.uuid4(),
            adjustments={"params": {"max_num_workers": 1}},
            tool_root="/benchmark",
            datasets_dir="/data",
            task_path="/data/deep-swe/tasks" if entry["benchmark"] == "DeepSWE" else None,
        ),
        target(),
    )
    assert not result["input_ready"]
    assert "startup_template_required" in result["blocking_reasons"]
    assert not result["execution_enabled"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("core_postgres_url")
async def test_postgres_concurrent_import_conflict_and_immutable_history():
    app = create_app(Settings(environment="test"))
    source = bundle().model_dump()
    source["revision"] = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    source["files"] = {"TEST-" + path: value for path, value in source["files"].items()}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/autoeval/v1/standard-inputs"
            preview = await client.post(base + "/preview", json=source)
            assert preview.status_code == 200, preview.text
            body = {"bundle": source, "expected_sha256": digest(source)}
            a, b = await asyncio.gather(
                client.post(base + "/import", json=body), client.post(base + "/import", json=body)
            )
            assert a.status_code == b.status_code == 201, (a.text, b.text)
            assert [r["id"] for r in a.json()["data"]] == [r["id"] for r in b.json()["data"]]
            params = {"include_test": "true", "revision": source["revision"]}
            for benchmarks in (["DeepSWE"], ["DeepSWE", "GPQA_Diamond"]):
                result = await client.get(base, params={**params, "dataset": benchmarks})
                assert result.status_code == 200, result.text
                assert {row["benchmark"] for row in result.json()["data"]} == set(benchmarks)
            identifier = a.json()["data"][0]["id"]
            changed = copy.deepcopy(source)
            first = next(iter(changed["files"]))
            changed["files"][first] += "\n"
            conflict = await client.post(
                base + "/import", json={"bundle": changed, "expected_sha256": digest(changed)}
            )
            assert conflict.status_code == 409
            suggestion = await client.post(base + f"/{identifier}/autocomplete", json={})
            assert suggestion.status_code == 200, suggestion.text
            assert suggestion.json()["data"]["requires_confirmation"]
            before = (await client.get(base + f"/{identifier}")).json()["data"]
            assert before["compilations"] == []
            from autoeval.catalog.registry import Asset

            source_name = before["source_model"]
            async with app.state.sessions() as session, session.begin():
                matched_model = Asset(
                    asset_key=source_name.swapcase(), kind="model", name="Case fixture"
                )
                session.add(matched_model)
                await session.flush()
                matched_id = matched_model.id
            try:
                matched = await client.post(base + f"/{identifier}/autocomplete", json={})
                assert matched.status_code == 200, matched.text
                assert matched.json()["data"]["candidate"]["model_id"] == str(matched_id)
                async with app.state.sessions() as session, session.begin():
                    ambiguous_model = Asset(
                        asset_key=source_name, kind="model", name="Ambiguous fixture"
                    )
                    session.add(ambiguous_model)
                    await session.flush()
                    ambiguous_id = ambiguous_model.id
                try:
                    ambiguous = await client.post(base + f"/{identifier}/autocomplete", json={})
                    assert ambiguous.json()["data"]["candidate"]["model_id"] is None
                finally:
                    async with app.state.sessions() as session, session.begin():
                        await session.delete(await session.get(Asset, ambiguous_id))
            finally:
                async with app.state.sessions() as session, session.begin():
                    await session.delete(await session.get(Asset, matched_id))

            assert not suggestion.json()["data"]["preview"]["execution_enabled"]
            compiled = await client.post(base + f"/{identifier}/compile", json={})
            assert compiled.status_code == 200, compiled.text
            assert not compiled.json()["data"]["execution_enabled"]
            assert (await client.post(base + f"/{identifier}/compile", json={})).json()["data"][
                "sha256"
            ] == compiled.json()["data"]["sha256"]
            altered = await client.post(
                base + f"/{identifier}/compile", json={"template": {"params": {"debug": True}}}
            )
            assert altered.status_code == 409
            detail = (await client.get(base + f"/{identifier}")).json()["data"]
            assert len(detail["compilations"]) == 1
        async with app.state.sessions() as session:
            with pytest.raises(DBAPIError):
                await session.execute(
                    text("UPDATE standard_input_version SET source_model = 'changed' WHERE id=:id"),
                    {"id": uuid.UUID(identifier)},
                )
            await session.rollback()


@pytest.mark.asyncio
async def test_batch_configures_alpha5_and_reuses_named_snapshot(
    core_postgres_url, tmp_path, monkeypatch
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from autoeval.catalog.registry import Asset, AssetVersion
    from autoeval.catalog.standard_inputs import CompilationDisplayName, StandardInputCompilation
    from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding

    source = alpha5_bundle()
    node_id = uuid.uuid4()
    shared = {
        "version": "fixture",
        "image_id": "sha256:" + "9" * 64,
        "aisbench_revision": "a" * 40,
        "harbor_revision": "b" * 40,
        "tool_root": "/benchmark",
    }
    inventory = tmp_path / "nodes.json"
    inventory.write_text(
        json.dumps(
            {
                "aisbench_runtime": shared,
                str(node_id): {"datasets": {"DeepSWE": ["/data/deep-swe/tasks"]}},
            }
        )
    )
    monkeypatch.setenv("AE_PLANNING_CONTAINER_CONFIG", str(inventory))

    async def tags():
        return {
            "tags": [{"name": "2026-RP0-alpha5", "revision": source.revision}],
            "status": "available",
        }

    monkeypatch.setattr("autoeval.catalog.standard_inputs.fetch_repository_tags", tags)
    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    async with app.router.lifespan_context(app), app.state.engine.connect() as connection:
        transaction = await connection.begin()
        app.state.sessions = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        async with app.state.sessions() as session, session.begin():
            model = Asset(kind="model", asset_key=uuid.uuid4().hex, name="deepseek-flash")
            session.add(model)
            await session.flush()
            ver = AssetVersion(asset_id=model.id, version="fixture", metadata_json={})
            provider = ResourceProvider(name=uuid.uuid4().hex, kind="customer_ssh")
            session.add_all([ver, provider])
            await session.flush()
            endpoint = TargetBinding(
                model_version_id=ver.id,
                remote_model="deepseek-flash",
                base_url="https://fixture.invalid/v1",
                credential_ref="fixture",
            )
            session.add_all(
                [
                    endpoint,
                    SSHResourceBinding(
                        id=node_id,
                        binding_key=uuid.uuid4().hex,
                        version=1,
                        provider_id=provider.id,
                        host="node.invalid",
                        port=22,
                        username="fixture",
                        fingerprint="fixture",
                        workdir="/tmp/fixture",
                        auth_kind="key",
                        credential_ref="fixture",
                    ),
                ]
            )
            await session.flush()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = "/api/autoeval/v1/standard-inputs"
            raw = source.model_dump()
            imported = await client.post(
                base + "/import", json={"bundle": raw, "expected_sha256": digest(raw)}
            )
            assert imported.status_code == 201, imported.text
            entry_id = imported.json()["data"][0]["id"]
            body = {
                "datasets": ["GPQA", "DeepSWE"],
                "target_id": str(endpoint.id),
                "resource_ids": [str(node_id)],
            }
            response = await client.post("/api/autoeval/v1/planning/batch-configure", json=body)
            assert response.status_code == 200, response.text
            failed, ready = response.json()["data"]
            assert failed["blocking_reasons"] and not failed["compilation_id"]
            assert ready["display_name"] == "2026-RP0-alpha5" and not ready["blocking_reasons"]
            identifier = uuid.UUID(ready["compilation_id"])
            async with app.state.sessions() as session, session.begin():
                saved = await session.get(StandardInputCompilation, identifier)
                assert saved.payload["source_revision"] == source.revision
                assert saved.payload["config"]["params"]["agent_name"] == "mini-swe-agent"
                config = saved.payload["config"]["params"]["agent_kwargs"]["config"]
                assert config["agent"]["step_limit"] == 500
                assert config["model"]["model_kwargs"]["temperature"] == 1
                session.add(CompilationDisplayName(compilation_id=identifier, name="我的配置"))
            app.state.standard_tags_cache = (float("inf"), {"tags": [], "status": "unavailable"})
            repeated = (
                await client.post("/api/autoeval/v1/planning/batch-configure", json=body)
            ).json()["data"][1]
            assert (
                repeated["compilation_id"] == str(identifier)
                and repeated["display_name"] == "我的配置"
            )
            draft = {
                "model_id": str(model.id),
                "target_id": str(endpoint.id),
                "resource_ids": [str(node_id)],
                "input_policy": "repository",
            }
            preview = (await client.post(base + f"/{entry_id}/autocomplete", json=draft)).json()[
                "data"
            ]
            assert preview["preview"]["input_ready"]
            manual = (await client.post(base + f"/{entry_id}/compile", json=draft)).json()["data"]
            assert manual["id"] == str(identifier)
            assert (
                len((await client.get(base + f"/{entry_id}")).json()["data"]["compilations"]) == 1
            )
            adjusted = await client.post(
                base + f"/{entry_id}/compile",
                json={
                    **draft,
                    "adjustments": {"params": {"max_num_workers": 2}},
                },
            )
            assert adjusted.json()["data"]["standard_version_name"] == source.revision[:12]

            other_revision = uuid.uuid4().hex + uuid.uuid4().hex[:8]
            other = {**raw, "revision": other_revision}
            other_model = "Unrelated-Model/DeepSWE/standard_config.json"
            other["files"] = {**raw["files"], other_model: next(iter(raw["files"].values()))}
            imported_other = await client.post(
                base + "/import", json={"bundle": other, "expected_sha256": digest(other)}
            )
            assert imported_other.status_code == 201, imported_other.text
            unrelated = next(
                row["id"]
                for row in imported_other.json()["data"]
                if row["source_model"] == "Unrelated-Model"
            )
            app.state.standard_tags_cache = (
                float("inf"),
                {
                    "tags": [{"name": "2026-RP0-alpha5", "revision": source.revision}],
                    "status": "available",
                },
            )
            options = await client.get(
                "/api/autoeval/v1/planning/standard-configs",
                params={"target_id": str(endpoint.id), "dataset": "DeepSWE"},
            )
            assert options.status_code == 200, options.text
            listed = {row["revision"]: row for row in options.json()["data"]}
            assert {source.revision, other_revision} <= listed.keys()
            selected = listed[source.revision]
            assert selected["input_id"] == entry_id
            assert selected["version_name"] == "2026-RP0-alpha5"
            assert selected["benchmark"] == selected["dataset"] == "DeepSWE"
            assert selected["has_standard_config"] is True

            selection = {**body, "datasets": ["DeepSWE"]}
            exact = await client.post(
                "/api/autoeval/v1/planning/batch-configure",
                json={**selection, "input_ids": {"DeepSWE": entry_id}},
            )
            assert exact.status_code == 200, exact.text
            assert exact.json()["data"][0]["compilation_id"] == str(identifier)
            for invalid in (str(uuid.uuid4()), unrelated):
                rejected = await client.post(
                    "/api/autoeval/v1/planning/batch-configure",
                    json={**selection, "input_ids": {"DeepSWE": invalid}},
                )
                assert rejected.status_code == 200, rejected.text
                item = rejected.json()["data"][0]
                assert item["compilation_id"] is None
                assert item["blocking_reasons"] == ["所选标准输入不适用于该数据集或当前模型"]
        await transaction.rollback()
