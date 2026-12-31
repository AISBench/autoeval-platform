"""Build a task report against the original manifest from selected case evidence."""

import asyncio
import re
from collections import Counter
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError

from autoeval.catalog import datasets as catalog_datasets
from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.evaluation.repetitions import repetition_fields, section_key
from autoeval.evaluation.tool_dispatch import unified_contract_for
from autoeval.reporting.automation_projection import project_for_report
from autoeval.reporting.process_metrics import native_mean, selected_policy
from autoeval.reporting.task_reports import (
    aggregate_weighted_accuracy,
    any_failed_samples_scored_zero,
    checksum,
    dataset_context,
    scored_summary,
)


def _selected_mean(settings, run_id, task, origins, choices):
    """Recover an all-manifest native mean only from the exact original collection."""
    if len(origins) != 1 or not choices:
        return None
    sha = next(iter(origins))
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        return None
    repeat = task.get("repeat_index", 1)
    folder = "" if repeat == 1 else f"repeat-{repeat}/"
    key = f"unified-results/{run_id}/{folder}{sha}.json"
    try:
        body = read_manifest(settings, SimpleNamespace(object_key=key, sha256=sha))
        if body.get("score_source") != "ais_bench_results_json" or Counter(
            checksum(c) for c in body["cases"]
        ) != Counter(checksum(c["raw"]) for c in choices):
            return None
        checked = scored_summary(canonical_manifest(body), task)
        if checked["accuracy"] is None or checked.get("missing_cases"):
            return None
        mean = native_mean(body, checked, len(task["samples"]))
        if not mean:
            return None
        return dict(mean, collection_sha256=sha, score_source=body["score_source"])
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError, OSError):
        return None


async def _load_evidence(settings, client, records):
    if not records:
        return []
    results = [None] * len(records)
    state = {"next": 0, "stop": False, "error": None}

    async def worker():
        while True:
            if state["stop"]:
                return
            index = state["next"]
            if index >= len(records):
                return
            state["next"] = index + 1
            try:
                results[index] = await asyncio.to_thread(
                    read_manifest, settings, records[index], client=client
                )
            except Exception as exc:  # noqa: BLE001 - fail fast on any archive read failure
                if state["error"] is None:
                    state["error"] = exc
                state["stop"] = True
                return

    workers = [asyncio.create_task(worker()) for _ in range(min(32, len(records)))]
    pending = set(workers)
    try:
        while pending:
            _, pending = await asyncio.wait(pending)
    except BaseException:
        state["stop"] = True
        if pending:
            await asyncio.wait(pending)
        raise
    if state["error"] is not None:
        raise state["error"]
    return results


async def build_follow_up_report(
    settings, run_id, frozen, case_evidence, historical_state, records=(), *, session=None
):
    """Each identity maps to the evidence selected from a single execution group."""
    client = catalog_datasets.storage(settings, max_pool_connections=32)
    try:
        datasets = []
        for task in frozen["inputs"]["tasks"]:
            dataset = task["dataset"]
            ordered_records = []
            for sample in task["samples"]:
                sample_id = sample["sample_id"]
                ordered_records.extend(case_evidence.get((section_key(task), sample_id), ()))
            loaded = iter(await _load_evidence(settings, client, ordered_records))
            cases = []
            choices = []
            origins = set()
            index = []
            for sample in task["samples"]:
                sample_id = sample["sample_id"]
                sample_records = case_evidence.get((section_key(task), sample_id), ())
                refs = []
                for record in sample_records:
                    evidence = next(loaded)
                    if (
                        evidence.get("dataset_key") != dataset
                        or evidence.get("repeat_index", 1) != task.get("repeat_index", 1)
                        or evidence.get("sample_id") != sample_id
                        or evidence.get("attempt_no") != record.attempt_no
                    ):
                        raise ValueError("Archived case identity differs from the report selection")
                    choices.append(evidence)
                    metadata = getattr(record, "tool_metadata", None) or {}
                    origins.add(metadata.get("native_summary_sha256"))
                    cases.append(
                        {
                            **evidence["raw"],
                            "dataset": dataset,
                            "case_id": sample_id,
                            "attempt": record.attempt_no,
                        }
                    )
                    refs.append(
                        {
                            "id": str(record.id),
                            "object_key": record.object_key,
                            "sha256": record.sha256,
                        }
                    )
                index.append({"sample_id": sample_id, "attempts": refs})
            subcommand, unified_tool = unified_contract_for(task)
            if unified_tool is None:
                raise ValueError(
                    f"Subcommand {subcommand!r} has no unified output contract tool"
                )
            combined = {
                "schema_version": 1,
                "tool": unified_tool,
                "subcommand": subcommand,
                "cases": cases,
                **selected_policy(choices),
                "case_count": len(cases),
            }
            raw = canonical_manifest(combined)
            summary = scored_summary(raw, task, require_attempt_group=True)
            selected_ids = {ref["id"] for entry in index for ref in entry["attempts"]}
            history = []
            for prior in records:
                if (
                    prior.dataset_key != dataset
                    or getattr(prior, "repeat_index", 1) != task.get("repeat_index", 1)
                    or str(prior.id) in selected_ids
                    or not prior.object_key
                ):
                    continue
                metadata = prior.tool_metadata or {}
                if metadata.get("process_trial"):
                    metadata = {"archived_trial": metadata["process_trial"]}
                history.append({**metadata, "case_id": prior.sample_id, "attempt": prior.attempt_no})
            projection = await project_for_report(
                session, settings, run_id, task, summary, combined, history, records, frozen=frozen
            )
            if projection and len(origins) == 1 and None not in origins:
                mean = await asyncio.to_thread(_selected_mean, settings, run_id, task, origins, choices)
                if mean:
                    projection["process_metrics"]["metrics"]["mean_score"] = mean
            sha = checksum(combined)
            index_number = task.get("repeat_index", 1)
            folder = "" if index_number == 1 else f"repeat-{index_number}/"
            key = f"reports/{run_id}/datasets/{folder}{sha}.json"
            await asyncio.to_thread(write_manifest, settings, key, raw)
            await asyncio.to_thread(
                read_manifest,
                settings,
                SimpleNamespace(object_key=key, sha256=sha),
                client=client,
            )
            datasets.append(
                {
                    "dataset_key": dataset,
                    **repetition_fields(task),
                    "summary": summary,
                    "validity": summary["validity"],
                    "context": dataset_context(frozen, task),
                    "archive": {"object_key": key, "sha256": sha, "kind": "follow_up"},
                    "case_index": index,
                    **projection,
                }
            )
        complete = all(dataset["validity"] == "complete" for dataset in datasets)
        accuracy = aggregate_weighted_accuracy(datasets)
        summary = {
            "accuracy": accuracy,
            "dataset_count": len({d["dataset_key"] for d in datasets}),
            **({"job_count": len(datasets)} if any("repeat_index" in d for d in datasets) else {}),
            "scoring_status": "succeeded" if complete else "partial",
            **({"metric_scope": "selected_manifest"} if accuracy is not None else {}),
            **(
                {"failed_samples_scored_zero": True}
                if any_failed_samples_scored_zero(datasets)
                else {}
            ),
            "dataset_results": [
                {"dataset_key": dataset["dataset_key"], **repetition_fields(dataset), "summary": dataset["summary"]}
                for dataset in datasets
            ],
        }
        for counter in (
            "expected_samples",
            "executed_attempts",
            "successful_samples",
            "failed_samples",
            "missing_samples",
        ):
            summary[counter] = sum(dataset["summary"][counter] for dataset in datasets)
        return {
            "summary": summary,
            "datasets": datasets,
            "validity": "complete" if complete else "partial",
            "historical_task_state": historical_state,
        }
    finally:
        client.close()
