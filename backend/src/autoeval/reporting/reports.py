"""Read-only immutable report catalog, separate from prototype report data."""

import asyncio
import uuid
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from time import perf_counter
from typing import Annotated, Any, Literal

import anyio
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import String, and_, case, cast, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError

from autoeval.analysis import ReportAnalysis, analysis_status_for
from autoeval.catalog.benchmarks import compare_baseline
from autoeval.catalog.dataset_identity import (
    REPORT_DATASET_PATH,
    TASK_DATASET_PATH,
    dataset_array,
    dataset_option_names,
    report_dataset,
)
from autoeval.catalog.datasets import read_manifest, storage
from autoeval.catalog.models import BenchmarkBaseline
from autoeval.evaluation.models import EvaluationReport
from autoeval.identity.guards import (
    Principal,
    creator_condition,
    owner_condition,
    owner_login,
    require_admin,
    require_user,
)
from autoeval.infrastructure.audit import record_audit
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.infrastructure.responses import (
    Envelope,
    ListFilters,
    TotalPageEnvelope,
)
from autoeval.reporting.report_integrity import verified_report_body, verify_report_body_sync
from autoeval.reporting.report_view import ACCURACY_DATASETS, report_data, report_task_type
from autoeval.reporting.subtask_reviews import (
    apply_subtask_review,
    canonical_dataset_name,
    review_key,
    section_repeat,
    subtask_review_data,
    subtask_review_entries,
    subtask_review_status,
)

router = APIRouter(prefix="/api/autoeval/v1/reports", tags=["reports"])

# 审核与撤销是治理操作：仅管理员可执行（矩阵约定），普通用户对报告只读
ADMIN_GUARD = Depends(require_admin)
USER_GUARD = Depends(require_user)


class ReportView(BaseModel):
    task_type: Literal["accuracy", "performance", "other"]
    dataset_concurrency: int | None = None
    dataset_results: list[dict] | None = None
    id: str
    run_id: str
    execution_kind: str
    created_at: str
    updated_at: str
    created_by: str
    created_by_name: str
    validity: str
    evidence_status: str
    summary: dict
    dataset_key: str
    sha256: str
    snapshot_sha256: str
    run_mode: str | None
    remote_model: Any
    config_version_id: Any = None
    manifest_id: Any = None
    nomination_conditions: dict
    execution_origin: str
    gate_status: str
    analysis_status: str
    analysis_id: str | None
    baseline_comparison: dict
    review_status: str
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    review_note: str | None = None
    subtask_reviews: list[dict] | None = None
    subtask_review_targets: list[dict] | None = None


class ReviewInput(BaseModel):
    decision: Literal["approve", "revoke"]
    note: str | None = Field(default=None, max_length=1000)
    dataset_key: str | None = Field(default=None, max_length=128)
    repeat_index: int | None = Field(default=None, ge=1, le=10)


def task_type_expression(frozen):
    children = frozen["inputs"]["tasks"]
    tasks = case(
        (func.jsonb_typeof(children) == "array", children), else_=literal_column("'[]'::jsonb")
    )
    item = func.jsonb_array_elements(tasks).table_valued("value").alias("task")
    child = cast(item.c.value, JSONB)

    def all_in(field, values):
        return ~select(1).select_from(item).where(func.coalesce(field, "").notin_(values)).exists()

    return case(
        (frozen["task_type"].astext.in_(["performance", "accuracy"]), frozen["task_type"].astext),
        (frozen.has_key("task_type"), "other"),
        (func.jsonb_typeof(children).notin_(["array", "null"]), "other"),
        (
            func.jsonb_array_length(tasks) > 0,
            case(
                (
                    all_in(
                        child["compilation"]["config"]["subcommand"].astext, ["agentx", "llm_perf"]
                    ),
                    "performance",
                ),
                (all_in(child["dataset"].astext, ACCURACY_DATASETS), "accuracy"),
                else_="other",
            ),
        ),
        (frozen["dataset_key"].astext.in_(ACCURACY_DATASETS), "accuracy"),
        else_="other",
    )


class ReportFilters(ListFilters):
    models: list[str]
    analysis_statuses: list[str]


def report_result_datasets():
    """报告归档摘要中的子数据集名称展开。"""
    return dataset_array(EvaluationReport.summary["dataset_results"])


SAMPLE_ID_PATH = literal_column("'$[*].sample_id'::jsonpath")
NON_DIAMOND_SAMPLE_PATH = literal_column(
    "'$[*].sample_id ? (@ == null || !(@ like_regex \"^gpqa_diamond:\"))'::jsonpath"
)
MISSING_RESULT_NAME_PATH = literal_column(
    "'$.dataset_results[*] ? (!(exists (@.dataset_key)) || @.dataset_key == null"
    " || @.dataset_key == \"\")'::jsonpath"
)


def snapshot_samples():
    """报告样本：顶层 samples 为空且只有一个任务时取该任务的样本。"""
    body = RunSnapshot.canonical_body
    top = dataset_array(body["samples"])
    return case(
        (
            func.jsonb_array_length(top) == 0,
            dataset_array(body["inputs"]["tasks"][0]["samples"]),
        ),
        else_=top,
    )


def derived_report_dataset():
    """历史报告在列表中的显示名，复用 report_dataset() 的样本前缀推导规则。

    归档摘要缺失或含空名称且快照带 parameters 时，列表使用推导名，
    数据集选项与筛选条件需跟随同一名称，否则按显示名选不到该报告。
    """
    body = RunSnapshot.canonical_body
    samples = snapshot_samples()
    diamond = and_(
        func.jsonb_array_length(samples) > 0,
        func.jsonb_array_length(func.jsonb_path_query_array(samples, SAMPLE_ID_PATH))
        == func.jsonb_array_length(samples),
        ~func.jsonb_path_exists(samples, NON_DIAMOND_SAMPLE_PATH),
    )
    name = case(
        (
            body["dataset_key"].astext.in_(("AutomationBench", "MMMU-Pro", "DeepSWE")),
            body["dataset_key"].astext,
        ),
        (diamond, "GPQA-Diamond"),
        else_="GPQA",
    )
    missing = and_(
        body.has_key("parameters"),
        or_(
            func.jsonb_array_length(report_result_datasets()) == 0,
            func.jsonb_path_exists(EvaluationReport.summary, MISSING_RESULT_NAME_PATH),
        ),
    )
    return case((missing, name), else_=None)


def report_dataset_condition(dataset: str):
    """按数据集名称筛选：匹配归档摘要、冻结任务、根数据集标识与历史推导名。"""
    result_item = (
        func.jsonb_array_elements(report_result_datasets())
        .table_valued("value")
        .alias("dataset_result")
    )
    result_name = cast(result_item.c.value, JSONB)["dataset_key"].astext
    task_item = (
        func.jsonb_array_elements(dataset_array(RunSnapshot.canonical_body["inputs"]["tasks"]))
        .table_valued("value")
        .alias("dataset_task")
    )
    task_name = cast(task_item.c.value, JSONB)["dataset"].astext
    return or_(
        RunSnapshot.canonical_body["dataset_key"].astext == dataset,
        select(1).select_from(result_item).where(result_name == dataset).exists(),
        select(1).select_from(task_item).where(task_name == dataset).exists(),
        derived_report_dataset() == dataset,
    )


class ReportPage(TotalPageEnvelope[ReportView]):
    filters: ReportFilters


async def catalog_evidence(settings, rows):
    if not rows:
        return []
    try:
        client = await anyio.to_thread.run_sync(storage, settings)
    except (BotoCoreError, ClientError):
        return [("unavailable", None)] * len(rows)
    except ValueError:
        return [("invalid", None)] * len(rows)

    # The task group joins every reader before the shared connection pool closes.
    results = [None] * len(rows)
    capacity = asyncio.Semaphore(8)

    async def check(index, row):
        async with capacity:
            results[index] = await anyio.to_thread.run_sync(
                partial(
                    verify_report_body_sync,
                    settings,
                    *row[:3],
                    client=client,
                    verify_case_evidence=False,
                )
            )

    with closing(client):
        async with anyio.create_task_group() as group:
            for index, row in enumerate(rows):
                group.start_soon(check, index, row)
    return results


@router.get("", response_model=ReportPage)
async def catalog(
    request: Request,
    offset: int = 0,
    limit: int = 20,
    summary_only: bool = False,
    evidence_check: Literal["live", "deferred"] = "live",
    model: str | None = None,
    analysis_status: str | None = None,
    query: str | None = None,
    review_status: str | None = None,
    task_type: Literal["accuracy", "performance", "other"] | None = None,
    mine: bool = False,
    creator: Annotated[str | None, Query(max_length=256, description="创建人登录名")] = None,
    dataset: Annotated[str | None, Query(max_length=128, description="数据集名称")] = None,
    principal: Principal = USER_GUARD,
):

    if evidence_check == "deferred" and not summary_only:
        raise HTTPException(422, "evidence_check=deferred requires summary_only=true")
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    if review_status is not None and review_status not in {"pending", "approved", "revoked"}:
        raise HTTPException(422, "Invalid review status")

    try:
        async with request.app.state.sessions() as session:
            model_name = RunSnapshot.canonical_body["remote_model"].astext
            status = func.coalesce(
                ReportAnalysis.state, analysis_status_for(None, request.app.state.settings)
            )
            catalog_query = (
                select(EvaluationReport, EvaluationRun, RunSnapshot, ReportAnalysis)
                .select_from(EvaluationReport)
                .join(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
                .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
                .outerjoin(ReportAnalysis, ReportAnalysis.report_id == EvaluationReport.id)
                .where(
                    EvaluationRun.trigger_scope.in_(
                        ["local-operator:evaluation", "local-operator:orchestration"]
                    ),
                    EvaluationReport.is_current,
                    EvaluationReport.execution_origin == "real",
                )
            )
            if review_status:
                catalog_query = catalog_query.where(EvaluationReport.review_status == review_status)
            if mine:
                catalog_query = catalog_query.where(
                    owner_condition(EvaluationRun.created_by, principal)
                )
            if task_type:
                catalog_query = catalog_query.where(
                    task_type_expression(RunSnapshot.canonical_body) == task_type
                )
            options = (await session.execute(
                catalog_query.with_only_columns(model_name, status).distinct()
            )).all()
            if model:
                catalog_query = catalog_query.where(model_name == model)
            if analysis_status:
                catalog_query = catalog_query.where(status == analysis_status)
            if query:
                searchable = func.concat_ws(
                    " ", cast(EvaluationReport.id, String), cast(EvaluationRun.id, String), model_name
                )
                catalog_query = catalog_query.where(searchable.icontains(query, autoescape=True))
            # 创建人与数据集选项跟随已应用的模型、分析状态与搜索条件，但不包含自身筛选。
            creator_rows = (await session.execute(
                catalog_query.with_only_columns(EvaluationRun.created_by).distinct()
            )).scalars()
            dataset_rows = (await session.execute(
                catalog_query.with_only_columns(
                    cast(
                        func.jsonb_path_query_array(
                            report_result_datasets(), REPORT_DATASET_PATH
                        ),
                        String,
                    ),
                    cast(
                        func.jsonb_path_query_array(
                            dataset_array(RunSnapshot.canonical_body["inputs"]["tasks"]),
                            TASK_DATASET_PATH,
                        ),
                        String,
                    ),
                    RunSnapshot.canonical_body["dataset_key"].astext,
                    derived_report_dataset(),
                ).distinct()
            )).all()
            filters = {
                "creators": sorted({owner_login(value) for value in creator_rows if value}),
                "datasets": dataset_option_names(dataset_rows),
            }
            if creator:
                catalog_query = catalog_query.where(
                    creator_condition(EvaluationRun.created_by, creator)
                )
            if dataset:
                catalog_query = catalog_query.where(report_dataset_condition(dataset))
            total = await session.scalar(catalog_query.with_only_columns(func.count()))
            selected = (await session.execute(
                catalog_query.order_by(EvaluationReport.created_at.desc(), EvaluationReport.id.desc())
                .offset(offset).limit(limit)
            )).all()
            baselines = (await session.scalars(select(BenchmarkBaseline))).all()

        if evidence_check == "deferred":
            evidence = [("not_checked", None)] * len(selected)
            request.state.report_validation_ms = 0
        else:
            started = perf_counter()
            evidence = await catalog_evidence(request.app.state.settings, selected)
            request.state.report_validation_ms = (perf_counter() - started) * 1000
        data = []
        for row, (status, body) in zip(selected, evidence, strict=True):
            job = row[3]
            item = report_data(
                *row[:3],
                baselines,
                analysis_status=analysis_status_for(
                    job,
                    request.app.state.settings,
                    execution_origin=row[0].execution_origin,
                ),
                analysis_id=job.id if job else None,
                evidence_status=status,
            )
            if evidence_check == "deferred":
                item["dataset_key"] = archived_dataset_label(
                    row[0].summary, row[2].canonical_body, item["dataset_key"]
                )
            else:
                attach_datasets(item, body, baselines, summary_only=summary_only)
            data.append(item)

    except SQLAlchemyError as exc:
        raise HTTPException(503, "Report catalog unavailable") from exc

    return {
        "data": data,
        "total": total,
        "filters": {
            **filters,
            "models": sorted({name for name, _ in options if name}),
            "analysis_statuses": sorted({state for _, state in options}),
        },
        "next_offset": offset + limit if offset + limit < total else None,
        "request_id": request.state.request_id,
    }


@router.get("/{report_id}", response_model=Envelope[ReportView])
async def detail(report_id: uuid.UUID, request: Request):

    try:
        async with request.app.state.sessions() as session:
            row = (
                await session.execute(
                    select(EvaluationReport, EvaluationRun, RunSnapshot)
                    .join(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
                    .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
                    .where(
                        EvaluationReport.id == report_id,
                        or_(
                            and_(
                                EvaluationRun.trigger_scope.in_(
                                    ["local-operator:evaluation", "local-operator:orchestration"]
                                ),
                                EvaluationReport.execution_origin == "real",
                            ),
                            and_(
                                EvaluationRun.trigger_scope == "local-operator:unified-fixture",
                                EvaluationReport.execution_origin == "simulation",
                                request.app.state.settings.environment in {"development", "test"},
                            ),
                        ),
                    )
                )
            ).one_or_none()

            if row is None:
                raise HTTPException(404, "Report not found")

            baselines = (await session.scalars(select(BenchmarkBaseline))).all()

            job = await session.scalar(
                select(ReportAnalysis).where(ReportAnalysis.report_id == report_id)
            )

            status, body = await verified_report_body(
                request.app.state.settings,
                *row,
                verify_performance_bytes=True,
                verify_case_evidence=False,
            )
            data = report_data(
                *row,
                baselines,
                analysis_status=analysis_status_for(
                    job,
                    request.app.state.settings,
                    execution_origin=row[0].execution_origin,
                ),
                analysis_id=job.id if job else None,
                evidence_status=status,
            )

            attach_datasets(data, body, baselines)

    except SQLAlchemyError as exc:
        raise HTTPException(503, "Report database unavailable") from exc

    return {"data": data, "request_id": request.state.request_id}


@router.get("/{report_id}/performance-csv")
async def performance_csv(report_id: uuid.UUID, path: str, request: Request):
    from pathlib import PurePosixPath
    from urllib.parse import quote

    from fastapi.responses import StreamingResponse

    from autoeval.reporting.performance import verified_csv

    # Apply the same catalog visibility and report integrity checks as the detail page.
    view = (await detail(report_id, request))["data"]
    if view["task_type"] != "performance" or view["evidence_status"] != "verified":
        raise HTTPException(409, "性能报告证据不可用")
    async with request.app.state.sessions() as session:
        report = await session.get(EvaluationReport, report_id)
        try:
            stream = await asyncio.to_thread(verified_csv, request.app.state.settings, report, path)
        except KeyError as exc:
            raise HTTPException(404, "该报告中没有指定 CSV") from exc
        except (BotoCoreError, ClientError, ValueError) as exc:
            raise HTTPException(409, "CSV 证据不可用") from exc

    def chunks():
        with stream:
            while chunk := stream.read(65536):
                yield chunk

    name = quote(PurePosixPath(path).name, safe="")
    return StreamingResponse(chunks(), media_type="text/csv", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + name,
    })


def _review_targets(row, snapshot, report_body=None):
    """列出报告的子任务审核目标，优先使用已验证报告体。"""
    from autoeval.reporting.badcases import report_sections, section_task

    targets = []
    if report_body is not None:
        for section in report_sections(row, snapshot, report_body):
            context = section.get("context") or {}
            dataset_key = section.get("dataset_key") or canonical_dataset_name(
                section_task(context).get("dataset")
                if section_task(context)
                else context.get("dataset_key")
            )
            targets.append(
                (
                    canonical_dataset_name(dataset_key),
                    section_repeat(section, section_task(context)),
                )
            )
    if not targets:
        summary = getattr(row, "summary", None)
        if isinstance(summary, dict):
            for item in summary.get("dataset_results") or []:
                if isinstance(item, dict) and item.get("dataset_key"):
                    targets.append(
                        (
                            canonical_dataset_name(item["dataset_key"]),
                            int(item.get("repeat_index", 1) or 1),
                        )
                    )
        for entry in subtask_review_entries(row):
            targets.append(
                (
                    canonical_dataset_name(entry["dataset_key"]),
                    int(entry.get("repeat_index", 1) or 1),
                )
            )
    if not targets:
        frozen = getattr(snapshot, "canonical_body", None) or {}
        tasks = (frozen.get("inputs") or {}).get("tasks") if isinstance(frozen, dict) else None
        if isinstance(tasks, list):
            for task in tasks:
                if isinstance(task, dict) and task.get("dataset"):
                    targets.append(
                        (
                            canonical_dataset_name(task["dataset"]),
                            int(task.get("repeat_index", 1) or 1),
                        )
                    )
        if not targets and isinstance(frozen, dict):
            identity = frozen.get("dataset_key") or report_dataset(frozen)
            targets.append((canonical_dataset_name(identity), 1))
    return list(dict.fromkeys(targets))


def review_response(row, request, target_dataset=None, target_repeat=None):
    data = review_data(row)
    if target_dataset is not None:
        data["subtask"] = {
            "dataset_key": target_dataset,
            "repeat_index": target_repeat,
            **subtask_review_data(row, target_dataset, target_repeat),
        }
    return {"data": data, "request_id": request.state.request_id}


@router.post("/{report_id}/review", response_model=Envelope[dict])
async def review(
    report_id: uuid.UUID,
    body: ReviewInput,
    request: Request,
    principal: Principal = ADMIN_GUARD,
):
    """按子任务审核报告历史来源；不修改报告证据本身。

    单子任务报告可沿用无 dataset_key 的旧调用；多子任务报告必须指定
    dataset_key 与 repeat_index，避免把整个大任务一次性录入/排除。
    """
    actor = f"{principal.provider}:{principal.login}"
    if body.decision == "approve" and body.note is not None:
        body = body.model_copy(update={"note": body.note.strip() or None})
    requested_dataset = (
        canonical_dataset_name(body.dataset_key) if body.dataset_key else None
    )
    requested_repeat = int(body.repeat_index or 1)
    try:
        async with request.app.state.sessions() as session, session.begin():
            row = await session.get(EvaluationReport, report_id, with_for_update=True)
            if row is None:
                raise HTTPException(404, "Report not found")
            run = await session.get(EvaluationRun, row.run_id)
            snapshot = await session.scalar(
                select(RunSnapshot).where(RunSnapshot.run_id == row.run_id)
            )
            if run is None or snapshot is None:
                raise HTTPException(409, "Report source is unavailable")
            if report_task_type(snapshot.canonical_body) == "performance":
                raise HTTPException(409, "性能报告不参与精度历史评审")

            targets = _review_targets(row, snapshot)
            full_target_keys = {
                review_key(dataset_key, repeat_index)
                for dataset_key, repeat_index in targets
            }
            multi_target = len(targets) > 1
            if multi_target and (
                requested_dataset is None or body.repeat_index is None
            ):
                raise HTTPException(
                    409,
                    "多子任务报告请按子任务审核（需要 dataset_key 和 repeat_index）",
                )
            if requested_dataset is not None:
                target_key = review_key(requested_dataset, requested_repeat)
                if target_key not in full_target_keys:
                    raise HTTPException(404, "Report subtask not found")
                target_dataset, target_repeat = requested_dataset, requested_repeat
            else:
                target_dataset, target_repeat = targets[0]
                if body.repeat_index is not None and body.repeat_index != target_repeat:
                    raise HTTPException(404, "Report subtask not found")

            previous = subtask_review_status(row, target_dataset, target_repeat)
            if body.decision == "approve":
                if previous == "approved":
                    return review_response(row, request, target_dataset, target_repeat)
                if (
                    row.execution_origin != "real"
                    or row.validity != "complete"
                    or run.state != "completed"
                ):
                    raise HTTPException(409, "Only complete real reports can be approved")
                status, report_body = await verified_report_body(
                    request.app.state.settings, row, run, snapshot, use_cache=False
                )
                if status != "verified":
                    reason = {
                        "missing": "报告归档缺失",
                        "invalid": "报告归档完整性校验失败",
                        "unavailable": "暂时无法读取报告归档，请稍后重试",
                    }
                    raise HTTPException(409, reason[status])
                verified_targets = _review_targets(row, snapshot, report_body)
                if verified_targets:
                    if len(verified_targets) > 1 and (
                        requested_dataset is None or body.repeat_index is None
                    ):
                        raise HTTPException(
                            409,
                            "多子任务报告请按子任务审核（需要 dataset_key 和 repeat_index）",
                        )
                    target_keys = {
                        review_key(dataset_key, repeat_index)
                        for dataset_key, repeat_index in verified_targets
                    }
                    if requested_dataset is not None and target_key not in target_keys:
                        raise HTTPException(404, "Report subtask not found")
                    targets = verified_targets
                    if requested_dataset is None:
                        target_dataset, target_repeat = targets[0]
                target_key = review_key(target_dataset, target_repeat)
                previous = subtask_review_status(row, target_dataset, target_repeat)
                if previous == "approved":
                    return review_response(row, request, target_dataset, target_repeat)
                apply_subtask_review(
                    row,
                    [review_key(ds, repeat) for ds, repeat in targets],
                    target_key,
                    decision="approve",
                    actor=actor,
                    note=body.note,
                    occurred_at=datetime.now(UTC),
                )
                action = "report.review.approve"
                outcome = "approved"
            else:
                if previous == "revoked":
                    return review_response(row, request, target_dataset, target_repeat)
                if previous not in {"pending", "approved"}:
                    raise HTTPException(409, "Only pending or approved reports can be revoked")
                apply_subtask_review(
                    row,
                    [review_key(ds, repeat) for ds, repeat in targets],
                    review_key(target_dataset, target_repeat),
                    decision="revoke",
                    actor=actor,
                    note=body.note,
                    occurred_at=datetime.now(UTC),
                )
                action = "report.review.revoke"
                outcome = "revoked"
            record_audit(
                session,
                action=action,
                resource_id=str(row.id),
                run_id=row.run_id,
                outcome=outcome,
                request_id=request.state.request_id,
                details={
                    "previous": previous,
                    "dataset_key": target_dataset,
                    "repeat_index": target_repeat,
                    "note": body.note,
                },
                resource_type="evaluation_report",
                actor=actor,
            )
            return review_response(row, request, target_dataset, target_repeat)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Report review database unavailable") from exc


def review_data(row):
    return {
        "id": str(row.id),
        "run_id": str(row.run_id),
        "review_status": row.review_status,
        "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "review_note": row.review_note,
        "subtask_reviews": subtask_review_entries(row),
    }


@router.get("/{report_id}/evidence", response_model=Envelope[dict])
async def evidence(report_id: uuid.UUID, request: Request):

    try:
        async with request.app.state.sessions() as session:
            row = await session.scalar(
                select(EvaluationReport)
                .join(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
                .where(
                    EvaluationReport.id == report_id,
                    EvaluationRun.trigger_scope.in_(
                        ["local-operator:evaluation", "local-operator:orchestration"]
                    ),
                    EvaluationReport.execution_origin == "real",
                )
            )

            if row is None:
                raise HTTPException(404, "Report not found")

            data = await asyncio.to_thread(read_manifest, request.app.state.settings, row)

    except SQLAlchemyError as exc:
        raise HTTPException(503, "Report database unavailable") from exc

    except (BotoCoreError, ClientError, ValueError) as exc:
        raise HTTPException(503, "Report evidence unavailable or integrity check failed") from exc

    return {"data": data, "request_id": request.state.request_id}


def grouped_dataset_names(labels):
    return ", ".join(
        name if count == 1 else f"{name} × {count}" for name, count in Counter(labels).items()
    )


def archived_dataset_label(summary, snapshot, fallback):
    labels = [d.get("dataset_key") for d in summary.get("dataset_results") or []]
    if not labels or not all(labels):
        if "parameters" in snapshot:
            # Legacy single-dataset reports derive the variant from frozen sample IDs.
            return fallback
        tasks = (snapshot.get("inputs") or {}).get("tasks") or []
        labels = [task.get("dataset") for task in tasks]
    if labels and all(isinstance(label, str) and label for label in labels):
        return grouped_dataset_names(labels)
    return snapshot.get("dataset_key") or fallback


def attach_datasets(data, body, baselines, *, summary_only=False):
    if body is None or body.get("schema_version") != "task-report.v2":
        return

    data["dataset_key"] = grouped_dataset_names(d["dataset_key"] for d in body["datasets"])
    if summary_only:
        return

    data["dataset_results"] = [
        {
            **d,
            "evidence_status": "verified" if d["archive"] else "missing",
            "baseline_comparison": compare_baseline(d["summary"], d["context"], baselines),
            "nomination_dataset": report_dataset(d["context"]),
            "nomination_conditions": {
                **d["context"]["parameters"],
                "manifest_sha256": d["context"]["manifest_sha256"],
                "tool_revision": d["context"]["tool"]["revision"],
            },
        }
        for d in body["datasets"]
    ]
