"""Verify the first-admin path without external identity providers."""

import secrets
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from autoeval.entrypoints.api import create_app
from autoeval.identity import ensure_superadmin_bootstrap
from autoeval.identity.bootstrap import bootstrap
from autoeval.identity.providers import available_providers
from autoeval.identity.schemas import CreatePasswordUser
from autoeval.infrastructure.audit import AuditEvent
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database


def production(**values):
    return Settings(
        _env_file=None,
        environment="production",
        frontend_origin="https://internal.example",
        oauth_redirect_base="https://internal.example",
        **values,
    )


def test_production_modes_are_explicit():
    with pytest.raises(ValidationError):
        production(auth_mode="local")
    with pytest.raises(ValidationError):
        production(auth_mode="oauth", oauth_enabled_providers=[])
    with pytest.raises(ValidationError):
        production(auth_mode="aiclusterhub", aiclusterhub_token="")
    assert (
        production(auth_mode="aiclusterhub", aiclusterhub_token="test").auth_mode == "aiclusterhub"
    )
    assert not available_providers(
        production(auth_mode="password", github_client_id="unused", github_client_secret="unused")
    )


@pytest.mark.smoke("postgres")
async def test_first_admin_login_and_duplicate_refusal(core_postgres_url):
    settings = production(auth_mode="password", database_url=core_postgres_url)
    engine, _ = create_database(settings)
    app = create_app(settings)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            sessions = async_sessionmaker(
                connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            app.state.settings = settings
            app.state.sessions = sessions
            with pytest.raises(RuntimeError, match="password superadmin"):
                await ensure_superadmin_bootstrap(sessions, settings)
            password = secrets.token_urlsafe(20)
            user = CreatePasswordUser(username="Offline" + uuid.uuid4().hex, password=password)
            await bootstrap(sessions, user)
            await ensure_superadmin_bootstrap(sessions, settings)
            with pytest.raises(ValueError, match="已有超级管理员"):
                await bootstrap(sessions, user.model_copy(update={"username": "another"}))
            async with sessions() as session:
                event = (
                    await session.scalars(
                        select(AuditEvent).where(AuditEvent.action == "user.bootstrap")
                    )
                ).one()
                assert event.details == {"provider": "password"}
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://internal.example/api/autoeval/v1/",
            ) as client:
                assert (await client.get("admin/config")).status_code == 401
                assert (await client.get("auth/login/github")).status_code == 404
                login = await client.post(
                    "auth/password", json={"username": user.username.lower(), "password": password}
                )
                assert login.status_code == 200
                assert "secure" in login.headers["set-cookie"].lower()
                assert (await client.get("auth/me")).json()["data"]["role"] == "superadmin"
                assert (await client.get("admin/config")).status_code == 200
            await transaction.rollback()
    finally:
        await engine.dispose()
