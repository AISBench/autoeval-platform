"""Versioned evaluation profiles. Registration does not approve or verify a tool."""

import hashlib
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from autoeval.catalog.datasets import canonical_manifest, dataset_asset_aliases
from autoeval.catalog.models import (
    Asset,
    AssetVersion,
    DatasetManifest,
    EvaluationProfile,
)
from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion


class ToolContract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: Literal["aisbench", "harbor", "pier"]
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


TEST_PROFILE_KEY_PATTERN = (
    r"^(fixture-[a-f0-9]{32}|browser-[a-f0-9]{12}|pipeline-[a-f0-9]{32})$"
)


def visible_profile_clause(include_test: bool):
    """选项接口隐藏测试 Profile；显式 include_test 时不过滤。"""
    return (
        True
        if include_test
        else ~EvaluationProfile.profile_key.bool_op("~")(TEST_PROFILE_KEY_PATTERN)
    )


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


PROFILE_FAMILY_BY_SUBCOMMAND = {
    "llm_accuracy": "aisbench",
    "harbor_agent": "harbor",
    "pier_agent": "pier",
}


async def _cached(cache, key, loader):
    if cache is not None and key in cache:
        return cache[key]
    value = await loader()
    if cache is not None:
        cache[key] = value
    return value


async def allowed_manifest_ids(
    session,
    *,
    dataset_name,
    compilation_id,
    config,
    runtime_config,
    archived_manifest_ids=(),
    resource_ids=None,
    visible_profile=None,
    pinned_profile=None,
    cache=None,
):
    """当前执行配置/执行镜像可选的样本清单集合。

    平台部署的节点发生作用域收窄：只允许当前 Runtime 工具/场景已就绪的数据集资产版本
    对应 Manifest，不再回退合并全局历史未绑定 Profile；未发生平台部署的旧手工环境保留
    原有 Profile 匹配行为以兼容历史快照。
    """
    from sqlalchemy import select

    from autoeval.resources.runtime_deployments import (
        AssetInventory,
        RuntimeInventory,
    )

    subcommand = str((config or {}).get("subcommand") or "")
    family = PROFILE_FAMILY_BY_SUBCOMMAND.get(subcommand)
    scenario = subcommand
    tool_name = "pier" if subcommand == "pier_agent" else "ais_bench"
    raw_resources = (
        resource_ids
        if resource_ids is not None
        else (runtime_config or {}).get("resource_ids") or []
    )
    node_ids = []
    for value in raw_resources:
        try:
            node_ids.append(uuid.UUID(str(value)))
        except (TypeError, ValueError):
            continue
    node_ids = list(dict.fromkeys(node_ids))

    scoped = False
    deployed_versions: set[str] = set()
    if node_ids and scenario:
        async def load_inventory():
            runtime_exists = await session.scalar(
                select(RuntimeInventory.id)
                .where(
                    RuntimeInventory.ssh_resource_id.in_(node_ids),
                    RuntimeInventory.tool == tool_name,
                    RuntimeInventory.scenario == scenario,
                    RuntimeInventory.state == "installed",
                )
                .limit(1)
            )
            assets = list(
                await session.scalars(
                    select(AssetInventory).where(
                        AssetInventory.ssh_resource_id.in_(node_ids),
                        AssetInventory.tool == tool_name,
                        AssetInventory.scenario == scenario,
                        AssetInventory.state == "ready",
                    )
                )
            )
            return runtime_exists is not None or bool(assets), assets

        inventory_key = (
            "inventory",
            tuple(str(item) for item in node_ids),
            tool_name,
            scenario,
        )
        has_inventory, assets = await _cached(cache, inventory_key, load_inventory)
        if has_inventory:
            scoped = True
            asset_aliases = dataset_asset_aliases(dataset_name)
            deployed_versions = {
                str(row.dataset_version)
                for row in assets
                if str(row.dataset_key) in asset_aliases
            }

    async def load_manifest_rows():
        from sqlalchemy import select

        rows = (
            await session.execute(
                select(
                    DatasetManifest.id,
                    DatasetManifest.dataset_version_id,
                    AssetVersion.version,
                    AssetVersion.metadata_json,
                )
                .join(AssetVersion, AssetVersion.id == DatasetManifest.dataset_version_id)
                .join(Asset, Asset.id == AssetVersion.asset_id)
                .where(
                    Asset.kind == "dataset",
                    Asset.asset_key.in_(sorted(dataset_asset_aliases(dataset_name))),
                )
            )
        ).all()
        return rows

    manifest_rows = await _cached(
        cache, ("manifests", str(dataset_name)), load_manifest_rows
    )
    if scoped:
        if not deployed_versions:
            return set()
        from autoeval.resources.runtime_selection import dataset_version_matches

        matching_versions = {
            row.dataset_version_id
            for row in manifest_rows
            if any(
                dataset_version_matches(row.version, row.metadata_json, deployed)
                for deployed in deployed_versions
            )
        }
        matching_manifests = {
            str(row.id)
            for row in manifest_rows
            if row.dataset_version_id in matching_versions
        }
    else:
        matching_manifests = {str(row.id) for row in manifest_rows}

    async def load_profiles():
        statement = select(EvaluationProfile).where(
            applicable_profile(dataset_name, compilation_id)
        )
        if visible_profile is not None:
            statement = statement.where(visible_profile)
        return list(await session.scalars(statement))

    if pinned_profile is not None:
        # resolve_version_profile has verified the binding against the original input.
        # A derived compilation has a different ID. Keep inventory and family checks below.
        profile_rows = [pinned_profile] if pinned_profile.dataset_name == dataset_name else []
    else:
        profile_rows = await _cached(
            cache,
            ("profiles", str(dataset_name), str(compilation_id), id(visible_profile)),
            load_profiles,
        )
    if family:
        # 指定工具族后严格匹配；仅保留未声明工具族的旧 Profile 以兼容历史登记，
        # 不再回退接受其它工具族的评分契约。
        profile_rows = [
            profile
            for profile in profile_rows
            if profile_matches_family(profile, family)
        ]
    allowed: set[str] = set()
    for profile in profile_rows:
        full = str(profile.full_manifest_id)
        lite = str(profile.lite_manifest_id) if profile.lite_manifest_id else None
        if scoped:
            if full not in matching_manifests:
                continue
            allowed.add(full)
            if lite and lite in matching_manifests:
                allowed.add(lite)
        else:
            if full in matching_manifests:
                allowed.add(full)
            if lite and lite in matching_manifests:
                allowed.add(lite)
    bound = (runtime_config or {}).get("manifest_ids")
    if isinstance(bound, list):
        allowed &= {str(item) for item in bound}
    archived = {str(item) for item in archived_manifest_ids or ()}
    return allowed - archived


def profile_family(profile):
    """读取 Profile 的工具族；未声明工具族的旧 Profile 返回 None。"""
    contract = getattr(profile, "contract", None)
    if not isinstance(contract, dict):
        return None
    return contract.get("family") or None


def profile_matches_family(profile, family):
    """旧 Profile 无工具族时保持兼容；已声明工具族时必须与当前工具族一致。"""
    actual = profile_family(profile)
    return actual is None or actual == family


async def resolve_profile(session, dataset, manifest_id, compilation_id, *, family=None):
    conditions = [
        applicable_profile(dataset, compilation_id),
        (EvaluationProfile.full_manifest_id == manifest_id)
        | (EvaluationProfile.lite_manifest_id == manifest_id),
    ]
    if family:
        family_expr = EvaluationProfile.contract["family"].astext
        return await session.scalar(
            select(EvaluationProfile)
            .where(
                *conditions,
                or_(family_expr == family, family_expr.is_(None), family_expr == ""),
            )
            .order_by(
                # 同名清单优先匹配当前工具族的 Profile，其次才是无工具族的兼容 Profile。
                case((family_expr == family, 0), else_=1),
                EvaluationProfile.created_at.desc(),
                EvaluationProfile.id,
            )
            .limit(1)
        )
    return await session.scalar(
        select(EvaluationProfile)
        .where(*conditions)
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
        family = PROFILE_FAMILY_BY_SUBCOMMAND.get(compilation.payload["config"]["subcommand"])
        if (
            profile.dataset_name == dataset
            and profile_matches_family(profile, family)
            and manifest.id in (profile.full_manifest_id, profile.lite_manifest_id)
            and str(manifest.id) == pin["manifest_id"]
            and str(version.id) == pin["id"]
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
                body.tool.family in {"harbor", "pier"}
            ):
                raise HTTPException(422, "Dataset and tool family do not match")
            if body.tool.family == "pier" and body.dataset_name != "DeepSWE":
                raise HTTPException(422, "Pier agent evaluates DeepSWE only")
            if body.compilation_id is not None:
                compilation = await session.get(StandardInputCompilation, body.compilation_id)
                if compilation is None:
                    raise HTTPException(404, "Execution compilation not found")
                command = compilation.payload["config"]["subcommand"]
                if PROFILE_FAMILY_BY_SUBCOMMAND.get(command) != body.tool.family:
                    raise HTTPException(422, "Compilation tool family mismatch")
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
                        else ~EvaluationProfile.profile_key.bool_op("~")(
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
