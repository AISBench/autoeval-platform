"""Job-scoped route decisions and comparisons. Never persist endpoints or request bodies."""

import asyncio
import json
import logging
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.models import (
    DatasetExecution,
    ExecutionRound,
    ExecutionShard,
    JobRouteEvent,
)
from autoeval.infrastructure.models import EvaluationRun
from autoeval.reporting.models import UnifiedArtifact
from autoeval_runtime.route_observer import label, numeric, parameters, target_id

logger = logging.getLogger(__name__)
Status = Literal["matched", "mismatch", "pending", "not_applicable"]
Value = str | int | float | bool | None
ALIASES = {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro"}
FIELDS = ("model", "service", "dataset", "max_tokens", "concurrency", "temperature", "top_p")


class RouteEvent(BaseModel):
    seq: int
    job_id: uuid.UUID
    created_at: datetime
    kind: str
    details: dict[str, Value]


class RouteField(BaseModel):
    field: str
    expected: Value
    actual: Value
    status: Status


class RouteCheck(BaseModel):
    status: Status
    source: Literal["archive", "live", "missing", "unverified"]
    fields: list[RouteField]
    expected_samples: int
    observed_samples: int = 0
    affected_samples: int = 0
    requests: int = 0
    send_errors: int = 0
    sending: int = 0
    workers: list[int] = Field(default_factory=list)
    first_difference: datetime | None = None
    first_sample: int | None = None
    observation_failed: bool = False
    sha256: str | None = None


def supported(task):
    config = (task.get("compilation") or {}).get("config") or {}
    return task.get("dataset") in ALIASES and config.get("subcommand") == "llm_accuracy"


def expected(task, frozen, compilation):
    params = compilation["config"]["params"]
    overrides = params.get("model_overrides") or {}
    generation = (
        overrides.get(
            "generation_kwargs", params.get("generation_kwargs", params.get("sampling_args"))
        )
        or {}
    )
    return {
        "model": label(frozen.get("remote_model")),
        "service": label(frozen.get("target_id")),
        "dataset": task["dataset"],
        "max_tokens": numeric(overrides.get("max_out_len", params.get("max_out_len"))),
        "concurrency": numeric(task.get("concurrency")),
        "temperature": numeric(generation.get("temperature")),
        "top_p": numeric(generation.get("top_p")),
    }


async def append(session, run_id, job_id, kind, details):
    # Serialize cursor allocation per task so a later commit cannot hide a lower seq.
    await session.execute(select(EvaluationRun.id).filter_by(id=run_id).with_for_update())
    await session.execute(
        insert(JobRouteEvent)
        .values(run_id=run_id, job_id=job_id, kind=kind, details=details)
        .on_conflict_do_nothing(constraint="uq_route_event_identity")
    )


async def freeze(session, run_id, job_id, task, frozen, number=1):
    if not supported(task):
        return
    compilation = task["compilation"]
    custom = compilation.get("custom_version") or {}
    identity = {
        "dataset": task["dataset"],
        "round": number,
        "repeat_index": task.get("repeat_index", 1),
        "repeat_count": task.get("repeat_count", 1),
    }
    await append(
        session,
        run_id,
        job_id,
        "matched",
        {
            **identity,
            "service": label(frozen.get("target_id")),
            "model": label(frozen.get("remote_model")),
            "source": "custom" if custom else "standard",
            "version": label(
                custom.get("id") or (task.get("standard_baseline_source") or {}).get("revision")
            ),
            "rule": label(custom.get("profile_id") or task.get("profile_sha256")),
        },
    )
    await append(
        session,
        run_id,
        job_id,
        "frozen",
        {
            **identity,
            **expected(task, frozen, compilation),
            "compilation": label(task.get("compilation_id")),
            "snapshot": label(task.get("compilation_sha256")),
            "manifest": label(task.get("manifest_id")),
            "tool_revision": label((task.get("tool") or {}).get("revision")),
            "adaptor_revision": label(compilation.get("adaptor_revision")),
        },
    )


async def record(sessions, run_id, child, kind, **details):
    if not supported(child.payload):
        return
    try:
        async with sessions() as session, session.begin():
            await append(session, run_id, child.id, kind, details)
    except Exception:  # noqa: BLE001 - telemetry must not change execution
        # A telemetry outage must never trigger a second dispatch.
        logger.warning("Route event unavailable job=%s kind=%s", child.id, kind)


def observation_options(settings, contract, frozen, route):
    if not contract or not getattr(settings, "route_observation_enabled", True):
        return {}
    try:
        target = route or frozen["inputs"]["target"]
        identity = target_id(target["base_url"], base=True)
        return {"route_target": identity} if identity else {}
    except (KeyError, TypeError, ValueError):
        return {}


class Allocation(BaseModel):
    workers: list[int] = Field(max_length=256)
    concurrency: int
    dataset: str | None


class Group(BaseModel):
    first: datetime
    values: dict
    indices: list[int] = Field(min_length=1, max_length=100000)
    requests: int = Field(ge=1)
    errors: int = Field(ge=0)
    sending: int = Field(default=0, ge=0)
    first_index: int | None = None


class Evidence(BaseModel):
    groups: list[Group] = Field(max_length=128)
    failed: bool
    final: bool
    allocation: Allocation | None = None


def sanitize(raw, total):
    data = Evidence.model_validate_json(json.dumps(raw), strict=True)
    if a := data.allocation:
        if not a.workers or min(a.workers) < 1 or sum(a.workers) != a.concurrency:
            raise ValueError("Invalid worker allocation")
        a.dataset = label(a.dataset)
    for group in data.groups:
        if (
            min(group.indices) < 0
            or max(group.indices) >= total
            or len(group.indices) > group.requests
            or group.errors + group.sending > group.requests
            or (group.first_index is not None and group.first_index not in group.indices)
            or group.first.tzinfo is None
        ):
            raise ValueError("Unbound observation")
        v = group.values
        group.values = {
            **parameters(v),
            "dataset": label(v.get("dataset")),
            "service": v.get("service") if type(v.get("service")) is bool else None,
        }
    return data.model_dump(mode="json")


def compare(task, sent, evidence, source="missing"):
    total = len(task.get("samples", []))
    applicable = supported(task)
    result = RouteCheck(
        status="pending" if applicable else "not_applicable",
        source=source,
        expected_samples=total,
        fields=[],
    )
    if not applicable:
        return result
    allocation = evidence.get("allocation") or {}
    result.workers = allocation.get("workers", [])
    result.observation_failed = evidence.get("failed", False)
    groups = sorted(evidence.get("groups", []), key=lambda row: row["first"])
    observed, affected = set(), set()
    for group in groups:
        observed.update(group["indices"])
        result.requests += group["requests"]
        result.send_errors += group["errors"]
        result.sending += group.get("sending", 0)
    result.observed_samples = len(observed)
    complete = bool(
        total
        and len(observed) == total
        and not result.observation_failed
        and not result.sending
        and not result.send_errors
    )
    if source == "archive" and not evidence.get("final"):
        complete = False
    for field in FIELDS:
        wanted = sent.get(field)
        actual, mismatch, missing = None, False, False
        for group in groups:
            value = group["values"].get(field)
            if field == "concurrency":
                value = allocation.get(field)
            if field == "service":
                value = wanted if value is True else "目标不匹配" if value is False else None
            equal = value == wanted
            if field == "dataset" and wanted:
                aliases = {wanted, ALIASES.get(wanted)} - {None}
                equal = value in aliases
                if allocation.get("dataset") and allocation["dataset"] not in aliases:
                    value, equal = allocation["dataset"], False
            if actual is None:
                actual = value
            if value is None or wanted is None:
                missing = True
            elif not equal:
                if not mismatch:
                    actual = value
                mismatch = True
                affected.update(group["indices"])
                when = datetime.fromisoformat(group["first"])
                if result.first_difference is None or when < result.first_difference:
                    result.first_difference = when
                    result.first_sample = (
                        group["first_index"]
                        if group.get("first_index") is not None
                        else group["indices"][0]
                    ) + 1
        status = "mismatch" if mismatch else "matched" if complete and not missing else "pending"
        result.fields.append(RouteField(field=field, expected=wanted, actual=actual, status=status))
    result.affected_samples = len(affected)
    if affected:
        result.status = "mismatch"
    elif all(field.status == "matched" for field in result.fields):
        result.status = "matched"
    return result


async def lookup(session, run_id, job_id):
    job = await session.scalar(select(DatasetExecution).filter_by(run_id=run_id, id=job_id))
    if job is None:
        job = await session.scalar(
            select(ExecutionShard)
            .join(ExecutionRound, ExecutionShard.round_id == ExecutionRound.id)
            .where(ExecutionRound.run_id == run_id, ExecutionShard.id == job_id)
        )
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


async def decisions(session, run_id, job_id):
    rows = await session.scalars(select(JobRouteEvent).filter_by(run_id=run_id, job_id=job_id))
    events = {row.kind: row.details for row in rows}
    return events.get("routed", {}), events.get("frozen", {})


async def observe(sessions, settings, run_id, job, progress, *, terminal=False):
    """Consume only this execution's native progress. Keep storage faults out of scoring."""
    if (
        not supported(job.payload)
        or not isinstance(progress, dict)
        or progress.get("job_id") != str(job.id)
    ):
        return
    raw = progress.pop("route_observation", None)
    if not raw and not terminal:
        return
    try:
        async with sessions() as session:
            sent, _ = await decisions(session, run_id, job.id)
        if not raw:
            if sent.get("observed") is True:
                await record(sessions, run_id, job, "observation_failed", stage="observer")
            return
        evidence = sanitize(raw, len(job.payload["samples"]))
        result = compare(job.payload, sent, evidence, "live")
        if result.affected_samples:
            await record(
                sessions,
                run_id,
                job,
                "mismatch",
                first_sample=result.first_sample,
                fields="、".join(f.field for f in result.fields if f.status == "mismatch"),
            )
        if evidence["failed"] or (terminal and not evidence["final"]):
            await record(sessions, run_id, job, "observation_failed", stage="observer")
        if not terminal:
            progress["route_observation"] = evidence
            return
        bundle = {
            "run_id": str(run_id),
            "job_id": str(job.id),
            "source": "aisbench.route.v1",
            "launch": job.launch_sha256,
            "evidence": evidence,
        }
        sha = digest(bundle)
        key = f"execution-routes/{run_id}/{job.id}/{sha}.json"
        await asyncio.to_thread(write_manifest, settings, key, canonical_manifest(bundle))
        stored = await asyncio.to_thread(
            read_manifest, settings, SimpleNamespace(object_key=key, sha256=sha)
        )
        if stored != bundle:
            raise ValueError("Route archive readback failed")
        async with sessions() as session, session.begin():
            await session.execute(
                insert(UnifiedArtifact)
                .values(
                    run_id=run_id,
                    collection_key="route:" + str(job.id),
                    object_key=key,
                    sha256=sha,
                    manifest=bundle,
                )
                .on_conflict_do_nothing()
            )
    except Exception:  # noqa: BLE001 - telemetry must not change execution
        if not raw:
            logger.warning("Route dispatch decision unavailable job=%s", job.id)
            return
        await record(
            sessions, run_id, job, "observation_failed", stage="archive" if terminal else "observer"
        )


async def check(session, settings, run_id, job):
    sent, frozen = await decisions(session, run_id, job.id)
    task = job.payload
    source, data, sha = "missing", {}, None
    artifact = await session.scalar(
        select(UnifiedArtifact).filter_by(run_id=run_id, collection_key="route:" + str(job.id))
    )
    try:
        if artifact:
            bundle = await asyncio.to_thread(read_manifest, settings, artifact)
            if (
                bundle["run_id"] != str(run_id)
                or bundle["job_id"] != str(job.id)
                or bundle["launch"] != job.launch_sha256
                or bundle["source"] != "aisbench.route.v1"
            ):
                raise ValueError("Mismatched archive")
            data = sanitize(bundle["evidence"], len(task["samples"]))
            source, sha = "archive", artifact.sha256
        elif job.state not in {"succeeded", "failed", "cancelled"}:
            progress = (job.summary or {}).get("progress") or {}
            if progress.get("job_id") == str(job.id) and progress.get("route_observation"):
                data = sanitize(progress["route_observation"], len(task["samples"]))
                source = "live"
    except Exception:  # noqa: BLE001 - telemetry must not change execution
        source, data = "unverified", {}
    result = compare(task, sent or frozen, data if sent else {}, source)
    if source == "missing" and sent.get("observed"):
        failure = await session.scalar(
            select(JobRouteEvent.id).filter_by(
                run_id=run_id, job_id=job.id, kind="observation_failed"
            )
        )
        result.observation_failed = failure is not None
    result.sha256 = sha
    return result
