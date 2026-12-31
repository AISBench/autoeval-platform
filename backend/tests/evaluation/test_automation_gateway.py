"""Exercise both sides of the AutomationBench acceptance image without network I/O."""

import json
import runpy
from pathlib import Path

import httpx
import pytest

from autoeval_runtime.planning_runtime import (
    AutomationSamplingMismatch,
    approved_harbor_origin,
    prepare_automation_sampling,
)

GUARD = (
    Path(__file__).resolve().parents[3]
    / "deploy/langfuse/acceptance/automationbench_budget_guard.py"
)
BASE = "https://gateway.example.org/v1"
MODEL = "provider/flash"


def test_isolated_harbor_maps_only_frozen_and_phase_allowed_gateway(monkeypatch):
    import socket
    from types import SimpleNamespace

    helper = GUARD.parents[2] / "executors/harbor/harbor_model_network.py"
    mapping = runpy.run_path(str(helper))["model_host_mapping"]
    host = "gateway.example.org"
    params = {"api_base": BASE, "extra_allowed_hosts": [host]}
    origin = approved_harbor_origin(params)
    assert origin == "https://" + host
    monkeypatch.setenv("AE_DEEPSWE_MODEL_ORIGIN", origin)
    calls = []

    def resolve(*args):
        calls.append(args)
        return [(None, None, None, None, ("192.0.2.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert mapping([SimpleNamespace(allowed_hosts=["other.example.org"])]) == {}
    assert mapping([SimpleNamespace(allowed_hosts=[host])]) == {host: "192.0.2.1"}
    assert calls == [(host, 443, socket.AF_INET, socket.SOCK_STREAM)]
    for base in (
        BASE.replace("https:", "http:"),
        BASE.replace("//", "//user@"),
        BASE.replace("/v1", ":8443/v1"),
        BASE + "?query",
        BASE + "#fragment",
        "https://gateway.example.org.other",
    ):
        assert approved_harbor_origin({**params, "api_base": base}) is None
    for hosts in (None, [], ["*.example.org"], host):
        assert approved_harbor_origin({**params, "extra_allowed_hosts": hosts}) is None


def configured(monkeypatch, base=BASE, *, tokens=128, effort="max"):
    for name, value in {
        "API_BASE": base,
        "MAX_REQUESTS": "2",
        "MODEL": MODEL,
        "MAX_OUTPUT_TOKENS": str(tokens),
        "EFFORT": effort,
    }.items():
        monkeypatch.setenv("AE_ACCEPTANCE_" + name, value)
    return {
        "api_base": base,
        "agent_import_path": "automationbench_adapter.agent:AutomationBenchOfficialAgent",
        "model_names": [MODEL],
        "agent_kwargs": {
            "sampling_args": {
                "thinking": {"type": "enabled"},
                "reasoning_effort": effort,
                "max_tokens": tokens,
            }
        },
    }


@pytest.mark.parametrize(
    "base", ["http://example.org/v1", "https://user@example.org", BASE + "?query", BASE + "#anchor"]
)
def test_guarded_endpoint_rejects_invalid_pins(monkeypatch, base):
    with pytest.raises(AutomationSamplingMismatch):
        prepare_automation_sampling(configured(monkeypatch, base))


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens,effort", [(128, "max"), (65536, "high")])
async def test_gateway_rejects_misrouting_retries_and_budget_overrun(
    monkeypatch, tmp_path, tokens, effort
):
    monkeypatch.delenv("AE_ACCEPTANCE_MAX_REQUESTS", raising=False)
    guard = runpy.run_path(str(GUARD))["guarded_send"]
    params = configured(monkeypatch, tokens=tokens, effort=effort)
    prepare_automation_sampling(params)
    options = params["agent_kwargs"]
    assert options["base_url"] == BASE
    args = options["sampling_args"].copy()
    extra = args.pop("extra_body")
    body = {"model": MODEL, **args, **extra}
    calls = []

    async def original(client, request, **kwargs):
        assert kwargs["follow_redirects"] is False
        calls.append(request)
        return httpx.Response(200, request=request)

    log = tmp_path / "budget.jsonl"
    send = guard(
        original,
        limit=2,
        max_tokens=tokens,
        model=MODEL,
        effort=effort,
        audit_path=log,
        api_base=BASE,
    )

    async def post(base=BASE, n=1, **overrides):
        payload = {**body, "messages": [{"role": "user", "content": f"private-{n}"}], **overrides}
        request = httpx.Request("POST", base + "/chat/completions", json=payload)
        return (await send(None, request, follow_redirects=True)).status_code

    assert await post("https://api.deepseek.com/v1") == 400
    assert await post(BASE + "/other") == 400
    assert await post(model="flash") == 400
    assert await post(max_tokens=tokens + 1) == 400
    assert await post() == 200
    assert await post() == 400
    assert await post(n=2) == 200
    assert await post(n=3) == 400
    assert len(calls) == 2
    raw = log.read_text()
    assert "private-" not in raw and BASE not in raw
    assert [row["reason"] for row in map(json.loads, raw.splitlines()) if "reason" in row] == [
        "endpoint",
        "endpoint",
        "configuration",
        "configuration",
        "duplicate",
        "request_budget",
    ]
