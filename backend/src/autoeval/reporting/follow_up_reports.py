"""Build a task report against the original manifest from selected case evidence."""

import asyncio
from types import SimpleNamespace

from autoeval.catalog import datasets as catalog_datasets
from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.evaluation.repetitions import repetition_fields, section_key
from autoeval.evaluation.tool_dispatch import unified_tool_for
from autoeval.reporting.task_reports import (
    aggregate_weighted_accuracy,
    any_failed_samples_scored_zero,
    checksum,
    dataset_context,
    scored_summary,
)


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


async def build_follow_up_report(settings, run_id, frozen, case_evidence, historical_state):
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
            index = []
            for sample in task["samples"]:
                sample_id = sample["sample_id"]
                records = case_evidence.get((section_key(task), sample_id), ())
                refs = []
                for record in records:
                    evidence = next(loaded)
                    if (
                        evidence.get("dataset_key") != dataset
                        or evidence.get("repeat_index", 1) != task.get("repeat_index", 1)
                        or evidence.get("sample_id") != sample_id
                        or evidence.get("attempt_no") != record.attempt_no
                    ):
                        raise ValueError("Archived case identity differs from the report selection")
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
            subcommand = task["compilation"]["config"]["subcommand"]
            unified_tool = unified_tool_for(task)
            if unified_tool is None:
                raise ValueError(
                    f"Subcommand {subcommand!r} has no unified output contract tool"
                )
            combined = {
                "schema_version": 1,
                "tool": unified_tool,
                "subcommand": subcommand,
                "cases": cases,
                "case_count": len(cases),
            }
            raw = canonical_manifest(combined)
            summary = scored_summary(raw, task, require_attempt_group=True)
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
