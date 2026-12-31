"""Version selection and executable inputs, with real catalog rows and fixed samples."""

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from autoeval.catalog.custom_parameters import custom_conditions, parameter_overlay
from autoeval.catalog.models import Asset, AssetVersion, DatasetManifest, EvaluationProfile
from autoeval.catalog.standard_compilation import digest
from autoeval.catalog.standard_inputs import (
    STANDARD_REPO,
    StandardInputCompilation,
    StandardInputVersion,
)
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.configuration_review import configuration_review
from autoeval.evaluation.inputs import resolve_inputs
from autoeval.evaluation.submission import create_run
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.models import RunSnapshot
from autoeval.planning import standard_selection
from autoeval.planning.schemas import PlanInput
from autoeval.resources.models import TargetBinding

PARAMS = {"output": 2048, "temperature": 0.5, "top_p": 0.8, "concurrency": 2, "scope": "Lite"}


@pytest.mark.parametrize("agent", [True, False])
def test_only_supported_generation_parameters_are_applied(agent):
    standard = {
        "tool": "ais_bench",
        "subcommand": "harbor_agent" if agent else "llm_accuracy",
        "params": {"llm_kwargs": {"max_tokens": 128}} if agent else {"max_out_len": 128},
    }
    overlay = parameter_overlay(standard, PARAMS)["params"]
    assert (overlay["llm_kwargs"]["max_tokens"] if agent else overlay["max_out_len"]) == 2048
    assert overlay["n_concurrent_trials" if agent else "batch_size"] == 2
    with pytest.raises(ValueError, match="params"):
        parameter_overlay(
            standard, {**PARAMS, "adapter_input": {**standard, "params": {"url": "invalid"}}}
        )
    with pytest.raises(ValueError, match="冲突"):
        parameter_overlay(standard, {**PARAMS, "adapter_input": standard})


def test_legacy_custom_version_without_standard_values_is_reference_only():
    import hashlib

    from autoeval.catalog.benchmarks import compare_frozen_standard

    raw = json.dumps({"metric": "accuracy", "median": 80, "unit": "percent"})
    task = {
        "dataset": "GPQA",
        "compilation": {"custom_version": {"id": "legacy"}, "config": {}},
        "standard_baseline_source": {
            "revision": "r1",
            "source_model": "model",
            "repository": "fixture",
            "benchmark": "GPQA_Diamond",
            "file": {"path": "baseline.json", "raw": raw, "sha256": hashlib.sha256(raw.encode()).hexdigest()},
        },
    }
    summary = {"accuracy": 90, "scoring_status": "succeeded", "validity": "complete", "subset_scope": "full"}
    assert custom_conditions(task) == {
        "id": "legacy", "differences": [], "differences_available": False
    }
    assert compare_frozen_standard(summary, task)["status"] == "reference"
    task["compilation"]["custom_version"]["standard_values"] = {}
    assert compare_frozen_standard(summary, task)["status"] == "matched"


async def seed(
    sessions,
    revision=None,
    source_id=None,
    dataset="GPQA",
    built_in=False,
    *,
    pier=False,
    scoped=False,
):
    name = "custom-model-" + uuid.uuid4().hex
    async with sessions.begin() as db:
        model = Asset(kind="model", asset_key=name, name=name)
        db.add(model)
        await db.flush()
        model_version = AssetVersion(asset_id=model.id, version="1", metadata_json={})
        db.add(model_version)
        await db.flush()
        services = [
            TargetBinding(
                model_version_id=model_version.id,
                service_name=key,
                base_url="https://fixture.invalid",
                remote_model=name,
                credential_ref="fixture",
            )
            for key in ("A", "B")
        ]
        db.add_all(services)
        await db.flush()
        model_id, targets = str(model.id), [str(s.id) for s in services]
    source, rules = await seed_dataset(
        sessions,
        name,
        dataset,
        revision,
        source_id,
        built_in=built_in,
        pier=pier,
        parent_model=model_id if scoped else None,
    )
    return model_id, source, targets, rules


async def seed_dataset(
    sessions,
    source_model,
    dataset_name,
    revision,
    source_id,
    *,
    built_in=False,
    pier=False,
    parent_model=None,
):
    benchmark = "GPQA_Diamond" if dataset_name == "GPQA" else dataset_name
    name = f"{source_model}-{dataset_name}"
    async with sessions.begin() as db:
        dataset = await db.scalar(select(Asset).where(Asset.asset_key == dataset_name))
        if dataset is None:
            dataset = Asset(kind="dataset", asset_key=dataset_name, name=dataset_name)
            db.add(dataset)
            await db.flush()
        edition = AssetVersion(asset_id=dataset.id, version=name, metadata_json={})
        db.add(edition)
        await db.flush()
        full = DatasetManifest(
            dataset_version_id=edition.id,
            manifest_key="full",
            scope="full",
            sample_count=7,
            object_key=name,
            sha256=digest(name),
        )
        standard = {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {
                "datasets": [dataset_name.lower()],
                "model_type": "vllm_api_general_chat",
                "max_out_len": 64,
            },
        }
        startup = {
            **standard,
            "params": {
                **standard["params"],
                "ais_bench_root": "/benchmark",
                "datasets_dir": "/data",
            },
        }
        files = {
            k: {
                "path": f"{source_model}/{benchmark}/{k}",
                "raw": json.dumps(doc),
                "sha256": digest(doc),
            }
            for k, doc in [("standard_config.json", standard), ("benchmark_config.json", startup)]
        }
        if dataset_name == "DeepSWE":
            fixture = (
                Path(__file__).parent
                / "fixtures/standard_inputs/deepseek_flash_deepswe_alpha5.json"
            )
            standard = json.loads(fixture.read_text(encoding="utf-8"))
            startup = {
                "tool": "ais_bench",
                "subcommand": "harbor_agent",
                "params": {"ais_bench_root": "/benchmark", "max_num_workers": 3},
            }
            files["benchmark_config.json"].update(raw=json.dumps(startup), sha256=digest(startup))
        if pier:
            standard = {
                "tool": "pier",
                "subcommand": "pier_agent",
                "params": {"path": "/data/pier/tasks", "n_concurrent": 1, "n_attempts": 1},
            }
            del files["benchmark_config.json"]
        elif built_in:
            del files["benchmark_config.json"]
            standard["params"]["ais_bench_root"] = "/benchmark"
            if dataset_name != "DeepSWE":
                standard["params"]["datasets_dir"] = "/data"
        files["standard_config.json"].update(raw=json.dumps(standard), sha256=digest(standard))
        source = StandardInputVersion(
            repository=STANDARD_REPO,
            id=source_id or uuid.uuid4(),
            revision=revision or uuid.uuid4().hex + "a" * 8,
            source_model=source_model,
            benchmark=benchmark,
            content_sha256=digest(files),
            payload={"benchmark": benchmark, "files": files, "subcommand": standard["subcommand"]},
        )
        db.add_all([full, source])
        await db.flush()
        parent = None
        if parent_model:
            parent = StandardInputCompilation(
                input_id=source.id,
                model_id=uuid.UUID(parent_model),
                sha256=digest([name, "parent"]),
                payload={"config": standard, "input_ready": False},
            )
            db.add(parent)
            await db.flush()
        rules = []
        for size in (5, 2):
            lite = DatasetManifest(
                dataset_version_id=edition.id,
                parent_id=full.id,
                scope="lite",
                manifest_key=f"lite-{size}",
                sample_count=size,
                object_key=f"{name}/{size}",
                sha256=digest([name, size]),
            )
            db.add(lite)
            await db.flush()
            profile = EvaluationProfile(
                compilation_id=parent.id if parent else None,
                profile_key=name,
                version=str(size),
                dataset_name=dataset_name,
                full_manifest_id=full.id,
                lite_manifest_id=lite.id,
                contract={
                    "family": "pier"
                    if pier
                    else "harbor"
                    if dataset_name == "DeepSWE"
                    else "aisbench",
                    "revision": "a" * 40,
                },
                sha256=digest([name, "profile", size]),
            )
            db.add(profile)
            await db.flush()
            rules.append((str(profile.id), str(lite.id)))
        return str(source.id), rules


def test_selected_version_freezes_manifest_parameters_service_and_rule(
    monkeypatch, core_postgres_url
):
    settings = Settings(
        environment="test",
        auth_mode="local",
        allowed_model_hosts=["fixture.invalid"],
        database_url=core_postgres_url,
    )
    app = create_app(settings)
    prefix = "/api/autoeval/v1"
    with TestClient(app) as client:
        model, source, services, rules = client.portal.call(seed, app.state.sessions)
        key = "custom-" + uuid.uuid4().hex
        ids = []
        for i, (profile, manifest) in enumerate(rules):
            payload = {
                "config_key": key,
                "display_name": key,
                "version_label": f"v{i + 1}",
                "expected_version": i,
                "items": {"GPQA": {**PARAMS, "output": 2048 + 1024 * i}},
                "profile_bindings": {"GPQA": profile},
                "model_asset_id": model,
                "standard_inputs": {"GPQA": source},
            }
            created = client.post(prefix + "/test-configs", json=payload)
            assert created.status_code == 201, created.text
            pin = created.json()["data"]["manifests"]["GPQA"]
            assert pin["id"] == manifest and pin["sample_count"] == (5 if i == 0 else 2)
            ids.append(created.json()["data"]["id"])
        options = client.get(
            prefix + "/test-configs/standard-options", params={"model_asset_id": model}
        )
        assert options.status_code == 200 and source in [
            row["id"] for row in options.json()["data"]
        ]
        versions = client.get(prefix + "/test-configs", params={"model_asset_id": model}).json()[
            "data"
        ]
        assert [v["id"] for v in versions] == ids[::-1]
        assert versions[1]["manifests"]["GPQA"] == {
            "id": rules[0][1],
            "name": "lite-5",
            "scope": "lite",
            "sample_count": 5,
            "archived": False,
        }
        assert versions[1]["items"]["GPQA"]["output"] == 2048

        def resolve(version, service):
            response = client.post(
                prefix + "/planning/resolve-custom-config",
                json={"config_version_id": version, "target_id": service},
            )
            assert response.status_code == 200, response.text
            result = response.json()["data"][0]
            assert not result["blocking_reasons"], result
            return result

        old = resolve(ids[0], services[0])
        assert old == resolve(ids[0], services[0])
        assert old["compilation_id"] != resolve(ids[0], services[1])["compilation_id"]
        assert old["manifest_id"] == rules[0][1] and old["sample_count"] == 5
        assert resolve(ids[1], services[0])["manifest_id"] == rules[1][1]
        assert old["compilation_id"] not in [
            r["id"] for r in client.get(prefix + "/planning/options").json()["data"]["compilations"]
        ]

        monkeypatch.setattr(
            "autoeval.planning.planning_transport.select_execution_template",
            lambda settings, candidates, supported, task: (
                str(candidates[0]),
                {"image_id": "fixture"},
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

        async def frozen(service, manifest, compilation_id=old["compilation_id"]):
            async with app.state.sessions() as db:
                return await resolve_inputs(
                    db,
                    settings,
                    PlanInput(
                        target_id=service,
                        resource_kind="customer_ssh",
                        resource_id=uuid.uuid4(),
                        tasks=[
                            {
                                "dataset": "GPQA",
                                "task_id": "gpqa",
                                "manifest_id": manifest,
                                "compilation_id": compilation_id,
                                "concurrency": 3,
                            }
                        ],
                    ),
                )

        task = client.portal.call(frozen, services[0], rules[0][1])["tasks"][0]
        conditions = {c["field"]: c for c in custom_conditions(task)["differences"]}
        assert conditions["params.max_out_len"] == {
            "field": "params.max_out_len",
            "before": 64,
            "after": 2048,
        }
        assert conditions["params.batch_size"]["after"] == 3
        assert [s["sample_id"] for s in task["samples"]] == [f"id-{i}" for i in range(5)]
        assert task["compilation"]["config"]["params"]["max_out_len"] == 2048
        assert task["compilation"]["custom_version"]["id"] == ids[0] and task["concurrency"] == 3
        with pytest.raises(HTTPException, match="清单"):
            client.portal.call(frozen, services[0], rules[1][1])
        with pytest.raises(HTTPException, match="another target"):
            client.portal.call(frozen, services[1], rules[0][1])

        async def preflight(db, inputs):
            return SimpleNamespace(
                sha256="f" * 64,
                payload={
                    "execution_ready": True,
                    "execution_templates": {
                        task["task_id"]: task["execution_template"] for task in inputs["tasks"]
                    },
                    "supported_datasets": ["GPQA"],
                    "cpu_cores": 8,
                    "mem_mb": 8192,
                    "disk_gb": 20,
                },
            )

        monkeypatch.setattr("autoeval.evaluation.submission.current_preflight", preflight)

        async def accept_within_rollback():
            body = PlanInput(
                target_id=services[0],
                resource_kind="customer_ssh",
                resource_id=uuid.uuid4(),
                tasks=[
                    {
                        "dataset": "GPQA",
                        "task_id": "gpqa",
                        "compilation_id": old["compilation_id"],
                        "manifest_id": rules[0][1],
                        "concurrency": 3,
                        "repeat_count": 2,
                    }
                ],
            )
            async with app.state.sessions() as db:
                request_key = str(uuid.uuid4())
                accepted = await create_run(db, settings, body, None, request_key)
                assert accepted["state"] == "accepted"
                assert (await create_run(db, settings, body, None, request_key))[
                    "run_id"
                ] == accepted["run_id"]
                snapshot = await db.scalar(
                    select(RunSnapshot).where(RunSnapshot.run_id == uuid.UUID(accepted["run_id"]))
                )
                frozen_task = snapshot.canonical_body["inputs"]["tasks"][0]
                assert frozen_task["compilation"]["custom_version"]["id"] == ids[0]
                assert frozen_task["manifest_id"] == rules[0][1]
                binding = await db.get(TargetBinding, uuid.UUID(services[0]))
                binding.service_name = "renamed after submission"
                await db.flush()
                review = await configuration_review(db, snapshot)
                assert review.service_name == "A" and review.remote_model == binding.remote_model
                assert review.target_version_id == services[0]
                selection, repeated = review.datasets
                assert [s.repeat_index for s in review.datasets] == [1, 2]
                assert selection.repeat_count == repeated.repeat_count == 2
                assert selection.manifest_id == repeated.manifest_id
                assert selection.version_id == repeated.version_id
                assert selection.config_name == key and selection.version_label == "v1"
                assert selection.version_id == ids[0] and selection.dataset == "GPQA"
                assert selection.scope == "lite" and selection.sample_count == 5
                assert selection.manifest_id == rules[0][1] and selection.manifest_name == "lite-5"
                from autoeval.reporting.reports import ReportView, report_data

                report_row = SimpleNamespace(
                    id=uuid.uuid4(),
                    run_id=snapshot.run_id,
                    created_at=snapshot.created_at,
                    validity="complete",
                    summary={"accuracy": 60, "subset_scope": "lite"},
                    sha256="b" * 64,
                    snapshot_sha256=snapshot.sha256,
                    execution_origin="real",
                )
                report = ReportView.model_validate(
                    report_data(report_row, SimpleNamespace(run_mode="exploration"), snapshot)
                )
                assert [c.repeat_index for c in report.custom_configurations] == [1, 2]
                row = report.custom_configurations[0]
                assert row.differences_available
                assert row.version_label == selection.version_label
                assert row.sample_count == selection.sample_count == 5
                assert row.manifest_name == selection.manifest_name
                assert row.output == selection.output_limit == 2048
                assert row.target_version_id == review.target_version_id
                assert row.tool_revision == frozen_task["tool"]["revision"]
                assert "params.max_out_len" in {change.field for change in row.differences}
                await db.rollback()  # No outbox record is published.

        client.portal.call(accept_within_rollback)

        with monkeypatch.context() as changed:
            changed.setattr(settings, "archived_manifest_ids", [uuid.UUID(rules[0][1])])
            archived = client.post(
                prefix + "/planning/resolve-custom-config",
                json={"config_version_id": ids[0], "target_id": services[0]},
            ).json()["data"][0]
            assert archived["compilation_id"] is None and "归档" in archived["blocking_reasons"][0]
        with monkeypatch.context() as changed:
            changed.setattr(
                "autoeval.evaluation.inputs.read_manifest",
                lambda settings, m: {
                    "samples": [
                        {"sample_id": f"id-{i}", "sha256": digest(i)}
                        for i in ([0, 1, 3, 4, 5] if m.scope == "lite" else range(7))
                    ]
                },
            )
            with pytest.raises(HTTPException, match="Non-contiguous"):
                client.portal.call(frozen, services[0], rules[0][1])

        successor_id = uuid.uuid4()

        async def update_service():
            async with app.state.sessions.begin() as db:
                root = await db.get(TargetBinding, uuid.UUID(services[0]))
                root.superseded = True
                db.add(
                    TargetBinding(
                        id=successor_id,
                        service_id=root.id,
                        model_version_id=root.model_version_id,
                        service_name=root.service_name,
                        base_url=root.base_url,
                        remote_model=root.remote_model + "-updated",
                        credential_ref=root.credential_ref,
                    )
                )

        client.portal.call(update_service)
        with pytest.raises(HTTPException, match="模型服务配置已更新") as stale:
            client.portal.call(frozen, services[0], rules[0][1])
        assert stale.value.status_code == 409
        # The console keeps the service ID stable, but resolves new work against its new version.
        listed = client.get(
            prefix + "/target-bindings", params={"target_id": services[0], "include_test": True}
        )
        assert listed.status_code == 200, listed.text
        (service,) = listed.json()["data"]
        assert service["id"] == services[0]
        assert service["service_version_id"] == str(successor_id)
        refreshed = resolve(ids[0], service["id"])
        assert refreshed["compilation_id"] != old["compilation_id"]
        assert refreshed["manifest_id"] == old["manifest_id"]
        inputs = client.portal.call(frozen, service["id"], rules[0][1], refreshed["compilation_id"])
        assert inputs["target_version_id"] == str(successor_id)
        assert len(inputs["tasks"][0]["samples"]) == 5


def test_custom_and_batch_lock_shared_inputs_in_same_order(monkeypatch, core_postgres_url):
    settings = Settings(
        environment="test",
        auth_mode="local",
        allowed_model_hosts=["fixture.invalid"],
        database_url=core_postgres_url,
    )
    app = create_app(settings)
    revision = uuid.uuid4().hex + "a" * 8
    high, low = sorted([uuid.uuid4(), uuid.uuid4()], reverse=True)

    async def seed_pair():
        sessions = app.state.sessions
        model, gpqa, services, rules = await seed(sessions, revision=revision, source_id=high)
        async with sessions() as db:
            name = (await db.get(Asset, uuid.UUID(model))).name
        mmmu, other = await seed_dataset(sessions, name, "MMMU-Pro", revision, low)
        return (
            model,
            services[0],
            {"GPQA": gpqa, "MMMU-Pro": mmmu},
            {"GPQA": rules[0][0], "MMMU-Pro": other[0][0]},
        )

    monkeypatch.setattr(
        standard_selection, "cached_repository_tags", AsyncMock(return_value={"tags": []})
    )
    original = standard_selection.save_compilation
    orders = {"custom": [], "standard": []}
    # Synchronize before the first advisory lock, never while holding it.
    barrier = asyncio.Barrier(2)

    async def save(session, source, candidate, compiled, tags):
        order = orders["custom" if "custom_version" in compiled else "standard"]
        order.append(source.id)
        if len(order) == 1:
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return await original(session, source, candidate, compiled, tags)

    monkeypatch.setattr(standard_selection, "save_compilation", save)
    with TestClient(app) as client:
        model, target, sources, profiles = client.portal.call(seed_pair)
        key = "custom-" + uuid.uuid4().hex
        created = client.post(
            "/api/autoeval/v1/test-configs",
            json={
                "config_key": key,
                "display_name": key,
                "version_label": "v1",
                "expected_version": 0,
                "items": {name: PARAMS for name in sources},
                "profile_bindings": profiles,
                "model_asset_id": model,
                "standard_inputs": sources,
            },
        )
        assert created.status_code == 201, created.text
        request = SimpleNamespace(app=app, state=SimpleNamespace(request_id="test"))

        async def resolve_both():
            return await asyncio.gather(
                standard_selection.configure_selection(
                    standard_selection.ConfigureSelection(
                        target_id=target, datasets=["MMMU-Pro", "GPQA"], revision=revision
                    ),
                    request,
                ),
                standard_selection.resolve_custom_config(
                    standard_selection.ResolveVersion(
                        target_id=target, config_version_id=created.json()["data"]["id"]
                    ),
                    request,
                ),
            )

        for response in client.portal.call(resolve_both):
            assert len(response["data"]) == 2
            assert all(row.compilation_id for row in response["data"])
        assert orders["standard"] == orders["custom"] == [high, low]


@pytest.mark.parametrize(
    "dataset,built_in", [("GPQA", True), ("DeepSWE", True), ("DeepSWE", False)]
)
def test_repository_templates_and_agent_defaults(core_postgres_url, dataset, built_in, monkeypatch):
    from autoeval.catalog.adaptor_versions import DEEPSWE_ADAPTOR

    app = create_app(
        Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    )
    prefix = "/api/autoeval/v1"

    async def read_compilation(identifier):
        async with app.state.sessions() as db:
            return (await db.get(StandardInputCompilation, uuid.UUID(identifier))).payload

    with TestClient(app) as client:
        model, source, targets, rules = client.portal.call(
            seed, app.state.sessions, None, None, dataset, built_in
        )
        options = client.get(
            prefix + "/test-configs/standard-options", params={"model_asset_id": model}
        )
        option = next(row for row in options.json()["data"] if row["id"] == source)
        params = {**PARAMS, "temperature": 0.6, "top_p": 0.95}
        key = "custom-" + uuid.uuid4().hex
        body = {
            "config_key": key,
            "display_name": key,
            "version_label": "v1",
            "expected_version": 0,
            "model_asset_id": model,
            "items": {dataset: params},
            "standard_inputs": {dataset: source},
            "profile_bindings": {dataset: rules[0][0]},
        }
        if dataset == "DeepSWE":
            rejected = client.post(prefix + "/test-configs", json=body)
            assert rejected.status_code == 422 and "model_kwargs.temperature" in rejected.text
            assert option["agent_defaults"] == {"temperature": 1, "top_p": 1}
            params.update(option["agent_defaults"])
        created = client.post(prefix + "/test-configs", json=body)
        assert created.status_code == 201, created.text
        response = client.post(
            prefix + "/planning/resolve-custom-config",
            json={
                "config_version_id": created.json()["data"]["id"],
                "target_id": targets[0],
            },
        )
        assert response.status_code == 200, response.text
        row = response.json()["data"][0]
        assert not row["blocking_reasons"], row
        assert row["manifest_id"] == rules[0][1]
        compiled = client.portal.call(read_compilation, row["compilation_id"])
        assert compiled["input_policy"] == "repository"
        actual = compiled["config"]["params"]
        assert actual["max_num_workers"] == (1 if built_in else 3)
        if dataset == "DeepSWE":
            assert row["subcommand"] == "harbor_agent"
            monkeypatch.setattr(
                "autoeval.resources.runtime_selection.preflight_selection",
                AsyncMock(return_value=None),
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

            async def verify():
                plan = PlanInput(
                    target_id=targets[0],
                    resource_kind="customer_ssh",
                    resource_id=uuid.uuid4(),
                    tasks=[
                        {
                            "dataset": dataset,
                            "task_id": "agent",
                            "manifest_id": row["manifest_id"],
                            "compilation_id": row["compilation_id"],
                        }
                    ],
                )
                async with app.state.sessions() as db:
                    default = await resolve_inputs(db, app.state.settings, plan)
                    plan.tasks[0].concurrency = 2
                    explicit = await resolve_inputs(db, app.state.settings, plan)
                    assert default["tasks"][0]["compilation"] == explicit["tasks"][0]["compilation"]
                    assert (
                        default["tasks"][0]["compilation"]["config"]["params"]["max_num_workers"]
                        == 1
                    )

            client.portal.call(verify)
            assert compiled["adaptor_revision"] == DEEPSWE_ADAPTOR
            assert actual["deps_path"].endswith("mini-swe-agent.tar.gz")
            assert actual["llm_kwargs"] == {"temperature": 1, "top_p": 1, "max_tokens": 2048}


def test_pier_scoped_profile_survives_derived_compilation(core_postgres_url, monkeypatch):
    from functools import partial

    from autoeval.catalog.adaptor_versions import PIER_ADAPTOR
    from autoeval.catalog.profiles import allowed_manifest_ids

    settings = Settings(environment="test", auth_mode="local", database_url=core_postgres_url)
    app = create_app(settings)
    prefix = "/api/autoeval/v1"
    with TestClient(app) as client:
        model, source, targets, rules = client.portal.call(
            partial(seed, app.state.sessions, dataset="DeepSWE", pier=True, scoped=True)
        )
        profile_id, manifest_id = rules[0]
        key = "pier-" + uuid.uuid4().hex
        body = {
            "config_key": key,
            "display_name": key,
            "version_label": "v1",
            "expected_version": 0,
            "model_asset_id": model,
            "standard_inputs": {"DeepSWE": source},
            "profile_bindings": {"DeepSWE": profile_id},
            "items": {"DeepSWE": PARAMS},
        }
        rejected = client.post(prefix + "/test-configs", json=body)
        assert rejected.status_code == 422 and "Pier" in rejected.text
        body["items"]["DeepSWE"] = {"scope": "Lite", "concurrency": 3}
        saved = client.post(prefix + "/test-configs", json=body)
        assert saved.status_code == 201, saved.text
        resolved = client.post(
            prefix + "/planning/resolve-custom-config",
            json={
                "target_id": targets[0],
                "config_version_id": saved.json()["data"]["id"],
            },
        )
        assert resolved.status_code == 200, resolved.text
        row = resolved.json()["data"][0]
        assert row["compilation_id"] and not row["blocking_reasons"], row
        assert row["subcommand"] == "pier_agent"
        assert row["parameters"] == body["items"]["DeepSWE"]
        plan = PlanInput(
            target_id=targets[0],
            resource_kind="customer_ssh",
            resource_id=uuid.uuid4(),
            tasks=[
                {
                    "dataset": "DeepSWE",
                    "task_id": "pier",
                    "manifest_id": manifest_id,
                    "compilation_id": row["compilation_id"],
                }
            ],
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

        async def check():
            async with app.state.sessions() as db:
                pin = await db.get(EvaluationProfile, uuid.UUID(profile_id))
                derived = await db.get(StandardInputCompilation, uuid.UUID(row["compilation_id"]))
                assert pin.compilation_id and pin.compilation_id != derived.id
                assert derived.payload["adaptor_revision"] == PIER_ADAPTOR
                assert not await allowed_manifest_ids(
                    db,
                    dataset_name="DeepSWE",
                    compilation_id=derived.id,
                    config=derived.payload["config"],
                    runtime_config=derived.payload["runtime_config"],
                )
                task = (await resolve_inputs(db, settings, plan))["tasks"][0]
                assert task["profile_sha256"] == pin.sha256
                assert task["tool"]["family"] == "pier"
                assert task["concurrency"] == 3
                params = task["compilation"]["config"]["params"]
                assert params["n_concurrent"] == 3
                assert (
                    not {
                        "batch_size",
                        "max_out_len",
                        "generation_kwargs",
                        "llm_kwargs",
                        "n_concurrent_trials",
                    }
                    & params.keys()
                )
                assert params["task_names"] == [f"id-{i}" for i in range(5)]
                pin.sha256 = digest("changed")
                with pytest.raises(HTTPException, match="执行规则"):
                    await resolve_inputs(db, settings, plan)

        client.portal.call(check)


def test_runtime_and_custom_migrations_have_one_shared_head():
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "migrations"))
    head = scripts.get_current_head()
    assert head
    revisions = {rev.revision for rev in scripts.iterate_revisions(head, "base")}
    assert {"0061_merge_runtime_custom", "0062_merge_asset_report_heads"} <= revisions
    assert {"0060_merge_runtime_dataset_heads", "0057_merge_repeats_custom"} <= revisions
