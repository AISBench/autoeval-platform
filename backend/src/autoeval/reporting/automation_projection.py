"""Freeze AutomationBench observations during publication, independent of the local supplement."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace

from sqlalchemy import select

from autoeval.catalog.datasets import read_manifest, storage
from autoeval.reporting.automation_backfill import INVALID, enrich, trial_files
from autoeval.reporting.legacy_process import archived_attempt, legacy_harbor
from autoeval.reporting.models import UnifiedArtifact
from autoeval.reporting.process_metrics import project
from autoeval_runtime.automation_events import configured_tokenizer


def _missing(proc, binding):
    return (
        not isinstance(proc, dict)
        or not proc.get("events_sha256")
        or (binding is not None and not proc.get("tokenizer_version"))
    )


def _normalize(case):
    try:
        return legacy_harbor(case, "AutomationBench")
    except INVALID:
        return case


def _collect(settings, cutoff, jobs, cases, history, records, binding):
    with closing(storage(settings)) as client:
        store = SimpleNamespace(settings=settings, client=client)
        read = partial(read_manifest, settings, client=client)
        matches = trial_files(cutoff, jobs, read)

        def observe(case):
            prior = case.get("process") or {}
            if not _missing(prior, binding):
                return case
            try:
                # A worker-local tokenizer may complete a native-only executor record.
                # Require the very same sealed log before adding channel estimates.
                if digest := prior.get("events_sha256"):
                    candidate = dict(prior)
                    candidate.pop("events_sha256")
                    proofs = []
                    updated = enrich(store, dict(case, process=candidate), matches, proofs, binding)
                    proc = updated.get("process") or {}
                    if (
                        not proofs
                        or not proc.get("tokenizer_version")
                        or digest
                        not in (proofs[0]["original_events_sha256"], proofs[0]["events_sha256"])
                    ):
                        return case
                    # Keep the executor's timing, generation IDs and native observations.
                    old_steps, new_steps = prior.get("iterations") or [], proc["iterations"]
                    keys = ("id", "input_tokens", "output_tokens", "reasoning_tokens")
                    if len(old_steps) != len(new_steps) or any(
                        a.get(k) != b.get(k)
                        for a, b in zip(old_steps, new_steps, strict=True)
                        for k in keys
                    ):
                        return case
                    fields = (
                        "iterations",
                        "estimated_fields",
                        "reasoning_is_thinking",
                        "content_tokens",
                        "other_tokens",
                        "tokenizer_version",
                        "rule_version",
                    )
                    return dict(
                        case, process={**prior, **{k: proc[k] for k in fields if k in proc}}
                    )
                return enrich(store, _normalize(case), matches, [], binding)
            except INVALID:
                return case

        previous = {(r.sample_id, r.attempt_no): r for r in records}
        past = []
        for row in history:
            record = previous.get((row["case_id"], row["attempt"]))
            if record and _missing(row.get("archived_trial", {}), binding):
                try:
                    row = observe(archived_attempt(record, read))
                except INVALID:
                    pass
            past.append(row)
        return [observe(case) for case in cases], past


async def project_for_report(
    session, settings, run_id, task, summary, body, history=(), records=()
):
    if (
        session is None
        or task["dataset"] != "AutomationBench"
        or body.get("subcommand") != "harbor_agent"
    ):
        return project(task, summary, body, history)
    cases = body.get("cases", [])
    binding = await asyncio.to_thread(configured_tokenizer)
    if not any(_missing(c.get("process") or {}, binding) for c in cases) and not any(
        _missing(c.get("archived_trial") or {}, binding) for c in history
    ):
        return project(task, summary, body, history)
    cutoff = SimpleNamespace(run_id=run_id, created_at=datetime.now(UTC))
    jobs = list(
        await session.scalars(
            select(UnifiedArtifact).where(
                UnifiedArtifact.run_id == run_id,
                UnifiedArtifact.collection_key.startswith("job-outputs:"),
                UnifiedArtifact.created_at <= cutoff.created_at,
            )
        )
    )
    if not jobs:
        return project(task, summary, dict(body, cases=[_normalize(c) for c in cases]), history)
    scoped = [
        r
        for r in records
        if r.dataset_key == task["dataset"] and r.repeat_index == task.get("repeat_index", 1)
    ]
    try:
        cases, history = await asyncio.to_thread(
            _collect, settings, cutoff, jobs, cases, history, scoped, binding
        )
    except INVALID:
        pass
    return project(task, summary, dict(body, cases=cases), history)
