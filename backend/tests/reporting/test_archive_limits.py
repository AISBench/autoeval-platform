import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.catalog import datasets
from autoeval.reporting import task_reports, unified_outputs
from autoeval.reporting.process_backfill import Supplements

FIXTURES = Path(__file__).parents[1] / "fixtures"
ABOVE_PREVIOUS_LIMIT = 17 * 1024 * 1024


class _Body:
    def __init__(self, raw):
        self._raw = raw
        self.closed = False

    def read(self, size=-1):
        return self._raw if size < 0 else self._raw[:size]

    def close(self):
        self.closed = True


class _Storage:
    def __init__(self, raw):
        self.raw = raw
        self.closed = False

    def get_object(self, **kwargs):
        return {"Body": _Body(self.raw)}

    def close(self):
        self.closed = True


def _small_unified():
    body = json.loads((FIXTURES / "unified_outputs/gpqa.json").read_bytes())
    body["cases"] = body["cases"][:2]
    body["case_count"] = 2
    return body


def test_parse_output_accepts_follow_up_result_above_previous_limit():
    assert unified_outputs.MAX_UNIFIED_OUTPUT_BYTES == 64 * 1024 * 1024
    body = _small_unified()
    body["cases"][0]["follow_up_evidence"] = "x" * ABOVE_PREVIOUS_LIMIT
    raw = json.dumps(body).encode()
    assert len(raw) > 16 * 1024 * 1024
    cases, summary = unified_outputs.parse_output(raw, {"GPQA_diamond": ["0", "1"]})
    assert len(cases) == 2
    assert summary["validity"] == "complete"


def test_parse_output_rejects_result_above_limit(monkeypatch):
    monkeypatch.setattr(unified_outputs, "MAX_UNIFIED_OUTPUT_BYTES", 1024 * 1024)
    with pytest.raises(ValueError, match="Unified result exceeds 1 MB"):
        unified_outputs.parse_output(b"x" * (1024 * 1024 + 1), {"GPQA_diamond": ["0"]})


def test_read_raw_output_accepts_result_above_previous_limit(monkeypatch):
    raw = b"x" * ABOVE_PREVIOUS_LIMIT
    client = _Storage(raw)
    monkeypatch.setattr(unified_outputs, "storage", lambda settings: client)
    artifact = {
        "object_key": "unified-results/run/result.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert unified_outputs.read_raw_output(SimpleNamespace(s3_bucket="bucket"), artifact) == raw
    assert client.closed


def test_read_raw_output_rejects_result_above_limit(monkeypatch):
    monkeypatch.setattr(unified_outputs, "MAX_UNIFIED_OUTPUT_BYTES", 8)
    raw = b"x" * 9
    client = _Storage(raw)
    monkeypatch.setattr(unified_outputs, "storage", lambda settings: client)
    artifact = {
        "object_key": "unified-results/run/result.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    with pytest.raises(ValueError, match="Unified output checksum mismatch"):
        unified_outputs.read_raw_output(SimpleNamespace(s3_bucket="bucket"), artifact)


def test_read_manifest_accepts_follow_up_archive_above_previous_limit():
    assert datasets.MAX_MANIFEST_BYTES == 64 * 1024 * 1024
    raw = json.dumps(
        {"dataset_key": "DeepSWE", "samples": [], "padding": "x" * ABOVE_PREVIOUS_LIMIT}
    ).encode()
    assert len(raw) > 16 * 1024 * 1024
    row = SimpleNamespace(
        object_key="reports/run/datasets/report.json",
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    loaded = datasets.read_manifest(SimpleNamespace(s3_bucket="bucket"), row, client=_Storage(raw))
    assert loaded["dataset_key"] == "DeepSWE"
    assert len(loaded["padding"]) == ABOVE_PREVIOUS_LIMIT


def test_read_manifest_rejects_archive_above_limit(monkeypatch):
    monkeypatch.setattr(datasets, "MAX_MANIFEST_BYTES", 32)
    raw = b"x" * 33
    row = SimpleNamespace(
        object_key="reports/run/datasets/report.json",
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    with pytest.raises(ValueError, match="Manifest integrity mismatch"):
        datasets.read_manifest(SimpleNamespace(s3_bucket="bucket"), row, client=_Storage(raw))


def test_read_manifest_still_checks_integrity():
    raw = b'{"dataset_key":"DeepSWE"}'
    row = SimpleNamespace(
        object_key="reports/run/datasets/report.json",
        sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="Manifest integrity mismatch"):
        datasets.read_manifest(SimpleNamespace(s3_bucket="bucket"), row, client=_Storage(raw))


def test_large_process_case_keeps_attempts_through_supplement_readback():
    case = {
        "sample_id": "single",
        "selected": {"attempts": [{"evidence": "x" * ABOVE_PREVIOUS_LIMIT}]},
        "cumulative": {"attempts": []},
    }
    (raw,) = task_reports.process_chunks([case])
    settings = SimpleNamespace(s3_bucket="bucket")
    client = _Storage(raw)
    ref = Supplements(settings, client, False).save(raw)
    assert datasets.read_manifest(settings, SimpleNamespace(**ref), client=client) == {
        "cases": [case]
    }


def test_process_supplement_enforces_manifest_limit_before_upload(monkeypatch):
    store = Supplements(SimpleNamespace(s3_bucket="bucket"), None, True)
    monkeypatch.setattr(datasets, "MAX_MANIFEST_BYTES", 512)
    with pytest.raises(ValueError, match="Supplement too large"):
        store.save(b"x" * 513)
    case = {"selected": {"attempts": ["x" * 512]}, "cumulative": {"attempts": []}}
    (raw,) = task_reports.process_chunks([case])
    assert len(raw) <= 512
    assert json.loads(raw)["cases"][0]["selected"]["detail_unavailable"]
