"""Freeze native observations during publication, independent of the local supplement."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace

from sqlalchemy import select

from autoeval.catalog.adaptor_versions import DEEPSWE_ADAPTOR, PROCESS_ADAPTORS
from autoeval.catalog.datasets import read_manifest, storage
from autoeval.catalog.tokenizers import POINTER, load_frozen
from autoeval.evaluation.tool_dispatch import AGENT_SUBCOMMANDS
from autoeval.reporting.automation_backfill import INVALID, enrich, trial_files
from autoeval.reporting.legacy_process import archived_attempt, legacy_harbor
from autoeval.reporting.models import UnifiedArtifact
from autoeval.reporting.native_observations import (
    mini_case,
    prediction_case,
    prediction_index,
    trial_index,
)
from autoeval.reporting.process_metrics import SPLITS, archived_observation, project
from autoeval_runtime.automation_events import configured_tokenizer
from autoeval_runtime.process_counts import harbor_counts


def _missing(proc, binding):
    return (
        not isinstance(proc, dict)
        or not proc.get("events_sha256")
        or (binding is not None and not proc.get("tokenizer_version"))
    )


def normalize_harbor(case, task):
    revision = task.get("compilation", {}).get("adaptor_revision")
    if revision in PROCESS_ADAPTORS or case.get("archived_trial"):
        return case
    if case.get("process") and revision == DEEPSWE_ADAPTOR:
        return harbor_counts(case, task["dataset"])
    try:
        return legacy_harbor(case, task["dataset"])
    except INVALID:
        return harbor_counts(case, task["dataset"])


def _collect(settings, cutoff, jobs, cases, history, records, binding, frozen, task, command):
    with closing(storage(settings)) as client:
        store = SimpleNamespace(settings=settings, client=client)
        read = partial(read_manifest, settings, client=client)
        predictions = command == "llm_accuracy"
        automation = task["dataset"] == "AutomationBench" and command in AGENT_SUBCOMMANDS
        if predictions:
            matches = prediction_index(jobs, read, binding, (frozen or {}).get("remote_model"))
        elif automation:
            matches = trial_files(cutoff, jobs, read)
        else:
            matches = trial_index(cutoff, jobs, read)

        def observe(case):
            if predictions:
                return prediction_case(task, case, matches)
            if command == "harbor_agent":
                case = normalize_harbor(case, task)
            prior = case.get("process") or {}
            if not _missing(prior, binding):
                return case
            if not automation:
                return mini_case(store, case, matches, [], binding)
            try:
                return enrich(store, case, matches, [], binding)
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
            {
                k: v
                for k, v in step.items()
                if k
                not in ("content_tokens", "content_source", "think_verified", "other_estimated")
            }
            if isinstance(step, dict) and step.get("content_source") == "estimated"
            else step
            for step in proc["iterations"]
        ]
    return dict(case, process=proc)


def _pinned_history(row, expected):
    prior = archived_observation(row)
    if prior is None:
        return {k: v for k, v in row.items() if k != "archived_trial"}
    if not prior.get("tokenizer_version") or prior["tokenizer_version"] == expected:
        return row
    usage = dict(prior["usage"])
    for name in SPLITS:
        if prior.get("sources", {}).get(name) != "native":
            usage[name] = None
    trial = dict(prior, usage=usage)
    trial.pop("tokenizer_version")
    trial["rounds"] = [
        dict(step, content_estimated=None, think_verified=None, other_estimated=None)
        for step in prior["rounds"]
    ]
    return dict(row, archived_trial=trial)


def mark_tokenizer_status(data, expected, binding):
    if expected and data:
        used = any(
            t.get("tokenizer_version") == expected
            for row in data["process_cases"]
            for t in row["selected"]["attempts"]
        )
        data["process_metrics"]["tokenizer_status"] = (
            "used" if used else "insufficient_evidence" if binding else "unavailable"
        )


async def project_for_report(
    session, settings, run_id, task, summary, body, history=(), records=(), *, frozen=None
):
    if body.get("subcommand") == "harbor_agent":
        body = dict(body, cases=[normalize_harbor(c, task) for c in body.get("cases", [])])
        history = [normalize_harbor(c, task) for c in history]
    if (
        session is None
        or (settings is None and task["dataset"] != "AutomationBench")
        or body.get("subcommand") not in (*AGENT_SUBCOMMANDS, "llm_accuracy")
        or (not frozen and task["dataset"] != "AutomationBench")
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
        mark_tokenizer_status(data, expected, binding)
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
                UnifiedArtifact.collection_key.startswith(
                    "planning-native:" if body["subcommand"] == "llm_accuracy" else "job-outputs:"
                ),
                UnifiedArtifact.created_at <= cutoff.created_at,
            )
        )
    )
    if not jobs and not (records and history):
        return publish(cases, history)
    scoped = [
        r
        for r in records
        if r.dataset_key == task["dataset"] and r.repeat_index == task.get("repeat_index", 1)
    ]
    try:
        cases, history = await asyncio.to_thread(
            _collect,
            settings,
            cutoff,
            jobs,
            cases,
            history,
            scoped,
            binding,
            frozen,
            task,
            body["subcommand"],
        )
    except INVALID:
        pass
    return publish(cases, history)
