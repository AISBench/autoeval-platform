"""Read terminal process counts without mixing live events and official scores."""

import hashlib
import json
from pathlib import PurePosixPath

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel

from autoeval.catalog.datasets import read_manifest
from autoeval.reporting.process_supplements import with_backfill
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval_runtime.native_predictions import inference_events, matched_judgments, records

QUALITY = ("case_failure_rate", "case_timeout_rate", "attempt_error_rate", "truncated_case_rate")


class CountCoverage(BaseModel):
    hits: int | None
    observed: int
    expected: int


class ReportQuality(BaseModel):
    report_id: str
    dataset_key: str
    repeat_index: int
    repeat_count: int
    counts: dict[str, CountCoverage]


def report_quality(report, body):
    result = []
    for section in body.get("datasets", []):
        metrics = (section.get("process_metrics") or {}).get("metrics", {})
        counts = {}
        for key in QUALITY:
            if key in metrics:
                item = metrics[key]
                counts[key] = CountCoverage(
                    hits=item["numerator"], observed=item["observed"], expected=item["expected"]
                )
        if counts:
            result.append(
                ReportQuality(
                    report_id=str(report.id),
                    dataset_key=section["dataset_key"],
                    repeat_index=section.get("repeat_index", 1),
                    repeat_count=section.get("repeat_count", 1),
                    counts=counts,
                )
            )
    return result


def archived_phases(document, frozen, run_id):
    """Old CLI GPQA archives use local numeric prediction IDs and separate terminal files."""
    from autoeval.evaluation.monitored_execution import terminal_stage
    from autoeval.evaluation.task_monitor import stage_counts

    identity = frozen.get("monitor_identity") or {}
    model = frozen.get("model_abbr")
    dataset = "GPQA_diamond"
    if (
        not model
        or identity.get("task_name") != f"{model}/{dataset}"
        or document.get("run_id") != str(run_id)
    ):
        return None
    samples = [s["sample_id"] for s in frozen["samples"]]
    ids = {s.removeprefix("gpqa_diamond:") for s in samples if s.startswith("gpqa_diamond:")}
    if not ids or len(ids) != len(samples):
        return None
    phases = {}
    found = {}
    results = []
    terminal = {"monitor-final.json": "inference", "monitor-final.json.evaluation": "judging"}
    for file in document["files"]:
        path = file["path"]
        parts = PurePosixPath(path).parts[-3:]
        prediction = parts == ("predictions", model, dataset + ".jsonl")
        scores = parts == ("results", model, dataset + ".json")
        if path not in terminal and not prediction and not scores:
            continue
        content = file["content"]
        if hashlib.sha256(content.encode()).hexdigest() != file["sha256"]:
            raise ValueError("Native file digest mismatch")
        if path in terminal:
            name = terminal[path]
            if name in phases:
                raise ValueError("Ambiguous stage evidence")
            status = terminal_stage(json.loads(content), identity)
            if status:
                phases[name] = {"status": status}
        elif scores:
            results.append(json.loads(content))
        else:
            for row in records(content):
                key = str(row.get("id"))
                if (
                    key not in ids
                    or row.get("data_abbr") != dataset
                    or not row.get("uuid")
                    or type(row.get("success")) is not bool
                    or "prediction" not in row
                ):
                    continue
                if key in found and found[key][0] != row:
                    raise ValueError("Ambiguous prediction identity")
                found[key] = (row, None)
    if found:
        phases.setdefault("inference", {})["events"] = inference_events(found)
        if len(results) == 1:
            judged = matched_judgments(results[0], {}, found)
            if judged:
                phases.setdefault("judging", {})["events"] = judged
    counts = stage_counts({"stages": phases}, ids)
    for item in (counts or {}).values():
        item["source"] = "cli-native-v1"
    return counts


def terminal_counts(settings, report, run, snapshot, artifact):
    from autoeval.reporting.task_reports import checksum

    if not snapshot or checksum(snapshot.canonical_body) != snapshot.sha256:
        return [], None
    stages = None
    if artifact and artifact.collection_key == "cli-native-v1":
        try:
            stages = archived_phases(
                read_manifest(settings, artifact), snapshot.canonical_body, run.id
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OSError,
            BotoCoreError,
            ClientError,
        ):
            pass
    if not report or snapshot.canonical_body.get("task_type") == "performance":
        return [], stages
    status, body = verify_report_body_sync(settings, report, run, snapshot)
    if status != "verified":
        return [], stages
    return report_quality(report, with_backfill(settings, report, body)), stages
