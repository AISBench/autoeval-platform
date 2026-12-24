"""远端未知状态与容器丢失的对账契约测试。"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from autoeval.infrastructure.config import Settings
from autoeval.planning.planning_transport import (
    IsolatedPlanningContainer,
    RecordedContainerMissing,
    container_network_args,
    template_with_network_defaults,
)


def adapter_without_container(expected=True):
    adapter = object.__new__(IsolatedPlanningContainer)
    adapter.container_id = "c" * 64
    adapter.image_id = "sha256:" + "a" * 64
    adapter.expected_container_id = "c" * 64 if expected else None
    adapter.host_output_path = None
    adapter.output_probe = False
    adapter.template = {"family": "aisbench"}
    adapter._inspect_owned = lambda: None
    return adapter


def test_container_network_args_default_to_node_dns():
    assert container_network_args({"family": "aisbench"}) == []
    assert container_network_args({"family": "pier"}) == []


def test_container_network_args_only_inject_explicit_config():
    template = {
        "family": "pier",
        "dns_servers": ["10.0.0.53"],
        "add_hosts": ["api.deepseek.com:10.0.0.8"],
    }
    assert container_network_args(template) == [
        "--dns",
        "10.0.0.53",
        "--add-host",
        "api.deepseek.com:10.0.0.8",
    ]


def test_container_network_args_reject_invalid_values():
    with pytest.raises(ValueError, match="Invalid DNS server"):
        container_network_args({"dns_servers": ["not-an-ip"]})
    with pytest.raises(ValueError, match="Invalid add-host mapping"):
        container_network_args({"add_hosts": ["api.deepseek.com"]})
    with pytest.raises(ValueError, match="Invalid add-host address"):
        container_network_args({"add_hosts": ["api.deepseek.com:bad"]})


def test_template_network_config_prefers_template_and_settings_are_explicit():
    template = {"family": "aisbench", "dns_servers": ["10.0.0.53"]}
    settings = Settings(
        _env_file=None,
        planning_dns_servers="1.1.1.1, 8.8.8.8",
        planning_add_hosts="gateway.internal:10.1.0.9",
    )
    merged = template_with_network_defaults(template, settings)
    assert merged["dns_servers"] == ["10.0.0.53"]
    assert merged["add_hosts"] == ["gateway.internal:10.1.0.9"]

    default_settings = Settings(_env_file=None)
    assert default_settings.planning_dns_servers == []
    assert default_settings.planning_add_hosts == []
    assert template_with_network_defaults({"family": "harbor"}, default_settings) == {
        "family": "harbor"
    }


@pytest.mark.asyncio
async def test_validate_reports_recorded_container_missing():
    with pytest.raises(RecordedContainerMissing):
        await adapter_without_container().validate({"kind": "framework_smoke"})


@pytest.mark.asyncio
async def test_validate_rejects_container_without_recorded_identity():
    with pytest.raises(ValueError, match="Owned task container is unavailable"):
        await adapter_without_container(expected=False).validate({"kind": "framework_smoke"})


@pytest.mark.skipif(sys.platform != "linux", reason="job_runtime 依赖 fcntl")
def test_job_runtime_reports_unknown_when_receipt_is_missing(tmp_path):
    runtime = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "autoeval"
        / "infrastructure"
        / "job_runtime.py"
    )
    environment = {**os.environ, "AE_JOB_ROOT": str(tmp_path / "jobs")}
    result = subprocess.run(
        [sys.executable, str(runtime), "status", str(uuid.uuid4())],
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    assert json.loads(result.stdout) == {"state": "unknown"}
