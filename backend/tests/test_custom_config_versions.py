"""Version selection and executable inputs, with real catalog rows and fixed samples."""

import json
import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from autoeval.catalog.custom_parameters import custom_conditions, parameter_overlay
from autoeval.catalog.models import Asset, AssetVersion, DatasetManifest, EvaluationProfile
from autoeval.catalog.standard_compilation import digest
from autoeval.catalog.standard_inputs import STANDARD_REPO, StandardInputVersion
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.configuration_review import configuration_review
from autoeval.evaluation.inputs import resolve_inputs
from autoeval.evaluation.submission import create_run
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.models import RunSnapshot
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


async def seed(sessions):
    name = "custom-model-" + uuid.uuid4().hex
    async with sessions.begin() as db:
        model = Asset(kind="model", asset_key=name, name=name)
        dataset = await db.scalar(select(Asset).where(Asset.asset_key == "GPQA"))
        if dataset is None:
            dataset = Asset(kind="dataset", asset_key="GPQA", name="GPQA")
            db.add(dataset)
        db.add(model)
        await db.flush()
        model_version = AssetVersion(asset_id=model.id, version="1", metadata_json={})
        edition = AssetVersion(asset_id=dataset.id, version=name, metadata_json={})
        db.add_all([model_version, edition])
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
                "datasets": ["gpqa"],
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
            k: {"path": f"{name}/GPQA_Diamond/{k}", "raw": json.dumps(doc), "sha256": digest(doc)}
            for k, doc in [("standard_config.json", standard), ("benchmark_config.json", startup)]
        }
        source = StandardInputVersion(
            repository=STANDARD_REPO,
            revision=uuid.uuid4().hex + "a" * 8,
            source_model=name,
            benchmark="GPQA_Diamond",
            content_sha256=digest(files),
            payload={"benchmark": "GPQA_Diamond", "files": files},
        )
        db.add_all([*services, full, source])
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
                profile_key=name,
                version=str(size),
                dataset_name="GPQA",
                full_manifest_id=full.id,
                lite_manifest_id=lite.id,
                contract={"family": "aisbench", "revision": "a" * 40},
                sha256=digest([name, "profile", size]),
            )
            db.add(profile)
            await db.flush()
            rules.append((str(profile.id), str(lite.id)))
        return str(model.id), str(source.id), [str(s.id) for s in services], rules


@pytest.mark.skipif(
    not os.getenv("AE_TEST_DATABASE_URL"), reason="isolated migrated PostgreSQL required"
)
def test_selected_version_freezes_manifest_parameters_service_and_rule(monkeypatch):
    settings = Settings(
        environment="test",
        auth_mode="local",
        allowed_model_hosts=["fixture.invalid"],
        database_url=os.environ["AE_TEST_DATABASE_URL"],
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

        async def frozen(service, manifest):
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
                                "compilation_id": old["compilation_id"],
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
                    }
                ],
            )
            async with app.state.sessions() as db:
                request_key = str(uuid.uuid4())
                accepted = await create_run(db, settings, body, None, request_key)
                assert accepted["state"] == "accepted"
                assert (await create_run(db, settings, body, None, request_key))["run_id"] == accepted[
                    "run_id"
                ]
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
                selection, = review.datasets
                assert selection.config_name == key and selection.version_label == "v1"
                assert selection.version_id == ids[0] and selection.dataset == "GPQA"
                assert selection.scope == "lite" and selection.sample_count == 5
                assert selection.manifest_id == rules[0][1] and selection.manifest_name == "lite-5"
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

        async def update_service():
            async with app.state.sessions.begin() as db:
                root = await db.get(TargetBinding, uuid.UUID(services[0]))
                root.superseded = True
                db.add(
                    TargetBinding(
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
        refreshed = resolve(ids[0], services[0])
        assert refreshed["compilation_id"] != old["compilation_id"]
        assert refreshed["manifest_id"] == old["manifest_id"]
