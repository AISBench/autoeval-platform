from __future__ import annotations

import errno
import json
import multiprocessing
import os
import uuid
from types import SimpleNamespace

import pytest

from autoeval.planning import planning_worker
from autoeval.resources import planning_containers
from autoeval.resources.planning_containers import (
    PlanningContainerError,
    _atomic_update_config,
    ensure_planning_container,
    pinned_planning_binding,
    planning_container_identity_error,
    planning_container_name,
    prune_planning_container_bindings,
    remove_planning_container_binding,
)

IMAGE_ID = "sha256:" + "a" * 64
CONTAINER_ID = "b" * 64


class PlanningNode:
    def __init__(self, *, existing: dict | None = None):
        self.identity = existing
        self.commands: list[list[str]] = []

    def container_identity(self, reference):
        if self.identity is None:
            return None
        if reference in {self.identity["Id"], self.identity["Config"]["Labels"].get(
            "com.docker.compose.service"
        )}:
            return self.identity
        name_label = self.identity.get("Name")
        if reference == name_label or reference == str(name_label or "").lstrip("/"):
            return self.identity
        return None

    def run(self, argv, *, timeout=300):
        argv = list(argv)
        self.commands.append(argv)
        if argv[:2] == ["docker", "run"]:
            name = argv[argv.index("--name") + 1]
            image = argv[argv.index("--entrypoint") + 2]
            label = argv[argv.index("--label") + 1].split("=", 1)
            self.identity = {
                "Id": CONTAINER_ID,
                "Image": image,
                "Name": "/" + name,
                "State": {"Running": True, "Status": "running"},
                "Config": {"Labels": {label[0]: label[1]}},
            }
            return CONTAINER_ID + "\n"
        if argv[:3] == ["docker", "rm", "-f"]:
            if self.identity is not None:
                name_label = str(self.identity.get("Name") or "").lstrip("/")
                if not name_label or argv[-1] in {name_label, self.identity["Id"]}:
                    self.identity = None
            return ""
        if argv[:2] == ["docker", "start"]:
            if self.identity is not None:
                self.identity["State"]["Running"] = True
            return ""
        return ""


def _settings(path):
    return SimpleNamespace(planning_container_config=str(path))


def test_pinned_binding_reports_missing_and_identity_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    path = tmp_path / "planning-containers.json"
    settings = _settings(path)
    resource_id = uuid.uuid4()
    with pytest.raises(PlanningContainerError) as excinfo:
        pinned_planning_binding(settings, resource_id)
    assert excinfo.value.code == "planning_container_missing"
    assert "no pinned planning container" in str(excinfo.value)

    path.write_text(json.dumps({str(resource_id): {"container_id": CONTAINER_ID}}))
    with pytest.raises(PlanningContainerError) as excinfo:
        pinned_planning_binding(settings, resource_id)
    assert excinfo.value.code == "planning_container_missing"

    path.write_text(
        json.dumps(
            {
                str(resource_id): {
                    "container_id": CONTAINER_ID,
                    "image_id": IMAGE_ID,
                    "executors": {"aisbench": {"revision": "x"}},
                }
            }
        )
    )
    binding = pinned_planning_binding(settings, resource_id)
    assert binding == {"container_id": CONTAINER_ID, "image_id": IMAGE_ID}


def test_planning_container_identity_error_distinguishes_id_and_image():
    binding = {"container_id": CONTAINER_ID, "image_id": IMAGE_ID}
    assert planning_container_identity_error(
        binding, {"Id": CONTAINER_ID, "Image": IMAGE_ID, "State": {"Running": True}}
    ) is None
    missing = planning_container_identity_error(binding, None)
    assert missing is not None and missing.code == "planning_container_identity_mismatch"
    mismatch_id = planning_container_identity_error(
        binding,
        {"Id": "c" * 64, "Image": IMAGE_ID, "State": {"Running": True}},
    )
    assert mismatch_id is not None and mismatch_id.code == "planning_container_identity_mismatch"
    stopped = planning_container_identity_error(
        binding, {"Id": CONTAINER_ID, "Image": IMAGE_ID, "State": {"Running": False}}
    )
    assert stopped is not None and stopped.code == "planning_container_identity_mismatch"
    mismatch_image = planning_container_identity_error(
        binding,
        {"Id": CONTAINER_ID, "Image": "sha256:" + "d" * 64, "State": {"Running": True}},
    )
    assert mismatch_image is not None and mismatch_image.code == "planning_container_image_mismatch"


def test_ensure_planning_container_creates_and_keeps_other_entries(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_id = uuid.uuid4()
    stale_id = uuid.uuid4()
    active_other = uuid.uuid4()
    path = tmp_path / "planning-containers.json"
    path.write_text(
        json.dumps(
            {
                "aisbench_runtime": {"version": "v1"},
                str(stale_id): {"container_id": "e" * 64, "image_id": IMAGE_ID},
                str(active_other): {
                    "container_id": "f" * 64,
                    "image_id": IMAGE_ID,
                    "executors": {"aisbench": {"revision": "r"}},
                },
            },
            indent=2,
        )
    )
    node = PlanningNode()
    result = ensure_planning_container(
        node,
        _settings(path),
        resource_id,
        IMAGE_ID,
        active_resource_ids={str(resource_id), str(active_other)},
    )
    assert result["name"] == planning_container_name(resource_id)
    assert result["name"] == "autoeval-planning-" + resource_id.hex[:8]
    assert result["container_id"] == CONTAINER_ID
    assert result["image_id"] == IMAGE_ID
    assert result["registered"] is True
    assert result["created"] is True
    create = node.commands[0]
    assert create[:3] == ["docker", "run", "-d"]
    assert "--pull" in create and "never" in create
    assert create[create.index("--restart") + 1] == "unless-stopped"
    assert create[create.index("--network") + 1] == "host"
    assert create[create.index("--entrypoint") + 2] == IMAGE_ID

    saved = json.loads(path.read_text())
    assert saved["aisbench_runtime"] == {"version": "v1"}
    # 部署仅更新本资源，不能按启动时快照清理其他条目。
    assert str(stale_id) in saved
    assert saved[str(active_other)]["executors"] == {"aisbench": {"revision": "r"}}
    assert saved[str(resource_id)]["container_id"] == CONTAINER_ID
    assert saved[str(resource_id)]["image_id"] == IMAGE_ID
    assert remove_planning_container_binding(_settings(path), resource_id) is True
    assert str(resource_id) not in json.loads(path.read_text())


def test_out_of_order_deployments_do_not_prune_newer_binding(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_a = uuid.uuid4()
    resource_b = uuid.uuid4()
    path = tmp_path / "planning-containers.json"
    settings = _settings(path)
    # A 在只有 A 的时点开始部署；B 随后新增并先完成部署。
    result_b = ensure_planning_container(
        PlanningNode(), settings, resource_b, IMAGE_ID, active_resource_ids={str(resource_b)}
    )
    # A 最后用启动时的旧集合 {A} 完成登记，不能误删仍有效的 B。
    result_a = ensure_planning_container(
        PlanningNode(), settings, resource_a, IMAGE_ID, active_resource_ids={str(resource_a)}
    )
    assert result_a["registered"] and result_b["registered"]
    saved = json.loads(path.read_text())
    assert str(resource_a) in saved
    assert str(resource_b) in saved


def test_stale_binding_removal_requires_explicit_reconciliation(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    active = uuid.uuid4()
    stale = uuid.uuid4()
    path = tmp_path / "planning-containers.json"
    settings = _settings(path)
    ensure_planning_container(PlanningNode(), settings, active, IMAGE_ID)
    ensure_planning_container(PlanningNode(), settings, stale, IMAGE_ID)
    # 再用只有 active 的旧快照部署 active，仍不能删除 stale。
    ensure_planning_container(
        PlanningNode(), settings, active, IMAGE_ID, active_resource_ids={str(active)}
    )
    assert str(stale) in json.loads(path.read_text())
    # 只有独立对账流程显式确认失效后才删除指定条目。
    removed = prune_planning_container_bindings(settings, {str(stale)})
    assert removed == [str(stale)]
    saved = json.loads(path.read_text())
    assert str(active) in saved
    assert str(stale) not in saved


def _config_update_worker(path: str, index: int, ready) -> None:
    settings = SimpleNamespace(planning_container_config=path)
    if ready is not None:
        ready.wait()
    _atomic_update_config(
        settings,
        uuid.UUID(int=index + 1),
        container_id=f"{index + 1:064x}",
        image_id="sha256:" + "a" * 64,
    )


def _run_config_workers(path: str, indexes: list[int]) -> None:
    context = multiprocessing.get_context("fork")
    ready = context.Event()
    processes = [
        context.Process(target=_config_update_worker, args=(path, index, ready))
        for index in indexes
    ]
    for process in processes:
        process.start()
    ready.set()
    for process in processes:
        process.join(30)
        assert process.exitcode == 0


@pytest.mark.skipif(
    planning_containers.fcntl is None, reason="requires POSIX fcntl.flock"
)
def test_concurrent_first_creation_config_updates_keep_all_entries(tmp_path):
    path = tmp_path / "planning-containers.json"
    _run_config_workers(str(path), list(range(5)))
    saved = json.loads(path.read_text())
    assert len(saved) == 5
    assert (tmp_path / ".planning-containers.json.lock").exists()


@pytest.mark.skipif(
    planning_containers.fcntl is None, reason="requires POSIX fcntl.flock"
)
def test_concurrent_replace_updates_with_waiters_keep_all_entries(tmp_path):
    path = tmp_path / "planning-containers.json"
    settings = _settings(path)
    _atomic_update_config(
        settings,
        uuid.UUID(int=1),
        container_id=f"{1:064x}",
        image_id=IMAGE_ID,
    )
    lock_inode = (tmp_path / ".planning-containers.json.lock").stat().st_ino
    _run_config_workers(str(path), list(range(1, 6)))
    saved = json.loads(path.read_text())
    assert len(saved) == 6
    assert (tmp_path / ".planning-containers.json.lock").stat().st_ino == lock_inode


def test_ensure_planning_container_reuses_and_starts_existing_container(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_id = uuid.uuid4()
    name = planning_container_name(resource_id)
    existing = {
        "Id": CONTAINER_ID,
        "Image": IMAGE_ID,
        "Name": "/" + name,
        "State": {"Running": False, "Status": "exited"},
        "Config": {"Labels": {"autoeval.planning.resource_id": str(resource_id)}},
    }
    node = PlanningNode(existing=existing)
    path = tmp_path / "planning-containers.json"
    result = ensure_planning_container(node, _settings(path), resource_id, IMAGE_ID)
    assert result["created"] is False
    assert result["recreated"] is False
    assert result["registered"] is True
    assert any(cmd[:2] == ["docker", "start"] for cmd in node.commands)
    assert not any(cmd[:2] == ["docker", "run"] for cmd in node.commands)


def test_ensure_planning_container_recreates_existing_container_with_old_image(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_id = uuid.uuid4()
    name = planning_container_name(resource_id)
    old_image = "sha256:" + "c" * 64
    existing = {
        "Id": CONTAINER_ID,
        "Image": old_image,
        "Name": "/" + name,
        "State": {"Running": True, "Status": "running"},
        "Config": {"Labels": {"autoeval.planning.resource_id": str(resource_id)}},
    }
    node = PlanningNode(existing=existing)
    path = tmp_path / "planning-containers.json"
    path.write_text(
        json.dumps(
            {
                str(resource_id): {
                    "container_id": CONTAINER_ID,
                    "image_id": old_image,
                    "executors": {"aisbench": {"revision": "keep"}},
                }
            }
        )
    )
    result = ensure_planning_container(node, _settings(path), resource_id, IMAGE_ID)
    assert result["created"] is True
    assert result["recreated"] is True
    assert result["image_id"] == IMAGE_ID
    assert result["registered"] is True
    assert node.commands[0] == ["docker", "rm", "-f", name]
    create = node.commands[1]
    assert create[:2] == ["docker", "run"]
    assert create[create.index("--entrypoint") + 2] == IMAGE_ID
    saved = json.loads(path.read_text())
    assert saved[str(resource_id)]["image_id"] == IMAGE_ID
    assert saved[str(resource_id)]["executors"] == {"aisbench": {"revision": "keep"}}


def test_config_update_and_remove_fall_back_in_place_on_exdev(tmp_path, monkeypatch):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_id = uuid.uuid4()
    other_id = uuid.uuid4()
    path = tmp_path / "planning-containers.json"
    path.write_text(
        json.dumps(
            {
                "aisbench_runtime": {"version": "v1"},
                str(other_id): {"container_id": "e" * 64, "image_id": IMAGE_ID},
            }
        )
    )
    inode = path.stat().st_ino

    def raise_exdev(_src, _dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "replace", raise_exdev)
    _atomic_update_config(
        _settings(path),
        resource_id,
        container_id=CONTAINER_ID,
        image_id=IMAGE_ID,
    )
    updated = json.loads(path.read_text())
    assert updated[str(resource_id)] == {
        "container_id": CONTAINER_ID,
        "image_id": IMAGE_ID,
    }
    assert updated["aisbench_runtime"] == {"version": "v1"}
    assert path.stat().st_ino == inode
    assert not list(tmp_path.glob("*.tmp"))

    assert remove_planning_container_binding(_settings(path), other_id) is True
    after_remove = json.loads(path.read_text())
    assert str(other_id) not in after_remove
    assert str(resource_id) in after_remove
    assert path.stat().st_ino == inode
    assert not list(tmp_path.glob("*.tmp"))


def test_ensure_planning_container_surfaces_unwritable_config_without_losing_identity(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("AE_PLANNING_CONTAINER_CONFIG", raising=False)
    resource_id = uuid.uuid4()
    directory = tmp_path / "missing-parent"
    path = directory / "planning-containers.json"
    # 父路径是普通文件时原子写入必然失败（模拟只读挂载）。
    directory.write_text("not a directory")
    node = PlanningNode()
    result = ensure_planning_container(node, _settings(path), resource_id, IMAGE_ID)
    assert result["container_id"] == CONTAINER_ID
    assert result["image_id"] == IMAGE_ID
    assert result["registered"] is False
    assert result["registration_error"]


def test_preflight_blocking_problem_marks_result_and_dataset_checks():
    problem = PlanningContainerError(
        "planning_container_missing",
        "Selected SSH resource has no pinned planning container",
        {"resource_id": "res-1"},
    )
    item = {
        "dataset": "GPQA",
        "execution_template": {"image_id": "sha256:" + "a" * 64},
    }
    result = {
        "execution_ready": True,
        "planner_ready": True,
        "blocking_reasons": [],
        "blocking_details": [],
        "dataset_checks": [
            {
                "dataset": "GPQA",
                "blocking_reasons": [],
                "blocking_details": [],
            }
        ],
    }
    updated = planning_worker.apply_planning_container_problem(result, problem, item, "res-1")
    assert updated["execution_ready"] is False
    assert updated["planner_ready"] is False
    assert updated["blocking_reasons"] == ["planning_container_missing"]
    assert updated["blocking_details"][0]["code"] == "planning_container_missing"
    assert updated["dataset_checks"][0]["blocking_reasons"] == ["planning_container_missing"]
    assert updated["dataset_checks"][0]["blocking_details"][0]["title"] == "固定规划容器未登记"
