"""Pinned unified-result parsing and append-only, object-backed collection.

This module never launches a benchmark or approves a report. Expected case identities
must come from a frozen platform manifest, not be inferred from the collected output.
"""

import asyncio
import hashlib
import json
import math
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR
from autoeval.catalog.datasets import canonical_manifest, read_manifest, storage, write_manifest
from autoeval.evaluation.tool_dispatch import TOOLS
from autoeval.infrastructure.models import EvaluationRun
from autoeval.reporting.models import CaseExecutionRecord, UnifiedCollection
from autoeval.reporting.process_metrics import native_choice, trial
from autoeval.reporting.result_identity import DEEPSWE_APPLY_FAILED, deepswe_apply_failed

# Follow-up reports combine all selected attempts; DeepSWE evidence can
# legitimately exceed the original single-result transport ceiling.
MAX_UNIFIED_OUTPUT_BYTES = 64 * 1024 * 1024


def read_raw_output(settings, artifact):
    client = storage(settings)
    try:
        response = client.get_object(Bucket=settings.s3_bucket, Key=artifact["object_key"])
        try:
            raw = response["Body"].read(MAX_UNIFIED_OUTPUT_BYTES + 1)
        finally:
            response["Body"].close()
        if (
            len(raw) > MAX_UNIFIED_OUTPUT_BYTES
            or hashlib.sha256(raw).hexdigest() != artifact["sha256"]
        ):
            raise ValueError("Unified output checksum mismatch")
        return raw
    finally:
        client.close()


def finite(value, name, integer=False, *, signed=False):
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or (value < 0 and not signed)
        or (integer and not isinstance(value, int))
    ):
        raise ValueError("Invalid numeric field: " + name)
    return value


def timestamp(value, issues, name):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("Timezone required")
        return parsed
    except (ValueError, AttributeError, TypeError):
        issues.append("invalid_" + name)
        return None


def parse_output(
    raw: bytes, expected: dict[str, list[str]], default_dataset=None, *, legacy_deepswe_scores=False
):
    if len(raw) > MAX_UNIFIED_OUTPUT_BYTES:
        raise ValueError(f"Unified result exceeds {MAX_UNIFIED_OUTPUT_BYTES // (1024 * 1024)} MB")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    body = json.loads(raw, object_pairs_hook=pairs)
    subcommand = body.get("subcommand") if isinstance(body, dict) else None
    dispatch = TOOLS.get(subcommand) if isinstance(subcommand, str) else None
    if (
        not isinstance(body, dict)
        or type(body.get("schema_version")) is not int
        or body["schema_version"] != 1
        or dispatch is None
        or dispatch.unified_tool is None
        or body.get("tool") != dispatch.unified_tool
    ):
        raise ValueError("Unsupported unified output contract")
    if not expected or any(
        not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
        for ids in expected.values()
    ):
        raise ValueError("Frozen expected case identities required")
    cases = body.get("cases")
    if (
        not isinstance(cases, list)
        or type(body.get("case_count")) is not int
        or body["case_count"] != len(cases)
    ):
        raise ValueError("Case count mismatch")
    agent_case = dispatch.uses_trials
    normalized, identities = [], set()
    invalid_attempts = 0
    for index, case in enumerate(cases):
        path = f"cases[{index}]"
        if not isinstance(case, dict):
            raise ValueError("Invalid case")  # noqa: TRY004 -- contract validation
        dataset, sample = case.get("dataset") or default_dataset, case.get("case_id")
        attempt = case.get("attempt")
        if (
            dataset not in expected
            or not isinstance(sample, str)
            or sample not in expected[dataset]
            or len(sample) > 256
            or len(dataset) > 128
            or type(attempt) is not int
            or attempt < 1
        ):
            raise ValueError(f"Case identity does not match frozen manifest at {path}")
        identity = (dataset, sample, attempt)
        if identity in identities:
            raise ValueError("Duplicate case attempt")
        identities.add(identity)
        status = case.get("status")
        if status not in {"success", "failed", "other"}:
            raise ValueError("Unknown case status")
        issues = []
        raw_score = finite(case.get("score"), f"{path}.score", signed=agent_case)
        penalty = raw_score is not None and raw_score < 0
        score = 0.0 if penalty else raw_score
        if penalty:
            issues.append("negative_reward")
        if (
            dataset == "DeepSWE"
            and agent_case
            and not legacy_deepswe_scores
            and deepswe_apply_failed(case)
        ):
            invalid_attempts += 1
            issues.append(DEEPSWE_APPLY_FAILED)
            status, score = "failed", None
        start = timestamp(case.get("started_at"), issues, "started_at")
        end = timestamp(case.get("finished_at"), issues, "finished_at")
        duration = finite(case.get("duration_sec"), f"{path}.duration_sec")
        if start and end:
            if end < start:
                issues.append("reversed_tool_time")
            elif duration is not None and abs((end - start).total_seconds() - duration) > 0.01:
                issues.append("duration_mismatch")
        choice = None if agent_case else native_choice(body.get("best_of_n"), sample)
        normalized.append(
            {
                "dataset_key": dataset,
                "sample_id": sample,
                "attempt_no": attempt,
                "status": status,
                "score": score,
                **({"score_raw": raw_score} if penalty else {}),
                "tool_started_at": case.get("started_at"),
                "tool_finished_at": case.get("finished_at"),
                "duration_sec": duration,
                "input_tokens": finite(case.get("input_tokens"), f"{path}.input_tokens", True),
                "output_tokens": finite(case.get("output_tokens"), f"{path}.output_tokens", True),
                "statistics_source": "autoeval-adaptor.unified.v1",
                "diagnostics": issues,
                **({"error_code": DEEPSWE_APPLY_FAILED} if DEEPSWE_APPLY_FAILED in issues else {}),
                **({"native_choice": choice} if choice else {}),
                "raw": case,
            }
        )
    latest = {}
    for case in normalized:
        key = (case["dataset_key"], case["sample_id"])
        if key not in latest or latest[key]["attempt_no"] < case["attempt_no"]:
            latest[key] = case
    required = sum(len(ids) for ids in expected.values())
    failed = sum(c["status"] != "success" for c in latest.values())
    scored = sum(c["score"] is not None for c in latest.values())
    missing = required - len(latest)
    valid = not failed and not missing and scored == required
    summary = {
        "validity": "complete"
        if valid
        else "partial"
        if latest and failed < len(latest)
        else "failed",
        "expected_cases": required,
        "observed_cases": len(latest),
        "missing_cases": missing,
        "failed_cases": failed,
        "scored_cases": scored,
        "attempt_count": len(normalized),
        "token_coverage": {
            "known_attempts": sum(
                c["input_tokens"] is not None and c["output_tokens"] is not None for c in normalized
            ),
            "total_attempts": len(normalized),
            "input_tokens_known_sum": sum(
                c["input_tokens"] for c in normalized if c["input_tokens"] is not None
            )
            if any(c["input_tokens"] is not None for c in normalized)
            else None,
            "output_tokens_known_sum": sum(
                c["output_tokens"] for c in normalized if c["output_tokens"] is not None
            )
            if any(c["output_tokens"] is not None for c in normalized)
            else None,
        },
        "upstream_total_score": finite(body.get("total_score"), "total_score", signed=agent_case),
        "score_source": body.get("score_source"),
        "metric_conversion": "not_verified",
        "gate_status": "not_applicable",
        "adaptor_revision": CURRENT_ADAPTOR,
    }
    if "DeepSWE" in expected and agent_case and not legacy_deepswe_scores:
        summary["verifier_apply_failed_attempts"] = invalid_attempts
    return normalized, summary


class InvalidUnifiedOutput(ValueError):
    """The source result fails the frozen output contract."""


@asynccontextmanager
async def archive_transaction(sessions, session):
    if session is not None:
        yield session
    else:
        async with sessions() as writer, writer.begin():
            yield writer


async def archive_output(
    sessions,
    settings,
    run_id,
    collection_key,
    raw,
    expected,
    default_dataset=None,
    *,
    append_attempts=False,
    repeat_index=1,
    adaptor_revision=CURRENT_ADAPTOR,
    existing_session=None,
    gate_task=None,
):
    try:
        cases, summary = parse_output(raw, expected, default_dataset)
        summary["adaptor_revision"] = adaptor_revision
        if gate_task:
            from autoeval.reporting.gates import scoring_gate

            summary["gate_status"] = scoring_gate(gate_task, cases)
    except ValueError as exc:
        raise InvalidUnifiedOutput(str(exc)) from exc
    sha = hashlib.sha256(raw).hexdigest()
    run_id = uuid.UUID(str(run_id))
    if not collection_key or len(collection_key) > 128:
        raise ValueError("Invalid collection key")
    async with archive_transaction(sessions, existing_session) as session:
        run = await session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == run_id).with_for_update()
        )
        if run is None:
            raise ValueError("Run not found")
        existing = await session.scalar(
            select(UnifiedCollection).where(
                UnifiedCollection.run_id == run_id,
                UnifiedCollection.collection_key == collection_key,
            )
        )
        if existing:
            if (
                existing.payload.get("repeat_index", 1) != repeat_index
                or existing.sha256 != sha
                or existing.payload["expected"] != expected
                or existing.payload.get("append_attempts", False) != append_attempts
            ):
                raise ValueError("Collection identity conflicts with archived content")
            await asyncio.to_thread(read_manifest, settings, existing)
            return existing.payload["summary"]
        if append_attempts:
            await number_follow_up_attempts(session, run_id, cases, repeat_index)
            for case in cases:
                case["execution_collection_key"] = collection_key
        pending = []
        for case in cases:
            if repeat_index != 1:
                case["repeat_index"] = repeat_index
            evidence = canonical_manifest({"schema_version": "unified-case.v1", **case})
            evidence_sha = hashlib.sha256(evidence).hexdigest()
            old = await session.scalar(
                select(CaseExecutionRecord).where(
                    CaseExecutionRecord.run_id == run_id,
                    CaseExecutionRecord.dataset_key == case["dataset_key"],
                    CaseExecutionRecord.repeat_index == repeat_index,
                    CaseExecutionRecord.sample_id == case["sample_id"],
                    CaseExecutionRecord.attempt_no == case["attempt_no"],
                )
            )
            if old:
                if old.sha256 != evidence_sha:
                    raise ValueError("Existing attempt evidence conflicts")
                await asyncio.to_thread(read_manifest, settings, old)
                continue
            pending.append((case, evidence, evidence_sha))
        folder = "" if repeat_index == 1 else f"repeat-{repeat_index}/"
        key = f"unified-results/{run_id}/{folder}{sha}.json"
        await asyncio.to_thread(write_manifest, settings, key, raw)
        from autoeval_runtime.answer_quality import agent_output_total, archived_replies

        agent = TOOLS[json.loads(raw)["subcommand"]].uses_trials
        for case, evidence, evidence_sha in pending:
            identifier = uuid.uuid4()
            evidence_key = f"case-evidence/{run_id}/{identifier}/{evidence_sha}.json"
            await asyncio.to_thread(write_manifest, settings, evidence_key, evidence)
            session.add(
                CaseExecutionRecord(
                    id=identifier,
                    run_id=run_id,
                    dataset_key=case["dataset_key"],
                    repeat_index=repeat_index,
                    sample_id=case["sample_id"],
                    attempt_no=case["attempt_no"],
                    operation_key="unified:"
                    + hashlib.sha256(
                        canonical_manifest(
                            [case["dataset_key"], case["sample_id"], case["attempt_no"]]
                            + ([repeat_index] if repeat_index != 1 else [])
                        )
                    ).hexdigest(),
                    state="succeeded" if case["status"] == "success" else "failed",
                    finished_at=datetime.now(UTC),
                    object_key=evidence_key,
                    sha256=evidence_sha,
                    error_code=None
                    if case["status"] == "success"
                    else case.get("error_code", "UPSTREAM_EXECUTION_FAILURE"),
                    tool_metadata={
                        **{k: v for k, v in case.items() if k != "raw"},
                        **(
                            {"native_summary_sha256": sha}
                            if summary.get("score_source") == "ais_bench_results_json"
                            and summary.get("upstream_total_score") is not None
                            else {}
                        ),
                        **(
                            {
                                "process_trial": trial(
                                    {**case["raw"], "attempt": case["attempt_no"]},
                                    case["dataset_key"],
                                )
                            }
                            if case["raw"].get("process")
                            else {}
                        ),
                        "quality_replies": archived_replies(case["raw"], agent),
                        "quality_snapshot": agent and bool(case["raw"].get("observed_replies")),
                        "quality_trial": (case["raw"].get("trial_name") or case["raw"].get("trial_dir")) if agent else None,
                        "quality_attempt_tokens": agent_output_total(case["raw"]) if agent else None,
                    },
                )
            )
            if json.loads(raw).get("subcommand") == "harbor_agent":
                from autoeval.reporting.langfuse_integration import archive_trace

                await session.flush()
                await archive_trace(
                    session, settings, run_id, identifier, case["raw"].get("harbor_artifact")
                )
        session.add(
            UnifiedCollection(
                run_id=run_id,
                collection_key=collection_key,
                object_key=key,
                sha256=sha,
                payload={
                    "expected": expected,
                    **({"repeat_index": repeat_index} if repeat_index != 1 else {}),
                    "summary": summary,
                    **({"append_attempts": True} if append_attempts else {}),
                },
            )
        )
    return summary


async def number_follow_up_attempts(session, run_id, cases, repeat_index=1):
    """Allocate platform attempt numbers while the caller holds the run lock."""
    from sqlalchemy import func

    offsets = {}
    for case in cases:
        identity = (case["dataset_key"], case["sample_id"])
        if identity not in offsets:
            offsets[identity] = (
                await session.scalar(
                    select(func.max(CaseExecutionRecord.attempt_no)).where(
                        CaseExecutionRecord.run_id == run_id,
                        CaseExecutionRecord.dataset_key == identity[0],
                        CaseExecutionRecord.repeat_index == repeat_index,
                        CaseExecutionRecord.sample_id == identity[1],
                    )
                )
                or 0
            )
        case["native_attempt_no"] = case["attempt_no"]
        case["attempt_no"] += offsets[identity]


router = APIRouter(prefix="/api/autoeval/v1", tags=["unified output evidence"])


@router.get("/runs/{run_id}/unified-output")
async def output_summary(run_id: uuid.UUID, request: Request):
    async with request.app.state.sessions() as session:
        if await session.get(EvaluationRun, run_id) is None:
            raise HTTPException(404, "Run not found")
        rows = (
            await session.scalars(
                select(UnifiedCollection)
                .where(UnifiedCollection.run_id == run_id)
                .order_by(UnifiedCollection.created_at.desc(), UnifiedCollection.id.desc())
                .limit(1)
            )
        ).all()
        if not rows:
            return {"data": None, "request_id": request.state.request_id}
        row = rows[0]
        try:
            await asyncio.to_thread(read_manifest, request.app.state.settings, row)
        except Exception as exc:
            raise HTTPException(503, "Unified evidence unavailable or invalid") from exc
        return {
            "data": {
                **row.payload["summary"],
                "sha256": row.sha256,
                "scope": "latest_collection",
                "observed_at": row.created_at.isoformat(),
            },
            "request_id": request.state.request_id,
        }
