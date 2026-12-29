"""Per-reply metrics from this execution's monitor and archived case evidence."""

import asyncio
import re
from collections import defaultdict
from datetime import datetime

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field
from sqlalchemy import select

from autoeval.catalog.datasets import read_manifest
from autoeval.evaluation.models import DatasetExecution, ExecutionRound, ExecutionShard
from autoeval.evaluation.task_monitor import MonitorBinding
from autoeval.reporting.models import CaseExecutionRecord, UnifiedArtifact, UnifiedCollection
from autoeval_runtime.answer_quality import (
    agent_output_total,
    archived_replies,
    combine_streams,
    measured,
    merge_reply,
)


class Counts(BaseModel):
    replies: int
    known_length: int
    average: float | None
    maximum: int | None
    truncated: int
    known_truncated: int
    empty: int
    known_empty: int


class QualityView(BaseModel):
    total: Counts
    datasets: dict[str, Counts]
    sources: list[str]
    observed_at: str | None


class ReplyItem(BaseModel):
    execution_id: str | None = Field(default=None, exclude=True)
    dataset: str
    repeat_index: int = 1
    sample: str
    round: int
    attempt: int
    number: int | None
    tokens: int | None
    reason: str | None
    kind: str
    truncated: bool | None
    empty: bool | None
    source: str
    observed_at: str | None
    attempt_tokens: int | None


class ReplyPage(BaseModel):
    items: list[ReplyItem]
    total: int


def safe_stamp(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def merge_observations(old, observed, stamp):
    result = {(g["sample"], g.get("trial") or g["attempt"]): g for g in old}
    for g in observed:
        attempt = g.get("attempt")
        if type(attempt) is not int or attempt < 1 or not isinstance(g.get("sample"), str):
            continue
        key = (g["sample"], g.get("trial") or attempt)
        prev = result.get(key, {}).get("replies", [])
        snapshot = g.get("trial") and g.get("complete_snapshot")
        # A partially written trajectory can disappear for one poll.
        if snapshot and len(g.get("replies", [])) < len(prev):
            continue
        rows = [] if snapshot else list(prev)
        for i, value in enumerate(g.get("replies", [])):
            if not isinstance(value, dict):
                continue
            reason = value.get("reason")
            row = {
                "tokens": measured(value.get("tokens")),
                "reason": reason
                if reason
                in (
                    "stop",
                    "length",
                    "max_tokens",
                    "max_output_tokens",
                    "end_turn",
                    "tool_calls",
                    "tool_use",
                    "function_call",
                    "stop_sequence",
                    "content_filter",
                )
                else None,
                "kind": value.get("kind")
                if value.get("kind") in ("answer", "tool", "error", "timeout")
                else "unknown",
                **{
                    name: value[name] if type(value.get(name)) is bool else None
                    for name in ("empty", "truncated")
                },
                "observed_at": safe_stamp(value.get("observed_at")),
            }
            identifier = value.get("response_key")
            if isinstance(identifier, str) and re.fullmatch("[0-9a-f]{64}", identifier):
                row["response_key"] = identifier
            if not row["observed_at"]:
                old = prev[i] if i < len(prev) else None
                if old and (not snapshot or {**row, "observed_at": old["observed_at"]} == old):
                    row["observed_at"] = old["observed_at"]
                else:
                    row["observed_at"] = stamp
            if i < len(rows):
                rows[i] = merge_reply(prev[i], row)
            else:
                rows.append(row)
        result[key] = {
            "sample": key[0],
            "trial": g.get("trial"),
            "attempt": attempt,
            "replies": rows,
        }
    return list(result.values())


def summarize(rows):
    replies = [r for r in rows if r.number is not None]
    lengths = [r.tokens for r in replies if r.tokens is not None]
    return Counts(
        replies=len(replies),
        known_length=len(lengths),
        average=sum(lengths) / len(lengths) if lengths else None,
        maximum=max(lengths, default=None),
        truncated=sum(r.truncated is True for r in replies),
        known_truncated=sum(r.truncated is not None for r in replies),
        empty=sum(r.empty is True for r in replies),
        known_empty=sum(r.empty is not None for r in replies),
    )


async def jobs_by_round(session, run_id):
    first = await session.scalars(select(DatasetExecution).where(DatasetExecution.run_id == run_id))
    later = await session.execute(
        select(ExecutionRound.number, ExecutionShard)
        .join(ExecutionShard, ExecutionShard.round_id == ExecutionRound.id)
        .where(ExecutionRound.run_id == run_id)
    )
    return [(1, job) for job in first] + list(later)


async def quality_rows(session, settings, run, basis, *, dataset_key=None, sample_id=None):
    job_rows = await jobs_by_round(session, run.id)
    if dataset_key is not None:
        job_rows = [(n, job) for n, job in job_rows if job.payload["dataset"] == dataset_key]
    jobs = {str(job.id): (n, job.payload["dataset"], job.payload.get("repeat_index", 1)) for n, job in job_rows}
    last = run.state in {"completed", "cancelled", "failed"}
    groups = {}
    monitors = await session.scalars(select(MonitorBinding).where(MonitorBinding.run_id == run.id))
    for binding in monitors:
        job = jobs.get((binding.identity or {}).get("child_id"))
        if not job:
            continue
        number, dataset, index = job
        for group in (binding.latest or {}).get("answer_observations", []):
            if sample_id is not None and sample_id != group["sample"]:
                continue
            key = (dataset, index, group["sample"], number, group.get("trial") or group["attempt"])
            groups[key] = (
                group["attempt"],
                None,
                [{**row, "source": "last" if last else "live"} for row in group["replies"]],
                None,
            )
    query = select(CaseExecutionRecord).where(
        CaseExecutionRecord.run_id == run.id, CaseExecutionRecord.state != "started"
    )
    if dataset_key is not None:
        query = query.where(CaseExecutionRecord.dataset_key == dataset_key)
    if sample_id is not None:
        query = query.where(CaseExecutionRecord.sample_id == sample_id)
    records = list(await session.scalars(query))
    # Archive numbers are global per sample; a live retry starts again at native attempt 1.
    earlier = defaultdict(dict)
    for record in records:
        meta = record.tool_metadata or {}
        collection = meta.get("execution_collection_key") or ""
        n = jobs.get(collection.removeprefix("round-shard:"), (1,))[0]
        counts = earlier[record.dataset_key, getattr(record, "repeat_index", 1), record.sample_id]
        counts[n] = max(counts.get(n, 0), record.attempt_no)
    for key, (attempt, total, replies, stamp) in list(groups.items()):
        dataset, index, sample, number, _ = key
        offset = max((v for n, v in earlier[dataset, index, sample].items() if n < number), default=0)
        groups[key] = (attempt + offset, total, replies, stamp)
    execution_ids = {}
    originals = {}
    native = {}
    if any((r.tool_metadata or {}).get("quality_replies") is None for r in records):
        # Read each verified collection once, including jobs with thousands of samples.
        for n, job in job_rows:
            dataset = job.payload["dataset"]
            index = job.payload.get("repeat_index", 1)
            key = job.task_id if n == 1 else f"round-shard:{job.id}"
            collection = await session.scalar(
                select(UnifiedCollection).where(
                    UnifiedCollection.run_id == run.id, UnifiedCollection.collection_key == key
                )
            )
            if collection:
                try:
                    body = await asyncio.to_thread(read_manifest, settings, collection)
                    for case in body.get("cases", []):
                        originals[dataset, index, n, case.get("case_id"), case.get("attempt")] = case
                except (OSError, ValueError, BotoCoreError, ClientError):
                    pass
            if dataset in {"GPQA", "MMMU-Pro"}:
                from autoeval.planning.planning_observations import case_contract
                from autoeval_runtime.native_predictions import selected

                artifact = await session.scalar(
                    select(UnifiedArtifact).where(
                        UnifiedArtifact.run_id == run.id,
                        UnifiedArtifact.collection_key == f"planning-native:{job.id}",
                    )
                )
                if artifact:
                    try:
                        bundle = await asyncio.to_thread(read_manifest, settings, artifact)
                        contract = case_contract(job.payload)
                        if (
                            bundle.get("contract") == contract
                            and bundle.get("child_id") == str(job.id)
                            and bundle.get("run_id") == str(run.id)
                        ):
                            for tool_id, (result, _) in selected(bundle["files"], contract).items():
                                native[dataset, index, n, contract["sample_ids"][tool_id], 1] = result
                    except (OSError, ValueError, BotoCoreError, ClientError):
                        pass
    for record in records:
        meta = record.tool_metadata or {}
        collection = meta.get("execution_collection_key", "")
        number = jobs.get(collection.removeprefix("round-shard:"), (1,))[0]
        agent = record.dataset_key in {"DeepSWE", "AutomationBench"}
        replies = meta.get("quality_replies")
        trial = meta.get("quality_trial")
        total = meta.get("quality_attempt_tokens", meta.get("output_tokens")) if agent else None
        index = getattr(record, "repeat_index", 1)
        identity = (
            record.dataset_key,
            index,
            number,
            record.sample_id,
            meta.get("native_attempt_no", record.attempt_no),
        )
        if replies is None and identity in originals:
            raw = {**originals[identity], **native.get(identity, {})}
            replies = archived_replies(raw, agent)
            if agent:
                total = agent_output_total(raw)
            trial = raw.get("trial_name") or raw.get("trial_dir")
        if replies is None and record.object_key:
            try:
                evidence = await asyncio.to_thread(read_manifest, settings, record)
                raw = evidence.get("raw", evidence)
                replies = archived_replies(raw, agent)
                if agent:
                    total = agent_output_total(raw)
                trial = raw.get("trial_name") or raw.get("trial_dir")
            except (OSError, ValueError, BotoCoreError, ClientError):
                replies = []
        if not replies and not agent and meta.get("output_tokens") is not None:
            replies = archived_replies(meta, False)
        local_no = meta.get("native_attempt_no", record.attempt_no)
        key = (record.dataset_key, index, record.sample_id, number, trial or local_no)
        execution_ids[key] = str(record.id)
        previous = groups.get(key, (0, None, [], None))[2]
        stamp = record.finished_at.isoformat() if record.finished_at else None
        if agent and meta.get("quality_snapshot"):
            previous = []
        if agent and replies and previous:
            # Cancellation can leave only the last callback. Join within the trial
            # before assigning display numbers, never by the callback's position.
            callbacks = [{**item, "source": "mixed"} for item in previous]
            replies = combine_streams(replies, callbacks)
            previous = []
        merged = list(previous)
        for i, reply in enumerate(replies or []):
            live = previous[i] if i < len(previous) else {}
            values = {k: v for k, v in reply.items() if v is not None}
            supplemented = any(
                live.get(k) is not None and k not in values
                for k in ("tokens", "truncated", "empty")
            )
            row = {
                **merge_reply(live, values),
                "source": "mixed" if supplemented else reply.get("source", "archived"),
                "observed_at": safe_stamp(reply.get("observed_at"))
                or live.get("observed_at")
                or stamp,
            }
            if i < len(merged):
                merged[i] = row
            else:
                merged.append(row)
        groups[key] = (record.attempt_no, total, merged, stamp)
    rows = []
    latest = {}
    for key, (attempt, total, replies, stamp) in groups.items():
        dataset, index, sample, number, _ = key
        latest[dataset, index, sample] = max(latest.get((dataset, index, sample), (0, 0)), (number, attempt))
        if total is None and replies and all(r.get("tokens") is not None for r in replies):
            total = sum(r["tokens"] for r in replies)
        for i, row in enumerate(replies or [{}], 1):
            rows.append(
                ReplyItem(
                    execution_id=execution_ids.get(key),
                    dataset=dataset,
                    repeat_index=index,
                    sample=sample,
                    round=number,
                    attempt=attempt,
                    number=i if replies else None,
                    attempt_tokens=total,
                    tokens=row.get("tokens"),
                    truncated=row.get("truncated"),
                    empty=row.get("empty"),
                    kind=row.get("kind", "attempt"),
                    observed_at=row.get("observed_at") or stamp,
                    reason=row.get("reason"),
                    source=row.get("source", "archived"),
                )
            )
    return sorted(
        (r for r in rows if basis == "all" or latest[r.dataset, r.repeat_index, r.sample] == (r.round, r.attempt)),
        key=lambda r: (r.dataset, r.repeat_index, r.sample, r.round, r.attempt, r.number or 0),
    )


def overview(rows):
    groups = defaultdict(list)
    for row in rows:
        key = row.dataset if row.repeat_index == 1 else f"{row.dataset}#{row.repeat_index}"
        groups[key].append(row)
    return QualityView(
        total=summarize(rows),
        datasets={k: summarize(v) for k, v in groups.items()},
        sources=sorted({r.source for r in rows}),
        observed_at=max((r.observed_at for r in rows if r.observed_at), default=None),
    )
