"""Read count-only, content-addressed supplements after verification of the original report."""

from types import SimpleNamespace
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field

from autoeval.catalog.datasets import read_manifest

PREFIX = "process-backfill/v2"
LEGACY = ("gpqa-report.v1", "planned-report.v1")


def reference(sha):
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("Invalid supplement digest")
    return {"object_key": f"{PREFIX}/{sha}.json", "sha256": sha}


class ProcessMetric(BaseModel, extra="allow"):
    value: int | float | None
    unit: str
    numerator: int | float | None
    denominator: int
    observed: int
    expected: int
    source: str
    missing_reason: str | None


class TokenScope(BaseModel):
    metrics: dict[str, ProcessMetric]
    case_token_distribution: dict[str, ProcessMetric]


class ProcessMetrics(BaseModel):
    observation_rule: str | None = Field(default=None, exclude_if=lambda v: v is None)
    tokenizer_status: Literal["used", "insufficient_evidence", "unavailable"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    version: int
    agent: bool
    metrics: dict[str, ProcessMetric]
    selected: TokenScope
    cumulative: TokenScope


def _attach(section, entries):
    dataset = section["dataset_key"]
    entry = entries.get(f"{section.get('repeat_index', 1)}:{dataset}")
    if not entry or entry["dataset_key"] != dataset:
        return section
    if section.get("process_metrics") and entry.get("enrich_existing") is not True:
        return section
    refs = entry["process_archives"]
    if not refs or any(ref != reference(ref["sha256"]) for ref in refs):
        raise ValueError("Invalid process reference")
    metrics = ProcessMetrics.model_validate(entry["process_metrics"], strict=True)
    if metrics.version != 2 or metrics.metrics["accuracy"].value != section["summary"].get(
        "accuracy"
    ):
        raise ValueError("Supplement does not match original accuracy")
    for scope in (metrics.selected, metrics.cumulative):
        for key in ("input", "output", "total"):
            dist = scope.case_token_distribution[key]
            if (
                not isinstance(dist.bins, list)
                or dist.expected != section["summary"]["expected_samples"]
            ):
                raise ValueError("Invalid distribution")
    result = dict(section, process_metrics=entry["process_metrics"], process_archives=refs)
    result.pop("process_lookup", None)
    lookup = entry.get("process_lookup")
    if lookup:
        if any(ref != reference(ref["sha256"]) for ref in lookup):
            raise ValueError("Invalid process lookup")
        result["process_lookup"] = lookup
    return result


def embedded_sections(body):
    if body.get("schema_version") == "planned-report.v1" and body.get("process_section"):
        return [
            dict(
                body["process_section"],
                summary=body["summary"],
                validity=body["validity"],
                evidence_status="verified",
            )
        ]
    return body.get("datasets", [])


def with_backfill(settings, report, body):
    if body and body.get("schema_version") == "planned-report.v1" and body.get("process_section"):
        body = dict(body, supplemental=True, datasets=embedded_sections(body))
    digest = getattr(settings, "process_backfill_sha256", None)
    if not digest or settings.environment not in {"development", "test"} or not body:
        return body
    schema = body.get("schema_version")
    if schema not in (*LEGACY, "task-report.v2"):
        return body

    def load(sha):
        return read_manifest(settings, SimpleNamespace(**reference(sha)))

    try:
        ref = load(digest).get(str(report.id))
        if not ref:
            return body
        extra = load(ref)
        if (
            extra["report_sha256"] != report.sha256
            or extra["run_id"] != str(report.run_id)
            or extra.get("report_id", str(report.id)) != str(report.id)
        ):
            return body
        entries = extra["datasets"]
        if schema == "task-report.v2":
            return dict(
                body,
                datasets=[_attach(d, entries) if d.get("archive") else d for d in body["datasets"]],
            )
        if len(entries) == 1 and body.get("process_section"):
            return dict(body, datasets=[_attach(body["datasets"][0], entries)])
        if len(entries) == 1:
            entry = next(iter(entries.values()))
            section = _attach(
                {
                    "dataset_key": entry["dataset_key"],
                    "summary": body["summary"],
                    "validity": body["validity"],
                    "evidence_status": "verified",
                },
                entries,
            )
            if section.get("process_metrics"):
                return dict(body, supplemental=True, datasets=[section])
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError, AttributeError, OSError):
        # A diagnostic overlay is optional. It cannot invalidate the original.
        return body
    return body
