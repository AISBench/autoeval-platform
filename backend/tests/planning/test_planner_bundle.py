"""Bundled Task Planner distribution and planning runtime availability tests."""

import builtins
import importlib.util
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import autoeval_planner
from autoeval.planning.planning_transport import (
    PlanningDocker,
    PlanningRemoteContainer,
    planner_package_files,
    runtime_files,
)
from autoeval_runtime import planning_runtime


def test_bundled_planner_version_and_dataset_cap():
    from autoeval_planner.resources import dataset_cap

    assert autoeval_planner.__version__ == "0.1.0"
    assert autoeval_planner.PLANNER_REVISION == "bundled-0.1.0"
    assert callable(dataset_cap)


def test_runtime_files_include_planner_source_and_repetitions():
    files = runtime_files()
    assert "deps/autoeval_planner/__init__.py" in files
    assert "deps/autoeval_planner/probe.py" in files
    assert "deps/autoeval_planner/library/db.py" in files
    assert "deps/autoeval_planner/capabilities.py" in files
    assert "deps/autoeval_planner/adapters.py" in files
    assert "deps/autoeval_planner/planning_input.py" in files
    assert "repetitions.py" in files
    assert "planner-package.json" not in files
    assert all(isinstance(value, bytes) for value in files.values())
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in files)
    calculation = files["planning_calculation.py"].decode()
    assert "from planning_contract import" in calculation
    assert "from repetitions import" in calculation
    assert "from autoeval.evaluation.repetitions import" not in calculation
    contract = files["planning_contract.py"].decode()
    assert "def validate_config(value):" in contract
    assert "def digest(" in contract
    assert planner_package_files() == {
        key: value for key, value in files.items() if key.startswith("deps/autoeval_planner/")
    }


def test_remote_container_bundles_planner_without_external_distribution():
    connection = SimpleNamespace(workdir="/work", owner_id="owner")
    container = PlanningRemoteContainer(connection, "container", "sha256:" + "a" * 64)
    assert container.files["deps/autoeval_planner/__init__.py"]
    assert container.container_environment("jobs")[-1] == container.remote_dir + "/deps"


def test_aisbench_container_shm_size_uses_node_memory_with_floor_and_errors():
    from autoeval.planning.planning_transport import (
        IsolatedPlanningContainer,
        NodeEnvironmentUnavailable,
    )

    container = object.__new__(IsolatedPlanningContainer)
    raw = {"value": b"17179869184"}
    container.control = SimpleNamespace(
        command=lambda client, argv, **kwargs: raw["value"]
    )
    assert container._aisbench_shm_size(None) == 2 << 30
    raw["value"] = b"4294967296"
    assert container._aisbench_shm_size(None) == 1 << 30
    raw["value"] = b"not-a-number"
    with pytest.raises(NodeEnvironmentUnavailable, match="environment_memory_unavailable"):
        container._aisbench_shm_size(None)
    raw["value"] = b"0"
    with pytest.raises(NodeEnvironmentUnavailable, match="environment_memory_unavailable"):
        container._aisbench_shm_size(None)

    def fail(client, argv, **kwargs):
        raise RuntimeError("docker info failed")

    container.control = SimpleNamespace(command=fail)
    with pytest.raises(NodeEnvironmentUnavailable, match="environment_memory_unavailable"):
        container._aisbench_shm_size(None)


def test_planning_docker_command_injects_planner_pythonpath():
    docker = PlanningDocker("docker", "container", "sha256:" + "a" * 64)
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return SimpleNamespace(stdout=b"ok")

    with patch("subprocess.run", fake_run):
        docker.command(["exec", "-i", "container", "python", "-c", "print(1)"])
    argv = captured["argv"]
    assert docker.remote_dir + "/deps" in argv
    assert any('export PYTHONPATH="$1${PYTHONPATH:+:$PYTHONPATH}"' in arg for arg in argv)
    assert argv[-3:] == ["python", "-c", "print(1)"]


def test_planning_runtime_uses_bundled_planner(monkeypatch):
    assert planning_runtime.planner_available() is True
    assert planning_runtime.bundled_planner_revision() == "bundled-0.1.0"
    versions = planning_runtime.installed_tool_versions()
    assert versions["planner"] == {"expected": "bundled-0.1.0", "actual": "bundled-0.1.0"}

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert planning_runtime.planner_available() is False

    original_import = builtins.__import__

    def missing_planner(name, *args, **kwargs):
        if name == "autoeval_planner":
            raise ImportError("missing bundled planner")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_planner)
    assert planning_runtime.bundled_planner_revision() is None
    detail = planning_runtime.blocking_detail("planner_unavailable", {"actual_tool_revision": None})
    assert detail["code"] == "planner_unavailable"
    assert "autoeval-task-planner" not in detail["action"]
    assert "内置 Planner" in detail["action"]


def test_planning_engine_reports_bundled_revision():
    from autoeval.planning import planning_engine

    assert planning_engine.PLANNER_REVISION == autoeval_planner.PLANNER_REVISION


def _preflight_inputs():
    return {
        "target_id": "target",
        "resource_id": "resource",
        "resource_kind": "customer_ssh",
        "resource_ids": ["resource"],
        "tasks": [
            {
                "task_id": "GPQA",
                "dataset": "GPQA",
                "compilation_id": "compilation",
                "compilation_sha256": "a" * 64,
                "manifest_id": "manifest",
                "manifest_sha256": "b" * 64,
                "profile_sha256": "c" * 64,
                "assigned_resource_id": "resource",
                "assigned_resource_kind": "customer_ssh",
                "execution_template": {"image_id": "image"},
                "tool": {"revision": "rev"},
                "repeat_count": 1,
                "concurrency": 1,
            }
        ],
    }


def test_preflight_matches_ignores_repeat_count_and_concurrency():
    from autoeval.planning.artifacts import preflight_matches

    base = _preflight_inputs()
    changed = _preflight_inputs()
    changed["tasks"][0].update(repeat_count=3, concurrency=8)
    changed["dataset_concurrency"] = 2
    changed["tasks"].reverse()
    assert preflight_matches(base, changed) is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("target_id", "other"),
        ("resource_id", "other"),
        ("resource_kind", "docker_local"),
    ],
)
def test_preflight_matches_rejects_resource_or_target_changes(field, value):
    from autoeval.planning.artifacts import preflight_matches

    base = _preflight_inputs()
    changed = _preflight_inputs()
    changed[field] = value
    assert preflight_matches(base, changed) is False


def test_preflight_matches_rejects_task_identity_changes():
    from autoeval.planning.artifacts import preflight_matches

    base = _preflight_inputs()
    for field in ("compilation_id", "manifest_id", "profile_sha256", "compilation_sha256"):
        changed = _preflight_inputs()
        changed["tasks"][0][field] = "other"
        assert preflight_matches(base, changed) is False
