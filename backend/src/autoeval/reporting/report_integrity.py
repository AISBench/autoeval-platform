"""Report-object health is independent of immutable historical execution validity."""

import asyncio
import json
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Lock
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError

from autoeval.catalog import datasets as catalog_datasets
from autoeval.catalog.adaptor_versions import CURRENT_ADAPTOR, PIER_ADAPTOR
from autoeval.catalog.datasets import read_manifest
from autoeval.evaluation.repetitions import repetition_fields, section_key

# Reports and case evidence are immutable. Verification is expensive for large
# follow-up reports, so keep a bounded per-process cache of successful results.
_REPORT_BODY_CACHE: OrderedDict[tuple, tuple[str, dict]] = OrderedDict()
_REPORT_BODY_CACHE_LOCK = Lock()
_REPORT_BODY_CACHE_LIMIT = 8


def _report_body_cache_key(
    settings, report, run, snapshot, *, verify_performance_bytes, verify_case_evidence
):
    report_id = getattr(report, "id", None)
    report_sha256 = getattr(report, "sha256", None)
    s3_endpoint = getattr(settings, "s3_endpoint", None)
    s3_bucket = getattr(settings, "s3_bucket", None)
    if report_id is None or report_sha256 is None or s3_endpoint is None or s3_bucket is None:
        return None
    try:
        summary = json.dumps(
            report.summary, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return None
    return (
        str(report_id),
        report_sha256,
        getattr(report, "object_key", None),
        getattr(report, "snapshot_sha256", None),
        getattr(report, "execution_origin", None),
        getattr(report, "validity", None),
        summary,
        getattr(report, "execution_round", getattr(report, "version", 1)),
        str(getattr(run, "id", None)),
        getattr(snapshot, "sha256", None),
        bool(verify_performance_bytes),
        bool(verify_case_evidence),
        s3_endpoint,
        s3_bucket,
    )


async def report_evidence_status(
    settings, report, run, snapshot, *, verify_case_evidence=True, use_cache=True
):
    status, _ = await verified_report_body(
        settings,
        report,
        run,
        snapshot,
        verify_case_evidence=verify_case_evidence,
        use_cache=use_cache,
    )
    return status


def cached_verified_report_body(
    settings, report, run, snapshot, *, verify_performance_bytes=False, verify_case_evidence=True
):
    cache_key = _report_body_cache_key(
        settings,
        report,
        run,
        snapshot,
        verify_performance_bytes=verify_performance_bytes,
        verify_case_evidence=verify_case_evidence,
    )
    if cache_key is None:
        return None
    with _REPORT_BODY_CACHE_LOCK:
        cached = _REPORT_BODY_CACHE.get(cache_key)
        if cached is None:
            return None
        _REPORT_BODY_CACHE.move_to_end(cache_key)
        return cached[1]


def verify_follow_up_cases(read, dataset, task, combined, *, deep=True):
    index = dataset["case_index"]
    if [entry["sample_id"] for entry in index] != [
        sample["sample_id"] for sample in task["samples"]
    ]:
        return False
    references = []
    seen = set()
    for entry in index:
        for reference in entry["attempts"]:
            if reference["id"] in seen:
                return False
            seen.add(reference["id"])
            references.append((entry["sample_id"], reference))

    def load(item):
        sample_id, reference = item
        record = read(SimpleNamespace(**reference))
        if (
            record.get("schema_version") != "unified-case.v1"
            or record.get("dataset_key") != task["dataset"]
            or record.get("repeat_index", 1) != task.get("repeat_index", 1)
            or record.get("sample_id") != sample_id
        ):
            raise ValueError("Archived follow-up case identity differs")
        return record, {
            **record["raw"],
            "dataset": record["dataset_key"],
            "case_id": record["sample_id"],
            "attempt": record["attempt_no"],
        }

    if not deep and combined.get("best_of_n") in (None, {}):
        # Fast path for read-only dashboards: the immutable dataset archive itself is
        # checksum-verified above. Verify its case index structure and counts without
        # re-downloading every case-evidence object on each page view.
        if any(
            not isinstance(reference.get(field), str) or not reference.get(field)
            for _, reference in references
            for field in ("id", "object_key", "sha256")
        ):
            return False
        expected_counts = {}
        for sample_id, _ in references:
            expected_counts[sample_id] = expected_counts.get(sample_id, 0) + 1
        observed_counts = {}
        for case in combined.get("cases", []):
            if not isinstance(case, dict) or not isinstance(case.get("case_id"), str):
                return False
            sample_id = case["case_id"]
            observed_counts[sample_id] = observed_counts.get(sample_id, 0) + 1
        return observed_counts == expected_counts

    workers = min(32, len(references))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            cases = list(pool.map(load, references))
    else:
        cases = [load(item) for item in references]
    from autoeval.reporting.process_metrics import selected_policy

    return (
        [case for _, case in cases] == combined["cases"]
        and selected_policy([record for record, _ in cases]).get("best_of_n")
        == combined.get("best_of_n")
    )


async def verified_report_body(
    settings,
    report,
    run,
    snapshot,
    *,
    verify_performance_bytes=False,
    verify_case_evidence=True,
    use_cache=True,
    include_scores=False,
):
    return await asyncio.to_thread(
        verify_report_body_sync, settings, report, run, snapshot,
        verify_performance_bytes=verify_performance_bytes,
        verify_case_evidence=verify_case_evidence,
        use_cache=use_cache,
        include_scores=include_scores,
    )


def _summary_matches(task, raw, rebuilt, archived):
    if rebuilt == archived:
        return True
    # Early DeepSWE/Pier reports stored the unified parser's revision even
    # though their task pinned Pier. Replay only that historical metadata
    # difference. Never substitute a score, a tool identity or a new revision.
    compilation = task.get("compilation", {})
    config = compilation.get("config", {})
    if not (
        task.get("dataset") == "DeepSWE"
        and compilation.get("adaptor_revision") == PIER_ADAPTOR
        and rebuilt.get("adaptor_revision") == PIER_ADAPTOR
        and config.get("tool") == raw.get("tool") == "pier"
        and config.get("subcommand") == raw.get("subcommand") == "pier_agent"
        and rebuilt.get("score_source") == raw.get("score_source")
    ):
        return False
    if (
        rebuilt.get("metric_conversion") == "verified_pier_trial_accuracy"
        and "incomplete_attempt_groups" in rebuilt
    ):
        # Follow-ups omitted score_source. Only the two historical labels may differ.
        return archived == {
            **rebuilt,
            "adaptor_revision": CURRENT_ADAPTOR,
            "metric_conversion": "verified_harbor_trial_accuracy",
        }
    return (
        (
            (rebuilt.get("score_source"), rebuilt.get("metric_conversion"))
            == ("pier_job_result", "verified_case_accuracy")
            or (
                rebuilt.get("score_source") == "trials"
                and rebuilt.get("metric_conversion") == "failed_as_zero_case_accuracy"
                and rebuilt.get("validity") == "failed"
                and rebuilt.get("expected_cases") == rebuilt.get("failed_cases") == 1
                and rebuilt.get("accuracy") == 0
            )
        )
        and archived == {**rebuilt, "adaptor_revision": CURRENT_ADAPTOR}
    )


def verify_report_body_sync(
    settings, report, run, snapshot, *, verify_performance_bytes=False, client=None,
    verify_case_evidence=True, use_cache=True, include_scores=False
):
    cache_key = None
    if client is None and use_cache:
        cache_key = _report_body_cache_key(
            settings,
            report,
            run,
            snapshot,
            verify_performance_bytes=verify_performance_bytes,
            verify_case_evidence=verify_case_evidence,
        )
        if cache_key is not None:
            if include_scores:
                cache_key = (*cache_key, "verified-case-scores")
            with _REPORT_BODY_CACHE_LOCK:
                cached = _REPORT_BODY_CACHE.get(cache_key)
                if cached is not None:
                    _REPORT_BODY_CACHE.move_to_end(cache_key)
                    return cached
    s3 = client
    try:
        # One S3 client for all manifest/case-evidence reads in this verification.
        # Creating a client per case made report detail checks take minutes.
        if s3 is None:
            s3 = catalog_datasets.storage(settings, max_pool_connections=32)
        read = partial(read_manifest, settings, client=s3)
        body = read(report)
        if (
            not isinstance(body, dict)
            or body.get("schema_version")
            not in {"gpqa-report.v1", "planned-report.v1", "task-report.v2", "performance-report.v1"}
            or body.get("run_id") != str(run.id)
            or body.get("snapshot_sha256") != snapshot.sha256
            or report.snapshot_sha256 != snapshot.sha256
            or body.get("execution_origin") != report.execution_origin
            or body.get("summary") != report.summary
            or body.get("validity") != report.validity
        ):
            return "invalid", None
        if body.get("schema_version") == "performance-report.v1":
            from autoeval.reporting.performance import check_files
            from autoeval.reporting.task_reports import checksum

            if (
                snapshot.canonical_body.get("task_type") != "performance"
                or checksum(snapshot.canonical_body) != snapshot.sha256
                or body["summary"]["performance"]["config"]
                != snapshot.canonical_body["inputs"]["performance"]
            ):
                return "invalid", None

            files = body["summary"]["performance"]["files"]
            if not files:
                return "missing", body
            if not check_files(settings, files, verify_performance_bytes, client=s3):
                return "invalid", None
        if body.get("schema_version") == "task-report.v2":
            from autoeval.catalog.datasets import canonical_manifest
            from autoeval.reporting.task_reports import (
                aggregate_accuracy,
                aggregate_weighted_accuracy,
                any_failed_samples_scored_zero,
                checksum,
                dataset_context,
                scored_summary,
            )

            execution_round = getattr(report, "execution_round", getattr(report, "version", 1))
            if (
                checksum(snapshot.canonical_body) != snapshot.sha256
                or body.get("round", execution_round) != execution_round
            ):
                return "invalid", None
            tasks = snapshot.canonical_body["inputs"]["tasks"]
            datasets = body.get("datasets", [])
            if include_scores:
                # Keep verified scores isolated from ordinary report views.
                datasets = [dict(section) for section in datasets]
                body = dict(body, datasets=datasets)
            if len(tasks) != len(datasets) or len({section_key(d) for d in datasets}) != len(
                tasks
            ):
                return "invalid", None
            for task in tasks:
                d = next((d for d in datasets if section_key(d) == section_key(task)), None)
                if (
                    d is None
                    or repetition_fields(d) != repetition_fields(task)
                    or d["validity"] != d["summary"]["validity"]
                    or d["context"] != dataset_context(snapshot.canonical_body, task)
                ):
                    return "invalid", None
                archive = d.get("archive")
                if archive:
                    raw = read(SimpleNamespace(**archive))
                    scores = {} if include_scores else None
                    follow_up = archive.get("kind") == "follow_up"
                    rebuilt = scored_summary(
                        canonical_manifest(raw),
                        task,
                        require_attempt_group=follow_up,
                        case_scores=scores,
                        legacy_latest_attempt="incomplete_attempt_groups" not in d["summary"],
                        allow_partial_native=d["summary"].get("metric_conversion")
                        == "verified_native_summary",
                        allow_failed_as_zero=d["summary"].get("metric_conversion")
                        == "failed_as_zero_case_accuracy",
                        # Replay the scoring semantics used when the immutable report was built.
                        legacy_deepswe_scores="verifier_apply_failed_attempts" not in d["summary"],
                    )
                    if not _summary_matches(task, raw, rebuilt, d["summary"]):
                        return "invalid", None
                    if follow_up and not verify_follow_up_cases(
                        read, d, task, raw, deep=verify_case_evidence
                    ):
                        return "invalid", None
                    if include_scores:
                        d["_case_scores"] = scores
                elif d["validity"] == "complete":
                    return "invalid", None
            summary = body["summary"]
            summary_accuracy = summary.get("accuracy")
            is_follow_up = any(
                (d.get("archive") or {}).get("kind") == "follow_up" for d in datasets
            )
            expected_accuracy = (
                aggregate_weighted_accuracy(datasets)
                if is_follow_up and "metric_scope" in summary
                else aggregate_accuracy(datasets)
            )
            new_scoring_format = (
                "metric_scope" in summary
                or "failed_samples_scored_zero" in summary
                or any_failed_samples_scored_zero(datasets)
            )
            if expected_accuracy is None:
                if summary_accuracy is not None:
                    return "invalid", None
            elif summary_accuracy != expected_accuracy and not (
                summary_accuracy is None and not new_scoring_format
            ):
                return "invalid", None
            if bool(summary.get("failed_samples_scored_zero")) != (
                any_failed_samples_scored_zero(datasets)
            ):
                return "invalid", None
        if cache_key is not None:
            with _REPORT_BODY_CACHE_LOCK:
                _REPORT_BODY_CACHE[cache_key] = ("verified", body)
                _REPORT_BODY_CACHE.move_to_end(cache_key)
                while len(_REPORT_BODY_CACHE) > _REPORT_BODY_CACHE_LIMIT:
                    _REPORT_BODY_CACHE.popitem(last=False)
        return "verified", body
    except ClientError as exc:
        return (
            "missing"
            if exc.response["Error"]["Code"] in {"NoSuchKey", "NoSuchBucket", "404"}
            else "unavailable"
        ), None
    except BotoCoreError:
        return "unavailable", None
    except (AttributeError, ValueError, TypeError, OSError, KeyError, StopIteration):
        return "invalid", None
    finally:
        if client is None and s3 is not None:
            s3.close()
