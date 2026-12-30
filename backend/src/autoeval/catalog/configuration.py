"""Versioned configuration use cases; no in-memory persistence fallback."""

import hashlib
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from autoeval.catalog.models import (
    Asset,
    AssetVersion,
    ConfigDatasetBinding,
    DatasetManifest,
    EvaluationProfile,
    TestConfigItem,
    TestConfigVersion,
)
from autoeval.identity.guards import (
    Principal,
    actor_label,
    owner_condition,
    owner_login,
    require_user,
)
from autoeval.infrastructure.responses import Envelope, PageEnvelope


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    output: int = Field(ge=1, le=1048576)
    concurrency: int = Field(ge=1, le=100000)
    temperature: float = Field(ge=0, le=2)
    top_p: float = Field(gt=0, le=1)
    scope: str = Field(pattern="^(全量|Lite)$")
    adapter_input: dict | None = None

    @field_validator("adapter_input")
    @classmethod
    def validate_adapter_input(cls, value):
        if value is not None:
            from autoeval.catalog.standard_inputs import validate_config

            validate_config(value)
        return value

    @model_serializer(mode="wrap")
    def serialize_parameters(self, handler):
        result = handler(self)
        if self.adapter_input is None:
            result.pop("adapter_input", None)
        return result


class PierParameters(BaseModel):
    """Pier supports concurrency and a frozen manifest, without sampling overrides."""

    model_config = ConfigDict(extra="forbid")
    concurrency: int = Field(ge=1, le=256)
    scope: str = Field(pattern="^(全量|Lite)$")


class CreateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_key: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    display_name: str = Field(min_length=1, max_length=256)
    version_label: str = Field(min_length=1, max_length=128)
    items: dict[str, Parameters | PierParameters] = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=0)
    model_asset_id: uuid.UUID | None = None
    standard_inputs: dict[str, uuid.UUID] = Field(default_factory=dict, max_length=4)
    profile_bindings: dict[str, uuid.UUID] = Field(default_factory=dict, max_length=100)


class ConfigSpecItem(BaseModel):
    dataset_name: str
    parameters: dict
    profile_id: str
    profile_sha256: str
    tool: dict
    manifest_id: str
    manifest_sha256: str
    sample_count: int
    scope: str


class FrozenConfigSpec(BaseModel):
    schema_version: str
    config_version_id: str
    config_sha256: str
    items: list[ConfigSpecItem]


class ExecutionSpecData(BaseModel):
    spec: FrozenConfigSpec
    sha256: str
    bindings_complete: bool
    missing_profiles: list[str]
    execution_enabled: bool
    blocking_reasons: list[str]
    gate_status: str


class BoundManifest(BaseModel):
    id: uuid.UUID
    name: str
    scope: str
    sample_count: int
    archived: bool


def _bound_manifest(
    manifest: DatasetManifest, full_id: uuid.UUID, archived: set[uuid.UUID]
) -> BoundManifest:
    return BoundManifest(
        id=manifest.id,
        name=manifest.manifest_key,
        scope=manifest.scope,
        sample_count=manifest.sample_count,
        archived=manifest.id in archived or full_id in archived,
    )


class ConfigListItem(BaseModel):
    manifests: dict[str, BoundManifest] = Field(default_factory=dict)
    latest_version: int = Field(description="该配置所有版本中的最新版本号，用于保存时的并发校验")
    id: str
    config_key: str
    display_name: str
    version: int
    version_label: str
    kind: str
    content_hash: str
    created_by: str
    created_by_name: str
    created_at: str
    updated_at: str
    model_key: str | None = None
    source_url: str | None
    source_revision: str | None
    source_sha256: str | None
    approved_by: str | None
    approval_status: str
    items: dict[str, dict]
    model_asset_id: uuid.UUID | None = None
    standard_inputs: dict[str, uuid.UUID] = Field(default_factory=dict)
    profile_bindings: dict[str, str]


class CreatedConfig(BaseModel):
    manifests: dict[str, BoundManifest]
    id: str
    config_key: str
    version: int
    content_hash: str
    created_by: str
    created_by_name: str
    created_at: str
    updated_at: str


router = APIRouter(prefix="/api/autoeval/v1/test-configs", tags=["configuration"])

# 列表与创建都需要当前登录身份：用于“只看我”过滤与记录创建人
USER_GUARD = Depends(require_user)


def _timestamp(value) -> str:
    # 服务端默认值未回读时（如内存对象）没有时间，返回空串而不是报错。
    return value.isoformat() if value else ""


@router.get("/{config_id}/execution-spec", response_model=Envelope[ExecutionSpecData])
async def execution_spec(config_id: uuid.UUID, request: Request):
    try:
        async with request.app.state.sessions() as session:
            config = await session.get(TestConfigVersion, config_id)
            if config is None:
                raise HTTPException(404, "Configuration not found")
            items = (
                await session.scalars(
                    select(TestConfigItem)
                    .where(TestConfigItem.config_version_id == config_id)
                    .order_by(TestConfigItem.dataset_key)
                )
            ).all()
            evidence = []
            missing = []
            for item in items:
                binding = await session.scalar(
                    select(ConfigDatasetBinding).where(
                        ConfigDatasetBinding.config_item_id == item.id
                    )
                )
                if binding is None:
                    missing.append(item.dataset_key)
                    continue
                profile = await session.get(EvaluationProfile, binding.profile_id)
                manifest = await session.get(DatasetManifest, binding.manifest_id)
                evidence.append(
                    {
                        "dataset_name": item.dataset_key,
                        "parameters": item.parameter_values,
                        "profile_id": str(profile.id),
                        "profile_sha256": profile.sha256,
                        "tool": profile.contract,
                        "manifest_id": str(manifest.id),
                        "manifest_sha256": manifest.sha256,
                        "sample_count": manifest.sample_count,
                        "scope": manifest.scope,
                    }
                )
            frozen = {
                "schema_version": "config-spec.v1",
                "config_version_id": str(config.id),
                "config_sha256": config.content_hash,
                "items": evidence,
            }
            return {
                "data": {
                    "spec": frozen,
                    "sha256": hashlib.sha256(
                        json.dumps(
                            frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                        ).encode()
                    ).hexdigest(),
                    "bindings_complete": not missing,
                    "missing_profiles": missing,
                    "execution_enabled": False,
                    "blocking_reasons": (["missing_profile_bindings"] if missing else [])
                    + ["tool_adapter_not_verified"],
                    "gate_status": "not_applicable",
                },
                "request_id": request.state.request_id,
            }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Configuration database unavailable") from exc


@router.get("", response_model=PageEnvelope[ConfigListItem])
async def list_configs(
    request: Request,
    offset: int = 0,
    limit: int = 100,
    config_id: uuid.UUID | None = None,
    model_asset_id: uuid.UUID | None = None,
    config_key: str | None = None,
    include_test: bool = False,
    mine: bool = False,
    principal: Principal = USER_GUARD,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            sibling = aliased(TestConfigVersion)
            latest_version = (
                select(sibling.version)
                .where(sibling.config_key == TestConfigVersion.config_key)
                .order_by(sibling.version.desc())
                .limit(1)
                .scalar_subquery()
            )
            rows = (
                await session.execute(
                    select(TestConfigVersion, latest_version)
                    .where(
                        True
                        if include_test or config_id
                        else ~TestConfigVersion.config_key.bool_op("~")(
                            "^(fixture-|browser-|model-browser-|navigation-|pipeline-|TEST-)"
                        )
                    )
                    .where(TestConfigVersion.id == config_id if config_id else True)
                    .where(
                        TestConfigVersion.model_asset_id == model_asset_id
                        if model_asset_id
                        else True
                    )
                    .where(TestConfigVersion.config_key == config_key if config_key else True)
                    .where(
                        owner_condition(TestConfigVersion.created_by, principal) if mine else True
                    )
                    .order_by(TestConfigVersion.created_at.desc(), TestConfigVersion.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            versions = rows[:limit]
            ids = [v.id for v, _ in versions]
            items = (
                (
                    await session.scalars(
                        select(TestConfigItem).where(TestConfigItem.config_version_id.in_(ids))
                    )
                ).all()
                if ids
                else []
            )
            model_ids = {v.model_asset_id for v, _ in versions if v.model_asset_id}
            model_keys = (
                dict(
                    (
                        await session.execute(
                            select(Asset.id, Asset.asset_key).where(Asset.id.in_(model_ids))
                        )
                    ).all()
                )
                if model_ids
                else {}
            )
            data = [
                {
                    "id": str(v.id),
                    "model_key": model_keys.get(v.model_asset_id),
                    "config_key": v.config_key,
                    "display_name": v.display_name,
                    "version": v.version,
                    "latest_version": latest,
                    "version_label": v.version_label,
                    "kind": v.kind,
                    "content_hash": v.content_hash,
                    "created_by": v.created_by,
                    "created_by_name": owner_login(v.created_by),
                    "created_at": _timestamp(v.created_at),
                    # 配置版本行不可变，更新时间等同创建时间。
                    "updated_at": _timestamp(v.created_at),
                    "source_url": v.source_url,
                    "source_revision": v.source_revision,
                    "source_sha256": v.source_sha256,
                    "approved_by": v.approved_by,
                    "approval_status": "not_required",
                    "model_asset_id": v.model_asset_id,
                    "standard_inputs": {
                        i.dataset_key: i.standard_input_id
                        for i in items
                        if i.config_version_id == v.id and i.standard_input_id
                    },
                    "items": {
                        i.dataset_key: i.parameter_values
                        for i in items
                        if i.config_version_id == v.id
                    },
                }
                for v, latest in versions
            ]
            item_lookup = {item.id: item for item in items}
            binding_rows = (
                (
                    await session.execute(
                        select(
                            ConfigDatasetBinding,
                            DatasetManifest,
                            EvaluationProfile.full_manifest_id,
                        )
                        .join(
                            EvaluationProfile,
                            EvaluationProfile.id == ConfigDatasetBinding.profile_id,
                        )
                        .join(
                            DatasetManifest, DatasetManifest.id == ConfigDatasetBinding.manifest_id
                        )
                        .where(ConfigDatasetBinding.config_item_id.in_(list(item_lookup)))
                    )
                ).all()
                if item_lookup
                else []
            )
            by_version = {}
            manifests = {}
            archived = set(request.app.state.settings.archived_manifest_ids)
            for binding, manifest, full_id in binding_rows:
                item = item_lookup[binding.config_item_id]
                manifests.setdefault(str(item.config_version_id), {})[item.dataset_key] = (
                    _bound_manifest(manifest, full_id, archived)
                )
                by_version.setdefault(str(item.config_version_id), {})[item.dataset_key] = str(
                    binding.profile_id
                )
            for entry in data:
                entry["manifests"] = manifests.get(entry["id"], {})
                entry["profile_bindings"] = by_version.get(entry["id"], {})
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, "Configuration database unavailable or migration required"
        ) from exc
    return {
        "data": data,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


class StandardOption(BaseModel):
    subcommand: str | None = None
    agent_defaults: dict[str, int | float] = Field(default_factory=dict)
    id: uuid.UUID
    source_model: str
    benchmark: str
    revision: str


def version_sources(model=None):
    from autoeval.catalog.standard_inputs import (
        STANDARD_REPO,
        StandardInputCompilation,
        StandardInputVersion,
        directory_model_expression,
    )
    from autoeval.planning.standard_selection import model_names

    name = directory_model_expression()
    query = select(StandardInputVersion, name).where(
        StandardInputVersion.repository == STANDARD_REPO
    )
    if model is not None:
        names = model_names(model.asset_key) | model_names(model.name)
        query = query.where(
            or_(
                func.lower(name).in_(names),
                StandardInputVersion.id.in_(
                    select(StandardInputCompilation.input_id).where(
                        StandardInputCompilation.model_id == model.id
                    )
                ),
            )
        )
    return query


@router.get("/standard-options", response_model=PageEnvelope[StandardOption])
async def standard_options(
    request: Request,
    model_asset_id: uuid.UUID | None = None,
    offset: int = 0,
    limit: int = 100,
    principal: Principal = USER_GUARD,
):
    from autoeval.catalog.custom_parameters import agent_defaults
    from autoeval.catalog.standard_inputs import StandardInputVersion, directory_model_expression

    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    async with request.app.state.sessions() as session:
        model = await session.get(Asset, model_asset_id) if model_asset_id else None
        if model_asset_id and (not model or model.kind != "model"):
            raise HTTPException(422, "模型不存在")
        query = version_sources(model).with_only_columns(
            StandardInputVersion.id,
            directory_model_expression().label("source_model"),
            StandardInputVersion.benchmark,
            StandardInputVersion.revision,
            StandardInputVersion.payload["subcommand"].astext.label("subcommand"),
        )
        if model_asset_id:
            query = query.add_columns(
                case(
                    (
                        StandardInputVersion.benchmark.in_(("DeepSWE", "AutomationBench")),
                        StandardInputVersion.payload["files"],
                    )
                ).label("files")
            )
        rows = (
            (
                await session.execute(
                    query.order_by(StandardInputVersion.created_at.desc(), StandardInputVersion.id)
                    .offset(offset)
                    .limit(limit + 1)
                )
            )
            .mappings()
            .all()
        )
        return {
            "data": [
                StandardOption(**row, agent_defaults=agent_defaults(row.get("files") or {}))
                for row in rows[:limit]
            ],
            "next_offset": offset + limit if len(rows) > limit else None,
            "request_id": request.state.request_id,
        }


async def validate_runnable_item(session, request, body, dataset, params, profile, manifest):
    from autoeval.catalog.custom_parameters import parameter_overlay
    from autoeval.catalog.profiles import PROFILE_FAMILY_BY_SUBCOMMAND, profile_matches_family
    from autoeval.catalog.standard_compilation import BENCHMARKS, read_repository_config
    from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion
    from autoeval.evaluation.inputs import manifest_dataset_matches

    model = await session.get(Asset, body.model_asset_id)
    if not model or model.kind != "model":
        raise HTTPException(422, "模型不存在")
    source = await session.scalar(
        version_sources(model).where(StandardInputVersion.id == body.standard_inputs[dataset])
    )
    if not source or BENCHMARKS.get(source.benchmark, (None,))[0] != dataset:
        raise HTTPException(422, f"{dataset} 的标准输入与所选模型或数据集不匹配")
    if profile.compilation_id:
        parent = await session.get(StandardInputCompilation, profile.compilation_id)
        if not parent or parent.input_id != source.id or parent.model_id != model.id:
            raise HTTPException(422, f"{dataset} 的专用执行规则不属于该模型和标准版本")
    full = await session.get(DatasetManifest, profile.full_manifest_id)
    if (
        not full
        or not manifest
        or full.scope != "full"
        or manifest.scope != ("lite" if params["scope"] == "Lite" else "full")
        or (
            manifest.id != full.id
            and (
                manifest.parent_id != full.id
                or manifest.scope != "lite"
                or manifest.dataset_version_id != full.dataset_version_id
            )
        )
    ):
        raise HTTPException(422, f"{dataset} 的样本清单或父清单不匹配")
    asset = await session.scalar(
        select(Asset).join(AssetVersion).where(AssetVersion.id == full.dataset_version_id)
    )
    if not asset or not manifest_dataset_matches(dataset, asset.asset_key):
        raise HTTPException(422, f"{dataset} 与清单数据集不匹配")
    if {manifest.id, full.id} & set(request.app.state.settings.archived_manifest_ids):
        raise HTTPException(422, f"{dataset} 的清单已归档")
    standard_file = source.payload.get("files", {}).get("standard_config.json")
    if not standard_file:
        raise HTTPException(422, "缺少标准参数原文")
    try:
        standard = read_repository_config(standard_file)
        family = PROFILE_FAMILY_BY_SUBCOMMAND[standard["subcommand"]]
        if not profile_matches_family(profile, family):
            raise ValueError(f"执行规则与所选工具 {family} 不匹配")
        parameter_overlay(standard, params)
        startup = source.payload["files"].get("benchmark_config.json")
        if startup and standard["subcommand"] == "harbor_agent":
            from autoeval.catalog.standard_compilation import merge

            effective = merge(read_repository_config(startup), standard)
            parameter_overlay(effective, {**params, "adapter_input": None})
    except ValueError as exc:
        raise HTTPException(422, f"{dataset} · {exc}") from exc


@router.post("", status_code=201, response_model=Envelope[CreatedConfig])
async def create_version(body: CreateConfig, request: Request, principal: Principal = USER_GUARD):
    # The first configuration API writes custom revisions only. Standard source
    # import will be a separate privileged command; never trust client kind.
    values = {k: v.model_dump() for k, v in body.items.items()}
    for dataset, item in body.items.items():
        if isinstance(item, PierParameters) and (dataset != "DeepSWE" or not body.model_asset_id):
            raise HTTPException(422, "仅绑定 Pier 标准输入的 DeepSWE 可省略生成参数")
    if any(
        k not in {"GPQA", "GPQA_Diamond", "MMMU-Pro", "DeepSWE", "AutomationBench"} for k in values
    ):
        raise HTTPException(422, "Unknown dataset")
    if (body.model_asset_id or body.standard_inputs) and (
        not body.model_asset_id
        or values.keys() != body.standard_inputs.keys()
        or values.keys() != body.profile_bindings.keys()
    ):
        raise HTTPException(422, "请选择模型，并为每个数据集绑定标准输入和执行规则")
    if body.profile_bindings and body.profile_bindings.keys() != values.keys():
        raise HTTPException(422, "Profile bindings must cover every configured dataset")
    digest = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    try:
        async with request.app.state.sessions() as session, session.begin():
            bindings = {}
            manifests = {}
            archived = set(request.app.state.settings.archived_manifest_ids)
            for dataset, profile_id in body.profile_bindings.items():
                profile = await session.get(EvaluationProfile, profile_id)
                if profile is None or profile.dataset_name != dataset:
                    raise HTTPException(422, "Profile dataset mismatch or missing profile")
                manifest_id = (
                    profile.lite_manifest_id
                    if values[dataset]["scope"] == "Lite"
                    else profile.full_manifest_id
                )
                if manifest_id is None:
                    raise HTTPException(422, "Lite manifest is not configured")
                manifest = await session.get(DatasetManifest, manifest_id)
                if body.model_asset_id:
                    await validate_runnable_item(
                        session, request, body, dataset, values[dataset], profile, manifest
                    )
                manifests[dataset] = _bound_manifest(manifest, profile.full_manifest_id, archived)
                bindings[dataset] = {
                    "profile_id": str(profile.id),
                    "profile_sha256": profile.sha256,
                    "manifest_id": str(manifest.id),
                    "manifest_sha256": manifest.sha256,
                }
            if bindings:
                digest = hashlib.sha256(
                    json.dumps(
                        {
                            "parameters": values,
                            "bindings": bindings,
                            **(
                                {
                                    "model_asset_id": str(body.model_asset_id),
                                    "standard_inputs": {
                                        k: str(v) for k, v in body.standard_inputs.items()
                                    },
                                }
                                if body.model_asset_id
                                else {}
                            ),
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest()
            latest = await session.scalar(
                select(TestConfigVersion)
                .where(TestConfigVersion.config_key == body.config_key)
                .order_by(TestConfigVersion.version.desc())
                .limit(1)
                .with_for_update()
            )
            if latest and latest.kind == "standard":
                raise HTTPException(403, "Standard configurations are read-only")
            if latest and latest.model_asset_id and not body.model_asset_id:
                raise HTTPException(
                    409,
                    "当前版本已绑定模型，请刷新页面并在配置维护中保留模型和标准输入绑定后再保存",
                )
            if latest and not body.profile_bindings:
                has_binding = await session.scalar(
                    select(ConfigDatasetBinding.id)
                    .join(TestConfigItem, TestConfigItem.id == ConfigDatasetBinding.config_item_id)
                    .where(TestConfigItem.config_version_id == latest.id)
                    .limit(1)
                )
                if has_binding:
                    raise HTTPException(
                        409,
                        "This configuration has execution bindings; explicitly preserve or replace all profiles",
                    )
            if (latest.version if latest else 0) != body.expected_version:
                raise HTTPException(409, "Configuration version changed; refresh before saving")
            version = TestConfigVersion(
                config_key=body.config_key,
                display_name=body.display_name,
                version=body.expected_version + 1,
                version_label=body.version_label,
                kind="custom",
                model_asset_id=body.model_asset_id,
                content_hash=digest,
                created_by=actor_label(principal),
            )
            session.add(version)
            await session.flush()
            for dataset, params in values.items():
                item = TestConfigItem(
                    config_version_id=version.id,
                    dataset_key=dataset,
                    parameter_values=params,
                    standard_input_id=body.standard_inputs.get(dataset),
                )
                session.add(item)
                await session.flush()
                if dataset in bindings:
                    session.add(
                        ConfigDatasetBinding(
                            config_item_id=item.id,
                            profile_id=uuid.UUID(bindings[dataset]["profile_id"]),
                            manifest_id=uuid.UUID(bindings[dataset]["manifest_id"]),
                        )
                    )
            result = {
                "manifests": manifests,
                "id": str(version.id),
                "config_key": version.config_key,
                "version": version.version,
                "content_hash": digest,
                "created_by": version.created_by,
                "created_by_name": owner_login(version.created_by),
                "created_at": _timestamp(version.created_at),
                "updated_at": _timestamp(version.created_at),
            }
    except IntegrityError as exc:
        raise HTTPException(
            409, "Version or label already exists; existing version was preserved"
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, "Configuration database unavailable or migration required"
        ) from exc
    return {"data": result, "request_id": request.state.request_id}
