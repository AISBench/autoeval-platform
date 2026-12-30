import json
import os
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from autoeval.planning import planning_worker, preflight_cache
from autoeval.planning.artifacts import current_preflight
from autoeval.planning.planning_transport import execution_template, select_execution_template
from autoeval_runtime import planning_runtime


@pytest.mark.asyncio
async def test_archive_reader_recovery_never_submits_and_validates_before_install():
    from autoeval.planning.planning_transport import IsolatedPlanningContainer

    runner = SimpleNamespace(
        restore_archive_reader=True,
        validate=AsyncMock(side_effect=ValueError("wrong container")),
        install_runtime=AsyncMock(),
        _invoke=AsyncMock(return_value={"state": "succeeded"}),
    )
    key = str(uuid4())
    with pytest.raises(ValueError, match="wrong container"):
        await IsolatedPlanningContainer.lookup(runner, key)
    runner.install_runtime.assert_not_awaited()
    runner.validate.side_effect = None
    for _ in range(2):
        assert (await IsolatedPlanningContainer.lookup(runner, key)).state == "succeeded"
    runner.install_runtime.assert_awaited_once()
    runner._invoke.assert_awaited_with("status", key)


@pytest.mark.asyncio
async def test_pier_rootless_owner_only_for_pier_run(monkeypatch, tmp_path):
    import runpy

    env = SimpleNamespace(_chown_to_host_user=None)
    module = SimpleNamespace(DockerEnvironment=env)
    monkeypatch.setitem(sys.modules, "pier.environments.docker.docker", module)
    for args in (["pier", "check"], ["harbor", "run"], ["pier", "run"]):
        monkeypatch.setattr(sys, "argv", args)
        assert env._chown_to_host_user is None
        script = tmp_path / args[0]
        script.write_text(planning_runtime.PIER_ROOTLESS_HOOK)
        runpy.run_path(str(script))
    api = SimpleNamespace(exec=AsyncMock())
    await env._chown_to_host_user(api, "/logs/a b", recursive=True)
    api.exec.assert_awaited_once_with("chown -hR 0:0 -- '/logs/a b'", user="root")


def test_protected_retry_retains_only_unchanged_metadata():
    from autoeval.planning.planning_observations import retain_protected_previews

    entry = {"path": "output/a.json", "size": 1300000}
    previous = dict(entry, state="protected")
    items = [entry, dict(entry, size=7), dict(entry, path="b"), dict(entry, content="x")]
    assert retain_protected_previews(items, [previous]) == [previous, *items[1:]]
    assert "state" not in entry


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


@pytest.mark.parametrize(("dataset", "directory"), [("GPQA", "gpqa"), ("MMMU-Pro", "mmmu_pro")])
def test_same_revision_prefers_dataset_mount_across_bindings(tmp_path, dataset, directory):
    root = "/benchmark/ais_bench/datasets"
    base = {
        "revision": "rev",
        "image_id": "sha256:" + "1" * 64,
        "environment": {"AE_VALIDATED_DATASETS": dataset},
    }
    other = "mmmu_pro" if dataset == "GPQA" else "gpqa"
    entries = {
        "empty": [],
        "unrelated": [{"source": f"{root}/{directory}", "target": f"{root}/{other}"}],
        "common": [root],
        "mounted": [{"source": "/host/data", "target": f"{root}/{directory}"}],
        "drifted": [f"{root}/{directory}"],
    }
    inventory = {
        node: {"executors": {"aisbench": {**base, "readonly_mounts": mounts}}}
        for node, mounts in entries.items()
    }
    inventory["drifted"]["executors"]["aisbench"]["revision"] = "old"
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {
        "dataset": dataset,
        "tool": {"revision": "rev"},
        "compilation": {
            "config": {"subcommand": "llm_accuracy"},
            "runtime_config": {"datasets_dir": root},
        },
    }
    for candidates in (list(entries), list(reversed(entries))):
        selected, template = select_execution_template(settings, candidates, None, task)
        assert selected == "mounted"
        assert template["readonly_mounts"] == entries["mounted"]

    # An exact binding with data baked into the image remains eligible.
    assert select_execution_template(settings, ["drifted", "empty"], None, task)[0] == "empty"
    assert select_execution_template(settings, ["empty", "mounted"], ["empty"], task)[0] == "empty"
    assert select_execution_template(settings, ["empty", "common"], None, task)[0] == "common"
    assert select_execution_template(settings, ["empty", "unrelated"], None, task)[0] == "empty"


def test_harbor_binding_prefers_configured_task_directory(tmp_path):
    inventory = {}
    for node, target in (("other", "/tasks-other"), ("direct", "/tasks")):
        entry = {
            "revision": "rev",
            "image_id": "sha256:" + "2" * 64,
            "private_docker": True,
            "readonly_mounts": [target],
        }
        inventory[node] = {"executors": {"harbor": entry}}
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory))
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {
        "dataset": "DeepSWE",
        "tool": {"revision": "rev"},
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {"path": "/tasks"}}},
    }
    assert select_execution_template(settings, list(inventory), None, task)[0] == "direct"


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

    bundle = tmp_path / "agent.tar.gz"
    task["compilation"]["config"]["params"]["deps_path"] = str(bundle)
    for data in (None, b"", b"bundle"):
        if data is not None:
            bundle.write_bytes(data)
        checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
        assert checked["blocking_reasons"] == ([] if data else ["harbor_agent_bundle_unavailable"])

    # 平台部署的宿主机辅助资产是依赖包目录
    deps_dir = tmp_path / "agent-deps"
    task["compilation"]["config"]["params"]["deps_path"] = str(deps_dir)
    checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == ["harbor_agent_bundle_unavailable"]
    deps_dir.mkdir()
    (deps_dir / "empty.tar.gz").write_bytes(b"")
    checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == ["harbor_agent_bundle_unavailable"]
    (deps_dir / "mini-swe-agent-debian-12-x86_64.tar.gz").write_bytes(b"bundle")
    checked = planning_runtime.inspect_dataset(task, networks=1, validated={"DeepSWE"})
    assert checked["blocking_reasons"] == []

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

def test_model_endpoint_probe_checks_real_connectivity_and_reports_blocker(tmp_path, monkeypatch):
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from autoeval_runtime import planning_runtime

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/v1"
        assert planning_runtime.probe_model_endpoint(url, timeout=3) is None
    finally:
        server.shutdown()
        server.server_close()

    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    problem = planning_runtime.probe_model_endpoint(
        f"http://127.0.0.1:{closed_port}", timeout=0.5
    )
    assert problem and problem["reason"]

    scorer = tmp_path / "scorer.py"
    scorer.write_text("VALUE = 1\n")
    task = {
        "task_id": "gpqa",
        "dataset": "GPQA",
        "tool": {"revision": "a" * 40, "scorer_reference": scorer.name},
        "compilation": {
            "config": {
                "subcommand": "llm_accuracy",
                "params": {"ais_bench_root": str(tmp_path), "url": url},
            },
            "runtime_config": {"datasets_dir": str(tmp_path)},
        },
    }
    monkeypatch.setattr(planning_runtime, "_git_revision", lambda _: "a" * 40)
    monkeypatch.setattr(planning_runtime, "_module_importable", lambda *_: True)
    monkeypatch.setattr(
        planning_runtime,
        "probe_model_endpoint",
        lambda endpoint, timeout=5.0: {"reason": "connection refused"},
    )
    blocked = planning_runtime.inspect_dataset(task, networks=None, validated={"GPQA"})
    assert "model_endpoint_unreachable" in blocked["blocking_reasons"]
    detail = next(
        item for item in blocked["blocking_details"] if item["code"] == "model_endpoint_unreachable"
    )
    assert url in detail["detail"]
    assert detail["action"]


def test_aisbench_url_strips_registered_v1_suffix():
    helper = planning_runtime.aisbench_url
    assert helper("https://api.deepseek.com/v1") == "https://api.deepseek.com"
    assert helper("http://10.10.22.22:1234/v1/") == "http://10.10.22.22:1234"
    assert helper("https://api.deepseek.com") == "https://api.deepseek.com"


def test_model_endpoint_probe_reads_segmented_status_line(monkeypatch):
    import socket

    response = [b"HTTP/1.1 ", b"503 Service Unavailable\r\n"]

    class FakeSocket:
        def settimeout(self, timeout):
            self.timeout = timeout

        def sendall(self, payload):
            self.payload = payload

        def recv(self, size):
            return response.pop(0) if response else b""

        def close(self):
            self.closed = True

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 80))],
    )
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: FakeSocket())
    problem = planning_runtime.probe_model_endpoint("http://example.com/v1", timeout=1)
    assert problem and "503" in problem["reason"]


def test_model_endpoint_probe_rejects_partial_or_malformed_status_line(monkeypatch):
    import socket

    class PartialSocket:
        def settimeout(self, timeout):
            pass

        def sendall(self, payload):
            pass

        def recv(self, size):
            return b"HTTP/1.1 "

        def close(self):
            pass

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 80))],
    )
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: PartialSocket())
    problem = planning_runtime.probe_model_endpoint("http://example.com/v1", timeout=1)
    assert problem and "状态行" in problem["reason"]

    malformed = planning_runtime.probe_model_endpoint("http://[::1/v1", timeout=0.5)
    assert malformed and "地址格式无效" in malformed["reason"]


@pytest.mark.parametrize(
    ("subcommand", "kind", "endpoint_key"),
    [("llm_perf", "inference", "url"), ("agentx", "agentx", "api_base")],
)
def test_performance_preflight_blocks_unreachable_endpoint(
    tmp_path, monkeypatch, subcommand, kind, endpoint_key
):
    endpoint = "http://127.0.0.1:9/v1"
    task = {
        "task_id": "perf",
        "dataset": "DeepSWE",
        "tool": {"revision": "a" * 40},
        "compilation": {
            "config": {
                "subcommand": subcommand,
                "params": {
                    "kind": kind,
                    "ais_bench_root": str(tmp_path),
                    endpoint_key: endpoint,
                },
            },
            "runtime_config": {},
        },
    }
    monkeypatch.setattr(planning_runtime, "tool_available", lambda _: ("a" * 40, [], []))
    monkeypatch.setattr(planning_runtime.performance_adapter, "check_environment", lambda *_: None)
    blocked = planning_runtime.inspect_dataset(
        task,
        networks=None,
        validated={"DeepSWE"},
        endpoint_probes={endpoint: {"reason": "Connection refused"}},
    )
    assert "model_endpoint_unreachable" in blocked["blocking_reasons"]
    detail = next(
        item for item in blocked["blocking_details"] if item["code"] == "model_endpoint_unreachable"
    )
    assert endpoint in detail["detail"]
    reachable = planning_runtime.inspect_dataset(
        task,
        networks=None,
        validated={"DeepSWE"},
        endpoint_probes={endpoint: None},
    )
    assert "model_endpoint_unreachable" not in reachable["blocking_reasons"]


@pytest.mark.parametrize(("help_output", "expected"), [
    (b"usage: autoeval-adaptor [-h] --config CONFIG [--local]", ["--local"]),
    (b"usage: autoeval-adaptor [-h] --config CONFIG", []),
])
def test_adaptor_options_follow_cli_help(monkeypatch, help_output, expected):
    from types import SimpleNamespace

    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: None)
    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=help_output, stderr=b""),
    )
    assert planning_runtime.adaptor_options(["autoeval-adaptor"]) == expected


@pytest.mark.parametrize("current", [True, False])
def test_adaptor_cli_flags_fall_back_to_installed_revision(monkeypatch, current):
    revision = planning_runtime.DEEPSWE_ADAPTOR if current else planning_runtime.ADAPTOR_REVISION
    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: revision)
    assert planning_runtime.adaptor_options() == (["--local"] if current else [])
    monkeypatch.setattr(planning_runtime, "adaptor_command", lambda: ["pinned-cli"])
    run = MagicMock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(planning_runtime.subprocess, "run", run)
    assert planning_runtime.check_tool_environment({"subcommand": "harbor_agent", "params": {}})
    argv = run.call_args.args[0]
    assert argv[:-1] == planning_runtime.configured_adaptor(argv[2])
    assert argv[:2] == ["pinned-cli", "--config"] and argv[-1] == "--preflight-only"
    assert ("--local" in argv) is current
    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("missing adaptor")),
    )
    assert planning_runtime.adaptor_options(["autoeval-adaptor"]) == (
        ["--local"] if current else []
    )


def test_adaptor_options_probe_failure_defaults_to_legacy_cli(monkeypatch):
    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: None)
    monkeypatch.setattr(
        planning_runtime.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("missing adaptor")),
    )
    assert planning_runtime.adaptor_options(["autoeval-adaptor"]) == []


def test_check_tool_environment_uses_shared_adaptor_options(monkeypatch, tmp_path):
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(planning_runtime, "adaptor_options", lambda command=None: ["--local"])

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(planning_runtime.subprocess, "run", fake_run)
    ok = planning_runtime.check_tool_environment(
        {"tool": "ais_bench", "subcommand": "llm_accuracy", "params": {}},
        local=True,
        python_executable="/opt/venv/bin/python",
    )
    assert ok
    assert calls and "--local" in calls[-1] and "--python" in calls[-1]
    assert calls[-1][calls[-1].index("--python") + 1] == "/opt/venv/bin/python"


def test_process_adaptor_pin_and_preflight(monkeypatch, tmp_path):
    from pathlib import Path

    from autoeval.catalog.adaptor_versions import EXECUTION_ADAPTORS, PROCESS_ADAPTOR

    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "deploy/executors/deepswe/native"))
    from source_lock import source_lock

    released = source_lock(False)
    candidate = source_lock(True)
    assert released["sources"]["adaptor"]["revision"] == planning_runtime.DEEPSWE_ADAPTOR
    assert candidate["sources"]["adaptor"]["revision"] == PROCESS_ADAPTOR
    assert "images_manifest" not in candidate
    assert EXECUTION_ADAPTORS == planning_runtime.EXECUTION_ADAPTORS
    task = {"compilation": {
        "adaptor_revision": PROCESS_ADAPTOR,
        "config": {"subcommand": "llm_accuracy", "params": {"ais_bench_root": str(tmp_path)}},
    }}
    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: None)
    assert planning_runtime.tool_available(task)[1] == ["process_adaptor_mismatch"]
    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: PROCESS_ADAPTOR)
    monkeypatch.setattr(planning_runtime, "_module_importable", lambda *_: True)
    assert planning_runtime.adaptor_options() == ["--local"]
    assert "process_adaptor_mismatch" not in planning_runtime.tool_available(task)[1]
    previous = planning_runtime.PROCESS_ADAPTORS[0]
    task["compilation"]["adaptor_revision"] = previous
    assert planning_runtime.tool_available(task)[1] == ["process_adaptor_mismatch"]
    monkeypatch.setattr(planning_runtime, "installed_revision", lambda _: previous)
    assert "process_adaptor_mismatch" not in planning_runtime.tool_available(task)[1]
    assert planning_runtime.adaptor_options() == ["--local"]


@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="Linux execution container")
def test_mask_generated_configs_only(tmp_path):
    from autoeval_runtime.debug_files import scrub_generated_configs

    output = tmp_path / "output"
    secret = "dummy-credential"
    outside = tmp_path / "original.py"
    outside.write_text(secret)
    for path in (output / ".adaptor/tool.py", output / "run/configs/runtime.py"):
        path.parent.mkdir(parents=True)
        path.write_text(f"key = '{secret}'\nother = 1\n")
    (output / ".adaptor/link.py").symlink_to(outside)
    os.link(outside, output / "run/configs/other.py")
    (output / "other").symlink_to(tmp_path, target_is_directory=True)
    (output / "answer.py").write_text(secret)
    log = output / "adaptor.log"
    log.write_text(f"adaptor: {secret}\n")
    assert scrub_generated_configs(output, secret) == 3
    assert scrub_generated_configs(output, secret) == 0
    assert log.read_text() == "adaptor: [REDACTED]\n"
    assert path.read_text() == "key = '[REDACTED]'\nother = 1\n"
    assert outside.read_text() == (output / "answer.py").read_text() == secret


@pytest.mark.parametrize("model", ["model", "volcengine/model", "org/model"])
def test_mini_gateway_keeps_model_route(model):
    routed = planning_runtime.openai_gateway_model(model)
    assert routed == "openai/" + model
    assert planning_runtime.openai_gateway_model(routed) == routed


def test_manual_pier_image_uses_its_own_interpreter(monkeypatch):
    executable = "/opt/venvs/pier/bin/python"
    task = {
        "compilation": {"config": {"subcommand": "pier_agent", "params": {}}},
        "execution_template": {"family": "pier"},
    }
    monkeypatch.setattr(planning_runtime, "scenario_python", lambda *args: executable)
    monkeypatch.setattr(
        planning_runtime, "pier_available", lambda p: p["python_executable"] == executable
    )
    monkeypatch.setattr(planning_runtime, "pier_actual_version", lambda p: "0.3.1")
    assert planning_runtime.uses_scenario_python(task)
    assert planning_runtime.tool_available(task) == ("0.3.1", [], [])
    assert task["compilation"]["config"]["params"] == {}


def test_warmup_payment_error_diagnostic_is_bounded_and_redacted(tmp_path):
    path = tmp_path / "job/logs/infer/model/sample.out"
    path.parent.mkdir(parents=True)
    diagnostic = planning_runtime.missing_prediction_diagnostic
    fallback = diagnostic(tmp_path)
    path.write_bytes(b"Payment Required")
    assert diagnostic(tmp_path) == fallback
    error = b"TINFER-RUNTIME-001 all warmup requests failed: Payment Required secret"
    path.write_bytes(error + b"\n" + b"x" * 65536)
    assert diagnostic(tmp_path) == fallback
    path.write_bytes(b"x" * 65536 + b"\n" + error)
    assert "Payment Required" in diagnostic(tmp_path)
    assert "secret" not in diagnostic(tmp_path)


@pytest.mark.parametrize("family", ["harbor", "pier"])
def test_offline_image_requires_registered_archive_and_pinned_identity(tmp_path, family):
    from autoeval.planning.planning_transport import (
        IsolatedPlanningContainer,
        NodeEnvironmentUnavailable,
    )

    node = str(uuid4())
    image = {"archive": "/cache/base.tar", "tag": "test:fixed", "image_id": "sha256:" + "1" * 64}
    entry = {
        "revision": "rev",
        "image_id": "sha256:" + "2" * 64,
        "private_docker": True,
        "rootless_docker_helper": "/opt/helper",
        "offline_case_images": True,
        "case_image_archives": {"DeepSWE": image},
    }
    path = tmp_path / "inventory.json"
    settings = SimpleNamespace(planning_container_config=str(path))
    task = {
        "dataset": "DeepSWE",
        "tool": {"revision": "rev"},
        "compilation": {"config": {"subcommand": family + "_agent"}},
    }
    inventory = {node: {"executors": {family + "@rev": entry}}}
    path.write_text(json.dumps(inventory))
    with pytest.raises(ValueError, match="archive"):
        execution_template(settings, node, task)
    entry["readonly_mounts"] = [image["archive"]]
    path.write_text(json.dumps(inventory))
    template = execution_template(settings, node, task)
    assert template["case_image"] == image
    assert template["family"] == family
    assert template["rootless_docker_helper"] == "/opt/helper"

    runner = MagicMock()
    runner.output_probe = False
    command = runner.control.command
    digest = image["image_id"].encode()
    command.side_effect = [RuntimeError(), b"", digest, digest, b"wrong", b"", b"wrong"]
    for _ in range(2):
        IsolatedPlanningContainer._prepare_case_image(runner, "owned", image)
    assert command.call_count == 4
    assert command.call_args_list[1].args[1][-3:] == ["load", "--input", image["archive"]]
    for call in command.call_args_list:
        assert call.args[1][:6] == [
            "docker", "exec", "owned", "docker", "--host", "unix:///tmp/autoeval-docker.sock"
        ]
    with pytest.raises(NodeEnvironmentUnavailable, match="image_import_failed"):
        IsolatedPlanningContainer._prepare_case_image(runner, "owned", image)


def test_offline_preflight_verifies_docker_save_layers(tmp_path):
    import hashlib
    import io
    import subprocess
    import tarfile

    from autoeval.planning.planning_transport import CASE_ARCHIVE_CHECK

    path = tmp_path / "image.tar"
    digest = "sha256:" + hashlib.sha256(b"layer").hexdigest()
    config = json.dumps({"rootfs": {"diff_ids": [digest, digest]}}).encode()
    expected = "sha256:" + hashlib.sha256(config).hexdigest()
    layers = ["layer.tar", "duplicate/layer.tar"]
    manifest = [{"Config": "config.json", "RepoTags": ["local:base"], "Layers": layers}]
    for payload in (b"layer", b"corrupt"):
        with tarfile.open(path, "w") as output:
            for name, data in [
                ("manifest.json", json.dumps(manifest).encode()),
                ("config.json", config),
                ("layer.tar", payload),
            ]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                output.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("duplicate/layer.tar")
            link.type = tarfile.SYMTYPE
            link.linkname = "../layer.tar"
            output.addfile(link)
        result = subprocess.run(
            [sys.executable, "-I", "-c", CASE_ARCHIVE_CHECK, str(path), "local:base", expected],
            check=False,
            capture_output=True,
        )
        assert (result.returncode == 0) == (payload == b"layer")


def test_automation_sampling_preserves_guarded_request_and_rejects_conflicts(monkeypatch):
    for name, value in {
        "MODEL": "fixture",
        "EFFORT": "max",
        "MAX_OUTPUT_TOKENS": "100",
        "MAX_REQUESTS": "5",
    }.items():
        monkeypatch.setenv("AE_ACCEPTANCE_" + name, value)
    args = {
        "max_tokens": 100,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "max",
        "extra_body": {"other": True},
    }
    params = {
        "api_base": "https://api.deepseek.com/v1",
        "model_names": ["fixture"],
        "agent_import_path": "automationbench_adapter.agent:AutomationBenchOfficialAgent",
        "agent_kwargs": {"sampling_args": args},
    }
    with pytest.raises(planning_runtime.AutomationSamplingMismatch):
        planning_runtime.prepare_automation_sampling({**params, "api_base": "https://example.org"})
    assert args["max_tokens"] == 100
    planning_runtime.prepare_automation_sampling(params)
    planning_runtime.prepare_automation_sampling(params)
    assert "max_tokens" not in args
    assert args["extra_body"] == {"max_tokens": 100, "other": True}
    args["max_tokens"] = 101
    with pytest.raises(planning_runtime.AutomationSamplingMismatch):
        planning_runtime.prepare_automation_sampling(params)
    assert args["max_tokens"] == 101


def test_automation_explicit_gateway_never_uses_agent_default(monkeypatch):
    monkeypatch.delenv("AE_ACCEPTANCE_MAX_REQUESTS", raising=False)
    params = {
        "api_base": "https://example.org/v1/",
        "agent_import_path": "automationbench_adapter.agent:AutomationBenchOfficialAgent",
        "agent_kwargs": {"sampling_args": {"max_tokens": 32}},
    }
    planning_runtime.prepare_automation_sampling(params)
    assert params["agent_kwargs"] == {
        "base_url": "https://example.org/v1", "sampling_args": {"max_tokens": 32}
    }
    with pytest.raises(planning_runtime.AutomationSamplingMismatch):
        planning_runtime.prepare_automation_sampling(dict(params, api_base=None, agent_kwargs={}))
    for base in (None, "https://api.deepseek.com/v1"):
        with pytest.raises(planning_runtime.AutomationSamplingMismatch):
            planning_runtime.prepare_automation_sampling(dict(params, api_base=base))


@pytest.mark.parametrize("mounted", [True, False])
async def test_legacy_preflight_reports_the_selected_binding_and_mounts(monkeypatch, mounted):
    mounts = [{"source": "/host/data", "target": "/datasets/gpqa"}] if mounted else []
    template = {"family": "aisbench", "image_id": "sha256:" + "a" * 64, "readonly_mounts": mounts}
    item = {
        "assigned_resource_id": "mounted" if mounted else "bare",
        "execution_template": template,
        "task_id": "gpqa",
        "dataset": "GPQA",
        "compilation": {"config": {"subcommand": "llm_accuracy"}},
    }
    reasons = [] if mounted else ["dataset_mount_content_mismatch"]
    adapter = AsyncMock()
    adapter.ensure.return_value = "container"
    adapter.preflight.return_value = {
        "execution_ready": mounted,
        "dataset_checks": [{"dataset": "GPQA", "blocking_reasons": reasons}],
    }
    adapter.remove.return_value = True
    monkeypatch.setattr(
        planning_worker, "current_template_matches", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(planning_worker, "isolated_transport", AsyncMock(return_value=adapter))
    result = await planning_worker.preflight_isolated_task(
        MagicMock(), SimpleNamespace(), uuid4(), item, {}, AsyncMock()
    )
    (check,) = result["dataset_checks"]
    assert check["assigned_resource_id"] == item["assigned_resource_id"]
    assert check["image_id"] == template["image_id"]
    assert check["execution_mode"] == "llm_accuracy"
    assert check["readonly_mounts"] == mounts
    assert check["blocking_reasons"] == reasons
    assert result["execution_ready"] is mounted
    adapter.remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_preflight_memory_timeout_blocks_current_dataset_and_continues_next(monkeypatch):
    template = {
        "family": "aisbench",
        "image_id": "sha256:" + "a" * 64,
        "readonly_mounts": [],
    }

    def item(task_id, dataset):
        return {
            "assigned_resource_id": "node",
            "execution_template": template,
            "task_id": task_id,
            "dataset": dataset,
            "compilation": {"config": {"subcommand": "llm_accuracy"}},
            "tool": {"revision": "rev"},
        }

    blocked_adapter = AsyncMock()
    blocked_adapter.ensure.side_effect = planning_worker.NodeEnvironmentUnavailable(
        "environment_memory_unavailable"
    )
    blocked_adapter.remove.return_value = True
    ok_adapter = AsyncMock()
    ok_adapter.ensure.return_value = "container-ok"
    ok_adapter.preflight.return_value = {
        "execution_ready": True,
        "dataset_checks": [{"dataset": "GPQA", "blocking_reasons": []}],
    }
    ok_adapter.remove.return_value = True
    monkeypatch.setattr(
        planning_worker, "current_template_matches", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        planning_worker,
        "isolated_transport",
        AsyncMock(side_effect=[blocked_adapter, ok_adapter]),
    )

    blocked = await planning_worker.preflight_isolated_task(
        MagicMock(), SimpleNamespace(), uuid4(), item("mmmu-pro", "MMMU-Pro"), {}, AsyncMock()
    )
    assert blocked["execution_ready"] is False
    assert blocked["blocking_reasons"] == ["environment_memory_unavailable"]
    assert blocked["blocking_details"][0]["title"] == "节点内存容量不可用"
    assert blocked["dataset_checks"][0]["blocking_reasons"] == [
        "environment_memory_unavailable"
    ]

    continued = await planning_worker.preflight_isolated_task(
        MagicMock(), SimpleNamespace(), uuid4(), item("gpqa", "GPQA"), {}, AsyncMock()
    )
    assert continued["execution_ready"] is True
    assert continued["dataset_checks"][0]["dataset"] == "GPQA"
    blocked_adapter.remove.assert_awaited_once()
    ok_adapter.remove.assert_awaited_once()


@pytest.mark.parametrize(
    ("endpoint", "http_endpoint", "allowed"),
    [
        ("http://90.254.59.15:8000/v1", "http://90.254.59.15:8000/v1", True),
        ("http://90.254.59.15:8000", "http://90.254.59.15:8000/v1", True),
        ("http://90.254.59.15:8000/v1/", "http://90.254.59.15:8000/v1", True),
        ("http://90.254.59.15:8000/v1", "http://90.254.59.15:8000", True),
        ("http://90.254.59.15:8000/v2", "http://90.254.59.15:8000/v1", False),
        ("http://90.254.59.15:8001/v1", "http://90.254.59.15:8000/v1", False),
        ("http://8.8.8.8:8000/v1", "", False),
        ("http://127.0.0.1:8000/v1", "", True),
        ("http://10.0.0.5:8000/v1", "", True),
        ("http://localhost:8000/v1", "", False),
        ("http://localhost:8000/v1", "http://localhost:8000/v1", True),
    ],
)
def test_plain_http_approved_endpoint_normalization(endpoint, http_endpoint, allowed):
    hostname = urlsplit(endpoint).hostname
    assert (
        planning_runtime._plain_http_allowed(endpoint, hostname, {"http_endpoint": http_endpoint})
        is allowed
    )


def test_collect_native_files_ignores_only_budget_overflow():
    assert planning_runtime._collect_native_files(
        lambda output, contract: [{"path": "predictions/model/a.jsonl"}],
        "output",
        {"model_abbr": "model", "case_ids": ["a"]},
    ) == [{"path": "predictions/model/a.jsonl"}]
    assert (
        planning_runtime._collect_native_files(
            lambda output, contract: (_ for _ in ()).throw(
                ValueError("Native prediction evidence exceeds budget")
            ),
            "output",
            {"model_abbr": "model", "case_ids": ["a"]},
        )
        == []
    )
    with pytest.raises(ValueError, match="Unsafe native prediction path"):
        planning_runtime._collect_native_files(
            lambda output, contract: (_ for _ in ()).throw(
                ValueError("Unsafe native prediction path")
            ),
            "output",
            {"model_abbr": "model", "case_ids": ["a"]},
        )
    assert planning_runtime._collect_native_files(lambda *_: 1 / 0, "output", None) == []


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.parametrize("observe_route", [False, True])
def test_execute_preserves_unified_score_when_native_files_exceed_budget(
    tmp_path, monkeypatch, oversized, observe_route
):
    monkeypatch.delenv("AE_JOB_OUTPUT_DIR", raising=False)
    monkeypatch.setattr(planning_runtime, "package_available", lambda _: True)
    monkeypatch.setattr(planning_runtime, "tool_available", lambda _: ("a" * 40, [], []))
    monkeypatch.setattr(planning_runtime, "adaptor_options", lambda _: [])
    completed = SimpleNamespace(pid=123, returncode=0, poll=lambda: 0)
    monkeypatch.setattr(planning_runtime.subprocess, "Popen", lambda *a, **kw: completed)
    # Only POSIX executors can use descriptor-relative cleanup of credential-bearing configs.
    key = "fixture-key" if hasattr(os, "fwalk") else ""
    (tmp_path / "credential.json").write_text(json.dumps({"value": key}))
    output = tmp_path / "output"
    predictions = output / "predictions" / "model"
    predictions.mkdir(parents=True)
    row = {"id": "a", "data_abbr": "mmmu_pro", "success": True, "prediction": "A"}
    path = predictions / "mmmu_pro.jsonl"
    path.write_text(json.dumps(row))
    if oversized:
        with path.open("ab") as stream:
            stream.truncate(12 * 1024 * 1024 + 1)
    case = {"case_id": "a", "score": 1}
    (output / "unified_result.json").write_text(json.dumps({"cases": [case]}))
    spec = {
        "kind": "adaptor",
        "tool": {"revision": "a" * 40},
        "credential": {},
        "compilation": {
            "adaptor_revision": planning_runtime.ADAPTOR_REVISION,
            "config": {"subcommand": "llm_accuracy", "params": {}},
        },
        "case_contract": {
            "model_abbr": "model",
            "dataset_abbr": "mmmu_pro",
            "case_ids": ["a"],
            "sample_ids": {"a": "sample-a"},
        },
    }
    if observe_route:
        spec["route_target"] = "a" * 64
        monkeypatch.setattr(planning_runtime, "capture_tool_log", lambda *args: None)
    result = planning_runtime.execute(tmp_path, spec)
    assert result["tool_exit_code"] == 0 and result["diagnostic"] is None
    if observe_route:
        hook = (tmp_path / "config-compatibility" / "sitecustomize.py").read_text()
        compile(hook, "sitecustomize.py", "exec")
        infer, judge = hook.split("'llm_judging'):")
        assert "route_observer.install(" in infer and "install_predictions()" in infer
        assert "observe_evaluator(" in judge
        progress = json.loads((tmp_path / "progress.json").read_text())
        assert progress["route_observation"]["final"] is True
        if not oversized:
            assert progress["stages"] and progress["answer_observations"]
    (actual,) = result["unified_result"]["cases"]
    if oversized:
        assert result["native_files"] == []
        assert actual == case
    else:
        assert len(result["native_files"]) == 1
        assert actual["score"] == 1 and actual["observed_replies"][0]["kind"] == "answer"
