"""Versioned local/Harbor monitor projection, independent from scoring."""

import asyncio
import hashlib
import uuid
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import ForeignKey, String, UniqueConstraint, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.evaluation.monitor_counts import ReportQuality, supplement_stages, terminal_counts
from autoeval.evaluation.repetitions import record_key, repetition_fields, section_key
from autoeval.infrastructure.models import Base, EvaluationRun, Record
from autoeval.infrastructure.responses import Envelope
from autoeval.reporting.models import UnifiedArtifact

KNOWN_TOOL_STATES = {
    "waiting",
    "pending",
    "running",
    "inferencing",
    "evaluating",
    "postprocessing",
    "finish",
    "finished",
    "completed",
    "succeeded",
    "failed",
    "error",
    "cancelled",
}
TRIAL_FIELDS = [
    "n_total_trials",
    "n_running_trials",
    "n_completed_trials",
    "n_errored_trials",
    "n_pending_trials",
    "n_cancelled_trials",
    "n_retries",
]
CASE_FIELDS = {"sample_id", "case_id", "trial_name", "status", "state", "score"}
EXTENSION_FIELDS = {"dataset", "model", "status", "created_at", "updated_at"}
ONLINE_BADCASE_COUNTERS = ("hits", "aborted", "max_out_len_hits", "wasted_chars", "wasted_ms")
ONLINE_BADCASE_DETAIL_FIELDS = (
    "reason",
    "period",
    "detected_at_chars",
    "total_chars",
    "repeat_chars",
    "wasted_ms",
    "aborted",
    "max_out_len_hit",
)


def safe_scalar(value):
    return value if value is None or type(value) in {str, int, float, bool} else None


def safe_text(value, limit=64):
    return value[:limit] if isinstance(value, str) else None


def safe_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if value >= 0 else None


def safe_online_badcase(value):
    """Archive bounded online badcase counters; never free-form model text."""
    if not isinstance(value, dict):
        return None
    rows = value.get("details")
    details = []
    for row in (rows[:20] if isinstance(rows, list) else []):
        if not isinstance(row, dict):
            continue
        detail = {
            "case_id": safe_text(row.get("case_id")),
            "native_case_id": safe_text(row.get("native_case_id")),
        }
        for key in ONLINE_BADCASE_DETAIL_FIELDS:
            item = row.get(key)
            if key in {"aborted", "max_out_len_hit"}:
                detail[key] = item if type(item) is bool else None
            else:
                detail[key] = safe_scalar(item)
        details.append(detail)
    result = {"enabled": True}
    for key in ONLINE_BADCASE_COUNTERS:
        item = value.get(key)
        result[key] = safe_number(item) if key == "wasted_ms" else (
            item if type(item) is int and item >= 0 else None
        )
    result["wasted_ms_samples"] = safe_number(value.get("wasted_ms_samples"))
    result["details"] = details
    if value.get("collection_error") == "online_badcase_observation_failed":
        result["collection_error"] = "online_badcase_observation_failed"
    return result


def safe_cases(value):
    if not isinstance(value, list):
        return []
    return [
        {key: safe_scalar(case.get(key)) for key in CASE_FIELDS if key in case}
        for case in value[:1000]
        if isinstance(case, dict)
    ]


def safe_extensions(value):
    if not isinstance(value, dict):
        return {}
    return {
        key: safe_scalar(value[key])
        for key in EXTENSION_FIELDS
        if key in value and (not isinstance(value[key], str) or len(value[key]) <= 512)
    }


def safe_job_dir(value):
    if not isinstance(value, str) or "\\" in value or ".." in value.split("/"):
        return None
    name = value.rstrip("/").rsplit("/", 1)[-1]
    return name[:256] if name else None


def safe_harbor(value):
    value = value if isinstance(value, dict) else {}
    return {
        **{key: value.get(key) if type(value.get(key)) is int else None for key in TRIAL_FIELDS},
        "job_dir": safe_job_dir(value.get("job_dir")),
        "cases": safe_cases(value.get("cases")),
        "extensions": safe_extensions(value.get("extensions")),
    }


class MonitorBinding(Record, Base):
    __tablename__ = "run_monitor_binding"
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evaluation_run.id"))
    attempt: Mapped[int]
    identity: Mapped[dict] = mapped_column(JSONB)
    latest: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (UniqueConstraint("run_id", "attempt"),)


class MonitorSnapshot(Record, Base):
    __tablename__ = "run_monitor_snapshot"
    binding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("run_monitor_binding.id"))
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(256))
    kind: Mapped[str] = mapped_column(String(24))
    __table_args__ = (UniqueConstraint("binding_id", "sha256"),)


def observation_expired(source, stamp, now):
    # SSH status and Harbor file scans together can exceed ten seconds per cycle.
    max_age = 45 if source in {"harbor_result_files", "pier_result_files"} else 10
    return (now - stamp).total_seconds() > max_age


def stage_counts(task, samples, aliases=None):
    """Only explicit phase observations contribute. Job progress has a different meaning."""
    aliases = aliases or {}
    stages = task.get("stages")
    if not isinstance(stages, dict):
        return None
    result = {}
    allowed = {"waiting", "running", "succeeded", "failed", "cancelled", "timeout"}
    terminal = allowed - {"waiting", "running"}
    for name in ("inference", "judging"):
        stage = stages.get(name)
        if not isinstance(stage, dict):
            continue
        plan = stage.get("planned_ids")
        expected = samples if name == "inference" else None
        declared = None
        if isinstance(plan, list) and all(isinstance(v, str) for v in plan):
            declared = {aliases.get(key, key) for key in plan}
            if name == "judging" and declared <= samples:
                expected = declared
        events = stage.get("events")
        done = {}
        conflicts = set()
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict):
                continue
            key = event.get("sample_id")
            if isinstance(key, str):
                key = aliases.get(key, key)
            status = event.get("status")
            if (
                isinstance(key, str)
                and key in (expected if expected is not None else samples)
                and isinstance(status, str)
                and status in terminal
                and done.setdefault(key, status) != status
            ):
                conflicts.add(key)
        for key in conflicts:
            done.pop(key)
        status = stage.get("status")
        if conflicts or (
            status == "succeeded" and (
                any(value != "succeeded" for value in done.values())
                or (name == "inference" and plan is not None and declared != samples
                    and len(done) != len(samples))
            )
        ):
            status = None
        result[name] = {
            "status": status if isinstance(status, str) and status in allowed else None,
            "finish_count": len(done) if isinstance(events, list) else None,
            "total_count": len(expected) if expected is not None else None,
            "failed_count": sum(v in ("timeout", "failed") for v in done.values()),
            "timeout_count": sum(v == "timeout" for v in done.values()),
            "cancelled_count": sum(v == "cancelled" for v in done.values()),
        }
        try:
            start = datetime.fromisoformat(stage.get("started_at"))
            if start.utcoffset() is None or status not in allowed - {"waiting"}:
                continue
            result[name]["started_at"] = start.astimezone(UTC).isoformat()
            if status in terminal:
                end = datetime.fromisoformat(stage.get("finished_at"))
                if end.utcoffset() is not None and end >= start:
                    result[name]["finished_at"] = end.astimezone(UTC).isoformat()
        except (TypeError, ValueError, OverflowError):
            pass  # Optional clocks never invalidate the counters.
    return result or None


def normalize(task, identity, source, observed_at, *, snapshot_kind="live"):
    stamp = datetime.fromisoformat(observed_at)
    if stamp.utcoffset() is None:
        raise ValueError("Timezone required")
    observed_at = stamp.astimezone(UTC).isoformat()
    if source not in {
        "local_monitor",
        "harbor_monitor",
        "aisbench_native_predictions",
        "executor_lifecycle",
        "aisbench_performance",
        "harbor_result_files",
        "pier_result_files",
    } or snapshot_kind not in {
        "live",
        "final",
        "last_observed",
    }:
        raise ValueError("Unknown monitor contract")
    if task.get("task_name") != identity["task_name"]:
        raise ValueError("Monitor task does not belong to run")
    detail = task.get("progress_detail") or {} if source == "local_monitor" else task

    def count(name):
        value = detail.get(name)
        return value if type(value) is int and value >= 0 else None

    finished, total = count("finish_count"), count("total_count")
    issues = []
    if finished is not None and total is not None and finished > total:
        issues.append("progress_count_inconsistent")
    status = task.get("status")
    if status is not None and status not in KNOWN_TOOL_STATES:
        issues.append("unknown_tool_status")
    if stamp > datetime.now(UTC):
        issues.append("observed_at_in_future")
    harbor_source = dict(task.get("harbor") or {})
    for key in ["job_dir", "cases", "extensions"]:
        if key in task:
            harbor_source[key] = task[key]
    harbor = safe_harbor(harbor_source)
    if source == "harbor_monitor":
        statuses = {}
        for case in harbor["cases"]:
            label = case.get("status") or case.get("state") or "unknown"
            if isinstance(label, str):
                statuses[label] = statuses.get(label, 0) + 1
        harbor["cases"] = {"total": len(harbor["cases"]), "statuses": statuses}
    result_cases = (
        harbor["cases"] if source in {"harbor_result_files", "pier_result_files"} else None
    )
    score_count = count("score_count")
    score_sum = safe_number(task.get("score_sum"))
    average_score = safe_number(task.get("average_score"))
    # No inference from status strings, container PID, or elapsed wall time.
    return {
        "source": source,
        "task_name": identity["task_name"],
        "process_id": task.get("process_id")
        if type(task.get("process_id")) is int and task["process_id"] > 0
        else None,
        "tool_status": status,
        "finish_count": finished,
        "finished_sample_ids": task.get("finished_sample_ids")
        if source in {"harbor_result_files", "pier_result_files"}
        else None,
        "total_count": total,
        "cases": result_cases,
        "score_count": score_count,
        "score_sum": score_sum,
        "average_score": average_score,
        "progress_description": detail.get("description")
        if source == "local_monitor"
        else task.get("progress_description"),
        "progress_text": task.get("progress") if source == "local_monitor" else None,
        "tool_start_time": task.get("raw", {}).get("start_time")
        if source == "local_monitor"
        else task.get("start_time"),
        "time_cost": task.get("time_cost"),
        "observed_at": observed_at,
        "stale": snapshot_kind != "final" and observation_expired(source, stamp, datetime.now(UTC)),
        "snapshot_kind": snapshot_kind,
        "collection_status": "available",
        "harbor": harbor if source == "harbor_monitor" else None,
        "online_badcase": safe_online_badcase(task.get("online_badcase")),
        "diagnostics": issues,
        "log_available": bool(task.get("task_log_path")),
        "job_dir_available": bool(task.get("job_dir") or harbor_source.get("job_dir")),
    }


def safe_task(task):
    """Archive a bounded monitor contract, never credentials or arbitrary server paths."""
    result = {
        key: safe_scalar(task[key])
        for key in [
            "task_name",
            "process_id",
            "status",
            "progress",
            "finish_count",
            "total_count",
            "progress_description",
            "time_cost",
            "start_time",
            "score_count",
            "score_sum",
            "average_score",
        ]
        if key in task
    }
    detail = task.get("progress_detail") or {}
    if isinstance(detail, dict):
        result["progress_detail"] = {
            key: safe_scalar(detail[key])
            for key in ["finish_count", "total_count", "description"]
            if key in detail
        }
    result["raw"] = {
        key: safe_scalar(task.get("raw", {})[key])
        for key in ["start_time", "end_time", "finish_count", "total_count", "status"]
        if isinstance(task.get("raw"), dict) and key in task["raw"]
    }
    harbor_source = dict(task.get("harbor") or {})
    for key in ["job_dir", "cases", "extensions"]:
        if key in task:
            harbor_source[key] = task[key]
    result["harbor"] = safe_harbor(harbor_source)
    if "online_badcase" in task:
        result["online_badcase"] = safe_online_badcase(task["online_badcase"])
    if "task_log_path" in task:
        result["task_log_path"] = safe_job_dir(task["task_log_path"])
    if "job_dir" in task:
        result["job_dir"] = safe_job_dir(task["job_dir"])
    return result


def freshness(projection, now=None):
    result = dict(projection)
    stamp = datetime.fromisoformat(result["observed_at"])
    if stamp.utcoffset() is None:
        raise ValueError("Monitor observation requires timezone")
    result["stale"] = (
        result.get("snapshot_kind") != "final"
        and result.get("collection_status") != "waiting_tool"
        and observation_expired(result.get("source"), stamp, now or datetime.now(UTC))
    )
    return result


def accept_observation(latest, observation):
    if not latest:
        return True
    if latest["snapshot_kind"] == "final":
        return False

    # A local lifecycle heartbeat and a remote tool scan use different clocks.
    # Under the binding lock, prefer sample evidence over a live placeholder.
    def placeholder(row):
        return (
            row["source"] == "executor_lifecycle"
            and row["snapshot_kind"] == "live"
            and row.get("finish_count") is None
        )

    def counted_scan(row):
        done, total = row.get("finish_count"), row.get("total_count")
        return (
            row["source"] in {"aisbench_native_predictions", "harbor_result_files", "pier_result_files"}
            and done is not None
            and total is not None
            and 0 <= done <= total
            and total > 0
        )

    if placeholder(latest) and (
        counted_scan(observation)
        or (
            observation["source"] == "aisbench_native_predictions"
            and observation["snapshot_kind"] == "final"
        )
    ):
        return True
    if counted_scan(latest) and placeholder(observation):
        return False
    return datetime.fromisoformat(observation["observed_at"]) >= datetime.fromisoformat(
        latest["observed_at"]
    )


async def retry_jobs(session, run_id, ids):
    from types import SimpleNamespace

    from autoeval.evaluation.models import ExecutionRound, ExecutionShard

    rows = await session.execute(
        select(ExecutionShard, ExecutionRound.number)
        .join(ExecutionRound, ExecutionShard.round_id == ExecutionRound.id)
        .where(ExecutionRound.run_id == run_id, ExecutionShard.id.in_(ids))
    )
    return [
        SimpleNamespace(
            id=shard.id, run_id=run_id, round_number=number,
            payload=shard.payload, workspace_sha256=shard.workspace_sha256,
        )
        for shard, number in rows
        if shard.task_id == shard.payload.get("task_id")
    ]


async def save_observation(sessions, settings, binding_id, task, source, observed_at, kind="live"):
    async with sessions() as session, session.begin():
        binding = await session.scalar(
            select(MonitorBinding).where(MonitorBinding.id == binding_id).with_for_update()
        )
        if binding is None:
            raise ValueError("Monitor binding missing")
        projection = normalize(task, binding.identity, source, observed_at, snapshot_kind=kind)
        if source == "local_monitor":
            # This legacy GPQA path has no per-case terminal IDs in its monitor.
            # Only an explicit phase status or its own terminal file is authoritative.
            phase = {"inferencing": "inference", "evaluating": "judging"}.get(task.get("status"))
            if phase and kind == "live":
                task = {**task, "stages": {phase: {"status": "running"}}}
            if isinstance(task.get("stages"), dict):
                projection["stages"] = stage_counts(task, set())
                for stage in (projection["stages"] or {}).values():
                    stage["total_count"] = None
                    stage["finish_count"] = None
        elif isinstance(task.get("stages"), dict) and binding.identity.get("dataset"):
            from autoeval.infrastructure.models import RunSnapshot

            frozen = await session.scalar(
                select(RunSnapshot).where(RunSnapshot.run_id == binding.run_id)
            )
            jobs = frozen.canonical_body.get("inputs", {}).get("tasks", []) if frozen else []
            planned = [
                s
                for job in jobs
                if section_key(job) == section_key(binding.identity)
                for s in job["samples"]
            ]
            child_id = binding.identity.get("child_id")
            if child_id and planned:
                from autoeval.evaluation.models import DatasetExecution

                try:
                    child_key = uuid.UUID(str(child_id))
                except ValueError:
                    child_key = None
                number = binding.identity.get("round", 1)
                child = None
                if child_key and number == 1:
                    child = await session.get(DatasetExecution, child_key)
                elif child_key and type(number) is int and number > 1:
                    matches = await retry_jobs(session, binding.run_id, [child_key])
                    child = next((j for j in matches if j.round_number == number), None)
                if (
                    not child or child.run_id != binding.run_id
                    or section_key(child.payload) != section_key(binding.identity)
                ):
                    planned = []
                else:
                    dispatched = child.payload["samples"]
                    allowed = {s["sample_id"] for s in planned}
                    ids = {s["sample_id"] for s in dispatched}
                    planned = dispatched if ids <= allowed and len(ids) == len(dispatched) else []
            if planned:
                aliases = {s.get("tool_case_id", s["sample_id"]): s["sample_id"] for s in planned}
                projection["stages"] = stage_counts(
                    task, {s["sample_id"] for s in planned}, aliases
                )
        if projection.get("stages") and binding.latest:
            for name, value in (binding.latest.get("stages") or {}).items():
                projection["stages"].setdefault(name, {**value, "stale": True})
        if projection.get("stages"):
            for stage in projection["stages"].values():
                if not stage.get("stale"):
                    stage.update(source=source, observed_at=projection["observed_at"])
        elif (binding.latest or {}).get("stages"):
            projection["stages"] = {
                k: {**v, "stale": True} for k, v in binding.latest["stages"].items()
            }
        if not accept_observation(binding.latest, projection):
            return binding.latest
        # Persist changes/terminal evidence, not a full JSON row every poll.
        changed = not binding.latest or any(
            projection.get(k) != binding.latest.get(k)
            for k in [
                "tool_status",
                "finish_count",
                "finished_sample_ids",
                "total_count",
                "cases",
                "score_count",
                "score_sum",
                "average_score",
                "snapshot_kind",
                "harbor",
                "online_badcase",
                "diagnostics",
            ]
        )
        prior_replies = (binding.latest or {}).get("answer_observations", [])
        if task.get("answer_observations") or prior_replies:
            from autoeval.evaluation.reply_quality import merge_observations

            projection["answer_observations"] = merge_observations(
                prior_replies, task.get("answer_observations", []), observed_at
            )
            changed = changed or projection["answer_observations"] != prior_replies

        def phase_values(value):
            return {
                k: {a: b for a, b in v.items() if a != "observed_at"}
                for k, v in (value.get("stages") or {}).items()
            }

        if changed or phase_values(projection) != phase_values(binding.latest or {}):
            raw = canonical_manifest(
                {
                    "projection": projection,
                    "raw": safe_task(task),
                    "identity": {"task_name": binding.identity["task_name"]},
                }
            )
            sha = hashlib.sha256(raw).hexdigest()
            key = f"monitor/{binding.run_id}/{binding.id}/{sha}.json"
            import asyncio
            from types import SimpleNamespace

            await asyncio.to_thread(write_manifest, settings, key, raw)
            await asyncio.to_thread(
                read_manifest, settings, SimpleNamespace(object_key=key, sha256=sha)
            )
            session.add(
                MonitorSnapshot(binding_id=binding.id, object_key=key, sha256=sha, kind=kind)
            )
        binding.latest = projection
        return projection


router = APIRouter(prefix="/api/autoeval/v1/runs", tags=["run monitoring"])


class StageObservation(BaseModel, extra="allow"):
    started_at: str | None = Field(default=None, exclude_if=lambda v: v is None)
    finished_at: str | None = Field(default=None, exclude_if=lambda v: v is None)
    source: str | None = Field(default=None, exclude_if=lambda v: v is None)
    stale: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    status: str | None
    finish_count: int | None
    total_count: int | None
    failed_count: int
    timeout_count: int
    cancelled_count: int | None = Field(default=None, exclude_if=lambda v: v is None)


class MonitorDataset(BaseModel, extra="allow"):
    stages: dict[str, StageObservation] | None = Field(default=None, exclude_if=lambda v: v is None)


class RunMonitorView(MonitorDataset):
    datasets: list[MonitorDataset]
    quality: list[ReportQuality] | None = Field(default=None, exclude_if=lambda v: v is None)


@router.get("/{run_id}/monitor", response_model=Envelope[RunMonitorView])
async def latest(run_id: uuid.UUID, request: Request):
    async with request.app.state.sessions() as session:
        run = await session.get(EvaluationRun, run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        binding = await session.scalar(
            select(MonitorBinding)
            .where(MonitorBinding.run_id == run_id)
            .order_by(MonitorBinding.attempt.desc())
            .limit(1)
        )
        projection = (
            {**freshness(binding.latest), "run_id": str(run_id), "attempt": binding.attempt}
            if binding and binding.latest
            else {"collection_status": "not_collected", "stale": False}
        )
        if (not binding or not binding.latest) and run.state in {
            "completed",
            "failed",
            "cancelled",
        }:
            from autoeval.infrastructure.models import RunSnapshot
            from autoeval.reporting.case_history import CaseExecutionRecord

            frozen = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
            tasks = frozen.canonical_body.get("inputs", {}).get("tasks", []) if frozen else []
            expected = {(section_key(t), s["sample_id"]) for t in tasks for s in t["samples"]}
            if expected:
                attempts = list(
                    await session.scalars(
                        select(CaseExecutionRecord).where(
                            CaseExecutionRecord.run_id == run_id,
                            CaseExecutionRecord.state.in_(["succeeded", "failed"]),
                        )
                    )
                )
                done = {(record_key(a), a.sample_id) for a in attempts} & expected
                projection = {
                    "collection_status": "archived_cases",
                    "source": "archived_case_executions",
                    "snapshot_kind": "final",
                    "run_id": str(run_id),
                    "stale": False,
                    "finish_count": len(done),
                    "total_count": len(expected),
                    "progress_description": "已归档执行记录；不代表历史实时监控已采集",
                }
        dataset_bindings = list(
            await session.scalars(
                select(MonitorBinding)
                .where(MonitorBinding.run_id == run_id)
                .order_by(MonitorBinding.attempt)
            )
        )
        projection["platform_state"] = run.state
        projection["datasets"] = [
            {
                **freshness(row.latest),
                "dataset": row.identity.get("dataset"),
                **repetition_fields(row.identity),
                "attempt": row.attempt,
            }
            for row in dataset_bindings
            if row.latest
        ]
        artifact = await session.scalar(
            select(UnifiedArtifact).where(
                UnifiedArtifact.run_id == run_id,
                (UnifiedArtifact.collection_key == "cli-native-v1")
                | UnifiedArtifact.collection_key.startswith("planning-log:"),
            )
        )
        if artifact:
            if projection["collection_status"] == "not_collected":
                projection.update(
                    collection_status="archived_log_only",
                    snapshot_kind="last_observed",
                    diagnostics=["本次未采集实时监控；仅提供已归档作业日志。"],
                )
            logs = [
                row for row in artifact.manifest.get("files", []) if row.get("path") == "job.log"
            ]
            if len(logs) == 1:
                projection["log"] = {
                    "endpoint": f"/api/autoeval/v1/runs/{run_id}/monitor/log",
                    "sha256": logs[0]["sha256"],
                }
        if run.state in {"completed", "failed", "cancelled"} and run.trigger_scope in {
            "local-operator:evaluation", "local-operator:orchestration"
        }:
            from autoeval.evaluation.models import EvaluationReport
            from autoeval.infrastructure.models import RunSnapshot

            report = await session.scalar(
                select(EvaluationReport).where(
                    EvaluationReport.run_id == run_id,
                    EvaluationReport.is_current,
                    EvaluationReport.execution_origin == "real",
                )
            )
            frozen = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
            # Supplemental evidence may be missing or use a different schema. Keep
            # the persisted monitor, and commit each optional projection atomically.
            with suppress(Exception):
                quality, stages = await asyncio.to_thread(
                    terminal_counts, request.app.state.settings, report, run, frozen, artifact
                )
                if quality:
                    projection["quality"] = [ReportQuality.model_validate(q) for q in quality]
                identity = (frozen.canonical_body.get("monitor_identity") or {}) if frozen else {}
                target = identity.get("task_name")
                if stages and isinstance(target, str) and target:
                    for stage in stages.values():
                        StageObservation.model_validate(stage)
                    for job in [projection, *projection["datasets"]]:
                        if job.get("task_name") == target:
                            job["stages"] = {**(job.get("stages") or {}), **stages}
            with suppress(Exception):
                from autoeval.evaluation.models import DatasetExecution
                from autoeval.reporting.task_reports import checksum

                if (
                    frozen
                    and any(b.identity.get("child_id") for b in dataset_bindings)
                    and checksum(frozen.canonical_body) == frozen.sha256
                ):
                    jobs = await session.scalars(
                        select(DatasetExecution).where(
                            DatasetExecution.run_id == run_id,
                            DatasetExecution.workspace_sha256.is_not(None),
                        )
                    )
                    jobs = list(jobs)
                    shard_ids = [
                        uuid.UUID(b.identity["child_id"]) for b in dataset_bindings
                        if b.latest and b.identity.get("round", 1) > 1 and b.identity.get("child_id")
                    ]
                    if shard_ids:
                        jobs.extend(await retry_jobs(session, run_id, shard_ids))
                    candidate = deepcopy(projection)
                    await asyncio.to_thread(
                        supplement_stages,
                        request.app.state.settings,
                        jobs,
                        [b for b in dataset_bindings if b.latest],
                        candidate,
                    )
                    RunMonitorView.model_validate(candidate)
                    projection = candidate
        projection.setdefault("log", None)
        return {"data": projection, "request_id": request.state.request_id}


@router.get("/{run_id}/monitor/snapshots")
async def snapshots(
    run_id: uuid.UUID,
    request: Request,
    offset: int = 0,
    limit: int = 20,
    include_summary: bool = False,
):
    if offset < 0 or not 1 <= limit <= 100:
        raise HTTPException(422, "Invalid pagination")
    async with request.app.state.sessions() as session:
        if await session.get(EvaluationRun, run_id) is None:
            raise HTTPException(404, "Run not found")
        rows = (
            await session.execute(
                select(MonitorSnapshot, MonitorBinding.identity)
                .join(MonitorBinding)
                .where(MonitorBinding.run_id == run_id)
                .order_by(MonitorSnapshot.created_at, MonitorSnapshot.id)
                .offset(offset)
                .limit(limit + 1)
            )
        ).all()
    page = rows[:limit]
    data = [
        {
            "id": str(row.id),
            "kind": row.kind,
            "dataset": identity.get("dataset"),
            **repetition_fields(identity),
            "sha256": row.sha256,
            "created_at": row.created_at.isoformat(),
        }
        for row, identity in page
    ]
    if include_summary:
        slots = asyncio.Semaphore(4)

        async def add_summary(row, item):
            async with slots:
                try:
                    manifest = await asyncio.to_thread(
                        read_manifest, request.app.state.settings, row
                    )
                except Exception:  # noqa: BLE001 - evidence failures are isolated per row
                    item["summary_status"] = "unavailable"
                    return
            projection = manifest.get("projection", manifest) if isinstance(manifest, dict) else {}
            if isinstance(projection, dict):
                for field in ("progress_description", "progress_text"):
                    value = projection.get(field)
                    if isinstance(value, str) and value.strip():
                        item["summary"] = value.strip()[:240]
                        break

        await asyncio.gather(
            *(add_summary(row, item) for (row, _), item in zip(page, data, strict=True))
        )
    return {
        "data": data,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


@router.get("/{run_id}/monitor/snapshots/{snapshot_id}")
async def evidence(run_id: uuid.UUID, snapshot_id: uuid.UUID, request: Request):
    async with request.app.state.sessions() as session:
        row = await session.scalar(
            select(MonitorSnapshot)
            .join(MonitorBinding)
            .where(MonitorBinding.run_id == run_id, MonitorSnapshot.id == snapshot_id)
        )
        if not row:
            raise HTTPException(404, "Monitor snapshot not found")
        try:
            data = await asyncio.to_thread(read_manifest, request.app.state.settings, row)
        except Exception as exc:
            raise HTTPException(503, "Monitor evidence unavailable") from exc
        return {"data": data, "request_id": request.state.request_id}


@router.get("/{run_id}/monitor/log")
async def archived_log(
    run_id: uuid.UUID,
    request: Request,
    dataset_key: str | None = None,
    repeat_index: int = 1,
    round_number: int | None = None,
    shard_id: uuid.UUID | None = None,
):
    import asyncio

    from autoeval.reporting.models import UnifiedArtifact

    async with request.app.state.sessions() as session:
        if shard_id is not None or round_number is not None:
            from autoeval.evaluation.models import ExecutionRound, ExecutionShard

            if shard_id is None or round_number is None or dataset_key is not None:
                raise HTTPException(422, "Select a round and shard together")
            shard = await session.scalar(
                select(ExecutionShard.id)
                .join(ExecutionRound, ExecutionRound.id == ExecutionShard.round_id)
                .where(
                    ExecutionRound.run_id == run_id,
                    ExecutionRound.number == round_number,
                    ExecutionShard.id == shard_id,
                )
            )
            if shard is None:
                raise HTTPException(404, "Shard not found in this task and round")
            log_filter = UnifiedArtifact.collection_key == f"planning-log:{shard_id}"
        elif dataset_key:
            from autoeval.evaluation.models import DatasetExecution

            child = await session.scalar(
                select(DatasetExecution).where(
                    DatasetExecution.run_id == run_id,
                    DatasetExecution.payload["dataset"].astext == dataset_key,
                    func.coalesce(DatasetExecution.payload["repeat_index"].as_integer(), 1) == repeat_index,
                )
            )
            if not child:
                raise HTTPException(404, "Dataset not found in this task")
            log_filter = UnifiedArtifact.collection_key == "planning-log:" + str(child.id)
        else:
            from autoeval.evaluation.models import DatasetExecution

            children = list(
                await session.scalars(
                    select(DatasetExecution.id).where(DatasetExecution.run_id == run_id)
                )
            )
            if len(children) > 1:
                raise HTTPException(409, "Select a dataset to read its log")
            keys = ["cli-native-v1", *(f"planning-log:{child}" for child in children)]
            log_filter = UnifiedArtifact.collection_key.in_(keys)
        artifact = await session.scalar(
            select(UnifiedArtifact).where(
                UnifiedArtifact.run_id == run_id,
                log_filter,
            )
        )
        if artifact is None:
            raise HTTPException(404, "Run log has not been archived")
        try:
            bundle = await asyncio.to_thread(read_manifest, request.app.state.settings, artifact)
        except Exception as exc:
            raise HTTPException(503, "Archived log failed integrity verification") from exc
        files = [row for row in bundle["files"] if row["path"] == "job.log"]
        if len(files) != 1:
            raise HTTPException(404, "Archived run log unavailable")
        if shard_id is not None and bundle.get("child_id") != str(shard_id):
            raise HTTPException(503, "Archived log shard identity mismatch")
        return {
            "data": {
                "content": files[0]["content"],
                "sha256": files[0]["sha256"],
                "source": "archived_job_log",
            },
            "request_id": request.state.request_id,
        }
