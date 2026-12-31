from types import SimpleNamespace

import httpx
import pytest

from autoeval.resources.targets import (
    execution_url,
    probe_model_list,
    validate_target_url,
    validate_url,
)


def test_registered_target_uses_its_own_host_as_effective_allowlist():
    settings = SimpleNamespace(allowed_model_hosts=["api.deepseek.com"])
    official = SimpleNamespace(base_url="https://model.internal", service_kind="official")
    local = SimpleNamespace(base_url="http://10.0.0.8:8000/v1", service_kind="local")
    with pytest.raises(ValueError):
        validate_url(official.base_url, settings.allowed_model_hosts)
    assert validate_target_url(official, settings) == official.base_url
    assert validate_target_url(local, settings) == local.base_url


def test_http_execution_requires_local_binding():
    target = SimpleNamespace(service_kind="local", base_url="http://model.internal:8123/v1")
    assert execution_url(target, []) == target.base_url
    target.service_kind = "official"
    with pytest.raises(ValueError):
        execution_url(target, ["model.internal"])


async def test_failed_auth_does_not_expose_upstream_body():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, text="sensitive-placeholder")
        )
    ) as client:
        outcome, details = await probe_model_list(
            "https://api.deepseek.com", "test-model", "placeholder", client
        )
    assert outcome == "upstream_error"
    assert details == {"http_status": 401}


@pytest.mark.parametrize("ssh_fails", [False, True])
async def test_explicit_probe_uses_only_selected_ssh_resource(monkeypatch, ssh_fails, tmp_path):
    from unittest.mock import AsyncMock, MagicMock, Mock
    from uuid import uuid4

    from autoeval.resources import targets

    target_id, resource_id = uuid4(), uuid4()
    target = SimpleNamespace(
        service_kind="local",
        base_url="https://model.example/v1",
        credential_ref="ref",
        remote_model="test-model",
        id=target_id,
    )
    resource = SimpleNamespace(id=resource_id)
    session = MagicMock()
    session.get = AsyncMock(side_effect=[target, resource])
    session.commit = AsyncMock()
    manager = AsyncMock()
    manager.__aenter__.return_value = session
    settings = SimpleNamespace(allowed_model_hosts=["model.example"], secret_store_path=tmp_path)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=settings, sessions=lambda: manager)),
        state=SimpleNamespace(request_id="test"),
    )
    monkeypatch.setattr(targets.FileSecretStore, "get", lambda self, ref: "placeholder")
    connect = Mock(return_value=object())
    monkeypatch.setattr(targets, "connection_for", connect)
    remote = Mock(return_value=("matched", {}), side_effect=OSError() if ssh_fails else None)
    monkeypatch.setattr(targets, "probe_from_ssh", remote)
    monkeypatch.setattr(httpx, "AsyncClient", Mock(side_effect=AssertionError("local probe")))
    data = (
        await targets.check_connection(
            target_id, request, targets.ModelConnectionTestInput(ssh_resource_id=resource_id)
        )
    )["data"]
    connect.assert_called_once_with(resource, settings)
    remote.assert_called_once_with(
        connect.return_value, target.base_url, "test-model", "placeholder"
    )
    assert data["outcome"] == ("ssh_error" if ssh_fails else "matched")
    assert data["details"]["ssh_resource_id"] == str(resource_id)
    assert not data["generation_tested"]


@pytest.mark.parametrize("kind", ["local", "official", None])
async def test_register_without_credential(kind, tmp_path):
    from unittest.mock import MagicMock
    from uuid import uuid4

    from fastapi import HTTPException

    from autoeval.resources.targets import TargetInput, create_target

    session = MagicMock()
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    settings = SimpleNamespace(allowed_model_hosts=["model.example"], secret_store_path=tmp_path)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=settings, sessions=sessions)),
        state=SimpleNamespace(request_id="test"),
    )
    body = TargetInput(
        model_version_id=uuid4(),
        service_kind=kind,
        base_url="https://model.example",
        remote_model="served",
    )
    if kind == "local":
        from unittest.mock import AsyncMock

        session.scalar = AsyncMock()
        session.flush = AsyncMock()
        await create_target(body, request)
        assert session.add.call_args.args[0].credential_ref == ""
        assert list(tmp_path.iterdir()) == []
    else:
        with pytest.raises(HTTPException) as raised:
            await create_target(body, request)
        assert raised.value.status_code == 422
        sessions.assert_not_called()


async def test_edit_service_keeps_historical_binding_and_probes(core_postgres_url, tmp_path):
    from datetime import UTC, datetime
    from uuid import UUID, uuid4

    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from autoeval.catalog.models import Asset, AssetVersion
    from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion
    from autoeval.entrypoints.api import create_app
    from autoeval.infrastructure.config import Settings
    from autoeval.infrastructure.db import create_database
    from autoeval.planning.models import PlanningArtifact
    from autoeval.resources.models import ConnectionProbe, TargetBinding

    settings = Settings(_env_file=None, database_url=core_postgres_url, secret_store_path=tmp_path)
    app = create_app(settings)
    engine, app.state.sessions = create_database(settings)
    app.state.settings = settings
    asset = Asset(id=uuid4(), asset_key=f"service-edit-{uuid4().hex}", kind="model", name="test")
    version = AssetVersion(id=uuid4(), asset_id=asset.id, version="1", metadata_json={})
    async with app.state.sessions() as session, session.begin():
        session.add(asset)
        await session.flush()
        session.add(version)
    path = "/api/autoeval/v1/target-bindings"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            row = await c.post(path, json={"model_version_id": str(version.id), "service_kind": "local",
                                          "base_url": "http://model.invalid/v1", "remote_model": "old"})
            assert row.status_code == 201
            original = row.json()["data"]["id"]
            async with app.state.sessions() as session, session.begin():
                session.add(ConnectionProbe(target_id=UUID(original), checked_at=datetime.now(UTC),
                                            outcome="matched", details={}))

            async def options():
                # Seed the same legacy binding in a rollback-only transaction. The
                # immutable compilation history disallows deleting even test rows.
                from unittest.mock import patch

                source = StandardInputVersion(
                    id=uuid4(), repository="fixture", revision=uuid4().hex + "0" * 8,
                    source_model="model", benchmark="GPQA_Diamond", content_sha256="a" * 64, payload={}
                )
                compilation_id, curve_id = uuid4(), uuid4()
                async with engine.connect() as conn:
                    await conn.begin()
                    sessions = async_sessionmaker(conn, join_transaction_mode="create_savepoint")
                    async with sessions.begin() as session:
                        session.add(source)
                        await session.flush()
                        session.add(StandardInputCompilation(
                            id=compilation_id, input_id=source.id, model_id=asset.id,
                            sha256=uuid4().hex * 2, payload={"config": {}, "input_ready": True,
                                "credential_binding": {"target_id": original}},
                        ))
                        session.add(PlanningArtifact(
                            id=curve_id, kind="throughput", object_key="fixture", sha256="b" * 64,
                            payload={"target_id": original},
                        ))
                    with patch.object(app.state, "sessions", sessions):
                        data = (await c.get("/api/autoeval/v1/planning/options")).json()["data"]
                compiled = next(x for x in data["compilations"] if x["id"] == str(compilation_id))
                return compiled["input_ready"], any(x["id"] == str(curve_id) for x in data["curves"])

            assert await options() == (True, True)
            await c.patch(f"{path}/{original}", json={"service_name": "rename only"})
            assert await options() == (True, True)
            key = await c.post("/api/autoeval/v1/credentials", json={"value": "fixture-only"})
            ref = key.json()["data"]["credential_ref"]
            change = {"base_url": "http://model.invalid:8123/v2", "remote_model": "new",
                      "credential_ref": ref, "service_name": "edited"}
            saved = await c.patch(f"{path}/{original}", json=change)
            assert saved.status_code == 200
            current = saved.json()["data"]["id"]
            assert current == original
            assert await options() == (False, False)
            assert (await c.patch(f"{path}/{original}", json=change)).json()["data"]["id"] == original
            page = await c.get(path, params={"target_id": original, "include_archived": True})
            service, = page.json()["data"]
            assert (service["id"], service["remote_model"], service["base_url"]) == (
                original, "new", change["base_url"]
            )
            assert service["credential_configured"] and not service["archived"]
            assert "credential_ref" not in page.text and "fixture-only" not in page.text
            async with app.state.sessions() as session:
                from sqlalchemy import select

                from autoeval.resources.target_versions import current_target

                old = await session.get(TargetBinding, UUID(original))
                latest = await current_target(session, UUID(original))
                assert old.superseded and old.remote_model == "old" and not old.credential_ref
                assert latest.id != old.id and latest.credential_ref == ref
                assert latest.service_id == old.id
                assert await current_target(session, latest.id) is None
                probe, = (await session.scalars(select(ConnectionProbe).where(
                    ConnectionProbe.target_id.in_([old.id, latest.id])
                ))).all()
                assert probe.target_id == old.id
            rename = await c.patch(f"{path}/{current}", json={"service_name": "renamed"})
            assert rename.json()["data"]["id"] == current
            async with app.state.sessions() as session:
                assert (await current_target(session, UUID(current))).id == latest.id
            rejected = await c.patch(f"{path}/{current}", json={
                "service_name": "renamed", "base_url": "http://different.invalid/v1"
            })
            assert rejected.status_code == 422

            # Both partial edits address the same public ID. Each sees the last committed version.
            import asyncio
            other_ref = (await c.post("/api/autoeval/v1/credentials", json={
                "value": "other-fixture"
            })).json()["data"]["credential_ref"]
            edits = await asyncio.gather(*(
                c.patch(f"{path}/{original}", json={"service_name": "renamed", **fields})
                for fields in ({"remote_model": "third"}, {"credential_ref": other_ref})
            ))
            assert all(edit.json()["data"]["id"] == original for edit in edits)
            async with app.state.sessions() as session:
                latest = await current_target(session, UUID(original))
                assert (latest.remote_model, latest.credential_ref) == ("third", other_ref)
    finally:
        async with app.state.sessions() as session, session.begin():
            from sqlalchemy import select
            targets = select(TargetBinding.id).where(TargetBinding.model_version_id == version.id)
            await session.execute(delete(ConnectionProbe).where(ConnectionProbe.target_id.in_(targets)))
            await session.execute(delete(TargetBinding).where(TargetBinding.model_version_id == version.id))
            await session.execute(delete(AssetVersion).where(AssetVersion.id == version.id))
            await session.execute(delete(Asset).where(Asset.id == asset.id))
        await engine.dispose()
