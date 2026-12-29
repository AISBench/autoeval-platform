"""Exercise the assembled HTTP routes in-process, without starting external services."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from autoeval.entrypoints import api
from autoeval.evaluation import evaluation_tasks
from autoeval.infrastructure.config import Settings
from autoeval.planning.schemas import PerformanceTask

pytestmark = pytest.mark.smoke("offline")
API = "/api/autoeval/v1"


@pytest.fixture
async def platform():
    settings = Settings(_env_file=None, environment="test", auth_mode="local")
    app = api.create_app(settings)
    # ASGITransport intentionally skips lifespan (database cleanup and reconciliation).
    app.state.settings = settings
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        yield app, client


async def test_console_bootstrap_and_session_guard(platform):
    app, client = platform
    live = await client.get("/health/live")
    assert live.status_code == 200 and live.json() == {"status": "alive"}
    capabilities = await client.get(f"{API}/system/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["data"]["workspace_mode"] == "single"
    assert capabilities.json()["request_id"] == capabilities.headers["X-Request-ID"]
    me = await client.get(f"{API}/auth/me")
    assert me.status_code == 200 and me.json()["data"]["login"] == "local-operator"

    app.state.settings.auth_mode = "password"
    for path in ("auth/me", "evaluation-tasks", "reports"):
        response = await client.get(f"{API}/{path}")
        assert response.status_code == 401, path
        assert response.json()["request_id"] == response.headers["X-Request-ID"]


@pytest.mark.parametrize("unavailable", ["database", "temporal", "storage"])
async def test_readiness_requires_all_dependencies(platform, monkeypatch, unavailable):
    app, client = platform
    app.state.engine = MagicMock()
    connection = app.state.engine.connect.return_value.__aenter__.return_value
    temporal = AsyncMock()
    storage = MagicMock()
    monkeypatch.setattr(api.Client, "connect", temporal)
    monkeypatch.setattr(api.boto3, "client", lambda *args, **kwargs: storage)

    checks = {"database": "ready", "temporal": "ready", "storage": "ready"}
    ready = await client.get("/health/ready")
    assert ready.status_code == 200 and ready.json()["checks"] == checks
    connection.execute.assert_awaited_once()
    temporal.return_value.service_client.check_health.assert_awaited_once()
    storage.head_bucket.assert_called_once_with(Bucket=app.state.settings.s3_bucket)

    probes = {
        "database": connection.execute,
        "temporal": temporal.return_value.service_client.check_health,
        "storage": storage.head_bucket,
    }
    probes[unavailable].side_effect = OSError("fixture dependency unavailable")
    degraded = await client.get("/health/ready")
    assert degraded.status_code == 503
    assert degraded.json()["checks"] == {**checks, unavailable: "unavailable"}
    assert storage.close.call_count == 2


async def test_submission_gates_before_dispatch(platform, monkeypatch):
    app, client = platform
    app.state.sessions = MagicMock()
    accepted = {"run_id": "fixture-run", "state": "accepted"}
    dispatch = AsyncMock(return_value=accepted)
    monkeypatch.setattr(evaluation_tasks, "submit_planned_run", dispatch)
    url = f"{API}/evaluation-tasks"
    body = {
        "target_id": "11111111-1111-1111-1111-111111111111",
        "resource_id": "22222222-2222-2222-2222-222222222222",
        "resource_kind": "customer_ssh",
        "performance": {
            "kind": "inference",
            "input_tokens": 32,
            "max_output_tokens": 16,
            "requests": 3,
            "concurrency": 2,
        },
    }
    headers = {"Idempotency-Key": "smoke-intent"}
    app.state.platform_config_ready = False
    assert (await client.post(url, json=body, headers=headers)).status_code == 503
    app.state.platform_config_ready = True
    invalid = await client.post(url, json=body)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"
    assert invalid.json()["request_id"] == invalid.headers["X-Request-ID"]
    dispatch.assert_not_awaited()

    response = await client.post(url, json=body, headers=headers)
    assert response.status_code == 202 and response.json()["data"] == accepted
    dispatch.assert_awaited_once()
    task, plan, key = dispatch.await_args.args[2:]
    assert isinstance(task, PerformanceTask) and task.performance.requests == 3
    assert plan is None and key == "smoke-intent"
