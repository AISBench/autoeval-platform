"""Versioned evaluation profiles. Registration does not approve or verify a tool."""

import hashlib
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from autoeval.catalog.datasets import canonical_manifest
from autoeval.catalog.models import DatasetManifest, EvaluationProfile
from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion


class ToolContract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: Literal["aisbench", "harbor"]
    source_url: str = Field(pattern=r"^https://[^\s]+$", max_length=1024)
    revision: str = Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")
    scorer_reference: str = Field(min_length=1, max_length=1024)
    scorer_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parallelism_owner: Literal["tool", "platform"]


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_key: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")
    version: str = Field(min_length=1, max_length=128)
    dataset_name: Literal["GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"]
    full_manifest_id: uuid.UUID
    lite_manifest_id: uuid.UUID | None = None
    tool: ToolContract
    compilation_id: uuid.UUID | None = None


def applicable_profile(dataset, compilation_id):
    scoped = aliased(EvaluationProfile)
    has_scoped_profile = (
        select(scoped.id)
        .where(scoped.compilation_id == compilation_id)
        .correlate_except(scoped)
        .exists()
    )
    return (EvaluationProfile.dataset_name == dataset) & (
        (EvaluationProfile.compilation_id == compilation_id)
        | (EvaluationProfile.compilation_id.is_(None) & ~has_scoped_profile)
    )


async def resolve_profile(session, dataset, manifest_id, compilation_id):
    return await session.scalar(
        select(EvaluationProfile)
        .where(
            applicable_profile(dataset, compilation_id),
            (EvaluationProfile.full_manifest_id == manifest_id)
            | (EvaluationProfile.lite_manifest_id == manifest_id),
        )
        .order_by(EvaluationProfile.created_at.desc(), EvaluationProfile.id)
        .limit(1)
    )


async def resolve_version_profile(session, compilation, dataset, manifest, settings):
    """Validate the original version binding instead of searching interchangeable rules."""
    from autoeval.catalog.models import ConfigDatasetBinding, TestConfigItem, TestConfigVersion

    pin = compilation.payload["custom_version"]
    row = (
        await session.execute(
            select(TestConfigVersion, ConfigDatasetBinding, EvaluationProfile)
            .join(TestConfigItem, TestConfigItem.config_version_id == TestConfigVersion.id)
            .join(ConfigDatasetBinding, ConfigDatasetBinding.config_item_id == TestConfigItem.id)
            .join(EvaluationProfile, EvaluationProfile.id == ConfigDatasetBinding.profile_id)
            .where(
                TestConfigItem.id == uuid.UUID(pin["item_id"]),
                TestConfigItem.dataset_key == dataset,
                TestConfigItem.standard_input_id == compilation.input_id,
            )
        )
    ).first()
    if row:
        version, binding, profile = row
        if (
            str(version.id) == pin["id"]
            and version.content_hash == pin["content_hash"]
            and version.model_asset_id == compilation.model_id
            and binding.manifest_id == manifest.id
            and manifest.sha256 == pin["manifest_sha256"]
            and str(profile.id) == pin["profile_id"]
            and profile.sha256 == pin["profile_sha256"]
            and profile.full_manifest_id not in settings.archived_manifest_ids
        ):
            return profile
    raise HTTPException(409, "清单或执行规则与自定义版本不一致")


def profile_data(row):
    return {
        "id": str(row.id),
        "profile_key": row.profile_key,
        "version": row.version,
        "dataset_name": row.dataset_name,
        "full_manifest_id": str(row.full_manifest_id),
        "lite_manifest_id": str(row.lite_manifest_id) if row.lite_manifest_id else None,
        "tool": row.contract,
        **({"compilation_id": str(row.compilation_id)} if row.compilation_id else {}),
        "sha256": row.sha256,
        "tool_verified": False,
    }


router = APIRouter(prefix="/api/autoeval/v1/profiles", tags=["evaluation profiles"])


@router.post("", status_code=201)
async def register_profile(body: ProfileInput, request: Request):
    payload = body.model_dump(mode="json")
    if body.compilation_id is None:
        payload.pop("compilation_id")
    digest = hashlib.sha256(canonical_manifest(payload)).hexdigest()
    try:
        async with request.app.state.sessions() as session, session.begin():
            old = await session.scalar(
                select(EvaluationProfile).where(
                    EvaluationProfile.profile_key == body.profile_key,
                    EvaluationProfile.version == body.version,
                )
            )
            if old:
                if old.sha256 != digest:
                    raise HTTPException(409, "Profile is immutable; create a new version")
                return {"data": profile_data(old), "request_id": request.state.request_id}
            full = await session.get(DatasetManifest, body.full_manifest_id)
            if full is None or full.scope != "full":
                raise HTTPException(422, "Full manifest is required")
            if body.lite_manifest_id:
                lite = await session.get(DatasetManifest, body.lite_manifest_id)
                if lite is None or lite.scope != "lite" or lite.parent_id != full.id:
                    raise HTTPException(422, "Lite must belong to the selected full manifest")
            if (body.dataset_name in {"DeepSWE", "AutomationBench"}) != (
                body.tool.family == "harbor"
            ):
                raise HTTPException(422, "Dataset and tool family do not match")
            if body.compilation_id is not None:
                compilation = await session.get(StandardInputCompilation, body.compilation_id)
                if compilation is None:
                    raise HTTPException(404, "Execution compilation not found")
                source = await session.get(StandardInputVersion, compilation.input_id)
                benchmark = "GPQA_Diamond" if body.dataset_name == "GPQA" else body.dataset_name
                if source is None or source.benchmark != benchmark:
                    raise HTTPException(422, "Compilation dataset identity mismatch")
            row = EvaluationProfile(
                compilation_id=body.compilation_id,
                profile_key=body.profile_key,
                version=body.version,
                dataset_name=body.dataset_name,
                full_manifest_id=full.id,
                lite_manifest_id=body.lite_manifest_id,
                contract=body.tool.model_dump(),
                sha256=digest,
            )
            session.add(row)
            await session.flush()
            data = profile_data(row)
    except IntegrityError as exc:
        raise HTTPException(
            409, "Concurrent profile registration; retry identical content"
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Profile database unavailable") from exc
    return {"data": data, "request_id": request.state.request_id}


@router.get("")
async def list_profiles(
    request: Request,
    offset: int = 0,
    limit: int = 50,
    include_test: bool = False,
    standard_input_id: uuid.UUID | None = None,
    model_asset_id: uuid.UUID | None = None,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            rows = (
                await session.scalars(
                    select(EvaluationProfile)
                    .where(
                        True
                        if include_test
                        else ~EvaluationProfile.profile_key.op("~")(
                            "^(fixture-|browser-|model-browser-|navigation-|pipeline-|TEST-)"
                        )
                    )
                    .where(
                        (
                            EvaluationProfile.compilation_id.is_(None)
                            | EvaluationProfile.compilation_id.in_(
                                select(StandardInputCompilation.id).where(
                                    StandardInputCompilation.input_id == standard_input_id,
                                    StandardInputCompilation.model_id == model_asset_id,
                                )
                            )
                        )
                        if standard_input_id and model_asset_id
                        else True
                    )
                    .order_by(EvaluationProfile.created_at.desc(), EvaluationProfile.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            return {
                "data": [profile_data(row) for row in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None,
                "request_id": request.state.request_id,
            }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Profile database unavailable") from exc
