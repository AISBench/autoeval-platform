"""Acceptance-only HTTP budget guard; leaves official agent/scorer source unchanged."""

import functools
import hashlib
import json
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit


def guarded_send(original, *, limit, max_tokens, model, effort, audit_path, api_base=None):
    counter = 0
    lock = threading.Lock()
    base = ("https://api.deepseek.com/v1" if api_base is None else api_base).rstrip("/")
    target = urlsplit(base)
    valid_base = (
        target.scheme == "https"
        and target.hostname
        and target.username is None
        and not target.query
        and not target.fragment
    )
    seen = set()

    def audit(record):
        path = Path(audit_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")

    @functools.wraps(original)
    async def send(client, request, *args, **kwargs):
        nonlocal counter
        if not request.url.path.rstrip("/").endswith("/chat/completions") and (
            "authorization" not in request.headers
        ):
            return await original(client, request, *args, **kwargs)
        import httpx

        if (
            not valid_base
            or str(request.url) != base + "/chat/completions"
            or request.method != "POST"
        ):
            audit({"event": "blocked", "reason": "endpoint"})
            return httpx.Response(
                400, request=request, json={"error": {"message": "Wrong endpoint"}}
            )
        kwargs["follow_redirects"] = False
        body = json.loads(request.content)
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).digest()
        with lock:
            valid = (
                body.get("model") == model
                and body.get("max_tokens") == max_tokens
                and body.get("reasoning_effort") == effort
                and (body.get("thinking") or {}).get("type") == "enabled"
            )
            if not valid or counter >= limit or fingerprint in seen:
                audit(
                    {
                        "event": "blocked",
                        "reason": "configuration"
                        if not valid
                        else ("duplicate" if fingerprint in seen else "request_budget"),
                    }
                )
                return httpx.Response(
                    400,
                    request=request,
                    json={
                        "error": {
                            "message": "Acceptance request budget or configuration rejected",
                            "type": "invalid_request_error",
                        }
                    },
                )
            counter += 1
            seen.add(fingerprint)
            number = counter
            audit(
                {
                    "event": "request",
                    "number": number,
                    "model": model,
                    "max_tokens": max_tokens,
                    "reasoning_effort": effort,
                }
            )
        try:
            response = await original(client, request, *args, **kwargs)
            audit({"event": "response", "number": number, "status": response.status_code})
            return response
        except Exception:
            audit({"event": "transport_failure", "number": number})
            raise

    return send


if os.getenv("AE_ACCEPTANCE_MAX_REQUESTS"):
    import httpx

    httpx.AsyncClient.send = guarded_send(
        httpx.AsyncClient.send,
        limit=int(os.environ["AE_ACCEPTANCE_MAX_REQUESTS"]),
        max_tokens=int(os.environ["AE_ACCEPTANCE_MAX_OUTPUT_TOKENS"]),
        model=os.environ["AE_ACCEPTANCE_MODEL"],
        effort=os.environ["AE_ACCEPTANCE_EFFORT"],
        audit_path="/logs/agent/budget-audit.jsonl",
        api_base=os.getenv("AE_ACCEPTANCE_API_BASE"),
    )
