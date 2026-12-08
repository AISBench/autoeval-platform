"""Model-free SSH acceptance for output retention on a provisioned disposable test node."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.secrets import FileSecretStore
from autoeval.planning.output_mount import (
    host_command,
    job_output_path,
    matches_mount,
    probe_output_path,
)
from autoeval.planning.planning_transport import (
    IsolatedPlanningContainer,
    NodeEnvironmentUnavailable,
)
from autoeval.resources.ssh_executor import SSHConnection
from autoeval_runtime import performance_adapter, planning_runtime


def test_output_paths_and_mount_identity():
    run, child = uuid4(), uuid4()
    path = job_output_path(run, child)
    assert path != job_output_path(run, uuid4())
    assert path != job_output_path(uuid4(), child)
    row = {
        "Config": {"Env": ["AE_JOB_OUTPUT_DIR=" + path]},
        "Mounts": [{"Destination": path, "Type": "bind", "Source": path, "RW": True}],
    }
    assert matches_mount(row, path)
    row["Mounts"][0]["Source"] += "-other"
    assert not matches_mount(row, path)
    with pytest.raises(ValueError):
        host_command(path, "remove-probe")


# The native executable is the fixture. The deployed runtime still builds the tool
# command, passes its work directory, handles cancellation and records its exit.
FIXED_TOOL = """#!/usr/bin/env python3
import json, pathlib, subprocess, sys, time
if '--config' in sys.argv:
    config = json.loads(pathlib.Path(sys.argv[-1]).read_text())
    output = pathlib.Path(config['params']['work_dir'])
    harbor = config['subcommand'] == 'harbor_agent'
else:
    output = pathlib.Path(sys.argv[sys.argv.index('--work-dir') + 1])
    harbor = False
out = output / 'native' / 'nested'
out.mkdir(parents=True)
(out / 'observed.txt').write_text('fixed output')
(out / 'sample.bin').write_bytes(bytes(range(256)) * 513)
if harbor:
    subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--mount',
                    'type=bind,src=' + str(output) + ',dst=/trial', TRIAL_IMAGE,
                    '/bin/sh', '-c', 'printf trial > /trial/native/nested/harbor.txt'], check=True)
    time.sleep(120)
elif '--work-dir' in sys.argv:
    sys.exit(17)
else:
    (output / 'unified_result.json').write_text('{"cases":[]}')
"""

FIXED_RUNTIME = """
native_execute = execute


def execute(folder, spec):
    global verify_tool, installed_revision
    verify_tool = lambda spec: None
    installed_revision = lambda dist: ADAPTOR_REVISION
    executable = folder / 'autoeval-adaptor'
    executable.write_text(FIXED_TOOL)
    executable.chmod(0o700)
    os.environ['PATH'] = str(folder) + os.pathsep + os.environ['PATH']
    arguments = performance_adapter.arguments
    def fixture_arguments(params, directory):
        command = arguments(params, directory)
        return [sys.executable, str(executable), *command[command.index('--work-dir'):]]
    performance_adapter.arguments = fixture_arguments
    return native_execute(folder, spec)
"""

DIGESTS = """
import hashlib,json,pathlib,sys
root = pathlib.Path(sys.argv[1])
print(json.dumps({str(f.relative_to(root)):hashlib.sha256(f.read_bytes()).hexdigest()
                  for f in sorted(root.rglob('*')) if f.is_file()}))
"""


def node_connection(owner):
    config = os.getenv("AE_OUTPUT_SSH_FIXTURE")
    if not config:
        pytest.skip("Requires a disposable SSH Docker node with a provisioned output root")
    data = json.loads(Path(config).read_text(encoding="utf8"))
    fields = dict(data["connection"])
    key = FileSecretStore(get_settings().secret_store_path).get(fields.pop("credential_ref"))
    connection = SSHConnection(**fields, owner_id=owner, credential=key)
    return data, connection


async def test_ssh_preflight_cleanup_and_unclaimed_directory():
    owner = uuid4()
    data, connection = node_connection(owner)
    probe = IsolatedPlanningContainer(
        connection, owner, {"family": "aisbench", "image_id": data["image_id"]}
    )
    probe.host_output_path = probe_output_path(owner)
    probe.output_probe = True
    try:
        await probe.ensure()
    finally:
        assert await probe.remove()
    with probe.control.connect() as client:
        probe.control.command(client, ["test", "!", "-e", probe.host_output_path])

    path = job_output_path(uuid4(), owner)
    adapter = IsolatedPlanningContainer(connection, owner, probe.template)
    adapter.host_output_path = path
    with adapter.control.connect() as client:
        adapter.control.command(client, ["mkdir", "-p", "-m", "700", path])
    with pytest.raises(NodeEnvironmentUnavailable, match="output_directory_ownership_conflict"):
        await adapter.ensure()
    with adapter.control.connect() as client:
        assert adapter._find(client) is None


async def test_ssh_retry_preserves_previous_attempt_in_same_run():
    run = uuid4()
    attempts = {}
    for label in ("initial", "retry"):
        owner = uuid4()
        data, connection = node_connection(owner)
        adapter = IsolatedPlanningContainer(
            connection, owner, {"family": "aisbench", "image_id": data["image_id"]}
        )
        adapter.host_output_path = job_output_path(run, owner)
        try:
            container = await adapter.ensure()
            await asyncio.to_thread(
                adapter.command,
                [
                    "exec",
                    container,
                    "python3",
                    "-c",
                    (
                        "from pathlib import Path; import os,sys; "
                        "(Path(os.environ['AE_JOB_OUTPUT_DIR']) / 'attempt.txt').write_text(sys.argv[1])"
                    ),
                    label,
                ],
            )
        finally:
            assert await adapter.remove()
        attempts[adapter.host_output_path] = label
    assert len(attempts) == 2
    with adapter.control.connect() as client:
        for path, label in attempts.items():
            assert adapter.control.command(client, ["cat", path + "/attempt.txt"]).decode() == label


@pytest.mark.parametrize("family", ["aisbench", "harbor", "performance"])
async def test_ssh_files_after_container_removal(family):
    run, child = uuid4(), uuid4()
    data, connection = node_connection(child)
    template = {
        "family": "harbor" if family == "harbor" else "aisbench",
        "image_id": data["image_id"],
    }
    if family == "harbor":
        template.update(rootless_docker_helper=data["harbor_helper"], shared_trial_workdir=True)
    path = job_output_path(run, child)

    def connect():
        adapter = IsolatedPlanningContainer(connection, child, template)
        fixture_tool = FIXED_TOOL.replace("TRIAL_IMAGE", repr(data.get("trial_image", "")))
        adapter.files["planning_runtime.py"] += (
            "\nFIXED_TOOL = " + repr(fixture_tool) + "\n" + FIXED_RUNTIME
        ).encode()
        adapter.host_output_path = path
        return adapter

    adapter = connect()
    try:
        container = await adapter.ensure()
        subcommand = {
            "aisbench": "llm_accuracy",
            "harbor": "harbor_agent",
            "performance": "llm_perf",
        }[family]
        params = {"ais_bench_root": "/tmp"}
        revision = planning_runtime.ADAPTOR_REVISION
        if family == "performance":
            params.update(
                kind="inference",
                url="https://unused.invalid",
                model="fixture",
                tokenizer_path="/tmp",
                max_output_tokens=1,
                concurrency=1,
                requests=1,
                input_tokens=1,
            )
            revision = performance_adapter.adapter_digest()
        spec = {
            "kind": "adaptor",
            "credential": "fixture-only",
            "tool": {},
            "compilation": {
                "adaptor_revision": revision,
                "config": {"subcommand": subcommand, "params": params},
            },
        }
        job = await adapter.submit(spec, str(child))
        async with asyncio.timeout(45):
            while True:
                observed = await adapter.status(job)
                if family == "harbor":
                    with adapter.control.connect() as client:
                        done = (
                            adapter.control.command(
                                client,
                                [
                                    "/usr/bin/python3",
                                    "-c",
                                    "import pathlib,sys;print(pathlib.Path(sys.argv[1]).exists())",
                                    path + "/native/nested/harbor.txt",
                                ],
                            ).strip()
                            == b"True"
                        )
                    if done:
                        break
                if observed.state in {"failed", "succeeded", "cancelled"}:
                    assert observed.state == ("failed" if family == "performance" else "succeeded")
                    break
                await asyncio.sleep(0.2)
        recovered = connect()
        recovered.expected_container_id = container
        assert await recovered.ensure() == container
        before = json.loads(
            await asyncio.to_thread(
                adapter.command,
                [
                    "exec",
                    container,
                    "python3",
                    "-c",
                    DIGESTS,
                    path,
                ],
            )
        )
        assert (
            before["native/nested/sample.bin"]
            == hashlib.sha256(bytes(range(256)) * 513).hexdigest()
        )
        if family == "harbor":
            assert before["native/nested/harbor.txt"] == hashlib.sha256(b"trial").hexdigest()
            await adapter.cancel(job, "cancel-fixture")
            assert (await adapter.status(job)).state == "cancelled"
        else:
            result = (await adapter.collect(job))["result"]
            assert result["tool_exit_code"] == (17 if family == "performance" else 0)
            if family == "aisbench":
                archived = {entry["path"]: entry for entry in result["job_outputs"]}
                assert archived["output/native/nested/observed.txt"]["content"] == "fixed output"
                assert archived["output/native/nested/sample.bin"]["state"] == "binary"
    finally:
        assert await adapter.remove()
    assert await recovered.remove()
    with adapter.control.connect() as client:
        assert adapter._find(client) is None
        after = json.loads(
            adapter.control.command(client, ["/usr/bin/python3", "-c", DIGESTS, path])
        )
        assert after == before
