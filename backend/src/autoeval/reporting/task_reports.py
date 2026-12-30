"""Append-only dataset recovery and one immutable report per evaluation task.

No function here submits tools, changes task state, or rewrites case attempts.
"""

import asyncio
import copy
import hashlib
import json
import math
import uuid
from collections import Counter
from types import SimpleNamespace

from sqlalchemy import select

from autoeval.catalog import datasets
from autoeval.catalog.custom_parameters import generation_parameters
from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.evaluation.models import (
    DatasetExecution,
    EvaluationReport,
    ExecutionRound,
    ExecutionShard,
    ResultArchiveRevision,
)
from autoeval.evaluation.repetitions import record_key, repetition_fields, section_key
from autoeval.evaluation.sample_progress import report_summary, with_terminal_progress
from autoeval.evaluation.tool_dispatch import TOOLS
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.automation_projection import project_for_report
from autoeval.reporting.models import UnifiedCollection
from autoeval.reporting.process_metrics import project, scored_groups
from autoeval.reporting.result_identity import normalize_result_identities
from autoeval.reporting.unified_outputs import parse_output


async def attach_measurement_times(session, run_id, datasets, round_number=1):
    """Total observed job time through this version, excluding time waiting for dispatch."""
    if not any(d.get("repeat_count", 1) > 1 for d in datasets):
        return
    jobs = list(await session.scalars(select(DatasetExecution).where(DatasetExecution.run_id == run_id)))
    if round_number > 1:
        jobs.extend(await session.scalars(
            select(ExecutionShard).join(ExecutionRound).where(
                ExecutionRound.run_id == run_id, ExecutionRound.number <= round_number
            )
        ))
    durations = Counter()
    for job in jobs:
        if job.started_at and job.finished_at:
            durations[section_key(job.payload)] += (job.finished_at - job.started_at).total_seconds()
    for dataset in datasets:
        dataset["actual_duration_sec"] = durations.get(section_key(dataset))


def checksum(value):
    return hashlib.sha256(canonical_manifest(value)).hexdigest()


def dataset_context(frozen, task):
    """Dataset-specific view; the original run snapshot is never changed."""
    value = copy.deepcopy(frozen)
    config = task["compilation"]["config"]
    params = config["params"]
    if task["compilation"].get("custom_version"):
        sampling = generation_parameters(config)
    else:
        # Verification reconstructs this exact context for historical standard reports.
        generation = params.get("generation_kwargs", params.get("sampling_args", {}))
        sampling = {
            "output": params.get("max_out_len", generation.get("max_tokens")),
            "temperature": generation.get("temperature"),
            "top_p": generation.get("top_p"),
        }
    value.update(
        dataset_key=task["dataset"],
        samples=task["samples"],
        manifest_id=task["manifest_id"],
        manifest_sha256=task["manifest_sha256"],
        config_version_id=task["compilation_id"],
        tool=task["tool"],
        parameters={
            "scope": task["subset_scope"],
            "concurrency": task["concurrency"],
            **sampling,
        },
    )
    value["inputs"] = {**value["inputs"], "tasks": [copy.deepcopy(task)]}
    return value


def _number_in_range(value, minimum, maximum):
    return type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum


def _valid_native_cases(cases, *, binary):
    for case in cases:
        score = case["score"]
        if case["status"] == "success":
            if not _number_in_range(score, 0, 1) or (binary and score not in (0, 1)):
                return False
        elif score is not None:
            return False
    return True


def aggregate_accuracy(datasets):
    """Weighted accuracy for a single dataset across repeats; multi-dataset stays unscored."""
    if not datasets or len({d["dataset_key"] for d in datasets}) != 1:
        return None
    scores = []
    for dataset in datasets:
        summary = dataset.get("summary") or {}
        accuracy = summary.get("accuracy")
        expected = summary.get("expected_samples")
        if (
            not dataset.get("archive")
            or type(accuracy) not in (int, float)
            or not math.isfinite(accuracy)
            or type(expected) is not int
            or expected <= 0
        ):
            return None
        scores.append((accuracy, expected))
    if len(scores) == 1:
        return scores[0][0]
    return sum(accuracy * expected for accuracy, expected in scores) / sum(
        expected for _, expected in scores
    )


def any_failed_samples_scored_zero(datasets):
    return any((d.get("summary") or {}).get("failed_samples_scored_zero") is True for d in datasets)


def aggregate_weighted_accuracy(datasets):
    """Weighted accuracy across all archived datasets, including multi-dataset follow-up."""
    if not datasets:
        return None
    scores = []
    for dataset in datasets:
        summary = dataset.get("summary") or {}
        accuracy = summary.get("accuracy")
        expected = summary.get("expected_samples")
        if (
            not dataset.get("archive")
            or type(accuracy) not in (int, float)
            or not math.isfinite(accuracy)
            or type(expected) is not int
            or expected <= 0
        ):
            return None
        scores.append((accuracy, expected))
    if len(scores) == 1:
        return scores[0][0]
    return sum(accuracy * expected for accuracy, expected in scores) / sum(
        expected for _, expected in scores
    )


def native_summary_accuracy(body, task, cases, summary):
    """Return a native score only when it covers the exact frozen manifest."""
    expected = summary.get("expected_cases")
    if (
        summary.get("validity") != "partial"
        or summary.get("score_source") != "ais_bench_results_json"
        or body.get("tool") != "ais_bench"
        or body.get("subcommand") != task.get("compilation", {}).get("config", {}).get("subcommand")
        or type(expected) is not int
        or expected <= 0
        or summary.get("observed_cases") != expected
        or summary.get("missing_cases") != 0
    ):
        return None
    native = body.get("summary")
    if not isinstance(native, dict):
        return None
    command = body["subcommand"]
    attempts = (
        task.get("attempts", 1)
        if command in {"harbor_agent", "pier_agent"}
        else 1
    )
    counts = Counter(case["sample_id"] for case in cases)
    if len(counts) != expected or any(count != attempts for count in counts.values()):
        return None
    if any(case["attempt_no"] > attempts for case in cases):
        return None
    if command == "llm_accuracy":
        datasets = native.get("datasets")
        if not isinstance(datasets, list) or len(datasets) != 1:
            return None
        dataset = datasets[0]
        if (
            not isinstance(dataset, dict)
            or any(
                type(dataset.get(key)) is not int or dataset[key] != expected
                for key in ("total_count", "case_count")
            )
            or type(dataset.get("failed_count")) is not int
            or dataset["failed_count"] != summary["failed_cases"]
            or not _valid_native_cases(cases, binary=True)
        ):
            return None
        accuracy = dataset.get("raw_accuracy")
        if not _number_in_range(accuracy, 0, 100):
            return None
        correct = sum(case["score"] for case in cases if case["status"] == "success")
        if not math.isclose(accuracy, 100 * correct / expected, rel_tol=0, abs_tol=1e-8):
            return None
        return accuracy
    if command != "harbor_agent" or not _valid_native_cases(cases, binary=False):
        return None
    total = body.get("total_score")
    trials = native.get("n_total_trials")
    errors = native.get("n_errors")
    distribution = native.get("reward_distribution")
    if (
        not _number_in_range(total, 0, 1)
        or type(trials) is not int
        or trials != expected * attempts
        or type(errors) is not int
        or errors != sum(case["status"] != "success" for case in cases)
        or (
            native.get("total_count") is not None
            and (type(native.get("total_count")) is not int or native["total_count"] != trials)
        )
        or not isinstance(distribution, list)
    ):
        return None
    rewards = {}
    for item in distribution:
        if not isinstance(item, dict):
            return None
        score, count = item.get("score"), item.get("count")
        if (
            not _number_in_range(score, 0, 1)
            or type(count) is not int
            or count <= 0
            or score in rewards
        ):
            return None
        rewards[score] = count
    observed = Counter(case["score"] for case in cases if case["status"] == "success")
    if dict(observed) != rewards or sum(rewards.values()) + errors != trials:
        return None
    reward_sum = sum(score * count for score, count in rewards.items())
    if not math.isclose(total, round(reward_sum / trials, 4), rel_tol=0, abs_tol=1e-9):
        return None
    return total * 100


def scored_summary(
    raw,
    task,
    *,
    require_attempt_group=False,
    legacy_deepswe_scores=False,
    allow_partial_native=True,
    allow_failed_as_zero=True,
    legacy_latest_attempt=False,
    case_scores=None,
):
    cases, summary = parse_output(
        raw,
        {task["dataset"]: [s["sample_id"] for s in task["samples"]]},
        task["dataset"],
        legacy_deepswe_scores=legacy_deepswe_scores,
    )
    if task.get("required_for_gate") is True:
        from autoeval.reporting.gates import scoring_gate

        summary["gate_status"] = scoring_gate(task, cases)
    latest = {}
    for case in cases:
        if (
            case["sample_id"] not in latest
            or case["attempt_no"] > latest[case["sample_id"]]["attempt_no"]
        ):
            latest[case["sample_id"]] = case
    scores = [c["score"] for c in latest.values()]
    metric_conversion = "verified_case_accuracy"
    config = (task.get("compilation") or {}).get("config") or {}
    dispatch = TOOLS.get(config.get("subcommand"))
    harbor = bool(dispatch and dispatch.uses_trials)
    command = task.get("compilation", {}).get("config", {}).get("subcommand")
    if command == "pier_agent" and task["compilation"].get("adaptor_revision"):
        summary["adaptor_revision"] = task["compilation"]["adaptor_revision"]
    required = task.get("attempts", 1)
    multi_trial = (
        harbor
        and not legacy_latest_attempt
        and (required > 1 or any(case["attempt_no"] > 1 for case in latest.values()))
    )
    if require_attempt_group or multi_trial:
        successful_attempts = Counter(
            case["sample_id"]
            for case in cases
            if case["status"] == "success" and case["score"] is not None
        )
        observed_attempts = Counter(case["sample_id"] for case in cases)
        incomplete_groups = sum(
            observed_attempts[sample_id] != required
            or successful_attempts[sample_id] != required
            or (not require_attempt_group and last["attempt_no"] > required)
            for sample_id, last in latest.items()
        )
        summary["incomplete_attempt_groups"] = incomplete_groups
        if incomplete_groups and (require_attempt_group or successful_attempts):
            summary["validity"] = "partial"
        if harbor:
            # The pinned adaptor averages trial scores. A fixed number of trials
            # per sample gives every sample the same weight across shards.
            scores = [case["score"] for case in cases]
            metric_conversion = (
                "verified_pier_trial_accuracy"
                if command == "pier_agent"
                else "verified_harbor_trial_accuracy"
            )
    if case_scores is not None:
        # Project only the trials used by this report, never later execution history.
        selected = cases if multi_trial else latest.values()
        case_scores.update(
            scored_groups(
                ((item["sample_id"], item["status"], item["score"]) for item in selected),
                required if multi_trial else 1,
            )
        )
    verified = summary["validity"] == "complete" and all(
        type(v) in (int, float) and v in (0, 1) for v in scores
    )
    native_accuracy = (
        native_summary_accuracy(json.loads(raw), task, cases, summary)
        if allow_partial_native and not require_attempt_group and not verified
        else None
    )
    failed_as_zero_accuracy = None
    if (
        allow_failed_as_zero
        and not verified
        and native_accuracy is None
        and not require_attempt_group
        and required == 1
        and not multi_trial
        and summary["validity"] in {"partial", "failed"}
        and summary["failed_cases"] > 0
        and summary["missing_cases"] == 0
        and not summary.get("verifier_apply_failed_attempts")
        and summary["expected_cases"] > 0
        and len(latest) == summary["expected_cases"]
        and summary["attempt_count"] == summary["expected_cases"]
        and all(case["attempt_no"] == 1 for case in latest.values())
    ):
        binary = not harbor
        total_score = 0.0
        for case in latest.values():
            if case["status"] != "success":
                continue
            case_score = case["score"]
            if not _number_in_range(case_score, 0, 1) or (
                binary and case_score not in (0, 1)
            ):
                break
            total_score += case_score
        else:
            failed_as_zero_accuracy = total_score / summary["expected_cases"] * 100
    scored = (
        verified or failed_as_zero_accuracy is not None or native_accuracy is not None
    )
    return {
        **summary,
        "accuracy": (
            sum(scores) / len(scores) * 100
            if verified
            else failed_as_zero_accuracy
            if failed_as_zero_accuracy is not None
            else native_accuracy
        ),
        "scoring_status": "succeeded" if scored else "failed",
        **({"failed_samples_scored_zero": True} if failed_as_zero_accuracy is not None else {}),
        "subset_scope": task["subset_scope"],
        "dataset_samples": task.get("dataset_samples"),
        "expected_samples": summary["expected_cases"],
        "executed_attempts": summary["attempt_count"],
        "successful_samples": summary["observed_cases"] - summary["failed_cases"],
        "failed_samples": summary["failed_cases"],
        "missing_samples": summary["missing_cases"],
        "metric_scope": "selected_manifest",
        "metric_conversion": metric_conversion
        if verified
        else "failed_as_zero_case_accuracy"
        if failed_as_zero_accuracy is not None
        else "verified_native_summary"
        if scored
        else "not_verified",
    }


def restore_native_scores(original, task, native):
    """Require exact trial identity and matching native score files, not positional joins."""
    result = copy.deepcopy(original)
    seen = set()
    hashes = []
    for case in result["cases"]:
        name = case.get("trial_name") or case.get("trial_dir")
        if not name or name in seen or name not in native:
            raise ValueError("Missing or duplicate native trial identity")
        seen.add(name)
        files = native[name]
        r = json.loads(files["result.json"])
        if r.get("trial_name") != name or r.get("task_name") != case["case_id"]:
            raise ValueError("Native task/trial identity mismatch")
        if r.get("finished_at") != case.get("finished_at"):
            raise ValueError("Native attempt time mismatch")
        if r.get("exception_info"):
            raise ValueError("Native trial has execution exception")
        for path in ("result.json", "verifier/reward.json"):
            hashes.append(
                {
                    "trial": name,
                    "path": path,
                    "sha256": hashlib.sha256(files[path].encode()).hexdigest(),
                }
            )
        case["harbor_artifact"] = {
            "trial_name": name,
            "files": {k: files[k] for k in ("result.json", "verifier/reward.json")},
        }
        # Original adapter token zeros are not measurements when Harbor reports null.
        agent = r.get("agent_result") or {}
        case["input_tokens"] = agent.get("n_input_tokens")
        case["output_tokens"] = agent.get("n_output_tokens")
    if seen != set(native):
        raise ValueError("Unexpected native trials")
    result = normalize_result_identities(
        result, task["dataset"], task["compilation"]["config"], task["samples"]
    )
    return result, hashes


async def archive_revision(session, settings, run_id, dataset, raw, *, reason, source_hashes, repeat_index=None):
    """Caller supplies a transaction; serialization makes repeated import idempotent."""
    if not reason.strip() or not source_hashes:
        raise ValueError("Recovery reason and source hashes required")
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    if not run or run.state not in {"completed", "failed", "cancelled"}:
        raise ValueError("Only terminal tasks can be recovered")
    snap = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if checksum(snap.canonical_body) != snap.sha256:
        raise ValueError("Run snapshot hash mismatch")
    tasks = [t for t in snap.canonical_body["inputs"]["tasks"] if t["dataset"] == dataset and (repeat_index is None or t.get("repeat_index", 1) == repeat_index)]
    if len(tasks) != 1:
        raise ValueError("Ambiguous dataset")
    repeat_index = tasks[0].get("repeat_index", 1)
    parent = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id,
            UnifiedCollection.collection_key == tasks[0]["task_id"],
        )
    )
    if not parent:
        raise ValueError("Original collection required")
    original = await asyncio.to_thread(read_manifest, settings, parent)
    recovered = json.loads(raw)
    before = {(c["case_id"], c["attempt"]): c for c in original["cases"]}
    after = {(c["case_id"], c["attempt"]): c for c in recovered["cases"]}
    if len(after) != len(recovered["cases"]) or before.keys() != after.keys():
        raise ValueError("Recovery must preserve original attempts exactly")
    allowed = {
        "harbor_artifact",
        "score",
        "score_name",
        "score_source",
        "input_tokens",
        "output_tokens",
    }
    actual_hashes = []
    for identity, case in after.items():
        if {k: v for k, v in before[identity].items() if k not in allowed} != {
            k: v for k, v in case.items() if k not in allowed
        }:
            raise ValueError("Recovery changed original execution facts")
        files = case.get("harbor_artifact", {}).get("files", {})
        native = json.loads(files["result.json"])
        name = case.get("trial_name") or case.get("trial_dir")
        expected_name = case["case_id"]
        if (
            native.get("trial_name") != name
            or native.get("task_name") not in {expected_name, "automationbench/" + expected_name}
            or native.get("finished_at") != case.get("finished_at")
        ):
            raise ValueError("Native recovery identity mismatch")
        check = copy.deepcopy(case)
        check["score"] = None
        from autoeval.reporting.result_identity import apply_automationbench_accuracy

        apply_automationbench_accuracy(check)
        if check.get("score") != case.get("score"):
            raise ValueError("Recovered score differs from native evidence")
        for path in ("result.json", "verifier/reward.json"):
            actual_hashes.append(
                {
                    "trial": name,
                    "path": path,
                    "sha256": hashlib.sha256(files[path].encode()).hexdigest(),
                }
            )
    if sorted(source_hashes, key=lambda x: (x["trial"], x["path"])) != sorted(
        actual_hashes, key=lambda x: (x["trial"], x["path"])
    ):
        raise ValueError("Recovery source hash manifest mismatch")
    summary = scored_summary(raw, tasks[0])
    digest = hashlib.sha256(raw).hexdigest()
    provenance = {
        "reason": reason,
        "method": "native-score-recovery.v1",
        "actor": "local-operator",
        "parent_collection_id": str(parent.id),
        "parent_sha256": parent.sha256,
        "snapshot_sha256": snap.sha256,
        "source_files": source_hashes,
    }
    existing = await session.scalar(
        select(ResultArchiveRevision).where(
            ResultArchiveRevision.run_id == run_id,
            ResultArchiveRevision.dataset_key == dataset,
            ResultArchiveRevision.repeat_index == repeat_index,
            ResultArchiveRevision.sha256 == digest,
        )
    )
    if existing:
        await asyncio.to_thread(read_manifest, settings, existing)
        return existing
    folder = "" if repeat_index == 1 else f"repeat-{repeat_index}/"
    key = f"result-revisions/{run_id}/{dataset}/{folder}{digest}.json"
    await asyncio.to_thread(write_manifest, settings, key, raw)
    row = ResultArchiveRevision(
        run_id=run_id,
        dataset_key=dataset,
        repeat_index=repeat_index,
        parent_collection_id=parent.id,
        object_key=key,
        sha256=digest,
        provenance=provenance,
        summary=summary,
    )
    session.add(row)
    await session.flush()
    return row


def process_chunks(rows):
    """Target small pages, retaining an indivisible case up to the manifest read limit."""
    if not rows:
        return
    if len(rows) > 128:
        for start in range(0, len(rows), 128):
            yield from process_chunks(rows[start : start + 128])
        return
    raw = canonical_manifest({"cases": rows})
    limit = datasets.MAX_MANIFEST_BYTES
    if len(raw) <= limit and (len(rows) == 1 or len(raw) <= 12 * 1024 * 1024):
        yield raw
    elif len(rows) > 1:
        middle = len(rows) // 2
        yield from process_chunks(rows[:middle])
        yield from process_chunks(rows[middle:])
    else:
        # A pathological single trajectory must not block publication of a score.
        row = rows[0]
        compact = {**row}
        for key in ("selected", "cumulative"):
            compact[key] = {**row[key], "attempts": [], "detail_unavailable": True}
        yield canonical_manifest({"cases": [compact]})


def lookup_chunks(chunks):
    """Sort/filter projections contain no trial trajectories. Link each to its exact chunk."""
    if len(chunks) <= 1:
        return
    rows = []
    for page, raw in enumerate(chunks):
        for case in json.loads(raw)["cases"]:
            row = {k: v for k, v in case.items() if k not in ("selected", "cumulative")}
            for scope in ("selected", "cumulative"):
                row[scope] = {k: v for k, v in case[scope].items() if k != "attempts"}
            rows.append(dict(row, page=page))
            if len(rows) == 2048:
                yield canonical_manifest({"cases": rows})
                rows = []
    if rows:
        yield canonical_manifest({"cases": rows})


async def archive_process_cases(settings, run_id, sections):
    for section in sections:
        rows = section.pop("process_cases", None)
        if rows is None:
            continue

        async def save(raw):
            digest = hashlib.sha256(raw).hexdigest()
            key = f"reports/{run_id}/process/{digest}.json"
            await asyncio.to_thread(write_manifest, settings, key, raw)
            await asyncio.to_thread(
                read_manifest, settings, SimpleNamespace(object_key=key, sha256=digest)
            )
            return {"object_key": key, "sha256": digest}

        chunks = list(process_chunks(rows))
        section["process_archives"] = [await save(raw) for raw in chunks]
        if len(chunks) > 1:
            section["process_lookup"] = [await save(raw) for raw in lookup_chunks(chunks)]


def attach_selected_scores(cases, raw):
    scores = {(c["case_id"], c["attempt"]): c.get("score") for c in raw["cases"]}
    for item in cases:
        attempts = item["selected"]["attempts"]
        if attempts and item["failed"] is False:
            item["score"] = scores.get((item["sample_id"], attempts[0]["attempt"]))


async def attach_single_gpqa_process(session, settings, run_id, frozen, report):
    """Freeze diagnostics beside the v1 GPQA score without changing the scoring contract."""
    (task,) = frozen["inputs"]["tasks"]
    row = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id,
            UnifiedCollection.collection_key == task["task_id"],
        )
    )
    if row is None:
        return
    raw = await asyncio.to_thread(read_manifest, settings, row)
    if raw.get("subcommand") != "llm_accuracy" or not raw.get("cases"):
        return
    projection = await project_for_report(
        session, settings, run_id, task, report["summary"], raw, frozen=frozen
    )
    if not projection:
        return
    attach_selected_scores(projection["process_cases"], raw)
    await archive_process_cases(settings, run_id, [projection])
    report["process_section"] = {"dataset_key": task["dataset"], **projection}


async def publish_task_report(
    session, settings, run_id, *, revision_ids=(), expected_report_sha256=None
):
    """Explicit revisions; never choose a recovery implicitly by latest timestamp."""
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    if not run or run.state not in {"completed", "failed", "cancelled"}:
        raise ValueError("Task must be terminal")
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    frozen = snapshot.canonical_body
    if checksum(frozen) != snapshot.sha256:
        raise ValueError("Run snapshot hash mismatch")
    revisions = {}
    for identifier in revision_ids:
        r = await session.get(ResultArchiveRevision, uuid.UUID(str(identifier)))
        if not r or r.run_id != run_id or record_key(r) in revisions:
            raise ValueError("Invalid recovery revision selection")
        revisions[record_key(r)] = r
    old = await session.scalar(
        select(EvaluationReport).where(
            EvaluationReport.run_id == run_id, EvaluationReport.is_current
        )
    )
    previous = await asyncio.to_thread(read_manifest, settings, old) if old else None
    prior_sections = {section_key(d): d for d in (previous or {}).get("datasets", [])}
    replay_prior = old is not None and not revisions
    prior_summary = (previous or {}).get("summary") or {}
    if expected_report_sha256 and not old:
        raise ValueError("No current report matches the expected SHA-256")
    if old and revisions:
        if old.execution_round != 1 or not revisions.keys() <= prior_sections.keys():
            raise ValueError("Recovery requires the original execution round and matching sections")
        if all((prior_sections[key].get("archive") or {}).get("id") == str(row.id)
               for key, row in revisions.items()):
            return old
        if expected_report_sha256 and old.sha256 != expected_report_sha256:
            raise ValueError("Current report differs from expected SHA-256")
        if not expected_report_sha256:
            raise ValueError("Supply --expected-report-sha256 to append a recovery report version")
    datasets = []
    for task in frozen["inputs"]["tasks"]:
        row = revisions.get(section_key(task))
        recovered = row is not None
        if old and revisions and not recovered:
            datasets.append(copy.deepcopy(prior_sections[section_key(task)]))
            continue
        if row is None:
            row = await session.scalar(
                select(UnifiedCollection).where(
                    UnifiedCollection.run_id == run_id,
                    UnifiedCollection.collection_key == task["task_id"],
                )
            )
        if row is None:
            child = await session.scalar(
                select(DatasetExecution).where(
                    DatasetExecution.run_id == run_id, DatasetExecution.task_id == task["task_id"]
                )
            )
            summary = prior_sections.get(section_key(task), {}).get("summary") or {
                "validity": "failed",
                "accuracy": None,
                "scoring_status": "failed",
                "expected_samples": len(task["samples"]),
                "missing_samples": len(task["samples"]),
                **(report_summary(child.summary if child else None) or {}),
            }
            ref = None
        else:
            body = await asyncio.to_thread(read_manifest, settings, row)
            prior = prior_sections.get(section_key(task), {}).get("summary")
            summary = scored_summary(
                canonical_manifest(body),
                task,
                legacy_latest_attempt=prior is not None
                and "incomplete_attempt_groups" not in prior,
                legacy_deepswe_scores=(
                    prior is not None and "verifier_apply_failed_attempts" not in prior
                ),
                allow_failed_as_zero=not replay_prior
                or (
                    prior is not None
                    and prior.get("metric_conversion") == "failed_as_zero_case_accuracy"
                ),
            )
            ref = {
                "id": str(row.id),
                "object_key": row.object_key,
                "sha256": row.sha256,
                "kind": "recovery" if recovered else "original",
            }
        projection = {}
        if ref and (not old or recovered):
            projection = await project_for_report(
                session, settings, run_id, task, summary, body, frozen=frozen
            )
        elif ref and old:
            # Idempotent publication must not re-read late events or changed tokenizer assets.
            prior_section = prior_sections[section_key(task)]
            projection = {
                k: prior_section[k] for k in ("process_metrics", "process_archives", "process_lookup") if k in prior_section
            }
        datasets.append(
            {
                "dataset_key": task["dataset"],
                **repetition_fields(task),
                "summary": summary,
                "validity": summary["validity"],
                "context": dataset_context(frozen, task),
                "archive": ref,
                **projection,
                "provenance": row.provenance if recovered else None,
            }
        )
    await attach_measurement_times(session, run_id, datasets)
    complete = all(d["validity"] == "complete" for d in datasets)
    legacy_top = replay_prior and prior_summary.get("accuracy") is None
    accuracy = None if legacy_top else aggregate_accuracy(datasets)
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
        **{
            k: sum(d["summary"].get(k, 0) or 0 for d in datasets)
            for k in (
                "expected_samples",
                "executed_attempts",
                "successful_samples",
                "failed_samples",
                "missing_samples",
            )
        },
    }
    body = {
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": frozen["execution_origin"],
        "validity": "complete" if complete else "partial",
        "summary": summary,
        "datasets": datasets,
        "historical_task_state": previous.get("historical_task_state", run.state)
        if previous
        else run.state,
    }
    summary["dataset_results"] = [
        {"dataset_key": d["dataset_key"], **repetition_fields(d), "summary": d["summary"]} for d in datasets
    ]
    if old and revisions:
        body["report_revision"] = {
            "method": "native-score-recovery.v1",
            "previous_report_id": str(old.id),
            "previous_report_sha256": old.sha256,
        }
        return await publish_follow_up_report(
            session, settings, run_id, 1, snapshot, body, allow_same_round=True
        )
    await archive_process_cases(settings,run_id,datasets)
    digest = checksum(body)
    if old:
        if old.sha256 != digest:
            raise ValueError(
                "Task already has an immutable report; publication would overwrite history"
            )
        await asyncio.to_thread(read_manifest, settings, old)
        return old
    key = f"reports/{run_id}/{digest}.json"
    await asyncio.to_thread(write_manifest, settings, key, canonical_manifest(body))
    row = EvaluationReport(
        run_id=run_id,
        validity=body["validity"],
        execution_round=1,
        snapshot_sha256=snapshot.sha256,
        summary=summary,
        object_key=key,
        sha256=digest,
        execution_origin=frozen["execution_origin"],
    )
    session.add(row)
    await session.flush()
    return row


async def publish_follow_up_report(
    session, settings, run_id, round_number, snapshot, body, *, allow_same_round=False
):
    """Append a report version while retaining its actual execution round."""
    await session.get_one(EvaluationRun, run_id, with_for_update=True)
    body = {
        **body,
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": snapshot.canonical_body["execution_origin"],
        "round": round_number,
    }
    await attach_measurement_times(session, run_id, body["datasets"], round_number)
    await archive_process_cases(settings,run_id,body["datasets"])
    report_digest = checksum(body)
    reports = list(
        await session.scalars(select(EvaluationReport).where(EvaluationReport.run_id == run_id))
    )
    current = next((row for row in reports if row.is_current), None)
    existing = None
    if not allow_same_round:
        existing = next((row for row in reports if row.execution_round == round_number), None)
    if existing is not None:
        if existing.sha256 != report_digest:
            raise ValueError("Follow-up report conflicts with the existing round version")
        await asyncio.to_thread(read_manifest, settings, existing)
        return existing
    if current is not None and (
        current.execution_round > round_number
        or (current.execution_round == round_number and not allow_same_round)
    ):
        raise ValueError("A later report version is already current")
    report = EvaluationReport(
        run_id=run_id,
        version=max(round_number, max((row.version for row in reports), default=0) + 1),
        execution_outcome=current.execution_outcome if allow_same_round and current else None,
        execution_round=round_number,
        is_current=True,
        validity=body["validity"],
        snapshot_sha256=snapshot.sha256,
        summary=body["summary"],
        object_key=f"reports/{run_id}/{report_digest}.json",
        sha256=report_digest,
        execution_origin=body["execution_origin"],
    )
    await asyncio.to_thread(write_manifest, settings, report.object_key, canonical_manifest(body))
    await asyncio.to_thread(read_manifest, settings, report)
    if current is not None:
        current.is_current = False
        await session.flush()
    session.add(report)
    await session.flush()
    return report


async def republish_native_summary(
    session, settings, run_id, *, expected_report_sha256, reason, recover_mounted=False
):
    """Append a native-score interpretation without changing execution evidence."""
    if not reason.strip() or not expected_report_sha256:
        raise ValueError("Recovery reason and expected report SHA-256 required")
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    expected_state = "cancelled" if recover_mounted else "failed"
    if run is None or run.state != expected_state:
        raise ValueError(f"Expected a {expected_state} terminal task")
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if snapshot is None or checksum(snapshot.canonical_body) != snapshot.sha256:
        raise ValueError("Run snapshot hash mismatch")
    later_round = await session.scalar(
        select(ExecutionRound.id)
        .where(ExecutionRound.run_id == run_id, ExecutionRound.number > 1)
        .limit(1)
    )
    if later_round is not None:
        raise ValueError("Cannot republish an original score after later execution rounds")
    reports = list(
        await session.scalars(
            select(EvaluationReport)
            .where(EvaluationReport.run_id == run_id)
            .order_by(EvaluationReport.version)
        )
    )
    source = next((row for row in reports if row.sha256 == expected_report_sha256), None)
    current = next((row for row in reports if row.is_current), None)
    if source is None or current is None or source.version != 1 or source.execution_round != 1:
        raise ValueError("Expected original report is not available")
    original = await asyncio.to_thread(read_manifest, settings, source)
    tasks = snapshot.canonical_body["inputs"]["tasks"]
    datasets = original.get("datasets", [])
    if (
        original.get("schema_version") != "task-report.v2"
        or original.get("run_id") != str(run_id)
        or original.get("snapshot_sha256") != snapshot.sha256
        or source.summary != original.get("summary")
        or len(tasks) != 1
        or len(datasets) != 1
        or datasets[0]["dataset_key"] != tasks[0]["dataset"]
        or datasets[0]["summary"].get("accuracy") is not None
        or datasets[0]["context"] != dataset_context(snapshot.canonical_body, tasks[0])
    ):
        raise ValueError("Original report does not match the frozen task")
    archive = datasets[0].get("archive") or {}
    child = None
    if recover_mounted:
        if archive:
            raise ValueError("Expected original report without a result collection")
        if current.id != source.id:
            from autoeval.reporting.report_integrity import verified_report_body

            status, body = await verified_report_body(
                settings, current, run, snapshot, use_cache=False
            )
            revision = (body or {}).get("report_revision", {})
            if (
                status == "verified"
                and current.execution_round == 1
                and revision.get("method") == "mounted-output-recovery.v1"
                and revision.get("previous_report_sha256") == source.sha256
                and revision.get("previous_report_id") == str(source.id)
                and revision.get("reason") == reason
            ):
                return source, current
            raise ValueError("A different or unverifiable report is already current")
        from autoeval.reporting.mounted_results import collect_mounted_result

        child, archive = await collect_mounted_result(
            session, settings, run_id, snapshot.canonical_body, tasks[0]
        )
    if archive.get("kind") != "original":
        raise ValueError("Native-summary republish requires the original result archive")
    raw = await asyncio.to_thread(read_manifest, settings, SimpleNamespace(**archive))
    summary = scored_summary(
        canonical_manifest(raw),
        tasks[0],
        legacy_deepswe_scores=not recover_mounted
        and "verifier_apply_failed_attempts" not in datasets[0]["summary"],
    )
    if summary["accuracy"] is None or (
        not recover_mounted and summary["metric_conversion"] != "verified_native_summary"
    ):
        raise ValueError("No verified AISBench native summary is available")
    section = {
        **datasets[0],
        **project(tasks[0], summary, raw),
        "summary": summary,
        "validity": summary["validity"],
        "archive": archive,
    }
    accuracy = aggregate_accuracy([section])
    aggregate = {
        "accuracy": accuracy,
        "dataset_count": 1,
        "scoring_status": "succeeded" if summary["validity"] == "complete" else "partial",
        **({"metric_scope": "selected_manifest"} if accuracy is not None else {}),
        **(
            {"failed_samples_scored_zero": True}
            if any_failed_samples_scored_zero([section])
            else {}
        ),
        "dataset_results": [{"dataset_key": section["dataset_key"], "summary": summary}],
    }
    for key in (
        "expected_samples",
        "executed_attempts",
        "successful_samples",
        "failed_samples",
        "missing_samples",
    ):
        aggregate[key] = summary[key]
    body = {
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": snapshot.canonical_body["execution_origin"],
        "validity": "complete"
        if not recover_mounted and summary["validity"] == "complete"
        else "partial",
        "summary": aggregate,
        "datasets": [section],
        "historical_task_state": original.get("historical_task_state", run.state),
        "round": 1,
        "report_revision": {
            "method": "mounted-output-recovery.v1"
            if recover_mounted
            else "native-summary-republish.v1",
            "reason": reason,
            "previous_report_id": str(source.id),
            "previous_report_sha256": source.sha256,
            "source_result_sha256": archive["sha256"],
        },
    }
    await archive_process_cases(settings,run_id,[section])
    if current.id != source.id:
        existing = await asyncio.to_thread(read_manifest, settings, current)
        if current.execution_round != 1 or existing != body:
            raise ValueError("A different current report is already published")
        return source, current
    report = await publish_follow_up_report(
        session,
        settings,
        run_id,
        1,
        snapshot,
        body,
        allow_same_round=True,
    )
    if child is not None:
        child.summary = {**child.summary, **summary, "recovery_report_id": str(report.id)}
    return source, report


async def apply_recovered_state(session, settings, report):
    """Append recovery event, then update current projections; never erase failure history."""
    from datetime import UTC, datetime

    from autoeval.evaluation.task_monitor import MonitorBinding, MonitorSnapshot
    from autoeval.infrastructure.models import RunEvent
    from autoeval.reporting.report_integrity import report_evidence_status

    run = await session.get(EvaluationRun, report.run_id, with_for_update=True)
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run.id))
    if (
        report.validity != "complete"
        or await report_evidence_status(
            settings, report, run, snapshot, use_cache=False
        ) != "verified"
    ):
        raise ValueError("Verified complete report required for recovery completion")
    events = list(
        await session.scalars(
            select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
        )
    )
    if any(
        e.type == "results_recovered" and e.body.get("report_sha256") == report.sha256
        for e in events
    ):
        return
    if run.state not in {"failed", "completed"}:
        raise ValueError("Only terminal failed/completed tasks can be repaired")
    body = await asyncio.to_thread(read_manifest, settings, report)
    if body.get("schema_version") != "task-report.v2":
        raise ValueError("Dataset report required")
    prior = []
    for section in body["datasets"]:
        child = await session.scalar(
            select(DatasetExecution).where(
                DatasetExecution.run_id == run.id,
                DatasetExecution.task_id == section["context"]["inputs"]["tasks"][0]["task_id"],
            )
        )
        if child is None:
            raise ValueError("Dataset child missing")
        prior.append(
            {
                "child_id": str(child.id),
                "dataset": section["dataset_key"],
                "state": child.state,
                "summary": child.summary,
            }
        )
        child.state = "succeeded"
        child.summary = {
            **with_terminal_progress(section["summary"], section["summary"]["expected_cases"]),
            "recovery_report_id": str(report.id),
            "recovery_report_sha256": report.sha256,
        }
        bindings = list(
            await session.scalars(select(MonitorBinding).where(MonitorBinding.run_id == run.id))
        )
        for binding in bindings:
            if binding.identity.get("child_id") != str(child.id):
                continue
            projection = {
                **(binding.latest or {}),
                "collection_status": "archived_cases",
                "source": "archived_case_executions",
                "snapshot_kind": "final",
                "stale": False,
                "tool_status": "succeeded",
                "finish_count": section["summary"]["observed_cases"],
                "total_count": section["summary"]["expected_cases"],
                "observed_at": datetime.now(UTC).isoformat(),
                "diagnostics": ["恢复归档核验完成；此为同次执行的归档结果，不是新增实时采集。"],
                "recovery_report_id": str(report.id),
                "recovery_report_sha256": report.sha256,
            }
            raw = canonical_manifest(
                {
                    "projection": projection,
                    "recovery_report_id": str(report.id),
                    "report_sha256": report.sha256,
                }
            )
            digest = hashlib.sha256(raw).hexdigest()
            key = f"monitor/{run.id}/{binding.id}/{digest}.json"
            await asyncio.to_thread(write_manifest, settings, key, raw)
            binding.latest = projection
            session.add(
                MonitorSnapshot(binding_id=binding.id, object_key=key, sha256=digest, kind="final")
            )
    old_state = run.state
    run.state = "completed"
    if getattr(report, "execution_outcome", None):
        from autoeval.evaluation.execution_outcomes import conclusion

        datasets = {
            section_key(section): {
                **conclusion("succeeded", section["summary"]["expected_cases"], 0),
                "errors": {}, "blocked": [], "diagnostic": None,
            }
            for section in body["datasets"]
        }
        report.execution_outcome = {
            **report.execution_outcome,
            "task": conclusion("completed", sum(d["expected_cases"] for d in datasets.values()), 0),
            "datasets": datasets,
        }
    run.projection_version = (
        max(run.projection_version or 0, max((e.seq for e in events), default=0)) + 1
    )
    session.add(
        RunEvent(
            run_id=run.id,
            seq=run.projection_version,
            type="results_recovered",
            body={
                "previous_state": old_state,
                "previous_datasets": prior,
                "report_id": str(report.id),
                "report_sha256": report.sha256,
                "reason": "Recovered original native scoring evidence; no new execution or model calls",
            },
        )
    )
