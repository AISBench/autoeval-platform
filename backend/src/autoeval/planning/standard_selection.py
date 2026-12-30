"""Create console configurations from already imported, versioned standards."""

import uuid
from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import func, select

from autoeval.catalog.custom_parameters import apply_custom_parameters
from autoeval.catalog.models import (
    Asset,
    AssetVersion,
    ConfigDatasetBinding,
    DatasetManifest,
    EvaluationProfile,
    TestConfigItem,
    TestConfigVersion,
)
from autoeval.catalog.profiles import allowed_manifest_ids
from autoeval.catalog.standard_compilation import (
    BENCHMARKS,
    compile_config,
    read_repository_config,
    repository_body,
)
from autoeval.catalog.standard_inputs import (
    STANDARD_REPO,
    CompilationDisplayName,
    CompileInput,
    StandardInputVersion,
    Strict,
    cached_repository_tags,
    directory_model_expression,
    registered_resources,
    resolve_environment,
    save_compilation,
    version_name,
)
from autoeval.infrastructure.responses import Envelope, envelope
from autoeval.resources.target_versions import current_target, service_id

router = APIRouter()


DatasetName = Literal["GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"]


class ConfigureSelection(Strict):
    target_id: uuid.UUID
    datasets: list[DatasetName] = Field(min_length=1, max_length=4)
    resource_ids: list[uuid.UUID] = Field(default_factory=list, max_length=16)
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    input_ids: dict[DatasetName, uuid.UUID] | None = None


class ConfiguredDataset(Strict):
    dataset: DatasetName
    compilation_id: uuid.UUID | None = None
    display_name: str | None = None
    input_id: uuid.UUID | None = None
    manifest_ids: list[str] | None = None
    blocking_reasons: list[str] = Field(default_factory=list)


class StandardConfigOption(Strict):
    input_id: uuid.UUID
    revision: str
    version_name: str
    source_model: str
    benchmark: str
    dataset: str | None
    has_standard_config: bool
    created_at: datetime


def model_names(identity):
    aliases = {"deepseek-flash": "deepseek-v4.1-flash-1017"}
    name = identity.strip().casefold()
    tail = name.rsplit("/", 1)[-1]
    return {name, tail, aliases.get(tail, tail)}


def matching_inputs(rows, model, target):
    for identity in (model.asset_key, model.name, target.remote_model):
        names = model_names(identity)
        matches = [row for row in rows if row[1].casefold() in names]
        if matches:
            return [row[0] for row in matches]
    return []


@router.get("/standard-configs", response_model=Envelope[list[StandardConfigOption]])
async def standard_configs(
    request: Request,
    target_id: uuid.UUID,
    dataset: Annotated[list[DatasetName] | None, Query()] = None,
):
    tags = await cached_repository_tags(request.app.state)
    async with request.app.state.sessions() as session:
        target = await current_target(session, target_id)
        model = (
            await session.scalar(
                select(Asset)
                .join(AssetVersion)
                .where(Asset.kind == "model", AssetVersion.id == target.model_version_id)
            )
            if target
            else None
        )
        if not model or target.archived:
            raise HTTPException(422, "请选择已登记且可用的模型服务")
        rows = (
            await session.execute(
                select(StandardInputVersion, directory_model_expression())
                .where(
                    StandardInputVersion.repository == STANDARD_REPO,
                    ~StandardInputVersion.source_model.startswith("TEST-"),
                )
                .order_by(StandardInputVersion.created_at.desc(), StandardInputVersion.id.desc())
            )
        ).all()
        rows_by_revision = defaultdict(list)
        for row in rows:
            rows_by_revision[row[0].revision].append(row)
        matching_ids = {
            row.id
            for revision_rows in rows_by_revision.values()
            for row in matching_inputs(revision_rows, model, target)
        }
        selected = set(dataset) if dataset else None
        result = []
        for row, _ in rows:
            if row.id not in matching_ids:
                continue
            mapped = BENCHMARKS.get(row.benchmark, (None,))[0]
            if selected is not None and mapped not in selected:
                continue
            result.append(
                StandardConfigOption(
                    input_id=row.id,
                    revision=row.revision,
                    version_name=version_name(tags, row.revision),
                    source_model=row.source_model,
                    benchmark=row.benchmark,
                    dataset=mapped,
                    has_standard_config=bool(
                        (row.payload.get("files") or {}).get("standard_config.json")
                    ),
                    created_at=row.created_at,
                )
            )
        return envelope(result, request)


@router.post("/batch-configure", response_model=Envelope[list[ConfiguredDataset]])
async def configure_selection(body: ConfigureSelection, request: Request):
    tags = await cached_repository_tags(request.app.state)
    async with request.app.state.sessions() as session, session.begin():
        target = await current_target(session, body.target_id)
        model = (
            await session.scalar(
                select(Asset)
                .join(AssetVersion)
                .where(Asset.kind == "model", AssetVersion.id == target.model_version_id)
            )
            if target
            else None
        )
        if not model or target.archived:
            raise HTTPException(422, "请选择已登记且可用的模型服务")
        registered = await registered_resources(session, body.resource_ids)
        query = select(StandardInputVersion, directory_model_expression()).where(
            StandardInputVersion.repository == STANDARD_REPO,
            ~StandardInputVersion.source_model.startswith("TEST-"),
        )
        revision = body.revision or await session.scalar(
            query.with_only_columns(StandardInputVersion.revision)
            .order_by(StandardInputVersion.created_at.desc(), StandardInputVersion.id.desc())
            .limit(1)
        )
        rows = (await session.execute(query.where(StandardInputVersion.revision == revision))).all()
        matches = matching_inputs(rows, model, target)
        matches_by_revision = {revision: matches}
        selections = {}
        # All requests acquire per-input compilation locks in the same order.
        for dataset in sorted(set(body.datasets)):
            item = ConfiguredDataset(dataset=dataset)
            selections[dataset] = item
            selected_input = (body.input_ids or {}).get(dataset)
            if selected_input is not None:
                row = await session.get(StandardInputVersion, selected_input)
                mapped = BENCHMARKS.get(row.benchmark, (None,))[0] if row else None
                if (
                    row is None
                    or row.repository != STANDARD_REPO
                    or row.source_model.startswith("TEST-")
                    or mapped != dataset
                    or (body.revision is not None and row.revision != body.revision)
                ):
                    item.blocking_reasons = ["所选标准输入不适用于该数据集或当前模型"]
                    continue
                if row.revision not in matches_by_revision:
                    revision_rows = (
                        await session.execute(
                            query.where(StandardInputVersion.revision == row.revision)
                        )
                    ).all()
                    matches_by_revision[row.revision] = matching_inputs(
                        revision_rows, model, target
                    )
                if row not in matches_by_revision[row.revision]:
                    item.blocking_reasons = ["所选标准输入不适用于该数据集或当前模型"]
                    continue
            else:
                inputs = [
                    match
                    for match in matches
                    if BENCHMARKS.get(match.benchmark, (None,))[0] == dataset
                ]
                if len(inputs) != 1:
                    item.blocking_reasons = [
                        "所选标准版本没有该模型的数据集配置"
                        if not inputs
                        else "所选标准版本有多个匹配项，请在配置标准中选择"
                    ]
                    continue
                row = inputs[0]
            # Report the standard actually resolved for this dataset so the console
            # displays the backend decision instead of a locally guessed revision.
            item.input_id = row.id
            if not (row.payload.get("files") or {}).get("standard_config.json"):
                item.blocking_reasons = ["此记录缺少标准参数原文，请同步标准版本"]
                continue
            try:
                candidate = repository_body(
                    row.payload,
                    CompileInput(
                        model_id=model.id,
                        target_id=service_id(target),
                        resource_ids=body.resource_ids,
                    ),
                )
                candidate = await resolve_environment(
                    session, row, candidate, request, registered, automatic=True
                )
                result = compile_config(row.payload, candidate, target)
            except ValueError as exc:
                item.blocking_reasons = [str(exc)]
                continue
            if result["blocking_reasons"]:
                item.blocking_reasons = result["blocking_reasons"]
                continue
            try:
                saved = await save_compilation(session, row, candidate, result, tags)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                item.blocking_reasons = ["已有同名启动模板的内容不同，请在配置详情核对版本"]
                continue
            if saved.id in request.app.state.settings.archived_compilation_ids:
                item.blocking_reasons = ["此执行配置已归档，请在配置详情选择其他运行环境"]
                continue
            item.compilation_id = saved.id
            archived_manifests = {
                str(manifest_id) for manifest_id in request.app.state.settings.archived_manifest_ids
            }
            item.manifest_ids = sorted(
                await allowed_manifest_ids(
                    session,
                    dataset_name=BENCHMARKS[row.benchmark][0],
                    compilation_id=saved.id,
                    config=saved.payload.get("config") or {},
                    runtime_config=saved.payload.get("runtime_config") or {},
                    archived_manifest_ids=archived_manifests,
                )
            )
            custom = await session.get(CompilationDisplayName, saved.id)
            item.display_name = (
                custom.name
                if custom
                else (
                    saved.payload.get("standard_version_name") or version_name(tags, row.revision)
                )
            )
        return envelope([selections[d] for d in dict.fromkeys(body.datasets)], request)


class ResolveVersion(Strict):
    config_version_id: uuid.UUID
    target_id: uuid.UUID
    resource_ids: list[uuid.UUID] = Field(default_factory=list, max_length=16)


class ResolvedDataset(ConfiguredDataset):
    subcommand: str | None = None
    version_id: uuid.UUID
    manifest_id: uuid.UUID
    manifest_name: str
    sample_count: int
    scope: str
    parameters: dict


@router.post("/resolve-custom-config", response_model=Envelope[list[ResolvedDataset]])
async def resolve_custom_config(body: ResolveVersion, request: Request):
    async with request.app.state.sessions() as session, session.begin():
        version = await session.get(TestConfigVersion, body.config_version_id)
        if not version or version.kind != "custom":
            raise HTTPException(404, "自定义配置版本不存在")
        if not version.model_asset_id:
            raise HTTPException(422, "历史版本缺少执行绑定，请补全并另存新版本")
        target = await current_target(session, body.target_id)
        model_version = await session.get(AssetVersion, target.model_version_id) if target else None
        if (
            not model_version
            or target.archived
            or target.superseded
            or model_version.asset_id != version.model_asset_id
        ):
            raise HTTPException(422, "请选择此配置所属模型的可用服务")
        registered = await registered_resources(session, body.resource_ids)
        rows = (
            await session.execute(
                select(
                    TestConfigItem,
                    StandardInputVersion,
                    ConfigDatasetBinding,
                    EvaluationProfile,
                    DatasetManifest,
                )
                .join(
                    StandardInputVersion,
                    TestConfigItem.standard_input_id == StandardInputVersion.id,
                )
                .join(
                    ConfigDatasetBinding, ConfigDatasetBinding.config_item_id == TestConfigItem.id
                )
                .join(EvaluationProfile, EvaluationProfile.id == ConfigDatasetBinding.profile_id)
                .join(DatasetManifest, DatasetManifest.id == ConfigDatasetBinding.manifest_id)
                .where(TestConfigItem.config_version_id == version.id)
            )
        ).all()
        count = await session.scalar(
            select(func.count())
            .select_from(TestConfigItem)
            .where(TestConfigItem.config_version_id == version.id)
        )
        if not rows or len(rows) != count:
            raise HTTPException(422, "版本缺少执行绑定，请补全并另存新版本")
        result = []
        # Match configure_selection's Python ordering regardless of database collation.
        rows.sort(key=lambda row: row[0].dataset_key)
        for item, source, binding, profile, manifest in rows:
            row = ResolvedDataset(
                dataset=item.dataset_key,
                version_id=version.id,
                display_name=f"{version.display_name} · {version.version_label}",
                manifest_id=manifest.id,
                manifest_name=manifest.manifest_key,
                scope=manifest.scope,
                sample_count=manifest.sample_count,
                parameters={k: v for k, v in item.parameter_values.items() if k != "adapter_input"},
            )
            result.append(row)
            if {manifest.id, profile.full_manifest_id} & set(
                request.app.state.settings.archived_manifest_ids
            ):
                row.blocking_reasons = ["样本清单已归档，请另存使用可用清单的版本"]
                continue
            candidate = CompileInput(
                model_id=version.model_asset_id,
                target_id=body.target_id,
                resource_ids=body.resource_ids,
            )
            try:
                candidate = repository_body(source.payload, candidate)
                candidate = await resolve_environment(
                    session, source, candidate, request, registered, automatic=True
                )
                compiled = compile_config(source.payload, candidate, target)
                if compiled["blocking_reasons"]:
                    row.blocking_reasons = compiled["blocking_reasons"]
                    continue
                row.subcommand = compiled["config"]["subcommand"]
                standard_values = apply_custom_parameters(
                    compiled,
                    read_repository_config(source.payload["files"]["standard_config.json"]),
                    item.parameter_values,
                )
                compiled["custom_version"] = {
                    "id": str(version.id),
                    "name": version.display_name,
                    "version_label": version.version_label,
                    "content_hash": version.content_hash,
                    "model_asset_id": str(version.model_asset_id),
                    "item_id": str(item.id),
                    "standard_input_id": str(source.id),
                    "revision": source.revision,
                    "manifest_id": str(binding.manifest_id),
                    "manifest_sha256": manifest.sha256,
                    "manifest_name": manifest.manifest_key,
                    "profile_id": str(profile.id),
                    "profile_sha256": profile.sha256,
                    "standard_values": standard_values,
                }
                compiled["runtime_config"]["manifest_ids"] = [str(manifest.id)]
                saved = await save_compilation(session, source, candidate, compiled, None)
                if saved.id in request.app.state.settings.archived_compilation_ids:
                    row.blocking_reasons = ["执行快照已归档"]
                else:
                    row.compilation_id = saved.id
            except ValueError as exc:
                row.blocking_reasons = [str(exc)]
        return envelope(result, request)
