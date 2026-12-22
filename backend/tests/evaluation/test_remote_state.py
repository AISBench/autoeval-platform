"""远端未知状态与容器丢失的对账契约测试。"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from autoeval.planning.planning_transport import (
    IsolatedPlanningContainer,
    RecordedContainerMissing,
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
