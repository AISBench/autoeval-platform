from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from autoeval.reporting.reports import report_data


def snapshot():
    return SimpleNamespace(
        canonical_body={
            "remote_model": "model-a",
            "config_version_id": str(uuid4()),
            "manifest_id": str(uuid4()),
            "manifest_sha256": "a" * 64,
            "tool": {"revision": "tool-a"},
            "parameters": {
                "output": 32,
                "concurrency": 1,
                "temperature": 0,
                "top_p": 1,
                "scope": "Lite",
            },
        }
    )


def report():
    return SimpleNamespace(
        id=uuid4(),
        run_id=uuid4(),
        created_at=datetime.now(UTC),
        validity="complete",
        summary={"accuracy": 60, "subset_scope": "lite"},
        sha256="b" * 64,
        snapshot_sha256="c" * 64,
        execution_origin="real",
    )


def baseline(snapshot_body):
    return SimpleNamespace(
        baseline_key="approved-fixture",
        version="v1",
        dataset_key="GPQA",
        subset_scope="lite",
        metric_name="accuracy",
        unit="percent",
        value=50,
        direction="higher_is_better",
        conditions={
            "dataset_key": "GPQA",
            "manifest_sha256": snapshot_body["manifest_sha256"],
            "tool_revision": "tool-a",
            **snapshot_body["parameters"],
            "scope": "lite",
        },
    )


def test_report_conditions_record_expected_and_executed_tool_revisions():
    frozen = snapshot()
    frozen.canonical_body["resource"] = {
        "dataset_checks": [
            {
                "dataset": "GPQA",
                "tool_revision": "tool-b",
                "expected_tool_revision": "tool-a",
                "warnings": ["dataset_not_validated"],
            }
        ]
    }
    row = report()
    row.summary = {
        "accuracy": 100,
        "tool_identity": {
            "expected": "tool-a",
            "actual": "tool-b",
            "warnings": ["tool_version_differs"],
        },
    }
    run = SimpleNamespace(run_mode="exploration")
    conditions = report_data(row, run, frozen, [], evidence_status="verified")[
        "nomination_conditions"
    ]
    assert conditions["tool_revision"] == "tool-a"
    assert conditions["executed_tool_revision"] == "tool-b"
    assert conditions["tool_version_warnings"] == "dataset_not_validated, tool_version_differs"

    performance = report()
    performance.summary = {"performance": {"tool_identity": {"actual": "tool-c"}}}
    conditions = report_data(performance, run, snapshot(), [], evidence_status="verified")[
        "nomination_conditions"
    ]
    assert conditions["executed_tool_revision"] == "tool-c"
    assert conditions["tool_version_warnings"] is None


def test_report_data_includes_only_condition_exact_baseline_difference():
    frozen = snapshot()
    run = SimpleNamespace(run_mode="exploration")
    matched = report_data(
        report(), run, frozen, [baseline(frozen.canonical_body)], evidence_status="verified"
    )
    assert matched["baseline_comparison"]["status"] == "matched"
    assert matched["baseline_comparison"]["difference"] == 10

    missing = report_data(report(), run, frozen, [], evidence_status="verified")
    assert missing["baseline_comparison"]["status"] == "missing"
    assert missing["baseline_comparison"]["difference"] is None

    unverified = report_data(report(), run, frozen, [baseline(frozen.canonical_body)])
    assert unverified["baseline_comparison"]["status"] == "incomparable"
    assert unverified["baseline_comparison"]["difference"] is None
    assert unverified["baseline_comparison"]["measured_value"] is None
