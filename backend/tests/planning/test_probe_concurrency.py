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
    assert _probe(concurrency=list(range(1, 9))).adaptive is False
    assert _probe(concurrency=[8], adaptive=True).adaptive is True
    with pytest.raises(ValueError):
        _probe(concurrency=list(range(1, 66)))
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

    adaptive = {
        **base,
        "options": {
            **base["options"],
            "concurrency_levels": [8],
            "adaptive": True,
            "max_concurrency": 32,
        },
    }
    planning_runtime.validate_spec(adaptive)
    for bad_options, message in (
        ({"adaptive": "yes"}, "Invalid adaptive flag"),
        ({"max_concurrency": 0}, "Invalid max concurrency"),
        ({"max_concurrency": 1025}, "Invalid max concurrency"),
        ({"max_concurrency": True}, "Invalid max concurrency"),
        ({"max_concurrency": 4}, "Invalid concurrency"),
    ):
        with pytest.raises(ValueError, match=message):
            planning_runtime.validate_spec(
                {**adaptive, "options": {**adaptive["options"], **bad_options}}
            )


def test_runtime_probe_bypasses_proxy_and_publishes_progress(monkeypatch, tmp_path):
    import json
    import urllib.request

    folder = tmp_path / "probe-job"
    folder.mkdir()
    (folder / "credential.json").write_text(json.dumps({"value": "secret"}))
    captured = {}

    class FakeProfile:
        def __init__(self):
            self.levels = [type("Level", (), {"concurrency": 8})()]

        def to_dict(self):
            return {"levels": [{"concurrency": 8, "decode_tps": 100.0}]}

    def fake_run_probe(**kwargs):
        captured.update(kwargs)
        kwargs["progress"]("probing", 8, 0, 1)
        captured["progress_file"] = json.loads((folder / "progress.json").read_text())
        return FakeProfile()

    monkeypatch.setattr("autoeval_planner.probe.run_probe", fake_run_probe)
    openers = []
    monkeypatch.setattr("urllib.request.install_opener", lambda opener: openers.append(opener))
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    spec = {
        "kind": "planner_probe",
        "credential": "",
        "options": {
            "base_url": "http://model.internal/v1",
            "model": "mock",
            "concurrency_levels": [8],
            "adaptive": False,
            "max_concurrency": 32,
            "requests_per_level": 2,
            "prompt_tokens": 16,
            "max_tokens": 8,
        },
    }
    result = planning_runtime.execute(folder, spec)

    assert captured["adaptive"] is False
    assert captured["max_concurrency"] == 32
    assert captured["progress_file"]["stage"] == "probing"
    assert captured["progress_file"]["current_concurrency"] == 8
    assert captured["progress_file"]["completed_levels"] == 0
    assert captured["progress_file"]["total_levels"] == 1
    assert result["curve"] == {"levels": [{"concurrency": 8, "decode_tps": 100.0}]}
    assert result["progress"]["stage"] == "archiving"
    assert result["progress"]["completed_levels"] == 1
    assert result["progress"]["total_levels"] == 1
    assert len(openers) == 1
    assert not any(
        isinstance(handler, urllib.request.ProxyHandler) for handler in openers[0].handlers
    )
