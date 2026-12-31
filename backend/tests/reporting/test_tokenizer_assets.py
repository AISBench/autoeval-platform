"""Local tokenizer validation, immutable storage and model-version isolation."""

import hashlib
import io
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from tokenizers import Tokenizer, models

from autoeval.catalog import tokenizers as catalog
from autoeval_runtime.automation_events import tokenizer_from_bytes


def raw_tokenizer():
    return Tokenizer(models.WordLevel({"hello": 0}, unk_token="hello"))


@pytest.mark.parametrize("fault", ["json", "truncation", "padding", "empty"])
def test_reject_unusable_tokenizers(fault):
    tokenizer = raw_tokenizer()
    if fault == "truncation":
        tokenizer.enable_truncation(2)
    if fault == "padding":
        tokenizer.enable_padding()
    if fault == "empty":
        tokenizer = Tokenizer(models.WordLevel())
    raw = b"bad" if fault == "json" else tokenizer.to_str().encode()
    with pytest.raises(ValueError):
        tokenizer_from_bytes(hashlib.sha256(raw).hexdigest(), raw)


async def test_validate_upload_before_storage(monkeypatch):
    app = FastAPI()
    app.include_router(catalog.router)
    monkeypatch.setattr(catalog, "LIMIT", 10)
    path = f"/api/autoeval/v1/models/{uuid4()}/tokenizers?version="
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
        assert (await c.post(path + "x", json={})).status_code == 415
        c.headers["Content-Type"] = "application/octet-stream"
        assert (await c.post(path + "../bad", content=b"x")).status_code == 422
        assert (await c.post(path + "v1", content=b"x" * 11)).status_code == 413
        assert (await c.post(path + "v1", content=b"secret")).status_code == 422


def test_cache_after_verification_only(monkeypatch):
    store = Mock()
    raw = raw_tokenizer().to_str().encode()
    sha = hashlib.sha256(raw).hexdigest()
    settings = NS(s3_endpoint="local", s3_bucket=str(uuid4()))
    model_id = str(uuid4())
    ref = {
        "model_version_id": model_id,
        "id": str(uuid4()),
        "version": "v1",
        "sha256": sha,
        "size": len(raw),
        "revision": 1,
    }
    snapshot = {"model_version_id": model_id, "remote_model": "served", "process_tokenizer": ref}
    monkeypatch.setattr(catalog, "storage", lambda _: store)
    store.put_object.side_effect = ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "put")
    store.get_object.side_effect = [
        {"Body": io.BytesIO(value)} for value in (raw, b"x" * len(raw), raw)
    ]
    catalog._store(settings, sha, raw)
    assert store.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    assert catalog.load_frozen(settings, dict(snapshot, model_version_id=str(uuid4()))) is None
    assert catalog.load_frozen(settings, snapshot) is None
    binding = catalog.load_frozen(settings, snapshot)
    assert binding[:2] == ("served", "sha256-" + sha)
    assert catalog.load_frozen(settings, snapshot)[2] is binding[2]
    assert store.get_object.call_count == 3


async def test_explicit_unbind_distinct_from_legacy_model():
    target = NS(model_version_id=uuid4())
    version = NS(id=target.model_version_id, metadata_json={})
    session = NS(get=AsyncMock(return_value=version))
    snapshot = {}
    await catalog.freeze_tokenizer(session, target, snapshot)
    assert snapshot == {}
    version.metadata_json[catalog.POINTER] = {"revision": 3}
    await catalog.freeze_tokenizer(session, target, snapshot)
    assert snapshot[catalog.POINTER] is None
