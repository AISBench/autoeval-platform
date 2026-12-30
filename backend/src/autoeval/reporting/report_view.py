"""Present archived report metadata using the existing API fields."""

from autoeval.catalog.benchmarks import compare_baseline
from autoeval.catalog.custom_parameters import custom_conditions, generation_parameters
from autoeval.catalog.dataset_identity import report_dataset
from autoeval.evaluation.repetitions import repetition_fields
from autoeval.identity.guards import owner_login
from autoeval.reporting.gates import report_gate
from autoeval.reporting.subtask_reviews import (
    effective_review_targets,
    subtask_review_entries,
)

ACCURACY_DATASETS = {
    "GPQA",
    "GPQA_Diamond",
    "gpqa-diamond",
    "DeepSWE",
    "AutomationBench",
    "MMMU-Pro",
}


def report_task_type(frozen):
    if "task_type" in frozen:
        kind = frozen["task_type"]
        return kind if kind in ("accuracy", "performance") else "other"
    inputs = frozen.get("inputs")
    tasks = inputs.get("tasks") if isinstance(inputs, dict) else None
    if tasks is not None and not isinstance(tasks, list):
        return "other"
    if tasks:
        if not all(isinstance(task, dict) for task in tasks):
            return "other"
        commands = []
        for task in tasks:
            compilation = task.get("compilation")
            config = compilation.get("config") if isinstance(compilation, dict) else None
            commands.append(config.get("subcommand") if isinstance(config, dict) else None)
        if all(command in ("llm_perf", "agentx") for command in commands):
            return "performance"
        datasets = [task.get("dataset") for task in tasks]
    else:
        datasets = [frozen.get("dataset_key")]
    return (
        "accuracy"
        if all(isinstance(d, str) and d in ACCURACY_DATASETS for d in datasets)
        else "other"
    )


def tool_identity_conditions(frozen, summary):
    """Expected/observed tool revisions archived by preflight and execution."""
    resource = frozen.get("resource")
    checks = resource.get("dataset_checks") if isinstance(resource, dict) else None
    observed = {
        check.get("tool_revision")
        for check in checks or ()
        if isinstance(check, dict) and check.get("tool_revision")
    }
    executed = (summary or {}).get("performance") or {}
    identity = executed.get("tool_identity") or (summary or {}).get("tool_identity") or {}
    actual = identity.get("actual")
    if actual:
        observed.add(actual)
    deviations = {
        warning for warning in identity.get("warnings") or () if isinstance(warning, str)
    }
    warnings = {
        warning
        for check in checks or ()
        if isinstance(check, dict)
        for warning in (check.get("warnings") or ())
    } | deviations
    return {
        "executed_tool_revision": ", ".join(sorted(observed)) or None,
        "tool_version_warnings": ", ".join(sorted(warnings)) or None,
    }


def report_data(
    row,
    run,
    snapshot,
    baselines=(),
    *,
    analysis_status="not_enabled",
    analysis_id=None,
    evidence_status="not_checked",
):

    aggregate = "parameters" not in snapshot.canonical_body

    comparison = (
        {"status": "incomparable", "baseline_value": None, "difference": None}
        if aggregate
        else compare_baseline(row.summary, snapshot.canonical_body, baselines)
    )

    if evidence_status != "verified":
        comparison = {
            **comparison,
            "status": "incomparable",
            "measured_value": None,
            "difference": None,
            "reason": "report_evidence_unverified",
        }

    return {
        "task_type": report_task_type(snapshot.canonical_body),
        "process_tokenizer": snapshot.canonical_body.get("process_tokenizer"),
        "id": str(row.id),
        "run_id": str(row.run_id),
        "dataset_concurrency": (snapshot.canonical_body.get("inputs") or {}).get(
            "dataset_concurrency", 1
        ),
        "execution_kind": "planned"
        if snapshot.canonical_body.get("schema_version") == "planned-run.v1"
        else "evaluation",
        "created_at": row.created_at.isoformat(),
        "updated_at": (getattr(row, "reviewed_at", None) or row.created_at).isoformat(),
        "created_by": getattr(run, "created_by", ""),
        "created_by_name": owner_login(getattr(run, "created_by", "")),
        "validity": row.validity,
        "evidence_status": evidence_status,
        "summary": row.summary,
        "dataset_key": (
            ", ".join(t["dataset"] for t in snapshot.canonical_body["inputs"]["tasks"])
            if snapshot.canonical_body.get("task_type") == "performance"
            else "多个数据集"
            if aggregate
            else report_dataset(snapshot.canonical_body)
        ),
        "sha256": row.sha256,
        "snapshot_sha256": row.snapshot_sha256,
        "run_mode": run.run_mode,
        "remote_model": snapshot.canonical_body["remote_model"],
        "config_version_id": snapshot.canonical_body.get("config_version_id"),
        "manifest_id": snapshot.canonical_body.get("manifest_id"),
        "custom_configurations": [
            {
                **conditions,
                **generation_parameters(task["compilation"].get("config") or {}),
                "sample_count": len(task["samples"]) if isinstance(task.get("samples"), list) else None,
                "scope": task.get("subset_scope"),
                "manifest_name": conditions.get("manifest_name")
                or (snapshot.canonical_body.get("dataset_display_labels") or {})
                .get(task["dataset"], {})
                .get("manifest_name"),
                **repetition_fields(task),
                "dataset": task["dataset"],
                "concurrency": task.get("concurrency"),
                "compilation_id": task.get("compilation_id"),
                "target_id": snapshot.canonical_body.get("target_id"),
                "target_version_id": snapshot.canonical_body.get("target_version_id")
                or snapshot.canonical_body.get("target_id"),
                "tool_revision": (task.get("tool") or {}).get("revision"),
            }
            for task in (snapshot.canonical_body.get("inputs") or {}).get("tasks", [])
            if (conditions := custom_conditions(task))
        ],
        "nomination_conditions": {
            **snapshot.canonical_body.get("parameters", {}),
            "manifest_sha256": snapshot.canonical_body.get("manifest_sha256"),
            "tool_revision": snapshot.canonical_body.get("tool", {}).get("revision"),
            **tool_identity_conditions(snapshot.canonical_body, row.summary),
        },
        "execution_origin": row.execution_origin,
        "gate_status": report_gate(row.summary, snapshot.canonical_body),
        "analysis_status": analysis_status,
        "analysis_id": str(analysis_id) if analysis_id else None,
        "baseline_comparison": comparison,
        "review_status": getattr(row, "review_status", "pending"),
        "reviewed_by": getattr(row, "reviewed_by", None),
        "reviewed_at": (row.reviewed_at.isoformat() if getattr(row, "reviewed_at", None) else None),
        "review_note": getattr(row, "review_note", None),
        "subtask_reviews": subtask_review_entries(row),
        "subtask_review_targets": effective_review_targets(row, snapshot),
    }
