import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from autoeval.planning import planning_worker, preflight_cache
from autoeval.planning.artifacts import current_preflight
from autoeval.planning.planning_transport import execution_template, select_execution_template
from autoeval_runtime import planning_runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["fresh", "expired", "template_changed", "cleanup_failed"])
async def test_dataset_cache_requires_current_template_and_original_evidence(
    monkeypatch, condition
):
    session = MagicMock()
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    session.get_one = AsyncMock(
        return_value=SimpleNamespace(cancel_requested=False, started_at=None, result=None)
    )
    session.execute = AsyncMock()
    session.refresh = AsyncMock()
    now = datetime.now(UTC)
    checked_at = now - timedelta(minutes=6 if condition == "expired" else 1)
    evidence = {
        "checked_at": checked_at.isoformat(),
        "container_id": "a" * 64,
        "source_job_id": "old",
    }
    prior = {"execution_ready": True, "preflight_evidence": evidence}
    session.scalar = AsyncMock(
        return_value=None if condition == "cleanup_failed" else {"result": prior}
    )
    template = {"image_id": "image"}
    item = {"task_id": "dataset", "assigned_resource_id": "node", "execution_template": template}
    slot = SimpleNamespace(
        owner_id=uuid4(),
        host_fingerprint="fingerprint",
        cache_key="key",
        occupied=False,
        outcome=None,
    )
    monkeypatch.setattr(preflight_cache, "ticket_for", AsyncMock(return_value=slot))
    monkeypatch.setattr(preflight_cache, "active_checks", AsyncMock(return_value=set()))
    monkeypatch.setattr(preflight_cache, "may_enter", AsyncMock(return_value=True))
    monkeypatch.setattr(preflight_cache, "lock_host", AsyncMock())
    monkeypatch.setattr(preflight_cache, "finish_slot", AsyncMock())
    release = AsyncMock()
    monkeypatch.setattr(preflight_cache, "release_slot", release)
    monkeypatch.setattr(
        preflight_cache,
        "current_template_matches",
        AsyncMock(return_value=condition != "template_changed"),
    )
    save = AsyncMock()
    monkeypatch.setattr(preflight_cache, "artifact", save)
    run = AsyncMock(
        return_value={"execution_ready": False}
        if condition == "template_changed"
        else {
            "execution_ready": True,
            "preflight_evidence": {**evidence, "checked_at": now.isoformat()},
        }
    )
    if condition == "cleanup_failed":
        run.side_effect = preflight_cache.PreflightDeferred("cleanup_pending", "node")
    operation = preflight_cache.cached_isolated_check(
        sessions, SimpleNamespace(preflight_host_concurrency=2), uuid4(), item, {}, AsyncMock(), run
    )
    if condition == "cleanup_failed":
        with pytest.raises(preflight_cache.PreflightDeferred, match="cleanup_pending"):
            await operation
        save.assert_not_awaited()
        release.assert_not_awaited()
        return
    result, reused = await operation
    if condition == "fresh":
        assert reused and result["preflight_evidence"] == evidence
        run.assert_not_awaited()
        save.assert_not_awaited()
    else:
        assert not reused
        run.assert_awaited_once()
        if condition == "expired":
            save.assert_awaited_once()
        else:
            session.scalar.assert_not_awaited()
            save.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_resource_snapshot_cannot_extend_expired_dataset_evidence():
    now = datetime.now(UTC)
    inputs = {"resource_id": "node", "resource_kind": "customer_ssh"}
    latest = SimpleNamespace(
        created_at=now,
        payload={
            **inputs,
            "preflight_valid_until": (now - timedelta(seconds=1)).isoformat(),
        },
    )
    session = AsyncMock()
    rows = MagicMock()
    rows.all.return_value = [latest]
    session.scalars.return_value = rows
    assert await current_preflight(session, inputs) is None


def test_exact_harbor_template_precedes_host_socket_fallback(tmp_path):
    node = str(uuid4())
    exact = {"revision": "rev", "image_id": "sha256:" + "1" * 64, "private_docker": True}
    host = {
        "revision": "other",
        "image_id": "sha256:" + "2" * 64,
        "host_docker_helper": "/opt/autoeval/socket-helper",
    }
    inventory = {node: {"executors": {"harbor@rev": exact, "deepswe_host_socket": host}}}
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {"dataset": "DeepSWE", "tool": {"revision": "rev"}, "compilation": {"config": {}}}
    selected = execution_template(settings, node, task)
    assert selected["image_id"] == exact["image_id"]
    assert "host_docker_helper" not in selected

    task["tool"]["revision"] = "missing"
    fallback = execution_template(settings, node, task)
    assert fallback["revision"] == host["revision"]
    assert fallback["host_docker_helper"] == host["host_docker_helper"]


def test_exact_template_beats_drifted_fallback_across_candidates(tmp_path):
    drifted, exact = str(uuid4()), str(uuid4())
    inventory = {
        drifted: {"executors": {"harbor": {
            "revision": "old-rev", "image_id": "sha256:" + "1" * 64, "private_docker": True}}},
        exact: {"executors": {"harbor@rev": {
            "revision": "rev", "image_id": "sha256:" + "2" * 64, "private_docker": True}}},
    }
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {"dataset": "DeepSWE", "tool": {"revision": "rev"}, "compilation": {"config": {}}}
    # Registration order must not decide between a drifted fallback and an exact template.
    for candidates in ([drifted, exact], [exact, drifted]):
        resource_id, template = select_execution_template(settings, candidates, None, task)
        assert resource_id == exact
        assert template["image_id"] == "sha256:" + "2" * 64
    task["tool"]["revision"] = "unregistered"
    resource_id, template = select_execution_template(settings, [drifted, exact], None, task)
    assert resource_id == drifted and template["revision"] == "old-rev"


def test_frozen_deepswe_host_socket_keeps_its_execution_method(tmp_path):
    node = str(uuid4())
    socket_image = "sha256:" + "2" * 64
    inventory = {node: {"executors": {
        "harbor@rev": {"revision": "rev", "image_id": "sha256:" + "1" * 64, "private_docker": True},
        "deepswe_host_socket": {
            "revision": "host-rev", "image_id": socket_image,
            "host_docker_helper": "/opt/autoeval/socket-helper"},
    }}}
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {
        "dataset": "DeepSWE",
        "tool": {"revision": "rev"},
        "compilation": {"config": {}},
        "execution_template": {
            "revision": "host-rev", "image_id": socket_image,
            "host_docker_helper": "/opt/autoeval/socket-helper",
        },
    }
    # A queued task validated against the host-socket helper must not switch to the
    # exact revision template that appeared after an upgrade.
    selected = execution_template(settings, node, task)
    assert selected["image_id"] == socket_image
    assert selected["host_docker_helper"] == "/opt/autoeval/socket-helper"


def test_shared_image_fallback_still_checks_dataset_mount(tmp_path):
    node = str(uuid4())
    runtime = {
        "version": "fixture",
        "image_id": "sha256:" + "a" * 64,
        "aisbench_revision": "b" * 40,
        "harbor_revision": "c" * 40,
        "tool_root": "/benchmark",
    }
    mounts = ["/data/GPQA"]
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps({"aisbench_runtime": runtime, node: {"datasets": {"GPQA": mounts}}}))
    settings = SimpleNamespace(planning_container_config=str(path))
    paths = {"datasets_dir": mounts[0]}
    task = {
        "dataset": "GPQA",
        "tool": {"revision": "d" * 40},
        "compilation": {"config": {"subcommand": "llm_accuracy"}, "runtime_config": paths},
    }
    selected = execution_template(settings, node, task)
    assert selected["image_id"] == runtime["image_id"]
    assert selected["revision"] == runtime["aisbench_revision"]
    assert selected["readonly_mounts"] == mounts
    paths["datasets_dir"] = "/elsewhere/GPQA"
    assert execution_template(settings, node, task) is None


def test_harbor_preflight_warns_on_revision_drift_and_blocks_missing_scorer(tmp_path, monkeypatch):
    scorer = tmp_path / "scorer.py"
    scorer.write_text("VALUE = 1\n")
    task = {
        "task_id": "deep",
        "dataset": "DeepSWE",
        "tool": {"revision": "a" * 40, "scorer_reference": scorer.name},
        "compilation": {
            "config": {
                "subcommand": "harbor_agent",
                "params": {"ais_bench_root": str(tmp_path), "path": str(tmp_path)},
            }
        },
    }
    monkeypatch.setattr(planning_runtime, "harbor_available", lambda _: True)
    monkeypatch.setattr(planning_runtime, "harbor_actual_revision", lambda _: "b" * 40)
    monkeypatch.setattr(planning_runtime, "check_tool_environment", lambda *_, **__: True)
    monkeypatch.setattr(planning_runtime, "check_task_selection", lambda *_: True)
    checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == []
    assert checked["tool_revision"] == "b" * 40
    assert "harbor_version_differs" in checked["warnings"]

    scorer.unlink()
    blocked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert blocked["blocking_reasons"] == ["scorer_unavailable"]
    (detail,) = blocked["blocking_details"]
    assert detail["code"] == "scorer_unavailable"
    assert detail["title"] and detail["action"]
    assert str(scorer) in detail["detail"]


def test_deployed_harbor_preflight_runs_adaptor_locally_with_scenario_python(
    tmp_path, monkeypatch
):
    scorer = tmp_path / "scorer.py"
    scorer.write_text("VALUE = 1\n")
    task = {
        "task_id": "deep",
        "dataset": "DeepSWE",
        "tool": {"revision": "a" * 40, "scorer_reference": scorer.name},
        "compilation": {
            "config": {
                "subcommand": "harbor_agent",
                "params": {"ais_bench_root": str(tmp_path), "path": str(tmp_path)},
            }
        },
        "execution_template": {
            "family": "harbor",
            "deployed_runtime": {"dataset_key": "deepswe"},
        },
    }
    calls = {}

    def fake_check(config, **kwargs):
        calls.update(kwargs)
        return True

    monkeypatch.setattr(planning_runtime, "harbor_available", lambda _: True)
    monkeypatch.setattr(planning_runtime, "harbor_actual_revision", lambda _: "b" * 40)
    monkeypatch.setattr(planning_runtime, "check_tool_environment", fake_check)
    monkeypatch.setattr(planning_runtime, "check_task_selection", lambda *_: True)
    monkeypatch.setattr(
        planning_runtime, "scenario_python", lambda *_: "/opt/venvs/harbor/bin/python"
    )
    checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == []
    assert calls == {"local": True, "python_executable": "/opt/venvs/harbor/bin/python"}


def test_aisbench_preflight_warns_on_revision_and_scorer_hash_drift(tmp_path, monkeypatch):
    scorer = tmp_path / "scorer.py"
    scorer.write_text("VALUE = 1\n")
    task = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "tool": {
            "revision": "a" * 40,
            "scorer_reference": scorer.name,
            "scorer_sha256": "0" * 64,
        },
        "compilation": {
            "config": {"subcommand": "llm_accuracy", "params": {"ais_bench_root": str(tmp_path)}},
            "runtime_config": {"datasets_dir": str(tmp_path)},
        },
    }
    monkeypatch.setattr(planning_runtime, "_git_revision", lambda _: "b" * 40)
    monkeypatch.setattr(planning_runtime, "_module_importable", lambda *_: True)
    checked = planning_runtime.inspect_dataset(task, networks=None, validated={"GPQA"})
    assert checked["blocking_reasons"] == checked["blocking_details"] == []
    assert checked["tool_revision"] == "b" * 40
    assert {"tool_version_differs", "scorer_hash_differs"} <= set(checked["warnings"])


def test_template_blocking_details_are_excluded_from_persisted_snapshot():
    item = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "assigned_resource_id": "node",
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
        "tool": {"revision": "b" * 40},
    }
    result = planning_worker.blocked_dataset(item, "ssh_execution_template_changed")
    (detail,) = result["blocking_details"]
    assert detail["code"] == "ssh_execution_template_changed"
    assert detail["title"] and detail["detail"] and detail["action"]
    assert result["dataset_checks"][0]["blocking_details"] == [detail]
    persisted = planning_worker.without_blocking_details(result)
    assert "blocking_details" not in persisted
    assert "blocking_details" not in persisted["dataset_checks"][0]
    assert persisted["blocking_reasons"] == [detail["code"]]
    assert result["blocking_details"] == [detail]

def test_aisbench_url_strips_registered_v1_suffix():
    helper = planning_runtime.aisbench_url
    assert helper("https://api.deepseek.com/v1") == "https://api.deepseek.com"
    assert helper("http://10.10.22.22:1234/v1/") == "http://10.10.22.22:1234"
    assert helper("https://api.deepseek.com") == "https://api.deepseek.com"
