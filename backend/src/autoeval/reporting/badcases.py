"""Compare one report's cases with approved history sharing the scoring config.

The scoring adapts the T1 branch of the harbor badcase skill: hard signals, a
Beta-Binomial shrinkage pass rate, and an explicit low-confidence fallback when
no approved same-config history exists. IRT and cross-config neighbour voting
are intentionally out of scope because history is restricted to the same model
service and execution conditions. Target placement and case concurrency are
execution logistics; server/placement changes and parallelism do not make an
otherwise identical model/data configuration incomparable. Only approved
history is included; approved repeats are separate measurements.
"""

import asyncio
import copy
import hashlib
import math
import threading
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from autoeval.catalog.dataset_identity import report_dataset
from autoeval.catalog.datasets import canonical_manifest, read_manifest
from autoeval.catalog.standard_inputs import StandardInputVersion
from autoeval.evaluation.models import EvaluationReport
from autoeval.evaluation.repetitions import repetition_fields
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.models import CaseExecutionRecord
from autoeval.reporting.report_integrity import verified_report_body
from autoeval.reporting.subtask_reviews import (
    CANONICAL_DATASETS,
    canonical_dataset_name,
    section_repeat,
    subtask_review_data,
    subtask_review_entries,
    subtask_review_status,
)
from autoeval.reporting.unified_outputs import parse_output

ALPHA = 1.0
BETA = 1.0
MIN_HISTORY = 3
P_THRESHOLD = 0.5
SOFT_WEIGHT = 0.25
SOFT_CAP = 2.0
BAND_RANK = {"high": 2, "low": 1, "non_badcase": 0}

router = APIRouter(prefix="/api/autoeval/v1", tags=["badcase comparison"])


def canonical_dataset(context):
    tasks = context_tasks(context)
    task_dataset = (
        tasks[0].get("dataset")
        if len(tasks) == 1 and isinstance(tasks[0], dict)
        else None
    )
    identity = task_dataset or context.get("dataset_key") or report_dataset(context)
    return canonical_dataset_name(identity)


def context_tasks(context):
    tasks = (context.get("inputs") or {}).get("tasks") or []
    return tasks if isinstance(tasks, list) else []


def section_samples(context):
    task = context_tasks(context)
    samples = context.get("samples") or (task[0].get("samples") if len(task) == 1 else []) or []
    return [sample["sample_id"] for sample in samples if isinstance(sample, dict)]


def config_view(context):
    task = context_tasks(context)
    task = task[0] if len(task) == 1 else None
    frozen = context.get("parameters") or {}
    if task:
        params = ((task.get("compilation") or {}).get("config") or {}).get("params") or {}
        generation = params.get("generation_kwargs", params.get("sampling_args", {})) or {}
        output = params.get("max_out_len", generation.get("max_tokens"))
        temperature = generation.get("temperature")
        top_p = generation.get("top_p")
        concurrency = task.get("concurrency")
        scope = task.get("subset_scope")
        manifest_sha256 = task.get("manifest_sha256")
        tool_revision = (task.get("tool") or {}).get("revision")
    else:
        output = frozen.get("output")
        temperature = frozen.get("temperature")
        top_p = frozen.get("top_p")
        concurrency = frozen.get("concurrency")
        scope = frozen.get("scope")
        manifest_sha256 = context.get("manifest_sha256")
        tool_revision = (context.get("tool") or {}).get("revision")
    return {
        "remote_model": context.get("remote_model"),
        "target_id": context.get("target_id"),
        "manifest_sha256": manifest_sha256,
        "tool_revision": tool_revision,
        "output": output,
        "concurrency": concurrency,
        "temperature": temperature,
        "top_p": top_p,
        "scope": str(scope).lower() if scope is not None else None,
    }


def config_signature(config):
    raw = canonical_manifest(config)
    return hashlib.sha256(raw).hexdigest()


def same_config(left, right):
    # Compare the scoring-relevant model/data configuration. The target binding
    # (server placement) and concurrency are execution logistics; a changed
    # target row or parallelism should not hide otherwise identical history.
    keys = (
        "remote_model",
        "manifest_sha256",
        "tool_revision",
        "output",
        "temperature",
        "top_p",
        "scope",
    )
    return all(left.get(key) == right.get(key) for key in keys)


def dataset_keys_for(dataset_key):
    """Physical dataset spellings accepted for one canonical dataset."""
    if dataset_key == "GPQA-Diamond":
        return {"GPQA", "GPQA_diamond", "GPQA-Diamond"}
    return {dataset_key} if dataset_key else set()


def section_task(context):
    tasks = context_tasks(context)
    return tasks[0] if len(tasks) == 1 else None


def section_subcommand(context):
    task = section_task(context)
    if task:
        return (((task.get("compilation") or {}).get("config") or {}).get("subcommand"))
    return context.get("subcommand")


def section_dataset_key(context):
    task = section_task(context)
    return task.get("dataset") if task else context.get("dataset_key")


def section_cases(context, archive, settings):
    """Return (case map, from_archive) for one dataset section."""
    sample_ids = section_samples(context)
    dataset_key = section_dataset_key(context)
    if archive:
        row = SimpleNamespace(object_key=archive["object_key"], sha256=archive["sha256"])
        body = read_manifest(settings, row)
        cases, _ = parse_output(
            canonical_manifest(body),
            {dataset_key: sample_ids},
            dataset_key,
        )
        latest = {}
        for case in cases:
            latest[case["sample_id"]] = case
        return latest, True
    return {}, False


def record_view(row, trace_status="unsupported"):
    metadata = row.tool_metadata if isinstance(row.tool_metadata, dict) else {}
    score = metadata.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        score = None
    return {
        "score": score,
        "state": row.state,
        "attempt_no": row.attempt_no,
        "error_code": row.error_code,
        "has_evidence": row.sha256 is not None,
        "evidence_status": "available" if row.sha256 is not None else "unavailable",
        "score_status": "scored" if score is not None else "missing",
        "missing": False,
        "trace_status": trace_status,
        "input_tokens": metadata.get("input_tokens"),
        "output_tokens": metadata.get("output_tokens"),
        "duration_sec": metadata.get("duration_sec"),
        "tool_started_at": metadata.get("tool_started_at"),
        "tool_finished_at": metadata.get("tool_finished_at"),
        "status": metadata.get("status"),
    }


def missing_case():
    return {
        "score": None,
        "state": "missing",
        "attempt_no": 0,
        "error_code": None,
        "has_evidence": False,
        "evidence_status": "unavailable",
        "score_status": "missing",
        "missing": True,
        "trace_status": "unsupported",
        "input_tokens": None,
        "output_tokens": None,
        "duration_sec": None,
        "tool_started_at": None,
        "tool_finished_at": None,
        "status": "missing",
    }


async def latest_records(session, run_id, sample_ids, dataset_keys=None, repeat_index=1,
                         *, archived_cases=None, original_only=False):
    if not sample_ids:
        return {}
    query = select(CaseExecutionRecord).where(
        CaseExecutionRecord.run_id == run_id,
        CaseExecutionRecord.sample_id.in_(sample_ids),
        CaseExecutionRecord.repeat_index == repeat_index,
    )
    if dataset_keys:
        query = query.where(CaseExecutionRecord.dataset_key.in_(sorted(dataset_keys)))
    rows = (
        await session.scalars(
            query.order_by(CaseExecutionRecord.attempt_no)
        )
    ).all()
    latest = {}
    for row in rows:
        if original_only and (row.tool_metadata or {}).get("execution_collection_key"):
            continue
        if archived_cases is not None:
            case = archived_cases.get(row.sample_id)
            if case is None or row.attempt_no != case["attempt_no"]:
                continue
        latest[row.sample_id] = row
    return latest


async def trace_statuses(session, rows):
    if not rows:
        return {}
    from autoeval.reporting.langfuse_integration import TraceImport

    imports = (
        await session.scalars(
            select(TraceImport).where(TraceImport.attempt_id.in_([row.id for row in rows]))
        )
    ).all()
    return {row.attempt_id: row.status for row in imports}


async def dataset_cases(session, settings, run_id, context, archive, dataset_key):
    sample_ids = section_samples(context)
    try:
        cases, from_archive = await _section_cases_async(settings, context, archive)
    except (ValueError, KeyError, TypeError, OSError):
        cases, from_archive = {}, False
    records = await latest_records(
        session, run_id, sample_ids, dataset_keys_for(dataset_key),
        (section_task(context) or {}).get("repeat_index", 1),
        archived_cases=cases if archive else None, original_only=not archive,
    )
    statuses = await trace_statuses(session, list(records.values()))
    result = {}
    for sample_id in sample_ids:
        record = records.get(sample_id)
        if record is not None:
            current = record_view(record, statuses.get(record.id, "unsupported"))
            if sample_id in cases:
                case = cases[sample_id]
                if case.get("error_code"):
                    current.update(
                        state="failed", status=case["status"], error_code=case["error_code"]
                    )
                current["score"] = case["score"]
                current["attempt_no"] = case["attempt_no"]
                current["has_evidence"] = True
                current["evidence_status"] = "available"
                current["score_status"] = "scored" if case["score"] is not None else "missing"
            result[sample_id] = current
        elif sample_id in cases:
            case = cases[sample_id]
            result[sample_id] = {
                "score": case["score"],
                "state": "succeeded" if case["status"] == "success" else "failed",
                "attempt_no": case["attempt_no"],
                "error_code": case.get("error_code"),
                "has_evidence": True,
                "evidence_status": "available",
                "score_status": "scored" if case["score"] is not None else "missing",
                "missing": False,
                "trace_status": "unsupported",
                "input_tokens": case["input_tokens"],
                "output_tokens": case["output_tokens"],
                "duration_sec": case["duration_sec"],
                "tool_started_at": case["tool_started_at"],
                "tool_finished_at": case["tool_finished_at"],
                "status": case["status"],
            }
        else:
            result[sample_id] = missing_case()
    return result, from_archive or bool(cases)


async def _section_cases_async(settings, context, archive):
    if not archive:
        return {}, False
    key = (
        str(archive.get("sha256") or ""),
        str(archive.get("object_key") or ""),
        str(section_dataset_key(context) or ""),
    )
    with _SECTION_CASES_CACHE_LOCK:
        cached = _SECTION_CASES_CACHE.get(key)
        if cached is not None:
            _SECTION_CASES_CACHE.move_to_end(key)
            return cached, True
    cases, from_archive = await asyncio.to_thread(section_cases, context, archive, settings)
    if cases:
        with _SECTION_CASES_CACHE_LOCK:
            _SECTION_CASES_CACHE[key] = cases
            if len(_SECTION_CASES_CACHE) > _SECTION_CASES_CACHE_SIZE:
                _SECTION_CASES_CACHE.popitem(last=False)
    return cases, from_archive


def history_stats(entries):
    scores = [entry["score"] for entry in entries if entry.get("score") is not None]
    n = len(scores)
    k = sum(1 for score in scores if score >= 1)
    return {
        "n": n,
        "k": k,
        "mean": round(sum(scores) / n, 4) if n else None,
        "scores": entries,
    }


def soft_signals(current, subcommand):
    failures = (
        current["state"] == "failed"
        or current["error_code"]
        or current["score"] is None
        or current["score"] < 1
    )
    if not failures:
        return []
    signals = []
    if current.get("input_tokens") is None and current.get("output_tokens") is None:
        signals.append("no-tokens")
    if not current.get("has_evidence"):
        signals.append("no-evidence")
    if subcommand == "harbor_agent":
        if current.get("trace_status") not in {"succeeded"}:
            signals.append("no-trace")
        if current.get("duration_sec") is None:
            signals.append("no-duration")
    return signals


def verdict(current, stats, signals, subcommand):
    multiplier = round(min(SOFT_CAP, 1.0 + SOFT_WEIGHT * len(signals)), 4)
    if current.get("missing"):
        return {
            "is_badcase": False,
            "band": "non_badcase",
            "suspicion": 0.0,
            "method": "missing",
            "confidence": "missing",
            "p_hat": None,
            "hard_signals": [],
            "soft_signals": [],
            "multiplier": 1.0,
            "why_not_badcase": "missing_execution：清单内没有执行记录，不纳入模型能力判定",
            "reasons": ["清单内缺测，不纳入模型能力判定"],
        }
    hard = []
    if current["state"] == "failed":
        hard.append("execution-failed")
    if current.get("error_code"):
        hard.append("exception:" + current["error_code"])
    if current.get("score") is None:
        hard.append("score-missing")
    reason_prefix = "执行异常：" + ", ".join(hard) if hard else None

    if hard:
        return {
            "is_badcase": True,
            "band": "high",
            "suspicion": round(1.0 * multiplier, 4),
            "method": "hard",
            "confidence": "hard",
            "p_hat": 0.0,
            "hard_signals": hard,
            "soft_signals": signals,
            "multiplier": multiplier,
            "why_not_badcase": None,
            "reasons": [reason_prefix],
        }

    passed = current.get("score") is not None and current["score"] >= 1
    if passed:
        if not current.get("has_evidence"):
            return {
                "is_badcase": False,
                "band": "low",
                "suspicion": round(0.5 * multiplier, 4),
                "method": "suspicious_pass",
                "confidence": "suspicious-pass",
                "p_hat": None,
                "hard_signals": [],
                "soft_signals": signals,
                "multiplier": multiplier,
                "why_not_badcase": None,
                "reasons": ["本次通过但缺少执行证据，需人工核验"],
            }
        return {
            "is_badcase": False,
            "band": "non_badcase",
            "suspicion": 0.0,
            "method": "pass",
            "confidence": "pass",
            "p_hat": None,
            "hard_signals": [],
            "soft_signals": signals,
            "multiplier": multiplier,
            "why_not_badcase": None,
            "reasons": ["本次通过"],
        }

    n = stats["n"]
    if n == 0:
        return {
            "is_badcase": True,
            "band": "low",
            "suspicion": round(0.5 * multiplier, 4),
            "method": "fallback",
            "confidence": "fallback/no-history",
            "p_hat": None,
            "hard_signals": [],
            "soft_signals": signals,
            "multiplier": multiplier,
            "why_not_badcase": None,
            "reasons": ["没有同配置已审核历史，仅做失败复盘，不能推断本不该失败"],
        }

    p_hat = (stats["k"] + ALPHA) / (n + ALPHA + BETA)
    is_badcase = p_hat >= P_THRESHOLD
    if is_badcase:
        band = "high" if p_hat <= P_THRESHOLD else "low"
        confidence = "T1/exact" if n >= MIN_HISTORY else "T1/low-n"
        reasons = [f"同配置历史通过率 {p_hat:.1%}，本次未通过"]
        if n < MIN_HISTORY:
            reasons.append(f"历史仅 {n} 条，低置信")
        return {
            "is_badcase": True,
            "band": band,
            "suspicion": round((1.0 - p_hat) * multiplier, 4),
            "method": "T1",
            "confidence": confidence,
            "p_hat": round(p_hat, 4),
            "hard_signals": [],
            "soft_signals": signals,
            "multiplier": multiplier,
            "why_not_badcase": None,
            "reasons": reasons,
        }
    return {
        "is_badcase": False,
        "band": "non_badcase",
        "suspicion": 0.0,
        "method": "T1",
        "confidence": "T1/exact" if n >= MIN_HISTORY else "T1/low-n",
        "p_hat": round(p_hat, 4),
        "hard_signals": [],
        "soft_signals": signals,
        "multiplier": multiplier,
        "why_not_badcase": (
            f"low-expected-pass-rate: p_hat={p_hat:.4f} < {P_THRESHOLD:.2f}，"
            "该题对当前配置本就期望失败"
        ),
        "reasons": [f"同配置历史通过率 {p_hat:.1%}，属预期失败"],
    }


def sort_cases(cases):
    return sorted(
        cases,
        key=lambda item: (
            -BAND_RANK[item["verdict"]["band"]],
            -item["verdict"]["suspicion"],
            item["sample_id"],
        ),
    )


def legacy_task_context(frozen, task):
    """把历史 planned-run.v1 快照中的单个子任务投影为独立上下文。"""
    value = dict(frozen)
    copied_task = copy.deepcopy(task)
    inputs = value.get("inputs") if isinstance(value.get("inputs"), dict) else {}
    value["inputs"] = {**inputs, "tasks": [copied_task]}
    value["dataset_key"] = copied_task.get("dataset")
    value["samples"] = copied_task.get("samples") or []
    value["manifest_id"] = copied_task.get("manifest_id")
    value["manifest_sha256"] = copied_task.get("manifest_sha256")
    value["config_version_id"] = copied_task.get("compilation_id")
    value["tool"] = copied_task.get("tool")
    return value


def legacy_task_summary(report, frozen, task, dataset_key=None):
    summary = report.summary if isinstance(report.summary, dict) else {}
    results = summary.get("dataset_results")
    if isinstance(results, list) and results:
        if dataset_key is None:
            dataset_key = canonical_dataset(legacy_task_context(frozen, task))
        else:
            dataset_key = canonical_dataset_name(dataset_key)
        task_repeat = section_repeat(task)
        for item in results:
            if not isinstance(item, dict):
                continue
            item_dataset = CANONICAL_DATASETS.get(str(item.get("dataset_key")), None)
            if item_dataset != dataset_key:
                continue
            if section_repeat(item) != task_repeat:
                continue
            inner = item.get("summary")
            if isinstance(inner, dict):
                return inner
    if len(context_tasks(frozen)) == 1:
        return summary
    return {"validity": report.validity, "accuracy": None}


def report_sections(report, snapshot, body):
    if body.get("schema_version") == "task-report.v2":
        sections = []
        for section in body.get("datasets") or []:
            context = section.get("context") or {}
            dataset_key = CANONICAL_DATASETS.get(
                str(section.get("dataset_key") or ""), canonical_dataset(context)
            )
            sections.append({**section, "dataset_key": dataset_key})
        return sections
    context = snapshot.canonical_body
    tasks = context_tasks(context)
    if len(tasks) > 1:
        sections = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            task_context = legacy_task_context(context, task)
            section_dataset = canonical_dataset(task_context)
            summary = legacy_task_summary(report, context, task, section_dataset)
            sections.append(
                {
                    "dataset_key": section_dataset,
                    **repetition_fields(task),
                    "summary": summary,
                    "validity": (summary or {}).get("validity") or report.validity,
                    "context": task_context,
                    "archive": None,
                }
            )
        if sections:
            return sections
    return [
        {
            "dataset_key": canonical_dataset(context),
            "summary": report.summary,
            "validity": report.validity,
            "context": context,
            "archive": None,
        }
    ]


async def selected_report(session, run_id, report_id=None):
    query = select(EvaluationReport).where(EvaluationReport.run_id == run_id)
    if report_id is None:
        return await session.scalar(query.where(EvaluationReport.is_current))
    report = await session.scalar(query.where(EvaluationReport.id == report_id))
    if report is None:
        raise HTTPException(404, "Report not found for this run")
    return report


_SECTION_CASES_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_SECTION_CASES_CACHE_SIZE = 512
_SECTION_CASES_CACHE_LOCK = threading.Lock()
_HISTORY_SECTIONS_CACHE: "OrderedDict[tuple, list]" = OrderedDict()
_HISTORY_SECTIONS_CACHE_SIZE = 512
_HISTORY_SECTIONS_CACHE_LOCK = threading.Lock()
_STANDARD_IDENTITY_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_STANDARD_IDENTITY_CACHE_SIZE = 1024
_STANDARD_IDENTITY_CACHE_LOCK = threading.Lock()


async def _standard_identity(session, context):
    task = section_task(context) or {}
    compilation = task.get("compilation") or {}
    input_id = str(compilation.get("input_id") or "").strip()
    if not input_id:
        return None
    key = (input_id,)
    with _STANDARD_IDENTITY_CACHE_LOCK:
        cached = _STANDARD_IDENTITY_CACHE.get(key)
        if cached is not None:
            _STANDARD_IDENTITY_CACHE.move_to_end(key)
            return cached
    try:
        row = await session.get(StandardInputVersion, uuid.UUID(input_id))
    except (TypeError, ValueError):
        return None
    if row is None:
        return None
    files = (row.payload or {}).get("files") or {}
    standard = files.get("standard_config.json") or {}
    identity = {
        "standard_config_sha256": str(standard.get("sha256") or ""),
        "source_model": str(row.source_model or ""),
        "benchmark": str(row.benchmark or ""),
    }
    with _STANDARD_IDENTITY_CACHE_LOCK:
        _STANDARD_IDENTITY_CACHE[key] = identity
        if len(_STANDARD_IDENTITY_CACHE) > _STANDARD_IDENTITY_CACHE_SIZE:
            _STANDARD_IDENTITY_CACHE.popitem(last=False)
    return identity


def _history_sections_from_snapshot(snapshot):
    context = getattr(snapshot, "canonical_body", None)
    context = context if isinstance(context, dict) else {}
    tasks = context_tasks(context)
    if tasks:
        sections = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            task_context = legacy_task_context(context, task)
            sections.append(
                {
                    "dataset_key": canonical_dataset(task_context),
                    **repetition_fields(task),
                    "context": task_context,
                }
            )
        if sections:
            return sections
    return [{"dataset_key": canonical_dataset(context), "context": context}]


async def _history_entries(session, settings, history_rows):
    entries = []
    for history_report, history_run, history_snapshot in history_rows:
        if history_report.execution_origin != "real":
            continue
        key = (
            str(history_report.id),
            str(getattr(history_report, "sha256", "") or ""),
            str(getattr(history_snapshot, "sha256", "") or ""),
        )
        with _HISTORY_SECTIONS_CACHE_LOCK:
            sections = _HISTORY_SECTIONS_CACHE.get(key)
            if sections is not None:
                _HISTORY_SECTIONS_CACHE.move_to_end(key)
        if sections is None:
            sections = _history_sections_from_snapshot(history_snapshot)
            with _HISTORY_SECTIONS_CACHE_LOCK:
                _HISTORY_SECTIONS_CACHE[key] = sections
                if len(_HISTORY_SECTIONS_CACHE) > _HISTORY_SECTIONS_CACHE_SIZE:
                    _HISTORY_SECTIONS_CACHE.popitem(last=False)
        for section in sections:
            identity = await _standard_identity(session, section["context"])
            if identity is not None:
                section["standard_identity"] = identity
        entries.append((history_report, history_run, history_snapshot, sections))
    return entries


def _history_section_match(
    history_report, history_section, dataset_key, standard_identity, repeat_index
):
    history_context = history_section["context"]
    section_dataset = history_section.get("dataset_key") or canonical_dataset(history_context)
    if section_dataset != dataset_key:
        return None
    if not standard_identity or history_section.get("standard_identity") != standard_identity:
        return None
    task = section_task(history_context) or {}
    history_repeat = section_repeat(history_section, task)
    # Approved repeats are separate measurements of the same standard/config.
    review_status = subtask_review_status(history_report, section_dataset, history_repeat)
    if review_status != "approved":
        return None
    return review_status, history_repeat


async def comparable_history(
    session,
    settings,
    history_rows,
    dataset_key,
    standard_identity,
    repeat_index=None,
    history_entries=None,
):
    """Count each matching measurement once while keeping report counts distinct."""
    seen = set()
    report_ids = set()
    report_statuses = {}
    history_scores = {}
    if history_entries is None:
        history_entries = await _history_entries(session, settings, history_rows)
    for history_report, history_run, history_snapshot, raw_sections in history_entries:
        candidates = []
        for history_section in raw_sections:
            match = _history_section_match(
                history_report, history_section, dataset_key, standard_identity, repeat_index
            )
            if match is not None:
                candidates.append((history_section, *match))
        if not candidates:
            continue
        approved_only = all(status == "approved" for _, status, _ in candidates)
        if approved_only:
            report_id = str(history_report.id)
            for history_section, review_status, history_repeat in candidates:
                history_context = history_section["context"]
                history_key = (report_id, dataset_key, history_repeat)
                if history_key in seen:
                    continue
                seen.add(history_key)
                report_ids.add(report_id)
                report_statuses.setdefault(report_id, set()).add(review_status)
                try:
                    history_cases, _ = await _fallback_cases(
                        session, history_report.run_id, history_context, dataset_key
                    )
                except (ValueError, KeyError, TypeError, OSError):
                    history_cases = {}
                task = section_task(history_context) or {}
                for sample_id, case in history_cases.items():
                    if case.get("score") is None:
                        continue
                    history_scores.setdefault(sample_id, []).append(
                        {
                            "report_id": report_id,
                            "review_status": review_status,
                            **repetition_fields(history_section or task),
                            "attempt_no": case.get("attempt_no"),
                            "run_id": str(history_report.run_id),
                            "created_at": history_report.created_at.isoformat(),
                            "score": case["score"],
                        }
                    )
            continue
        status, history_body = await verified_report_body(
            settings,
            history_report,
            history_run,
            history_snapshot,
            verify_case_evidence=False,
        )
        if status != "verified" or history_body is None:
            continue
        report_id = str(history_report.id)
        for history_section in report_sections(history_report, history_snapshot, history_body):
            match = _history_section_match(
                history_report, history_section, dataset_key, standard_identity, repeat_index
            )
            if match is None:
                continue
            review_status, history_repeat = match
            history_context = history_section["context"]
            history_key = (report_id, dataset_key, history_repeat)
            if history_key in seen:
                continue
            seen.add(history_key)
            report_ids.add(report_id)
            report_statuses.setdefault(report_id, set()).add(review_status)
            try:
                history_cases, _ = await _section_cases_async(
                    settings, history_context, history_section.get("archive")
                )
            except (ValueError, KeyError, TypeError, OSError):
                history_cases = {}
            if not history_cases and not history_section.get("archive"):
                history_cases, _ = await _fallback_cases(
                    session, history_report.run_id, history_context, dataset_key
                )
            task = section_task(history_context) or {}
            for sample_id, case in history_cases.items():
                if case.get("score") is None:
                    continue
                history_scores.setdefault(sample_id, []).append(
                    {
                        "report_id": report_id,
                        "review_status": review_status,
                        **repetition_fields(history_section or task),
                        "attempt_no": case.get("attempt_no"),
                        "run_id": str(history_report.run_id),
                        "created_at": history_report.created_at.isoformat(),
                        "score": case["score"],
                    }
                )
    ordered = sorted(report_ids)
    approved_ids = [
        rid for rid in ordered if "approved" in report_statuses.get(rid, set())
    ]
    pending_ids = [
        rid for rid in ordered if rid not in set(approved_ids)
    ]
    return {
        "report_ids": ordered,
        "approved_reports": len(approved_ids),
        "approved_report_ids": approved_ids,
        "pending_reports": len(pending_ids),
        "pending_report_ids": pending_ids,
        "total_reports": len(ordered),
        "scores": history_scores,
    }


async def comparison(session, settings, run_id, report_id=None):
    report = await selected_report(session, run_id, report_id)
    if report is None:
        raise HTTPException(409, "report_not_published")
    run = await session.get(EvaluationRun, run_id)
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if run is None or snapshot is None:
        raise HTTPException(409, "report_evidence_unverified")
    current_verification = asyncio.create_task(
        verified_report_body(settings, report, run, snapshot)
    )
    history_rows = (
        await session.execute(
            select(EvaluationReport, EvaluationRun, RunSnapshot)
            .join(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
            .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
            .where(
                EvaluationReport.run_id != run_id,
                EvaluationReport.is_current.is_(True),
                EvaluationReport.execution_origin == "real",
                EvaluationReport.validity == "complete",
                EvaluationRun.trigger_scope.in_(
                    ["local-operator:evaluation", "local-operator:orchestration"]
                ),
            )
            .order_by(EvaluationReport.created_at)
        )
    ).all()
    history_entries = await _history_entries(session, settings, history_rows)
    current_status, body = await current_verification
    if current_status != "verified" or body is None:
        raise HTTPException(409, "report_evidence_unverified")

    current_sections = report_sections(report, snapshot, body)
    datasets = []
    history_cache = {}
    for section in current_sections:
        context = section["context"]
        dataset_key = section.get("dataset_key") or canonical_dataset(context)
        config = config_view(context)
        standard_identity = await _standard_identity(session, context)
        task = section_task(context) or {}
        repeat_index = section_repeat(section, task)
        history_key = (dataset_key, config_signature(standard_identity or {}), repeat_index)
        if history_key not in history_cache:
            history_cache[history_key] = await comparable_history(
                session,
                settings,
                history_rows,
                dataset_key,
                standard_identity,
                repeat_index=repeat_index,
                history_entries=history_entries,
            )
        history_meta = history_cache[history_key]
        history_scores = history_meta["scores"]

        current_cases, _ = await dataset_cases(
            session, settings, run_id, context, section.get("archive"), dataset_key
        )
        if section.get("archive"):
            for sample_id in section_samples(context):
                current_cases.setdefault(sample_id, missing_case())
        elif not current_cases:
            current_cases, _ = await _fallback_cases(
                session, run_id, context, dataset_key
            )
        subcommand = section_subcommand(context)
        rows = []
        for sample_id, current in current_cases.items():
            stats = history_stats(history_scores.get(sample_id, []))
            signals = soft_signals(current, subcommand)
            result = verdict(current, stats, signals, subcommand)
            delta = (
                round(current["score"] - stats["mean"], 4)
                if current.get("score") is not None and stats["mean"] is not None
                else None
            )
            rows.append(
                {
                    "sample_id": sample_id,
                    "current": current,
                    "history": stats,
                    "delta": delta,
                    "verdict": result,
                }
            )
        rows = sort_cases(rows)
        counts = {
            "total": len(rows),
            "high": 0,
            "low": 0,
            "non_badcase": 0,
            "missing": 0,
        }
        for row in rows:
            counts[row["verdict"]["band"]] += 1
            if row["current"].get("missing"):
                counts["missing"] += 1
        summary = section.get("summary") if isinstance(section.get("summary"), dict) else {}
        if not summary and len(current_sections) == 1 and isinstance(report.summary, dict):
            summary = report.summary
        history_cases = sum(1 for row in rows if row["history"]["n"] > 0)
        report_summary = {
            "accuracy": summary.get("accuracy"),
            "validity": summary.get("validity") or section.get("validity") or report.validity,
            "expected_samples": summary.get("expected_samples", len(rows)),
            "successful_samples": summary.get("successful_samples"),
            "failed_samples": summary.get("failed_samples"),
            "missing_samples": summary.get("missing_samples", counts["missing"]),
            "metric_conversion": summary.get("metric_conversion"),
            "failed_samples_scored_zero": summary.get("failed_samples_scored_zero"),
            "subset_scope": summary.get("subset_scope"),
            "actual_duration_sec": section.get(
                "actual_duration_sec", summary.get("actual_duration_sec")
            ),
        }
        task = section_task(context) or {}
        repeat_index = section_repeat(section, task)
        datasets.append(
            {
                "dataset_key": dataset_key,
                **repetition_fields(section or task),
                "config": {**config, "signature_sha256": history_key[1]},
                "review": subtask_review_data(report, dataset_key, repeat_index),
                "report_summary": report_summary,
                "history_coverage": round(history_cases / len(rows), 4) if rows else 0.0,
                "history": {
                    "approved_reports": history_meta["approved_reports"],
                    "approved_report_ids": history_meta["approved_report_ids"],
                    "pending_reports": history_meta["pending_reports"],
                    "pending_report_ids": history_meta["pending_report_ids"],
                    "total_reports": history_meta["total_reports"],
                    "report_ids": history_meta["report_ids"],
                },
                "summary": counts,
                "cases": rows,
            }
        )

    return {
        "run_id": str(run_id),
        "report_id": str(report.id),
        "generated_at": datetime.now(UTC).isoformat(),
        "report": {
            "validity": report.validity,
            "evidence_status": current_status,
            "review_status": report.review_status,
            "subtask_reviews": subtask_review_entries(report),
            "remote_model": snapshot.canonical_body.get("remote_model"),
            "created_at": report.created_at.isoformat(),
        },
        "algorithm": {
            "name": "beta-binomial-t1",
            "alpha": ALPHA,
            "beta": BETA,
            "min_history": MIN_HISTORY,
            "p_threshold": P_THRESHOLD,
        },
        "history_policy": {
            "review_statuses": ["approved"],
            "excluded_review_statuses": ["pending", "revoked"],
            "review_granularity": "subtask",
            "current_report_only": True,
            "legacy_formats": ["gpqa-report.v1", "planned-report.v1", "planned-run.v1"],
        },
        "datasets": datasets,
    }


async def _fallback_cases(session, run_id, context, dataset_key):
    sample_ids = section_samples(context)
    records = await latest_records(
        session, run_id, sample_ids, dataset_keys_for(dataset_key),
        (section_task(context) or {}).get("repeat_index", 1),
        original_only=True,
    )
    statuses = await trace_statuses(session, list(records.values()))
    cases = {}
    for sample_id, record in records.items():
        cases[sample_id] = record_view(record, statuses.get(record.id, "unsupported"))
    return cases, False


async def report_case(session, settings, run_id, dataset_key, sample_id, attempt_no=None, repeat_index=1, *, report_id=None):
    """Load one normalized case (including its raw inference payload) for export."""
    report = await selected_report(session, run_id, report_id)
    if report is None:
        return None
    run = await session.get(EvaluationRun, run_id)
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if run is None or snapshot is None:
        return None
    status, body = await verified_report_body(settings, report, run, snapshot)
    if status != "verified" or body is None:
        return None
    for section in report_sections(report, snapshot, body):
        section_context = section["context"]
        section_repeat_index = section_repeat(section, section_task(section_context))
        if (
            section_repeat_index != repeat_index
            or canonical_dataset(section_context) != dataset_key
        ):
            continue
        try:
            cases, _ = await _section_cases_async(
                settings, section_context, section.get("archive")
            )
        except (ValueError, KeyError, TypeError, OSError):
            cases = {}
        if not cases and not section.get("archive"):
            cases, _ = await _fallback_cases(
                session, run_id, section_context, dataset_key
            )
        for case_sample_id, case in cases.items():
            if case_sample_id != sample_id:
                continue
            if attempt_no is not None and case.get("attempt_no") != attempt_no:
                continue
            return case
    return None


@router.get("/runs/{run_id}/badcase-comparison")
async def badcase_comparison(run_id: uuid.UUID, request: Request, report_id: uuid.UUID | None = None):
    try:
        async with request.app.state.sessions() as session:
            data = await comparison(session, request.app.state.settings, run_id, report_id)
        return {"data": data, "request_id": request.state.request_id}
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Badcase comparison database unavailable") from exc
