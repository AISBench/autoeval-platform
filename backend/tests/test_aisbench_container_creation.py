import uuid
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from autoeval.planning.output_mount import job_output_path, probe_output_path
from autoeval.planning.planning_transport import (
    IsolatedPlanningContainer,
    NodeEnvironmentUnavailable,
)


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize("writable", [False, True])
def test_preflight_and_job_create_with_writable_runner_directories(probe, writable):
    owner = uuid.uuid4()
    path = probe_output_path(owner) if probe else job_output_path(uuid.uuid4(), owner)
    image = "sha256:" + "a" * 64
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.owner, adapter.name, adapter.image_id = str(owner), f"autoeval-task-{owner}", image
    adapter.host_output_path, adapter.output_probe = path, probe
    adapter.template = {"family": "aisbench", "readonly_mounts": ["/data/dataset"]}
    adapter.control = Mock()
    adapter.control.connect.return_value = nullcontext(None)
    row = {
        "Id": "task",
        "State": {"Status": "created"},
        "Config": {"Env": ["AE_JOB_OUTPUT_DIR=" + path]},
        "Mounts": [{"Type": "bind", "Source": path, "Destination": path, "RW": True}],
    }
    adapter._find = Mock(side_effect=[None, row])
    adapter.control.command.side_effect = [
        image.encode(),
        b"2731:4082",
        b"/private/accounts",
        b"1622134824960",
        b"",
        b"",
        b"",
        b"" if writable else RuntimeError("Permission denied"),
        b"",
    ]
    if writable:
        assert adapter._ensure() == "task"
    else:
        with pytest.raises(NodeEnvironmentUnavailable, match="/benchmark/tmp"):
            adapter._ensure()
    commands = [call.args[1] for call in adapter.control.command.call_args_list]
    info = next(cmd for cmd in commands if cmd[:2] == ["docker", "info"])
    assert info == ["docker", "info", "--format", "{{.MemTotal}}"]
    create = next(cmd for cmd in commands if cmd[:2] == ["docker", "create"])
    assert create[create.index("--user") + 1] == "2731:4082"
    assert create[create.index("--tmpfs") + 1] == (
        "/benchmark/tmp:rw,nosuid,nodev,noexec,mode=0700,uid=2731,gid=4082"
    )
    assert create[create.index("--shm-size") + 1] == "202766853120"
    assert "BFCL_PROJECT_ROOT=/tmp/autoeval-bfcl" in create
    for db in ("passwd", "group"):
        assert f"type=bind,src=/private/accounts/{db},dst=/etc/{db},readonly" in create
    assert "pwd.getpwuid" in commands[6][-1] and "grp.getgrgid" in commands[6][-1]
    check = commands[7]
    assert check[:4] == ["docker", "exec", "task", "python3"]
    assert "os.chdir('/benchmark')" in check[-1] and "NamedTemporaryFile(dir='tmp'" in check[-1]
    compile(check[-1], "<scratch-check>", "exec")
    assert len(commands) == (9 if writable else 8)


def test_harbor_host_socket_container_mounts_account_database():
    owner = uuid.uuid4()
    path = job_output_path(uuid.uuid4(), owner)
    image = "sha256:" + "a" * 64
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.owner, adapter.name, adapter.image_id = str(owner), f"autoeval-task-{owner}", image
    adapter.host_output_path, adapter.output_probe = path, False
    adapter.template = {"family": "harbor", "readonly_mounts": [], "host_docker_socket": True}
    adapter.control = Mock()
    adapter.control.connect.return_value = nullcontext(None)
    row = {
        "Id": "task",
        "State": {"Status": "created"},
        "Config": {"Env": ["AE_JOB_OUTPUT_DIR=" + path]},
        "Mounts": [{"Type": "bind", "Source": path, "Destination": path, "RW": True}],
    }
    adapter._find = Mock(side_effect=[None, row])
    seen = []

    def command(client, argv, **kwargs):
        seen.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            return image.encode()
        if argv[:2] == ["test", "-S"]:
            return b""
        if argv[:2] == ["stat", "-c"]:
            return b"999\n"
        if "accounts" in argv or any("prepare" in str(arg) for arg in argv):
            return b"/private/accounts" if any("accounts" in str(arg) for arg in argv) else b"1001:1002"
        return b""

    adapter.control.command.side_effect = command
    assert adapter._ensure() == "task"
    create = next(cmd for cmd in seen if cmd[:2] == ["docker", "create"])
    assert create[create.index("--user") + 1] == "1001:1002"
    assert "--group-add" in create and create[create.index("--group-add") + 1] == "999"
    assert "--shm-size" not in create
    assert not any(cmd[:2] == ["docker", "info"] for cmd in seen)
    for db in ("passwd", "group"):
        assert f"type=bind,src=/private/accounts/{db},dst=/etc/{db},readonly" in create


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"1622134824960\n", 202766853120),
        (b"17179869184", 2 << 30),
        (b"4294967296", 1 << 30),
        (b"1", 1 << 30),
    ],
)
def test_aisbench_shm_size_uses_node_memory_with_floor(raw, expected):
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.control = Mock()
    adapter.control.command.return_value = raw
    assert adapter._aisbench_shm_size(object()) == expected
    argv = adapter.control.command.call_args.args[1]
    assert argv == ["docker", "info", "--format", "{{.MemTotal}}"]


@pytest.mark.parametrize(
    "effect",
    [
        RuntimeError("docker unavailable"),
        TimeoutError("docker info timed out"),
        b"",
        b"not-a-number",
        b"0",
        b"-1",
        b"\xff",
    ],
)
def test_aisbench_shm_size_rejects_unavailable_or_invalid_memory(effect):
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.control = Mock()
    if isinstance(effect, Exception):
        adapter.control.command.side_effect = effect
    else:
        adapter.control.command.return_value = effect
    with pytest.raises(NodeEnvironmentUnavailable, match="environment_memory_unavailable") as excinfo:
        adapter._aisbench_shm_size(object())
    if isinstance(effect, Exception):
        assert excinfo.value.__cause__ is effect


def test_account_preflight_identifies_host_dependency():
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.image_id = "sha256:" + "a" * 64
    adapter.control = Mock()
    adapter.control.command.side_effect = RuntimeError("missing executable")
    with pytest.raises(NodeEnvironmentUnavailable, match="SSH.* /usr/bin/python3"):
        adapter._account_mounts(None, "2731:4082", [])
