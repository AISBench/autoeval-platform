"""Build immutable process supplements for local development and test reports."""

import argparse
import asyncio
import hashlib
import json
import uuid
from collections import Counter
from contextlib import closing
from functools import partial
from types import SimpleNamespace

from botocore.exceptions import ClientError
from sqlalchemy import select, text
from sqlalchemy.orm import defer

from autoeval.catalog.datasets import canonical_manifest, read_manifest, storage
from autoeval.evaluation.models import EvaluationReport
from autoeval.evaluation.repetitions import section_key
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.automation_backfill import enrich, trial_files
from autoeval.reporting.legacy_process import (
    archived_attempt,
    legacy_harbor,
    legacy_section,
    llm_timings,
    prediction_timings,
)
from autoeval.reporting.models import CaseExecutionRecord, UnifiedArtifact
from autoeval.reporting.process_metrics import project
from autoeval.reporting.process_supplements import LEGACY, reference
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval.reporting.task_reports import checksum, process_chunks
from autoeval_runtime.automation_events import tokenizer_for


class Supplements:
    def __init__(self, settings, client, apply):
        self.settings = settings
        self.client = client
        self.apply = apply
        self.created = 0

    def save(self, raw):
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError("Supplement too large")
        ref = reference(hashlib.sha256(raw).hexdigest())
        if self.apply:
            try:
                self.client.put_object(
                    Bucket=self.settings.s3_bucket,
                    Key=ref["object_key"],
                    Body=raw,
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
                self.created += 1
            except ClientError as exc:
                if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                    raise
            read_manifest(self.settings, SimpleNamespace(**ref), client=self.client)
        return ref


def historical_attempts(task, raw, records, read):
    selected = {(a["case_id"], a["attempt"]) for a in raw["cases"]}
    # A follow-up can inherit earlier samples. Stop at each selected group's last
    # attempt even if another round has already written records for this run.
    last = {}
    for sample, attempt in selected:
        last[sample] = max(last.get(sample, 0), attempt)
    seen = set(selected)
    history = []
    for a in records:
        if a.dataset_key != task["dataset"] or a.repeat_index != task.get("repeat_index", 1):
            continue
        key = (a.sample_id, a.attempt_no)
        if key in seen or a.attempt_no > last.get(a.sample_id, 0):
            continue
        seen.add(key)
        history.append(archived_attempt(a, read))
    if len(seen) != sum(last.values()):
        raise ValueError("Missing historical attempt")
    return history


def sections(frozen, body, records, read):
    if body["schema_version"] in LEGACY:
        yield from legacy_section(frozen, body, records, read)
        return
    tasks = {section_key(t): t for t in frozen["inputs"]["tasks"]}
    for d in body["datasets"]:
        if d.get("process_metrics") or not d.get("archive"):
            continue
        task = tasks[section_key(d)]
        raw = read(SimpleNamespace(**d["archive"]))
        if not raw["cases"]:
            continue
        history = []
        if d["archive"].get("kind") == "follow_up":
            history = historical_attempts(task, raw, records, read)
        if raw["subcommand"] == "harbor_agent":
            raw = dict(raw, cases=[legacy_harbor(c, task["dataset"]) for c in raw["cases"]])
            history = [legacy_harbor(c, task["dataset"]) for c in history]
        yield task, d["summary"], raw, history


def build(store, row, records, artifacts=(), *, tokenizer=None):
    snapshot = row[2]
    frozen = snapshot.canonical_body
    if frozen.get("task_type") == "performance":
        return "unsupported", {}
    if checksum(frozen) != snapshot.sha256:
        return "snapshot_mismatch", {}
    status, body = verify_report_body_sync(store.settings, *row, client=store.client)
    if status != "verified":
        return status, {}
    if body["schema_version"] not in (*LEGACY, "task-report.v2"):
        return "unsupported", {}
    read = partial(read_manifest, store.settings, client=store.client)
    entries = {}
    timings = None
    jobs = [a for a in artifacts if a.collection_key.startswith("job-outputs:")]
    predictions = [a for a in artifacts if not a.collection_key.startswith("job-outputs:")]
    matches = None
    for task, summary, raw, history in sections(frozen, body, records, read):
        proofs = []
        if task["dataset"] == "AutomationBench" and raw["subcommand"] == "harbor_agent":
            if matches is None:
                matches = trial_files(row[0], jobs, read)
            raw = dict(
                raw, cases=[enrich(store, c, matches, proofs, tokenizer) for c in raw["cases"]]
            )
            history = [enrich(store, c, matches, proofs, tokenizer) for c in history]
        if raw["subcommand"] == "llm_accuracy":
            if timings is None:
                # Native timing is optional. A damaged prediction file must not
                # invalidate the report's separately verified token observations.
                try:
                    timings = prediction_timings(predictions, read)
                except (ValueError, KeyError, TypeError, AttributeError):
                    timings = {}
            raw = llm_timings(task, raw, timings)
        data = project(task, summary, raw, history)
        if not data:
            continue
        dataset = task["dataset"]
        key = f"{task.get('repeat_index', 1)}:{dataset}"
        cases = data.pop("process_cases")
        if body["schema_version"] in LEGACY:
            scores = {(c["case_id"], c["attempt"]): c.get("score") for c in raw["cases"]}
            for item in cases:
                attempts = item["selected"]["attempts"]
                if attempts and item["failed"] is False:
                    item["score"] = scores.get((item["sample_id"], attempts[0]["attempt"]))
        entries[key] = dict(
            data,
            dataset_key=dataset,
            process_archives=[store.save(chunk) for chunk in process_chunks(cases)],
        )
        if proofs:
            entries[key]["automation_evidence"] = proofs
    return ("projected" if entries else "no_eligible_cases"), entries


async def generate(settings, apply=False, report_ids=(), *, tokenizer=None):
    if settings.environment not in {"development", "test"}:
        raise ValueError("Local development or test only")
    engine, sessions = create_database(settings)
    index = {}
    counts = Counter()
    automation = Counter()
    groups = 0
    query = (
        select(EvaluationReport, EvaluationRun, RunSnapshot)
        .join(EvaluationRun, EvaluationRun.id == EvaluationReport.run_id)
        .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
        .where(
            EvaluationReport.execution_origin == "real",
            EvaluationRun.trigger_scope.in_(
                ["local-operator:evaluation", "local-operator:orchestration"]
            ),
        )
        .order_by(EvaluationReport.id)
    )
    if report_ids:
        query = query.where(EvaluationReport.id.in_(report_ids))
    try:
        with closing(storage(settings)) as client:
            store = Supplements(settings, client, apply)
            async with sessions() as session, session.begin():
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                rows = await session.stream(query.execution_options(yield_per=20))
                async for row in rows:
                    report = row[0]
                    records = (
                        await session.scalars(
                            select(CaseExecutionRecord)
                            .options(defer(CaseExecutionRecord.tool_metadata))
                            .where(
                                CaseExecutionRecord.run_id == report.run_id,
                                CaseExecutionRecord.created_at <= report.created_at,
                                CaseExecutionRecord.finished_at <= report.created_at,
                            )
                            .order_by(CaseExecutionRecord.sample_id, CaseExecutionRecord.attempt_no)
                        )
                    ).all()
                    # Legacy CLI files are sealed just after report publication.
                    # Match only exact frozen prediction observations in those files.
                    artifacts = (
                        await session.scalars(
                            select(UnifiedArtifact)
                            .options(defer(UnifiedArtifact.manifest))
                            .where(
                                UnifiedArtifact.run_id == report.run_id,
                                (UnifiedArtifact.collection_key == "cli-native-v1")
                                | (
                                    (
                                        UnifiedArtifact.collection_key.startswith(
                                            "planning-native:"
                                        )
                                        | UnifiedArtifact.collection_key.startswith("job-outputs:")
                                    )
                                    & (UnifiedArtifact.created_at <= report.created_at)
                                ),
                            )
                        )
                    ).all()
                    try:
                        reason, entries = build(store, row, records, artifacts, tokenizer=tokenizer)
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] not in ("404", "NoSuchKey"):
                            raise
                        reason, entries = "missing", {}
                    except (ValueError, KeyError, TypeError, AttributeError) as exc:
                        reason, entries = "invalid_evidence", {}
                        print(report.id, reason, type(exc).__name__)
                    counts[reason] += 1
                    if not entries:
                        if reason != "invalid_evidence":
                            print(report.id, reason)
                        continue
                    groups += len(entries)
                    for entry in entries.values():
                        if entry["dataset_key"] == "AutomationBench":
                            automation["groups"] += 1
                            proofs = entry.get("automation_evidence", [])
                            automation["without_events"] += int(not proofs)
                            automation.update(p["verification"] for p in proofs)
                    obj = {
                        "report_id": str(report.id),
                        "report_sha256": report.sha256,
                        "run_id": str(report.run_id),
                        "datasets": entries,
                    }
                    index[str(report.id)] = store.save(canonical_manifest(obj))["sha256"]
            digest = store.save(canonical_manifest(index))["sha256"] if index else None
            print(
                json.dumps(
                    {
                        "apply": apply,
                        "reports": len(index),
                        "datasets": groups,
                        "counts": counts,
                        "automationbench": automation,
                        "created": store.created,
                        "sha256": digest,
                    },
                    sort_keys=True,
                )
            )
            return digest
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--automation-tokenizer",
        nargs=3,
        metavar=("MODEL", "SHA256", "FILE"),
        help="Explicit local tokenizer binding for AutomationBench channel estimates",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Write new S3 objects (default: preview only)"
    )
    parser.add_argument(
        "--report-id",
        action="append",
        type=uuid.UUID,
        help="Limit the new index to these report versions",
    )
    args = parser.parse_args()
    settings = Settings()
    if settings.environment == "production":
        parser.error("Only development and test environments are supported")
    try:
        tokenizer = tokenizer_for(*args.automation_tokenizer) if args.automation_tokenizer else None
    except (ImportError, OSError, ValueError) as exc:
        parser.error(str(exc))
    if not asyncio.run(generate(settings, args.apply, args.report_id, tokenizer=tokenizer)):
        parser.exit(1, "No eligible reports\n")


if __name__ == "__main__":
    main()
