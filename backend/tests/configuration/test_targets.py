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


@pytest.mark.smoke("offline")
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

        session.get = AsyncMock()
        session.flush = AsyncMock()
        await create_target(body, request)
        assert session.add.call_args.args[0].credential_ref == ""
        assert list(tmp_path.iterdir()) == []
    else:
        with pytest.raises(HTTPException) as raised:
            await create_target(body, request)
        assert raised.value.status_code == 422
        sessions.assert_not_called()
