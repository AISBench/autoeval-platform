"""冻结身份与派发前复核的纯逻辑测试。"""

from __future__ import annotations

import copy

import pytest

from autoeval.evaluation.freeze import (
    SNAPSHOT_VERSION,
    build_frozen_identity,
    compare_identity,
    identity_digest,
    standard_warnings,
)

TASK = {
    "execution_mode": "llm_accuracy",
    "tool": {"family": "ais_bench", "revision": "rev-1"},
    "runtime_selection": {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "runtime": {
            "runtime_version": "v3.1-20261207-master",
            "arch": "x86_64",
            "manifest_sha256": "a" * 64,
            "image_id": "autoeval/ais_bench-llm_accuracy@sha256:" + "b" * 64,
            "resolved_from": "default",
        },
        "datasets": [
            {
                "dataset_key": "gpqa",
                "dataset_version": "smoke-v1",
                "manifest_sha256": "c" * 64,
                "node_path": "/opt/autoeval/assets/gpqa",
                "bindings": {"root": "/opt/autoeval/assets/gpqa"},
            }
        ],
    },
    "standard_baseline_source": {
        "revision": "std-1",
        "repository": "aisbench",
        "benchmark": "gpqa",
        "file": {"sha256": "d" * 64},
    },
    "manifest_sha256": "e" * 64,
    "profile_sha256": "f" * 64,
    "samples": [{"sample_id": "s1", "sha256": "g" * 64}],
    "compilation_sha256": "h" * 64,
}


def test_build_frozen_identity_records_runtime_assets_and_standard():
    identity = build_frozen_identity(copy.deepcopy(TASK))
    assert identity["snapshot_version"] == SNAPSHOT_VERSION
    assert identity["scenario"] == "llm_accuracy"
    assert identity["runtime"]["runtime_version"] == "v3.1-20261207-master"
    assert identity["runtime"]["resolved_from"] == "default"
    assert identity["assets"][0]["dataset_key"] == "gpqa"
    assert identity["assets"][0]["bindings"] == {"root": "/opt/autoeval/assets/gpqa"}
    assert identity["standard"]["revision"] == "std-1"
    assert identity["standard"]["samples_sha256"]
    assert len(identity["digest"]) == 64
    assert identity["digest"] == identity_digest(identity)


def test_build_returns_none_without_inventory_selection():
    task = copy.deepcopy(TASK)
    task.pop("runtime_selection")
    assert build_frozen_identity(task) is None
    empty = copy.deepcopy(TASK)
    empty["runtime_selection"] = {"runtime": None, "datasets": []}
    assert build_frozen_identity(empty) is None


def test_compare_identity_accepts_unchanged_selection():
    identity = build_frozen_identity(copy.deepcopy(TASK))
    assert compare_identity(identity, copy.deepcopy(TASK["runtime_selection"])) == []


def test_compare_identity_reports_runtime_and_asset_drift():
    identity = build_frozen_identity(copy.deepcopy(TASK))
    moved = copy.deepcopy(TASK["runtime_selection"])
    moved["runtime"]["image_id"] = "autoeval/ais_bench-llm_accuracy@sha256:" + "9" * 64
    moved["datasets"][0]["manifest_sha256"] = "8" * 64
    moved["datasets"][0]["node_path"] = "/srv/other/gpqa"
    moved["datasets"][0]["bindings"] = {"root": "/srv/other/gpqa"}
    drift = compare_identity(identity, moved)
    fields = {item["field"] for item in drift}
    assert "runtime.image_id" in fields
    assert "asset.gpqa.manifest_sha256" in fields
    assert "asset.gpqa.node_path" in fields
    assert "asset.gpqa.bindings" in fields


def test_compare_identity_reports_missing_runtime_and_asset():
    identity = build_frozen_identity(copy.deepcopy(TASK))
    drift = compare_identity(identity, {"runtime": None, "datasets": []})
    fields = {item["field"] for item in drift}
    assert "runtime" in fields
    assert "asset.gpqa" in fields


def test_standard_warnings_only_warn_on_deviation():
    identity = build_frozen_identity(copy.deepcopy(TASK))
    same = {"standard": copy.deepcopy(identity["standard"])}
    assert standard_warnings(identity, same) == []
    changed = {
        "standard": {
            **identity["standard"],
            "revision": "std-2",
            "baseline_sha256": "7" * 64,
        }
    }
    warnings = standard_warnings(identity, changed)
    assert any("标准输入 revision" in item for item in warnings)
    assert any("评分基线文件" in item for item in warnings)


def _frozen_rows(identity):
    from types import SimpleNamespace

    runtime = identity["runtime"]
    asset = identity["assets"][0]
    runtime_rows = [
        SimpleNamespace(
            runtime_version=runtime["runtime_version"],
            arch=runtime["arch"],
            manifest_sha256=runtime["manifest_sha256"],
            image_id=runtime["image_id"],
            is_default=False,
            state="installed",
        ),
        SimpleNamespace(
            runtime_version="v4.0-new",
            arch="x86_64",
            manifest_sha256="9" * 64,
            image_id="autoeval/ais_bench-llm_accuracy@sha256:" + "9" * 64,
            is_default=True,
            state="installed",
        ),
    ]
    asset_rows = [
        SimpleNamespace(
            dataset_key=asset["dataset_key"],
            dataset_version=asset["dataset_version"],
            manifest_sha256=asset["manifest_sha256"],
            node_path=asset["node_path"],
            bindings=asset["bindings"],
            state="ready",
        ),
        SimpleNamespace(
            dataset_key=asset["dataset_key"],
            dataset_version="smoke-v2",
            manifest_sha256="8" * 64,
            node_path="/opt/autoeval/assets/gpqa-v2",
            bindings={"root": "/opt/autoeval/assets/gpqa-v2"},
            state="ready",
        ),
    ]
    return runtime_rows, asset_rows


@pytest.mark.asyncio
async def test_frozen_drift_uses_frozen_identity_after_default_switch_and_new_asset():
    import uuid

    from autoeval.evaluation.freeze import frozen_drift

    identity = build_frozen_identity(copy.deepcopy(TASK))
    runtime_rows, asset_rows = _frozen_rows(identity)

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    state = {"call": 0}

    class Session:
        async def scalars(self, _query):
            state["call"] += 1
            return Result(runtime_rows if state["call"] == 1 else asset_rows)

    task = {"frozen_identity": identity}
    assert await frozen_drift(Session(), task, str(uuid.uuid4())) == []

    runtime_rows[:] = runtime_rows[1:]
    asset_rows[:] = asset_rows[1:]
    state["call"] = 0
    drift = await frozen_drift(Session(), task, str(uuid.uuid4()))
    fields = {item["field"] for item in drift}
    assert "runtime" in fields or "runtime.runtime_version" in fields
    assert any(field.startswith("asset.gpqa") for field in fields)
