"""One public task contract; workflow and historical snapshot formats stay private."""

import uuid
from typing import Annotated, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from sqlalchemy import String, case, cast, func, or_, select

from autoeval.evaluation.configuration_review import (
    DatasetConfigDetail,
    ExecutionBinding,
    FrozenConfigurationReview,
    RoundDatasetConfig,
    configuration_review,
    dataset_selection,
    generation_fields,
    public_parameters,
)
from autoeval.evaluation.execution_outcomes import public_outcome
from autoeval.evaluation.models import EvaluationReport, ExecutionRound, ExecutionShard
from autoeval.evaluation.orchestration import child_view
from autoeval.evaluation.repetitions import repetition_fields, section_key
from autoeval.evaluation.reply_quality import (
    QualityView,
    ReplyPage,
    jobs_by_round,
    overview,
    quality_rows,
)
from autoeval.evaluation.resume_preview import preview_scope
from autoeval.evaluation.resume_submission import submit_follow_up
from autoeval.evaluation.sample_progress import planned_sample_count, with_terminal_progress
from autoeval.evaluation.service import (
    evaluation_retry_cleanup,
    evaluation_run_detail,
    evaluation_run_report,
    load_execution_jobs,
    planned_run_detail,
    planned_run_report,
)
from autoeval.evaluation.submission import submit_planned_run
from autoeval.identity.guards import (
    Principal,
    actor_label,
    owner_condition,
    owner_login,
    require_user,
)
from autoeval.infrastructure.models import EvaluationRun, RunEvent, RunSnapshot
from autoeval.infrastructure.responses import (
    Accepted,
    Envelope,
    SubmittedRun,
    TaskListEnvelope,
    TotalPageEnvelope,
    envelope,
)
from autoeval.planning.schemas import PerformanceTask, PlanInput, ResourceRef, TaskInput
from autoeval.reporting.case_history import CaseExecutionItem, attempt_items
from autoeval.reporting.models import CaseExecutionRecord


class TaskSelection(TaskInput):
    concurrency: int | None = Field(default=None, ge=1, le=256)


class SubmitTask(ResourceRef):
    resource_kind: Literal["customer_ssh"]
    resource_ids: list[uuid.UUID] = Field(default_factory=list, max_length=16)
    ignore_budget: bool = Field(default=False, strict=True)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        value = handler(self)
        if not self.resource_ids:
            value.pop("resource_ids", None)
        if not self.ignore_budget:
            value.pop("ignore_budget", None)
        return value

    target_id: uuid.UUID
    tasks: list[TaskSelection] = Field(min_length=1, max_length=4)
    dataset_concurrency: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def unique_selection(self):
        if self.resource_ids and (
            self.resource_id not in self.resource_ids
            or len(set(self.resource_ids)) != len(self.resource_ids)
        ):
            raise ValueError("Resource pool must be unique and contain the primary resource")
        if len({t.task_id for t in self.tasks}) != len(self.tasks) or len(
            {t.dataset for t in self.tasks}
        ) != len(self.tasks):
            raise ValueError("Duplicate task or dataset")
        return self


class SubmittedTask(BaseModel):
    run_id: str
    state: str


class ExecutionConclusion(BaseModel):
    state: str
    expected_cases: int
    case_error_count: int


class TaskListItem(BaseModel):
    id: str
    state: str
    outcome: ExecutionConclusion | None = None
    created_at: str
    updated_at: str
    created_by: str
    created_by_name: str
    report_id: str | None
    remote_model: str | None
    resource_kind: str | None
    datasets: list[str]
    sample_count: int | None = Field(ge=0, description="任务冻结清单中的计划样本总数")
    follow_up_enabled: bool = False


router = APIRouter(prefix="/api/autoeval/v1/evaluation-tasks", tags=["evaluation tasks"])
USER_GUARD = Depends(require_user)
SCOPES = ["local-operator:evaluation", "local-operator:orchestration"]
READ_SCOPES = [*SCOPES, "local-operator:unified-fixture"]


class FollowUpConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_round: int = Field(ge=1)
    scope_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class CaseTarget(BaseModel):
    repeat_index: int | None = Field(default=None, ge=1, le=10, strict=True)
    model_config = ConfigDict(extra="forbid")
    dataset_key: str = Field(min_length=1, max_length=128)
    sample_id: str = Field(min_length=1, max_length=256)


class CaseRetryConfirmation(FollowUpConfirmation, CaseTarget):
    pass


class BatchCaseSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[CaseTarget] = Field(min_length=1)

    def canonical_target(self):
        identities = {(case.dataset_key, case.repeat_index or 0, case.sample_id): case
                      for case in self.cases}
        return {"cases": [identities[key].model_dump(exclude_none=True) for key in sorted(identities)]}


class BatchCaseConfirmation(FollowUpConfirmation, BatchCaseSelection):
    pass


class FollowUpSample(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    dataset_key: str
    sample_id: str
    sample_sha256: str
    has_attempts: bool
    category: str
    reason: str
    attempt_ids: tuple[str, ...]


class ReplayJob(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    job_round: int
    dataset: str
    tool_revision: str
    payload_sha256: str
    metered: bool


class FollowUpPreview(BaseModel):
    job: ReplayJob | None = None
    source_round: int
    operation: str
    target: dict[str, str | int]
    samples: list[FollowUpSample]
    blockers: list[str]
    warnings: list[str] = Field(default_factory=list)
    sample_count: int
    scope_sha256: str


class FollowUpAccepted(BaseModel):
    run_id: str
    round: int
    target: dict[str, str | int]


class BatchCasePreview(FollowUpPreview):
    target: BatchCaseSelection


class BatchCaseAccepted(FollowUpAccepted):
    target: BatchCaseSelection


async def follow_up_preview(run_id, request, operation, target):
    async with request.app.state.sessions() as session:
        run = await session.get(EvaluationRun, run_id)
        scope = await preview_scope(session, request.app.state.settings, run, operation, target)
    return envelope({**scope.selection, "scope_sha256": scope.scope_sha256}, request)


@router.get("/{run_id}/jobs/{job_id}/retry-preview", response_model=Envelope[FollowUpPreview])
async def job_retry_preview(run_id: uuid.UUID, job_id: uuid.UUID, request: Request):
    return await follow_up_preview(run_id, request, "job_retry", {"job_id": str(job_id)})


@router.post("/{run_id}/jobs/{job_id}/retry", status_code=202, response_model=Envelope[FollowUpAccepted])
async def retry_job(run_id: uuid.UUID, job_id: uuid.UUID, request: Request,
                    body: FollowUpConfirmation, idempotency_key: str = Header(min_length=1, max_length=256)):
    return await confirm_follow_up(run_id, request, body, idempotency_key, "job_retry", {"job_id": str(job_id)})


@router.get("/{run_id}/resume-preview", response_model=Envelope[FollowUpPreview])
async def resume_preview(run_id: uuid.UUID, request: Request):
    return await follow_up_preview(run_id, request, "resume", {})


@router.get("/{run_id}/case-retry-preview", response_model=Envelope[FollowUpPreview])
async def case_retry_preview(
    run_id: uuid.UUID,
    request: Request,
    dataset_key: str,
    sample_id: str,
    repeat_index: Annotated[int | None, Query(ge=1, le=10)] = None,
):
    target = {"dataset_key": dataset_key, "sample_id": sample_id}
    if repeat_index is not None:
        target["repeat_index"] = repeat_index
    return await follow_up_preview(run_id, request, "case_retry", target)


@router.post("/{run_id}/batch-case-retry-preview", response_model=Envelope[BatchCasePreview])
async def batch_case_preview(run_id: uuid.UUID, request: Request, body: BatchCaseSelection):
    return await follow_up_preview(run_id, request, "case_retry", body.canonical_target())


@router.post("/{run_id}/batch-case-retry", status_code=202, response_model=Envelope[BatchCaseAccepted])
async def batch_retry_cases(
    run_id: uuid.UUID, request: Request, body: BatchCaseConfirmation,
    idempotency_key: str = Header(min_length=1, max_length=256),
):
    return await confirm_follow_up(
        run_id, request, body, idempotency_key, "case_retry", body.canonical_target()
    )


async def confirm_follow_up(run_id, request, body, key, operation, target):
    settings = request.app.state.settings
    if not getattr(settings, "evaluation_follow_up_enabled", False):
        raise HTTPException(503, "Follow-up execution is unavailable")

    async def resolve_scope(session, run):
        scope = await preview_scope(session, settings, run, operation, target)
        if scope.selection["blockers"]:
            raise HTTPException(409, detail={"blockers": scope.selection["blockers"]})
        return scope

    async with request.app.state.sessions() as session, session.begin():
        round_row = await submit_follow_up(
            session,
            run_id,
            operation=operation,
            source_number=body.source_round,
            scope_sha256=body.scope_sha256,
            key=key,
            target=target,
            resolve_scope=resolve_scope,
        )
        result = {"run_id": str(run_id), "round": round_row.number, "target": target}
    return envelope(result, request)


@router.post("/{run_id}/resume", status_code=202, response_model=Envelope[FollowUpAccepted])
async def resume_task(
    run_id: uuid.UUID,
    request: Request,
    body: FollowUpConfirmation,
    idempotency_key: str = Header(min_length=1, max_length=256),
):
    return await confirm_follow_up(run_id, request, body, idempotency_key, "resume", {})


@router.post("/{run_id}/case-retry", status_code=202, response_model=Envelope[FollowUpAccepted])
async def retry_case(
    run_id: uuid.UUID,
    request: Request,
    body: CaseRetryConfirmation,
    idempotency_key: str = Header(min_length=1, max_length=256),
):
    target = body.model_dump(include={"dataset_key", "repeat_index", "sample_id"}, exclude_none=True)
    return await confirm_follow_up(run_id, request, body, idempotency_key, "case_retry", target)


@router.post("", status_code=202, response_model=Envelope[SubmittedRun])
async def submit(
    body: SubmitTask | PerformanceTask,
    request: Request,
    idempotency_key: str = Header(min_length=1, max_length=256),
    principal: Principal = USER_GUARD,
):
    # No Planner job/plan ID is accepted. Final parameters are validated and frozen normally.
    inputs = body if isinstance(body, PerformanceTask) else PlanInput(**body.model_dump(), recommend=False)
    data = await submit_planned_run(
        request.app.state.sessions,
        request.app.state.settings,
        inputs,
        None,
        idempotency_key,
        actor=actor_label(principal),
    )
    return envelope(data, request)


@router.get("", response_model=TaskListEnvelope[TaskListItem])
async def list_tasks(
    request: Request,
    offset: int = 0,
    limit: int = 50,
    state: Annotated[
        str | None,
        Query(description="任务状态，active 匹配进行中，completed_with_errors 匹配已完成且有异常 Case"),
    ] = None,
    resource_kind: str | None = None,
    query: str = "",
    include_test: bool = False,
    mine: bool = False,
    principal: Principal = USER_GUARD,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    body = RunSnapshot.canonical_body
    conditions = [EvaluationRun.trigger_scope.in_(READ_SCOPES if include_test else SCOPES)]
    if not include_test:
        conditions += [
            func.coalesce(body["execution_origin"].astext, "unverified") == "real",
            ~func.coalesce(body["remote_model"].astext, "").bool_op("~*")(
                "^(test|fixture|browser|simulation)([-_:]|$)"
            ),
            ~EvaluationRun.created_by.bool_op("~*")("^(test|fixture|browser)([-_:]|$)"),
        ]
    newer_round = (
        select(ExecutionRound.id)
        .where(
            ExecutionRound.run_id == EvaluationRun.id,
            ExecutionRound.number > EvaluationReport.execution_round,
        )
        .correlate(EvaluationRun, EvaluationReport)
        .exists()
    )
    task_outcome = case(
        (
            EvaluationRun.state.in_(["completed", "failed", "cancelled"]) & ~newer_round,
            EvaluationReport.execution_outcome["task"],
        )
    )
    visible_state = func.coalesce(task_outcome["state"].astext, EvaluationRun.state)
    if state == "completed_with_errors":
        conditions.extend(
            (visible_state == "completed", task_outcome["case_error_count"].as_integer() > 0)
        )
    elif state == "active":
        conditions.append(EvaluationRun.state.notin_(["completed", "failed", "cancelled"]))
    elif state:
        conditions.append(visible_state == state)
    if resource_kind:
        conditions.append(body["resource_kind"].astext == resource_kind)
    if query.strip():
        term = (
            "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        )
        conditions.append(
            or_(
                cast(EvaluationRun.id, String).ilike(term, escape="\\"),
                body["remote_model"].astext.ilike(term, escape="\\"),
            )
        )
    if mine:
        conditions.append(owner_condition(EvaluationRun.created_by, principal))
    updated_at = (
        select(func.max(RunEvent.created_at))
        .where(RunEvent.run_id == EvaluationRun.id)
        .correlate(EvaluationRun)
        .scalar_subquery()
    )
    async with request.app.state.sessions() as session:
        base = (
            select(
                EvaluationRun, RunSnapshot, EvaluationReport.id, updated_at, task_outcome, visible_state
            )
            .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
            .outerjoin(
                EvaluationReport,
                (EvaluationReport.run_id == EvaluationRun.id) & EvaluationReport.is_current,
            )
            .where(*conditions)
        )
        counts = (
            await session.execute(
                base.with_only_columns(visible_state, func.count()).group_by(visible_state)
            )
        ).all()
        statistics = {
            "total": sum(n for _, n in counts),
            "active": 0,
            "completed": 0,
            "failed_cancelled": 0,
        }
        for status, n in counts:
            statistics[
                "completed"
                if status == "completed"
                else "failed_cancelled"
                if status in {"failed", "cancelled"}
                else "active"
            ] += n
        rows = (
            await session.execute(
                base.order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        ).all()
        return {
            **envelope(
                [
                    {
                        "id": str(r.id),
                        "state": display_state,
                        "outcome": outcome,
                        "created_at": r.created_at.isoformat(),
                        "updated_at": (updated or r.created_at).isoformat(),
                        "created_by": r.created_by,
                        "created_by_name": owner_login(r.created_by),
                        "report_id": str(report_id) if report_id else None,
                        "remote_model": s.canonical_body.get("remote_model"),
                        "resource_kind": s.canonical_body.get("resource_kind"),
                        "sample_count": planned_sample_count(s.canonical_body),
                        "follow_up_enabled": (
                            s.schema_version == "planned-run.v1"
                            and not s.canonical_body.get("inputs", {}).get("performance")
                            and bool(s.canonical_body.get("inputs", {}).get("tasks"))
                            and getattr(
                                request.app.state.settings, "evaluation_follow_up_enabled", False
                            )
                        ),
                        "datasets": [
                            t["dataset"]
                            for t in s.canonical_body.get("inputs", {}).get("tasks", [])
                        ]
                        or [s.canonical_body.get("dataset_key", "GPQA")],
                    }
                    for r, s, report_id, updated, outcome, display_state in rows[:limit]
                ],
                request,
            ),
            "statistics": statistics,
            "next_offset": offset + limit if len(rows) > limit else None,
        }


class ExecutionEnvironmentView(BaseModel):
    resource_id: str
    host: str | None
    tool: str
    revision: str
    container_id: str | None
    state: str
    host_output_path: str | None = Field(default=None, description="经核验的测评机原始输出绝对路径")


class JobEnvironmentView(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    round: int
    job_id: str
    dataset: str
    environment: ExecutionEnvironmentView


class TaskEnvironmentFields(BaseModel):
    model_config = ConfigDict(extra="allow")
    job_environments: list[JobEnvironmentView] = Field(default_factory=list)
    outcome: ExecutionConclusion | None = None


class TaskDatasetView(BaseModel):
    repeat_index: int = 1
    repeat_count: int = 1
    model_config = ConfigDict(extra="allow")
    state: str
    outcome: ExecutionConclusion | None = None


class TaskDetailView(TaskEnvironmentFields):
    configuration_review: FrozenConfigurationReview | None = None
    job_retry_enabled: bool = False
    single_error_case: CaseTarget | None = None
    datasets: list[TaskDatasetView] = Field(default_factory=list)


class TaskRoundsView(BaseModel):
    rounds: list[TaskEnvironmentFields]


@router.get(
    "/{run_id}", response_model=Envelope[TaskDetailView], response_model_exclude_unset=True
)
async def task_detail(run_id: uuid.UUID, request: Request, include_tool_parameters: bool = True):
    sessions = request.app.state.sessions
    async with sessions() as session:
        row = await session.get(EvaluationRun, run_id)
        if not row or row.trigger_scope not in READ_SCOPES:
            raise HTTPException(404, "Evaluation task not found")
        scope = row.trigger_scope
    data = await evaluation_run_detail(sessions, request.app.state.settings, run_id)
    if scope == "local-operator:orchestration":
        data["follow_up_enabled"] = getattr(
            request.app.state.settings, "evaluation_follow_up_enabled", False
        )
        data["job_retry_enabled"] = data["follow_up_enabled"]
        extra = await planned_run_detail(sessions, run_id)
        data.update(
            datasets=extra["datasets"],
            estimate=extra["estimate"],
            dataset_report=extra["report"],
            job_environments=extra["job_environments"],
        )
        async with sessions() as session:
            frozen = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
            tasks = frozen.canonical_body.get("inputs", {}).get("tasks", [])
            if frozen.canonical_body.get("task_type") == "performance":
                data["follow_up_enabled"] = False
                current = await session.scalar(select(ExecutionRound).where(
                    ExecutionRound.run_id == run_id).order_by(ExecutionRound.number.desc()).limit(1))
                data["current_round"] = current.number if current else 1
                if current:
                    shards = await session.scalars(select(ExecutionShard).where(
                        ExecutionShard.round_id == current.id).order_by(ExecutionShard.position))
                    data["datasets"] = [child_view(shard) for shard in shards]
            else:
                await project_follow_up_detail(session, run_id, data, tasks)
            data["snapshot"]["dataset_configurations"] = [
                {
                    **{
                        k: t.get(k)
                        for k in (
                            "dataset",
                            "compilation_id",
                            "manifest_id",
                            "manifest_sha256",
                            "concurrency",
                            "tool",
                        )
                    },
                    **repetition_fields(t),
                    "config": public_parameters(t.get("compilation", {}).get("config"))
                    if include_tool_parameters or frozen.canonical_body.get("task_type") == "performance"
                    else {"subcommand": (t.get("compilation", {}).get("config") or {}).get("subcommand")},
                }
                for t in tasks
            ]
    else:
        snap = data.get("snapshot") or {}
        data["datasets"] = [
            {
                "id": str(run_id),
                "dataset": snap.get("dataset_key", "GPQA"),
                "state": data["state"],
                "summary": (data.get("report") or {}).get("summary"),
                "actual_duration_sec": None,
                "started_at": None,
                "finished_at": None,
            }
        ]
    return envelope(data, request)


async def project_follow_up_detail(session, run_id, data, tasks):
    current = await session.scalar(
        select(ExecutionRound)
        .where(ExecutionRound.run_id == run_id)
        .order_by(ExecutionRound.number.desc())
        .limit(1)
    )
    report = await session.scalar(
        select(EvaluationReport).where(
            EvaluationReport.run_id == run_id,
            EvaluationReport.is_current,
        )
    )
    if current is not None and report is not None and report.execution_round != current.number:
        report = None
    terminal = data["state"] in {"completed", "failed", "cancelled"}
    outcome = getattr(report, "execution_outcome", None) if terminal else None
    if outcome:
        data["outcome"] = outcome["task"]
        data["state"] = outcome["task"]["state"]
        if outcome["task"]["case_error_count"] == 1:
            data["single_error_case"] = next(
                {"dataset_key": task["dataset"], "sample_id": sample,
                 **({"repeat_index": task["repeat_index"]} if "repeat_index" in task else {})}
                for task in tasks
                for dataset in [outcome["datasets"].get(section_key(task), {"errors": {}})]
                for sample in dataset["errors"]
            )
    summaries = {
        section_key(dataset): dataset["summary"]
        for dataset in (report.summary.get("dataset_results", []) if report else [])
    }
    original = {dataset["task_id"]: dataset for dataset in data["datasets"]}
    data["datasets"] = [original[task["task_id"]] for task in tasks if task["task_id"] in original]

    def project_summary(task):
        name = section_key(task)
        dataset = original.get(task["task_id"])
        if dataset is None:
            return
        result = outcome["datasets"].get(name) if outcome else None
        if result:
            dataset["outcome"] = public_outcome(result)
            dataset["state"] = result["state"]
        if name not in summaries:
            return
        previous = dataset.get("summary") or {}
        if current and result and result["state"] == "succeeded":
            previous = {}
        summary = {
            key: previous[key]
            for key in ("diagnostic", "reason", "tool_exit_code")
            if key in previous
        }
        summary.update(summaries[name])
        dataset["summary"] = with_terminal_progress(summary, len(task["samples"]))
        if result and result.get("diagnostic"):
            dataset["summary"]["diagnostic"] = result["diagnostic"]
        if current is not None and not result:
            dataset["state"] = (
                "succeeded"
                if summary["validity"] == "complete"
                else ("cancelled" if data["state"] == "cancelled" else "failed")
            )

    if current is None:
        for task in tasks:
            project_summary(task)
        return
    data["current_round"] = current.number
    shards = list(
        await session.scalars(
            select(ExecutionShard)
            .where(ExecutionShard.round_id == current.id)
            .order_by(ExecutionShard.position)
        )
    )
    for task in tasks:
        name = section_key(task)
        dataset = original.get(task["task_id"])
        if dataset is None:
            continue
        if name in summaries or (outcome and name in outcome["datasets"]):
            project_summary(task)
            continue
        children = [shard for shard in shards if shard.task_id == task["task_id"]]
        if not children and current.operation != "resume":
            continue
        reused = sum(
            section_key(sample) == name and sample["category"] == "reusable"
            for sample in current.selection["samples"]
            if current.operation == "resume"
        )
        dataset["state"] = next(
            (
                state
                for state in (
                    "unresolved",
                    "running",
                    "submitting",
                    "pending",
                    "failed",
                    "cancelled",
                )
                if any(shard.state == state for shard in children)
            ),
            "succeeded",
        )
        dataset["summary"] = {
            "expected_cases": len(task["samples"]),
            "observed_cases": reused
            + sum((shard.summary or {}).get("observed_cases", 0) for shard in children),
            "reused_cases": reused,
        }
    if report:
        data["dataset_report"] = {"round": current.number, "report_id": str(report.id)}


@router.get("/{run_id}/rounds", response_model=Envelope[TaskRoundsView], response_model_exclude_unset=True)
async def task_rounds(run_id: uuid.UUID, request: Request):
    async with request.app.state.sessions() as session:
        run = await session.get(EvaluationRun, run_id)
        if not run or run.trigger_scope != "local-operator:orchestration":
            raise HTTPException(404, "Evaluation task not found")
        rounds = list(
            await session.scalars(
                select(ExecutionRound)
                .where(ExecutionRound.run_id == run_id)
                .order_by(ExecutionRound.number)
            )
        )
        reports = {}
        outcomes = {}
        for report in await session.scalars(
            select(EvaluationReport)
            .where(EvaluationReport.run_id == run_id)
            .order_by(EvaluationReport.version)
        ):
            if report.execution_round not in reports or report.is_current:
                reports[report.execution_round] = str(report.id)
                if report.execution_outcome:
                    outcomes[report.execution_round] = report.execution_outcome["round"]
                else:
                    outcomes.pop(report.execution_round, None)
        shards = {}
        if rounds:
            for shard in await session.scalars(
                select(ExecutionShard)
                .where(ExecutionShard.round_id.in_([r.id for r in rounds]))
                .order_by(ExecutionShard.position)
            ):
                shards.setdefault(shard.round_id, []).append(child_view(shard))
        first_state = run.state
        first_cancel = run.cancel_requested_at
        if rounds:
            event = await session.scalar(
                select(RunEvent)
                .where(RunEvent.run_id == run_id, RunEvent.type == "follow_up_queued")
                .order_by(RunEvent.seq)
                .limit(1)
            )
            first_state = event.body.get("source_state") if event else None
            first_cancel = event.body.get("source_cancel_requested_at") if event else None
        data = [
            {
                "number": 1,
                "operation": "initial",
                "state": first_state,
                "cancel_requested_at": first_cancel,
                "report_id": reports.get(1),
            }
        ]
        data.extend(
            {
                "number": row.number,
                "operation": row.operation,
                "state": row.state,
                "target": row.selection.get("target"),
                "cancel_requested_at": row.cancel_requested_at,
                "cancelled_at": row.cancelled_at,
                "report_id": reports.get(row.number),
                "shards": shards.get(row.id, []),
            }
            for row in rounds
        )
        _, jobs = await load_execution_jobs(session, run_id)
        for item in data:
            # Legacy clients expect an explicit null even when repeat fields are omitted.
            item["outcome"] = outcomes.get(item["number"])
            if item["outcome"] is not None:
                item["state"] = item["outcome"]["state"]
            item["job_environments"] = [job for job in jobs if job["round"] == item["number"]]
    return envelope({"rounds": data}, request)


@router.get("/{run_id}/report", response_model=Envelope[dict])
async def task_report(run_id: uuid.UUID, request: Request):
    sessions = request.app.state.sessions
    async with sessions() as session:
        row = await session.get(EvaluationRun, run_id)
        if not row or row.trigger_scope not in READ_SCOPES:
            raise HTTPException(404, "Evaluation task not found")
        formal = await session.scalar(
            select(EvaluationReport).where(
                EvaluationReport.run_id == run_id, EvaluationReport.is_current
            )
        )
        if formal:
            if formal.version > 1:
                from autoeval.reporting.report_integrity import verified_report_body

                snapshot = await session.scalar(
                    select(RunSnapshot).where(RunSnapshot.run_id == run_id)
                )
                status, body = await verified_report_body(
                    request.app.state.settings, formal, row, snapshot, use_cache=False
                )
                if status != "verified":
                    raise HTTPException(
                        503, "Report evidence unavailable or integrity check failed"
                    )
                return envelope(body, request)
            import asyncio

            from autoeval.catalog.datasets import read_manifest

            try:
                return envelope(
                    await asyncio.to_thread(read_manifest, request.app.state.settings, formal),
                    request,
                )
            except (BotoCoreError, ClientError, ValueError) as exc:
                raise HTTPException(
                    503, "Report evidence unavailable or integrity check failed"
                ) from exc
        grouped = row.trigger_scope == "local-operator:orchestration"
    try:
        data = (
            await planned_run_report(sessions, request.app.state.settings, run_id)
            if grouped
            else await evaluation_run_report(sessions, request.app.state.settings, run_id)
        )
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(503, "Report evidence unavailable or integrity check failed") from exc
    return envelope(data, request)


@router.post("/{run_id}/cancel", status_code=202, response_model=Envelope[Accepted])
async def cancel_task(run_id: uuid.UUID, request: Request):
    from datetime import UTC, datetime

    async with request.app.state.sessions() as session, session.begin():
        row = await session.get(EvaluationRun, run_id, with_for_update=True)
        if not row or row.trigger_scope not in SCOPES:
            raise HTTPException(404, "Evaluation task not found")
        accepted = row.state not in {"completed", "failed", "cancelled"}
        if accepted and row.cancel_requested_at is None:
            row.cancel_requested_at = datetime.now(UTC)
            current_round = await session.scalar(
                select(ExecutionRound)
                .where(ExecutionRound.run_id == run_id)
                .order_by(ExecutionRound.number.desc())
                .limit(1)
            )
            if current_round is not None:
                current_round.cancel_requested_at = row.cancel_requested_at
        return envelope({"accepted": accepted}, request)


@router.post("/{run_id}/cleanup", status_code=202, response_model=Envelope[Accepted])
async def cleanup_task(run_id: uuid.UUID, request: Request):
    data = await evaluation_retry_cleanup(
        request.app.state.sessions, request.app.state.settings, run_id
    )
    return envelope(data, request)


@router.get("/{run_id}/budget", response_model=Envelope[dict])
async def task_budget(run_id: uuid.UUID, request: Request):
    from autoeval.billing.models import BudgetAccount, BudgetRequest

    async with request.app.state.sessions() as db:
        run = await db.get(EvaluationRun, run_id)
        if run is None or run.trigger_scope not in SCOPES:
            raise HTTPException(404, "Evaluation task not found")
        snapshot = await db.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        frozen = snapshot.canonical_body.get("model_budget") if snapshot else None
        if not frozen:
            return envelope({"state": "not_configured"}, request)
        if frozen.get("mode") == "ignored":
            return envelope(
                {
                    "state": "ignored",
                    "limits_applied": False,
                    "acknowledged_at": frozen["acknowledged_at"],
                    "execution_deadline": frozen["execution_deadline"],
                },
                request,
            )
        account = await db.get(BudgetAccount, uuid.UUID(frozen["budget_id"]))
        if account is None:
            raise HTTPException(409, "Frozen budget account missing")
        unresolved = await db.scalar(
            select(func.count())
            .select_from(BudgetRequest)
            .where(BudgetRequest.budget_id == account.id, BudgetRequest.state == "unresolved")
        )
        return envelope(
            {
                "budget_id": str(account.id),
                "currency": account.currency,
                "total_limit": str(account.total_limit),
                "evaluation_limit": str(account.evaluation_limit),
                "analysis_limit": str(account.analysis_limit),
                "reserved": str(account.reserved),
                "spent_upper_bound": str(account.spent),
                "remaining": str(account.total_limit - account.reserved - account.spent),
                "state": account.state,
                "deadline": frozen["deadline"],
                "unresolved_requests": unresolved,
                "cost_basis": "conservative_official_upper_bound_not_provider_invoice",
            },
            request,
        )

async def review_run(session, run_id):
    run = await session.get(EvaluationRun, run_id)
    if not run or run.trigger_scope not in READ_SCOPES:
        raise HTTPException(404, "Evaluation task not found")
    return run


@router.get("/{run_id}/answer-quality", response_model=Envelope[QualityView])
async def answer_quality(
    run_id: uuid.UUID, request: Request, basis: Literal["latest", "all"] = "latest"
):
    async with request.app.state.sessions() as session:
        run = await review_run(session, run_id)
        rows = await quality_rows(session, request.app.state.settings, run, basis)
    return envelope(overview(rows), request)


@router.get("/{run_id}/answer-quality/replies", response_model=Envelope[ReplyPage])
async def quality_replies(
    run_id: uuid.UUID,
    request: Request,
    dataset: str,
    metric: Literal["all", "empty", "truncated"] = "all",
    sample_id: str | None = None,
    repeat_index: Annotated[int | None, Query(ge=1, le=10)] = None,
    attempt_no: Annotated[int | None, Query(ge=1)] = None,
    round_no: Annotated[int | None, Query(ge=1)] = None,
    case_execution_id: uuid.UUID | None = None,
    basis: Literal["latest", "all"] = "latest",
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
):
    async with request.app.state.sessions() as session:
        run = await review_run(session, run_id)
        rows = await quality_rows(
            session, request.app.state.settings, run, basis, dataset_key=dataset, sample_id=sample_id
        )
        matches = [
            r
            for r in rows
            if (repeat_index is None or r.repeat_index == repeat_index)
            and (attempt_no is None or r.attempt == attempt_no)
            and (round_no is None or r.round == round_no)
            and (case_execution_id is None or r.execution_id == str(case_execution_id))
            and (metric == "all" or getattr(r, metric) is True)
        ]
    return envelope(ReplyPage(items=matches[offset : offset + limit], total=len(matches)), request)


class QualityAttempt(CaseExecutionItem):
    round_no: int
    created_at: str | None
    reply_count: int
    observed_only: bool = False


@router.get("/{run_id}/answer-quality/attempts", response_model=TotalPageEnvelope[QualityAttempt])
async def quality_attempts(
    run_id: uuid.UUID,
    request: Request,
    dataset_key: str,
    sample_id: str | None = None,
    repeat_index: Annotated[int | None, Query(ge=1, le=10)] = None,
    metric: Literal["all", "empty", "truncated"] = "all",
    basis: Literal["latest", "all"] = "latest",
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
):
    """Page by case attempt, including observations already visible before case archival."""
    async with request.app.state.sessions() as session:
        run = await review_run(session, run_id)
        groups = {}
        rows = await quality_rows(
            session,
            request.app.state.settings,
            run,
            basis,
            dataset_key=dataset_key,
            sample_id=sample_id,
        )
        for row in rows:
            if metric != "all" and getattr(row, metric) is not True:
                continue
            if repeat_index is not None and row.repeat_index != repeat_index:
                continue
            key = row.sample, row.attempt, row.round, row.execution_id, row.repeat_index
            groups[key] = groups.get(key, 0) + int(row.number is not None)
        keys = list(groups)[offset : offset + limit]
        items = []
        ids = [uuid.UUID(key[3]) for key in keys if key[3] is not None]
        archived = {}
        if ids:
            records = list(
                await session.scalars(
                    select(CaseExecutionRecord).where(
                        CaseExecutionRecord.run_id == run_id, CaseExecutionRecord.id.in_(ids)
                    )
                )
            )
            archived = {
                item["id"]: item
                for item in await attempt_items(session, request, run_id, records, "current")
            }
        for key in keys:
            sample, attempt, round_no, execution_id, index = key
            item = archived.get(execution_id)
            if item is None:
                item = {
                    "repeat_index": index,
                    "id": f"live:{dataset_key}:{index}:{sample}:{round_no}:{attempt}",
                    "dataset_key": dataset_key,
                    "sample_id": sample,
                    "attempt_no": attempt,
                    "state": "observed",
                    "observed_only": True,
                    "evidence_available": False,
                    "evidence_sha256": None,
                    "created_at": None,
                    "finished_at": None,
                    "tool_metadata": None,
                    "trace_status": "pending",
                    "trace_id": None,
                    "trace_url": None,
                    "error_code": None,
                }
            items.append({**item, "round_no": round_no, "reply_count": groups[key]})
    return {
        **envelope(items, request),
        "total": len(groups),
        "next_offset": offset + limit if offset + limit < len(groups) else None,
    }


@router.get("/{run_id}/configuration", response_model=Envelope[DatasetConfigDetail])
async def dataset_configuration(run_id: uuid.UUID, request: Request, dataset: str, repeat_index: int = Query(1, ge=1, le=10)):
    from autoeval.catalog.custom_parameters import custom_conditions

    async with request.app.state.sessions() as session:
        await review_run(session, run_id)
        snap = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        if not snap:
            raise HTTPException(404, "Configuration snapshot not found")
        body = snap.canonical_body
        tasks = (body.get("inputs") or {}).get("tasks")
        review = await configuration_review(session, snap)
        selection = next((r for r in review.datasets if (r.dataset or "") == dataset and r.repeat_index == repeat_index), None)
        if selection is None:
            raise HTTPException(404, "Dataset not found")
        task = next((t for t in tasks or [] if t.get("dataset") == dataset and t.get("repeat_index", 1) == repeat_index), {})
        source = task.get("standard_baseline_source") or {}
        binding = ExecutionBinding(
            **selection.model_dump(
                include={
                    "config_name",
                    "version_label",
                    "version_id",
                    "manifest_name",
                    "manifest_id",
                    "sample_count",
                }
            ),
            service_name=review.service_name,
            service_version=review.target_version_id,
            remote_model=review.remote_model,
            standard_input=" / ".join(
                filter(None, (source.get("source_model"), source.get("benchmark")))
            )
            or None,
            standard_revision=source.get("revision"),
        )
        if tasks is None:
            params = body.get("parameters") or {}
            return envelope(
                {
                    "fields": {
                        **{k: params.get(k) for k in ("concurrency", "temperature", "top_p")},
                        "output_limit": params.get("output"),
                        "revision": (body.get("tool") or {}).get("revision"),
                    },
                    "binding": binding,
                    "parameters": public_parameters(params),
                    "differences": [],
                },
                request,
            )
        diff = (custom_conditions(task) or {}).get("differences", [])
        return envelope(
            {
                "binding": binding,
                "fields": generation_fields(task),
                "parameters": public_parameters(
                    (task.get("compilation") or {}).get("config") or {}
                ),
                "differences": diff,
            },
            request,
        )


@router.get(
    "/{run_id}/rounds/{number}/configuration", response_model=Envelope[list[RoundDatasetConfig]]
)
async def round_configuration(run_id: uuid.UUID, number: int, request: Request):
    async with request.app.state.sessions() as session:
        await review_run(session, run_id)
        snap = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        labels = (snap.canonical_body if snap else {}).get("dataset_display_labels", {})
        result = []
        jobs = [
            (job.payload, job.state, job.summary or {})
            for n, job in await jobs_by_round(session, run_id)
            if n == number
        ]
        if number == 1 and snap:
            recorded = {section_key(task) for task, _, _ in jobs}
            jobs.extend(
                (task, "pending", {})
                for task in (snap.canonical_body.get("inputs") or {}).get("tasks", [])
                if section_key(task) not in recorded
            )
        for task, state, summary in jobs:
            selection = dataset_selection(task, labels.get(task["dataset"], {}))
            ids = [s["sample_id"] for s in task.get("samples", [])]
            if "confirmed_not_dispatched" in summary:
                pending = set(summary["confirmed_not_dispatched"])
                dispatched = [i for i in ids if i not in pending]
                status = "已核对"
            elif (summary.get("execution_receipt") or {}).get("archive_complete"):
                dispatched, status = ids, "已派发"
            elif state == "pending" or summary.get("reason") == "cancelled_before_launch":
                dispatched, status = [], "待派发" if state == "pending" else "未派发"
            else:
                dispatched, status = None, "待核对"
            result.append(
                {
                    "dataset": selection.dataset,
                    **repetition_fields(task),
                    "name": selection.config_name,
                    "version": selection.version_label or selection.version_id,
                    "selected": ids,
                    "dispatched": dispatched,
                    "status": status,
                }
            )
        return envelope(result, request)
