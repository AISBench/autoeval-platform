import uuid
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from autoeval.planning.output_mount import job_output_path, probe_output_path
from autoeval.planning.planning_transport import IsolatedPlanningContainer


@pytest.mark.parametrize("probe", [False, True])
def test_preflight_and_job_create_with_resolvable_user_and_writable_bfcl_root(probe):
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
        b"",
        b"",
        b"",
        b"",
    ]
    assert adapter._ensure() == "task"
    commands = [call.args[1] for call in adapter.control.command.call_args_list]
    create = next(cmd for cmd in commands if cmd[:2] == ["docker", "create"])
    assert create[create.index("--user") + 1] == "2731:4082"
    assert "BFCL_PROJECT_ROOT=/tmp/autoeval-bfcl" in create
    for db in ("passwd", "group"):
        assert f"type=bind,src=/private/accounts/{db},dst=/etc/{db},readonly" in create
    assert any("pwd.getpwuid" in arg and "grp.getgrgid" in arg for arg in commands[-2])
