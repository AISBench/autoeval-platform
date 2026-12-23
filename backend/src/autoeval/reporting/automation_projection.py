"""Freeze AutomationBench observations during publication, independent of the local supplement."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace

from sqlalchemy import select

from autoeval.catalog.datasets import read_manifest, storage
from autoeval.catalog.tokenizers import POINTER, load_frozen
from autoeval.reporting.automation_backfill import INVALID, enrich, trial_files
from autoeval.reporting.legacy_process import archived_attempt, legacy_harbor
from autoeval.reporting.models import UnifiedArtifact
from autoeval.reporting.process_metrics import SPLITS, project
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


def _collect(settings, cutoff, jobs, cases, history, records, binding, frozen):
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
                    raw = archived_attempt(record, read)
                    if POINTER in (frozen or {}):
                        raw = _pinned_case(raw, binding[1] if binding else None)
                    row = observe(raw)
                except INVALID:
                    pass
            past.append(row)
        return [observe(case) for case in cases], past


def _pinned_case(case, expected):
    """Do not mix remote environment estimates with a different frozen version."""
    prior = case.get("process") or {}
    if (
        not isinstance(prior, dict)
        or not prior.get("tokenizer_version")
        or prior["tokenizer_version"] == expected
    ):
        return case
    proc = dict(prior)
    proc.pop("tokenizer_version")
    estimated = proc.pop("estimated_fields", None)
    for name in estimated if isinstance(estimated, list) else SPLITS:
        if name in SPLITS:
            proc.pop(name + "_tokens", None)
    if isinstance(proc.get("iterations"), list):
        proc["iterations"] = [
            {k: v for k, v in step.items() if k not in ("content_tokens", "content_source")}
            if isinstance(step, dict) and step.get("content_source") == "estimated"
            else step
            for step in proc["iterations"]
        ]
    return dict(case, process=proc)


def _pinned_history(row, expected):
    prior = row.get("archived_trial") or {}
    if (
        not isinstance(prior, dict)
        or not prior.get("tokenizer_version")
        or prior["tokenizer_version"] == expected
    ):
        return row
    usage = dict(prior["usage"])
    for name in SPLITS:
        if prior.get("sources", {}).get(name) != "native":
            usage[name] = None
    trial = dict(prior, usage=usage)
    trial.pop("tokenizer_version")
    trial["rounds"] = [dict(step, content_estimated=None) for step in prior["rounds"]]
    return dict(row, archived_trial=trial)


async def project_for_report(
    session, settings, run_id, task, summary, body, history=(), records=(), *, frozen=None
):
    if (
        session is None
        or task["dataset"] != "AutomationBench"
        or body.get("subcommand") != "harbor_agent"
    ):
        return project(task, summary, body, history)
    cases = body.get("cases", [])
    ref = (frozen or {}).get(POINTER)
    expected = "sha256-" + ref["sha256"] if ref else None
    if POINTER in (frozen or {}):
        cases = [_pinned_case(c, expected) for c in cases]
        history = [_pinned_history(c, expected) for c in history]
        binding = await asyncio.to_thread(load_frozen, settings, frozen) if ref else None
    else:
        binding = await asyncio.to_thread(configured_tokenizer)

    def publish(selected, past):
        data = project(task, summary, dict(body, cases=selected), past)
        if ref and data:
            used = any(
                t.get("tokenizer_version") == expected
                for row in data["process_cases"]
                for t in row["selected"]["attempts"]
            )
            data["process_metrics"]["tokenizer_status"] = (
                "used" if used else "insufficient_evidence" if binding else "unavailable"
            )
        return data

    if not any(_missing(c.get("process") or {}, binding) for c in cases) and not any(
        _missing(c.get("archived_trial") or {}, binding) for c in history
    ):
        return publish(cases, history)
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
        return publish([_normalize(c) for c in cases], history)
    scoped = [
        r
        for r in records
        if r.dataset_key == task["dataset"] and r.repeat_index == task.get("repeat_index", 1)
    ]
    try:
        cases, history = await asyncio.to_thread(
            _collect, settings, cutoff, jobs, cases, history, scoped, binding, frozen
        )
    except INVALID:
        pass
    return publish(cases, history)
