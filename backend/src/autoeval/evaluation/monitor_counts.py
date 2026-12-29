"""Read terminal process counts without mixing live events and official scores."""

import hashlib
import json
from contextlib import closing, suppress
from pathlib import PurePosixPath

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel

from autoeval.catalog.datasets import read_manifest, storage
from autoeval.evaluation.repetitions import section_key
from autoeval.reporting.process_supplements import with_backfill
from autoeval.reporting.report_integrity import verify_report_body_sync
from autoeval_runtime.agent_stages import agent_stages, trial_phases
from autoeval_runtime.native_predictions import inference_events, matched_judgments, records

QUALITY = ("case_failure_rate", "case_timeout_rate", "attempt_error_rate", "truncated_case_rate")
_ARCHIVE_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    OSError,
    RecursionError,
    BotoCoreError,
    ClientError,
)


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
        process = section.get("process_metrics")
        if not isinstance(process, dict) or not isinstance(process.get("metrics"), dict):
            continue
        metrics = process["metrics"]
        counts = {}
        for key in QUALITY:
            item = metrics.get(key)
            if not isinstance(item, dict) or "numerator" not in item:
                continue
            hits, observed, expected = item["numerator"], item.get("observed"), item.get("expected")
            if (
                type(observed) is int
                and type(expected) is int
                and 0 <= observed <= expected
                and (hits is None or type(hits) is int and 0 <= hits <= observed)
            ):
                counts[key] = CountCoverage(hits=hits, observed=observed, expected=expected)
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


def _legacy_beam_judging(job, doc, read):
    """Recover the singleton plan only for the original direct-score executor."""
    from autoeval.planning.planning_observations import case_contract
    from autoeval_runtime import beam_cpu
    from autoeval_runtime.planning_runtime import PROCESS_ADAPTOR

    task = job.payload
    compilation = task["compilation"]
    params = compilation["config"].get("params") or {}
    stages = doc["stages"]
    if (
        params.get("model_type") != beam_cpu.MODE
        or compilation.get("adaptor_revision") != PROCESS_ADAPTOR
        or task.get("execution_template", {}).get("offline_beam") is not True
        or type(task.get("attempts")) is not int
        or task["attempts"] != 1
        or type(doc.get("tool_exit_code")) is not int
        or doc["tool_exit_code"] != 0
        or stages["inference"].get("status") != "succeeded"
    ):
        return None
    contract = case_contract(task)
    beam_cpu.validate(params, contract)
    ids = contract["case_ids"]
    events = [{"sample_id": ids[0], "status": "succeeded"}]
    if (
        stages["inference"].get("planned_ids") != ids
        or stages["inference"].get("events") != events
        or stages.get("judging") != {"events": events}
    ):
        return None

    # Match the sealed prediction and native decision. A score (including zero)
    # or a completed inference alone cannot establish judging progress.
    stem = f"{contract['model_abbr']}/{contract['dataset_abbr']}"
    prediction = read(f"output/predictions/{stem}.jsonl")
    result = read(f"output/results/{stem}.json")
    policy = result.get("best_of_n", {})
    if (
        prediction.get("uuid") != str(job.id)
        or prediction.get("data_abbr") != contract["dataset_abbr"]
        or prediction.get("id") != ids[0]
        or prediction.get("origin_prompt") != contract["sample_sha256"]
        or prediction.get("success") is not True
        or not isinstance(prediction.get("prediction"), str)
        or any(policy.get(k) != v for k, v in beam_cpu.SELECTOR.items())
        or set(result["details"]) != set(ids)
        or type(result["details"][ids[0]].get("correct")) is not bool
        or matched_judgments(result, contract, {ids[0]: (prediction, None)}) != events
    ):
        return None
    return {"planned_ids": ids, "events": events, "status": "succeeded"}


def workspace_phases(settings, job):
    """Read a sealed job's final events, never infer stages from the report score."""
    from autoeval.evaluation.task_monitor import stage_counts
    from autoeval.evaluation.workspace_archive import load_index
    from autoeval.planning.planning_observations import harbor_dispatch_contract

    task = job.payload
    config = task["compilation"]["config"]
    command = config["subcommand"]
    if command not in ("llm_accuracy", "harbor_agent", "pier_agent"):
        return {}
    index = load_index(settings, job.run_id, job)
    if index["payload"] != task:
        return {}
    files = index["files"]
    ids = {str(s["tool_case_id"]) for s in task["samples"]}
    if not ids or len(ids) != len(task["samples"]):
        return {}
    with closing(storage(settings)) as client:

        def read(path):
            entry = files[path]
            digest = entry["sha256"]
            if (
                entry["directory"]
                or not 0 < entry["size"] <= 2**21
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValueError("Invalid stage evidence")
            key = f"workspaces/{job.run_id}/{job.id}/{digest}"
            with closing(client.get_object(Bucket=settings.s3_bucket, Key=key)["Body"]) as stream:
                raw = stream.read(entry["size"] + 1)
            if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Invalid stage evidence checksum")
            return json.loads(raw)

        if command == "llm_accuracy":
            doc = read("progress.json")
            if (
                doc.get("job_id") != str(job.id)
                or doc.get("source") != "aisbench_native_predictions"
                or doc.get("snapshot_kind") != "final"
                or set(doc["stages"]["inference"]["planned_ids"]) != ids
            ):
                return {}
            # Damaged optional Beam files must not hide valid inference observations.
            with suppress(*_ARCHIVE_ERRORS):
                if judging := _legacy_beam_judging(job, doc, read):
                    doc["stages"]["judging"] = judging
        else:
            contract = harbor_dispatch_contract(task)
            aliases = contract["aliases"]
            attempts = task.get("attempts", 1)
            if config["params"].get("n_attempts", attempts) != attempts:
                return {}

            def records():
                for path in files:
                    parts = PurePosixPath(path).parts
                    if (
                        len(parts) < 4
                        or parts[0] != "output"
                        or ".." in parts
                        or parts[-1] != "result.json"
                        or (parts[-3] != "details" and not parts[-3].startswith("pier_"))
                    ):
                        continue
                    result = read(path)
                    if result.get("trial_name") == parts[-2] and result.get("id"):
                        yield trial_phases(aliases.get(result.get("task_name")), parts[-2], result)

            doc = {"stages": agent_stages(records(), ids, attempts)}
    # Do not apply last-write-wins to conflicting terminal observations.
    valid = {}
    for name, stage in doc["stages"].items():
        plan = stage.get("planned_ids")
        if not plan or not set(plan) <= ids or len(plan) != len(set(plan)):
            continue
        events = {(e["sample_id"], e["status"]) for e in stage["events"]}
        if len(events) != len(plan) or {k for k, _ in events} != set(plan):
            continue
        if (stage.get("status") == "succeeded") != all(v == "succeeded" for _, v in events):
            continue
        valid[name] = stage
    phases = stage_counts({"stages": valid}, ids) or {}
    return {
        k: dict(stage, source="workspace-native-v1")
        for k, stage in phases.items()
        if stage["finish_count"]
        and stage["status"] in ("succeeded", "failed", "timeout", "cancelled")
        and stage["finish_count"] == stage["total_count"]
    }


def supplement_stages(settings, jobs, bindings, projection):
    """Recover missing phases or confirm stale observations on the job's read view."""
    by_id = {str(job.id): job for job in jobs}
    for binding, item in zip(bindings, projection["datasets"], strict=True):
        job = by_id.get(binding.identity.get("child_id"))
        if (
            not job
            or not job.workspace_sha256
            or job.run_id != binding.run_id
            or getattr(job, "round_number", 1) != binding.identity.get("round", 1)
            or str(job.id) != item.get("task_name")
            or not (binding.identity.get("dataset_key") or binding.identity.get("dataset"))
            or not (job.payload.get("dataset_key") or job.payload.get("dataset"))
            or section_key(job.payload) != section_key(binding.identity)
        ):
            continue
        prior = item.get("stages") or {}
        terminal = ("succeeded", "failed", "timeout", "cancelled")
        missing = {
            key
            for key in ("inference", "judging")
            if (prior.get(key) or {}).get("status") not in terminal
            or (prior.get(key) or {}).get("stale")
        }
        if not missing:
            continue
        try:
            recovered = workspace_phases(settings, job)
        except _ARCHIVE_ERRORS:
            continue
        additions = {}
        for key in missing & recovered.keys():
            current, final = prior.get(key) or {}, recovered[key]
            if current.get("status") in terminal and any(
                current.get(field) != value for field, value in final.items() if field != "source"
            ):
                continue
            if current.get("total_count") not in (None, final["total_count"]):
                continue
            if any(
                (current.get(field) or 0) > final[field]
                for field in ("finish_count", "failed_count", "timeout_count", "cancelled_count")
            ):
                continue
            additions[key] = final
        if additions:
            item["stages"] = {**prior, **additions}
            if projection.get("task_name") == str(job.id):
                projection["stages"] = item["stages"]
