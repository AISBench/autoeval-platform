from __future__ import annotations

import uuid

import pytest

from autoeval.planning.schemas import ProbeInput
from autoeval_planner import probe
from autoeval_runtime import planning_runtime


def test_probe_protocol_concurrency_limit_is_1024():
    assert probe.MAX_CONCURRENCY == 1024
    assert planning_runtime.MAX_PROBE_CONCURRENCY == 1024


def test_probe_concurrency_limit_derives_from_capacity(monkeypatch):
    monkeypatch.delenv("AE_MAX_PROBE_CONCURRENCY", raising=False)
    assert planning_runtime.probe_concurrency_limit(512, 1524000, -1) == 1024
    assert planning_runtime.probe_concurrency_limit(2, 16 * 1024, -1) == 16
    assert planning_runtime.probe_concurrency_limit(1, 512, -1) == 4
    assert planning_runtime.probe_concurrency_limit(64, 1024 * 1024, 64) == 16
    assert planning_runtime.probe_concurrency_limit(None, None, None) == 1
    assert planning_runtime.probe_concurrency_limit("bad", "bad", "bad") == 1


def test_probe_concurrency_limit_honours_environment_upper_bound(monkeypatch):
    monkeypatch.setenv("AE_MAX_PROBE_CONCURRENCY", "32")
    assert planning_runtime.probe_concurrency_limit(512, 1524000, -1) == 32
    monkeypatch.setenv("AE_MAX_PROBE_CONCURRENCY", "invalid")
    assert planning_runtime.probe_concurrency_limit(512, 1524000, -1) == 1024


def _probe(**overrides):
    values = {
        "target_id": uuid.uuid4(),
        "resource_id": uuid.uuid4(),
        "resource_kind": "customer_ssh",
        "concurrency": [1, 2, 4, 8],
    }
    values.update(overrides)
    return ProbeInput(**values)


def test_probe_input_accepts_levels_above_64_up_to_1024():
    assert _probe(concurrency=[8, 16, 32, 64, 128, 512, 1024]).concurrency[-1] == 1024
    with pytest.raises(ValueError):
        _probe(concurrency=[8, 16, 1025])
    with pytest.raises(ValueError):
        _probe(concurrency=[8, 128, 64])


def test_validate_spec_allows_probe_concurrency_1024_and_rejects_above(monkeypatch):
    base = {
        "kind": "planner_probe",
        "credential": "secret",
        "options": {
            "base_url": "http://127.0.0.1:8000/v1",
            "model": "mock",
            "concurrency_levels": [8, 16, 32, 64, 128, 512, 1024],
            "requests_per_level": 2,
            "prompt_tokens": 8,
            "max_tokens": 8,
        },
    }
    planning_runtime.validate_spec(base)
    invalid = {
        **base,
        "options": {**base["options"], "concurrency_levels": [8, 16, 1025]},
    }
    with pytest.raises(ValueError, match="Invalid concurrency"):
        planning_runtime.validate_spec(invalid)
