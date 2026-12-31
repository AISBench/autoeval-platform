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

from autoeval.catalog import datasets
from autoeval.catalog.datasets import canonical_manifest, read_manifest, storage
from autoeval.catalog.tokenizers import POINTER, load_frozen
from autoeval.evaluation.models import EvaluationReport
from autoeval.evaluation.repetitions import section_key
from autoeval.evaluation.tool_dispatch import AGENT_SUBCOMMANDS
from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.automation_backfill import enrich, trial_files
from autoeval.reporting.legacy_process import (
    archived_attempt,
    legacy_section,
    llm_timings,
    prediction_timings,
)
from autoeval.reporting.models import CaseExecutionRecord, UnifiedArtifact
from autoeval.reporting.native_observations import (
    mini_case,
    prediction_case,
    prediction_index,
    trial_index,
)
from autoeval.reporting.process_metrics import project
from autoeval.reporting.process_supplements import LEGACY, reference
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval.reporting.task_reports import (
    attach_selected_scores,
    checksum,
    lookup_chunks,
    process_chunks,
)
from autoeval_runtime.automation_events import tokenizer_for


class Supplements:
    def __init__(self, settings, client, apply):
        self.settings = settings
        self.client = client
        self.apply = apply
        self.created = 0

    def save(self, raw):
        if len(raw) > datasets.MAX_MANIFEST_BYTES:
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
    # evidence() already limits both creation and finish to the report cutoff.
    # A retry with no returned case clears selection, not its earlier consumption.
    unselected = {s["sample_id"] for s in task["samples"]} - last.keys()
    for a in records:
        if (
            a.dataset_key == task["dataset"]
            and a.repeat_index == task.get("repeat_index", 1)
            and a.sample_id in unselected
        ):
            last[a.sample_id] = max(last.get(a.sample_id, 0), a.attempt_no)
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


def sections(frozen, body, records, read, *, existing=False):
    if body["schema_version"] in LEGACY:
        if existing or not body.get("process_section"):
            yield from legacy_section(frozen, body, records, read)
        return
    tasks = {section_key(t): t for t in frozen["inputs"]["tasks"]}
    for d in body["datasets"]:
        if (d.get("process_metrics") and not existing) or not d.get("archive"):
            continue
        task = tasks[section_key(d)]
        raw = read(SimpleNamespace(**d["archive"]))
        history = []
        if d["archive"].get("kind") == "follow_up":
            history = historical_attempts(task, raw, records, read)
        if not raw["cases"] and not history:
            continue
        if raw["subcommand"] == "harbor_agent":
            from autoeval.reporting.automation_projection import normalize_harbor

            raw = dict(raw, cases=[normalize_harbor(c, task) for c in raw["cases"]])
            history = [normalize_harbor(c, task) for c in history]
        yield task, d["summary"], raw, history


def build(store, row, records, artifacts=(), *, tokenizer=None, existing=False, workspaces=None):
    from autoeval.reporting.automation_projection import (
        _pinned_case,
        _pinned_history,
        mark_tokenizer_status,
    )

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
    index = None
    matches = None
    minis = None
    if POINTER in frozen:
        tokenizer = load_frozen(store.settings, frozen) if frozen[POINTER] else None
    for task, summary, raw, history in sections(frozen, body, records, read, existing=existing):
        if POINTER in frozen:
            expected = "sha256-" + frozen[POINTER]["sha256"] if frozen[POINTER] else None
            raw = dict(raw, cases=[_pinned_case(c, expected) for c in raw["cases"]])
            history = [_pinned_history(_pinned_case(c, expected), expected) for c in history]
        proofs = []
        if task["dataset"] == "AutomationBench" and raw["subcommand"] in AGENT_SUBCOMMANDS:
            if matches is None:
                matches = trial_files(row[0], jobs, read)
            raw = dict(
                raw, cases=[enrich(store, c, matches, proofs, tokenizer) for c in raw["cases"]]
            )
            history = [enrich(store, c, matches, proofs, tokenizer) for c in history]
        elif raw["subcommand"] in AGENT_SUBCOMMANDS:
            if minis is None:
                minis = trial_index(row[0], jobs, read)
            restore = partial(
                mini_case,
                store,
                candidates=minis,
                proofs=proofs,
                binding=tokenizer,
                workspaces=workspaces if raw["subcommand"] == "pier_agent" else None,
            )
            raw = dict(raw, cases=[restore(c) for c in raw["cases"]])
            history = [restore(c) for c in history]
        if raw["subcommand"] == "llm_accuracy":
            if timings is None:
                # Native timing is optional. A damaged prediction file must not
                # invalidate the report's separately verified token observations.
                try:
                    timings = prediction_timings(predictions, read)
                except (ValueError, KeyError, TypeError, AttributeError):
                    timings = {}
            raw = llm_timings(task, raw, timings)
            if index is None:
                index = prediction_index(predictions, read, tokenizer, frozen.get("remote_model"))
            raw = dict(raw, cases=[prediction_case(task, c, index) for c in raw["cases"]])
            history = [prediction_case(task, c, index) for c in history]
        data = project(task, summary, raw, history)
        if not data:
            continue
        dataset = task["dataset"]
        key = f"{task.get('repeat_index', 1)}:{dataset}"
        if frozen.get(POINTER):
            mark_tokenizer_status(data, expected, tokenizer)
        cases = data.pop("process_cases")
        if body["schema_version"] in LEGACY:
            attach_selected_scores(cases, raw)
        chunks = list(process_chunks(cases))
        entries[key] = dict(
            data,
            dataset_key=dataset,
            process_archives=[store.save(chunk) for chunk in chunks],
        )
        if len(chunks) > 1:
            entries[key]["process_lookup"] = [store.save(chunk) for chunk in lookup_chunks(chunks)]
        if proofs:
            entries[key][
                "automation_evidence" if dataset == "AutomationBench" else "agent_evidence"
            ] = proofs
    return ("projected" if entries else "no_eligible_cases"), entries


async def evidence(session, report):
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
            .order_by(UnifiedArtifact.id)
            .options(defer(UnifiedArtifact.manifest))
            .where(
                UnifiedArtifact.run_id == report.run_id,
                (UnifiedArtifact.collection_key == "cli-native-v1")
                | (
                    (
                        UnifiedArtifact.collection_key.startswith("planning-native:")
                        | UnifiedArtifact.collection_key.startswith("job-outputs:")
                    )
                    & (UnifiedArtifact.created_at <= report.created_at)
                ),
            )
        )
    ).all()
    return records, artifacts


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
                    records, artifacts = await evidence(session, report)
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
    parser.add_argument("--scan-all", action="store_true")
    parser.add_argument("--enrich-existing", action="store_true")
    parser.add_argument("--base-index")
    parser.add_argument("--verify-index")
    parser.add_argument("--tokenizer-map")
    parser.add_argument("--audit-output")
    args = parser.parse_args()
    settings = Settings()
    if settings.environment == "production":
        parser.error("Only development and test environments are supported")
    try:
        tokenizer = tokenizer_for(*args.automation_tokenizer) if args.automation_tokenizer else None
    except (ImportError, OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.scan_all or args.verify_index:
        from autoeval.reporting.backfill_audit import scan

        if args.report_id or tokenizer or (args.apply and args.verify_index):
            parser.error("Use one mode only. Verification is read-only.")
        if not asyncio.run(scan(settings, args)):
            parser.exit(1, "Index not approved. Check audit.\n")
        return
    if args.enrich_existing or args.base_index or args.tokenizer_map or args.audit_output:
        parser.error("Audit options require --scan-all or --verify-index")
    if not asyncio.run(generate(settings, args.apply, args.report_id, tokenizer=tokenizer)):
        parser.exit(1, "No eligible reports\n")


if __name__ == "__main__":
    main()
