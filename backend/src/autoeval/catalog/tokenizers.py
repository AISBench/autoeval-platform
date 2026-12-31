"""Versioned local tokenizer assets. Only content digests, never paths, enter a run."""

import asyncio
import base64
import hashlib
import logging
import uuid
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from threading import Lock

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from autoeval.catalog.datasets import storage
from autoeval.catalog.models import Asset, AssetVersion
from autoeval_runtime.automation_events import SHA, tokenizer_from_bytes

LIMIT = 20 * 1024 * 1024
POINTER = "process_tokenizer"
router = APIRouter(prefix="/api/autoeval/v1/models/{model_id}", tags=["models"])
log = logging.getLogger(__name__)


class TokenizerVersion(BaseModel):
    id: uuid.UUID
    version: str
    sha256: str
    size: int
    created_at: datetime


class TokenizerBinding(BaseModel):
    model_version_id: uuid.UUID
    model_version: str
    revision: int
    tokenizer_id: uuid.UUID | None


class TokenizerCatalog(BaseModel):
    versions: list[TokenizerVersion]
    bindings: list[TokenizerBinding]


class TokenizerResult(BaseModel):
    data: TokenizerCatalog
    request_id: str


class BindTokenizer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tokenizer_id: uuid.UUID | None
    expected_revision: int = Field(ge=0)


class FrozenTokenizer(BaseModel):
    model_version_id: uuid.UUID
    id: uuid.UUID
    version: str
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    size: int = Field(gt=0, le=LIMIT)
    revision: int


def _object_key(sha):
    if not SHA.fullmatch(sha):
        raise ValueError("Invalid tokenizer digest")
    return f"tokenizers/v1/{sha}/tokenizer.json"


def _read(client, bucket, sha, size):
    response = client.get_object(Bucket=bucket, Key=_object_key(sha))
    with closing(response["Body"]) as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Tokenizer object verification failed")
    return raw


def _store(settings, sha, raw):
    with closing(storage(settings)) as client:
        try:
            client.put_object(
                Bucket=settings.s3_bucket,
                Key=_object_key(sha),
                Body=raw,
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        _read(client, settings.s3_bucket, sha, len(raw))


_cache = OrderedDict()
_cache_lock = Lock()


def _cached(settings, sha, size):
    key = (settings.s3_endpoint, settings.s3_bucket, sha, size)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    with closing(storage(settings)) as client:
        raw = _read(client, settings.s3_bucket, sha, size)
    tokenizer = tokenizer_from_bytes(sha, raw)
    with _cache_lock:
        # A concurrent reader may have installed the same immutable version.
        tokenizer = _cache.setdefault(key, tokenizer)
        _cache.move_to_end(key)
        if len(_cache) > 4:
            _cache.popitem(last=False)
        return tokenizer


def _reference(snapshot):
    ref = FrozenTokenizer.model_validate(snapshot[POINTER])
    if str(ref.model_version_id) != snapshot["model_version_id"] or not snapshot["remote_model"]:
        raise ValueError("Model version mismatch")
    return ref


def execution_tokenizer(settings, snapshot, command):
    """Build a transient stdin payload, never part of a snapshot or a compilation."""
    if command not in {"llm_accuracy", "harbor_agent", "pier_agent"} or POINTER not in snapshot:
        return {}
    if snapshot[POINTER] is not None:
        try:
            ref = _reference(snapshot)
            with closing(storage(settings)) as client:
                raw = _read(client, settings.s3_bucket, ref.sha256, ref.size)
            return {
                POINTER: {
                    "model": snapshot["remote_model"],
                    "sha256": ref.sha256,
                    "size": ref.size,
                    "data": base64.b64encode(raw).decode("ascii"),
                }
            }
        except (BotoCoreError, ClientError, KeyError, TypeError, ValueError, OSError):
            log.warning("Frozen tokenizer unavailable at dispatch, retaining native observations")
    return {POINTER: None}


def load_frozen(settings, snapshot):
    """A failed frozen binding may never fall back to a different global tokenizer."""
    try:
        ref = _reference(snapshot)
        tokenizer = _cached(settings, ref.sha256, ref.size)
        return snapshot["remote_model"], "sha256-" + ref.sha256, tokenizer
    except (BotoCoreError, ClientError, KeyError, TypeError, ValueError, OSError):
        log.warning("Frozen tokenizer unavailable, retaining native observations")
        return None


def _key(model_id):
    return f"tokenizer:{model_id}"


async def _model(session, model_id, *, lock=False):
    query = select(Asset).where(Asset.id == model_id, Asset.kind == "model")
    model = await session.scalar(query.with_for_update() if lock else query)
    if not model:
        raise HTTPException(404, "未找到登记模型")
    return model


async def _catalog(session, model_id):
    versions = await session.scalars(
        select(AssetVersion)
        .join(Asset)
        .where(Asset.kind == "tokenizer", Asset.asset_key == _key(model_id))
        .order_by(AssetVersion.created_at.desc(), AssetVersion.id.desc())
    )
    models = await session.scalars(
        select(AssetVersion)
        .where(AssetVersion.asset_id == model_id)
        .order_by(AssetVersion.created_at.desc(), AssetVersion.id.desc())
    )
    bindings = []
    for row in models:
        ref = row.metadata_json.get(POINTER, {})
        bindings.append(
            TokenizerBinding(
                model_version_id=row.id,
                model_version=row.version,
                revision=ref.get("revision", 0),
                tokenizer_id=ref.get("id"),
            )
        )
    return TokenizerCatalog(
        versions=[
            TokenizerVersion(id=v.id, version=v.version, created_at=v.created_at, **v.metadata_json)
            for v in versions
        ],
        bindings=bindings,
    )


@router.get("/tokenizers")
async def list_tokenizers(model_id: uuid.UUID, request: Request) -> TokenizerResult:
    async with request.app.state.sessions() as session:
        await _model(session, model_id)
        return TokenizerResult(
            data=await _catalog(session, model_id), request_id=request.state.request_id
        )


@router.post(
    "/tokenizers",
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            },
        }
    },
)
async def upload_tokenizer(
    model_id: uuid.UUID,
    request: Request,
    version: str = Query(min_length=1, max_length=80, pattern=r"^[\p{L}\p{N}][\p{L}\p{N}._+-]*$"),
) -> TokenizerResult:
    """Upload the raw UTF-8 tokenizer.json as a new immutable version."""
    if request.headers.get("content-type", "").split(";")[0] != "application/octet-stream":
        raise HTTPException(415, "请上传 tokenizer.json 原文件")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > LIMIT:
            raise HTTPException(413, "分词器不能超过 20 MiB")
        payload.extend(chunk)
    raw = bytes(payload)
    sha = hashlib.sha256(raw).hexdigest()
    try:
        await asyncio.to_thread(tokenizer_from_bytes, sha, raw)
    except ValueError as exc:
        raise HTTPException(422, "无法加载分词器，请检查词表、JSON 格式及截断和填充设置") from exc
    try:
        async with request.app.state.sessions() as session, session.begin():
            model = await _model(session, model_id, lock=True)
            asset = await session.scalar(select(Asset).where(Asset.asset_key == _key(model_id)))
            if not asset:
                asset = Asset(asset_key=_key(model_id), name=model.name, kind="tokenizer")
                session.add(asset)
                await session.flush()
            if asset.kind != "tokenizer":
                raise HTTPException(409, "分词器资产标识冲突")
            session.add(
                AssetVersion(
                    asset_id=asset.id,
                    version=version,
                    metadata_json={"sha256": sha, "size": len(raw)},
                )
            )
            await session.flush()
            await asyncio.to_thread(_store, request.app.state.settings, sha, raw)
            data = await _catalog(session, model_id)
    except IntegrityError as exc:
        raise HTTPException(409, "该分词器版本已存在，请使用新版本号") from exc
    except (BotoCoreError, ClientError, ValueError, OSError) as exc:
        raise HTTPException(503, "分词器归档或校验失败，未登记新版本") from exc
    return TokenizerResult(data=data, request_id=request.state.request_id)


@router.put("/versions/{model_version_id}/tokenizer")
async def bind_tokenizer(
    model_id: uuid.UUID, model_version_id: uuid.UUID, body: BindTokenizer, request: Request
) -> TokenizerResult:
    async with request.app.state.sessions() as session, session.begin():
        await _model(session, model_id, lock=True)
        row = await session.scalar(
            select(AssetVersion)
            .where(AssetVersion.id == model_version_id, AssetVersion.asset_id == model_id)
            .with_for_update()
        )
        if not row:
            raise HTTPException(404, "未找到对应的模型版本")
        current = row.metadata_json.get(POINTER, {})
        if current.get("revision", 0) != body.expected_revision:
            raise HTTPException(409, "绑定已更新，请刷新后重试")
        ref = {"revision": body.expected_revision + 1}
        if body.tokenizer_id:
            version = await session.scalar(
                select(AssetVersion)
                .join(Asset)
                .where(
                    AssetVersion.id == body.tokenizer_id,
                    Asset.kind == "tokenizer",
                    Asset.asset_key == _key(model_id),
                )
            )
            if not version:
                raise HTTPException(404, "该模型下没有此分词器版本")
            ref.update(id=str(version.id), version=version.version, **version.metadata_json)
        row.metadata_json = {**row.metadata_json, POINTER: ref}
        await session.flush()
        data = await _catalog(session, model_id)
    return TokenizerResult(data=data, request_id=request.state.request_id)


async def freeze_tokenizer(session, target, snapshot):
    """Only submission resolves a mutable model binding. Retries use the same snapshot."""
    row = await session.get(AssetVersion, target.model_version_id)
    pointer = row.metadata_json.get(POINTER) if row else None
    if pointer is None:
        return
    snapshot["model_version_id"] = str(row.id)
    snapshot[POINTER] = (
        FrozenTokenizer(model_version_id=row.id, **pointer).model_dump(mode="json")
        if pointer.get("id")
        else None
    )
