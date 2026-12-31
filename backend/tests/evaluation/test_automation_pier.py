"""Offline checks of the Pier bridge. No Pier install or API access."""

import hashlib
import json
import os
import runpy
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setitem(sys.modules, "pier.agents.base", SimpleNamespace(BaseAgent=object))
    script = Path(__file__).resolve().parents[2] / "src/autoeval_runtime/automation_pier.py"
    return runpy.run_path(str(script))


def seal(folder, trial):
    events = [
        {
            "kind": "model_response",
            "response": {
                "id": "one",
                "usage": {"prompt_tokens": 0, "completion_tokens": 12},
            },
        },
        {"kind": "frozen"},
    ]
    raw = b"".join(
        json.dumps(dict(event, sequence=i, trial_id=trial)).encode() + b"\n"
        for i, event in enumerate(events, 1)
    )
    (folder / "events.jsonl").write_bytes(raw)
    (folder / "completion.json").write_text(
        json.dumps(
            {
                "trial_id": trial,
                "last_event_sequence": 2,
                "model": "deepseek-flash",
                "termination": "completed",
                "files": {"events.jsonl": hashlib.sha256(raw).hexdigest()},
            }
        )
    )


def test_accepted_usage_requires_sealed_identity(bridge, tmp_path):
    trial = str(uuid4())
    seal(tmp_path, trial)
    assert bridge["usage"](tmp_path, trial) == (0, 12)
    with pytest.raises(ValueError):
        bridge["usage"](tmp_path, str(uuid4()))
    (tmp_path / "events.jsonl").write_bytes(b"")
    with pytest.raises(ValueError):
        bridge["usage"](tmp_path, trial)


@pytest.mark.parametrize("failure", [False, True])
async def test_pier_worker_one_shot(bridge, tmp_path, monkeypatch, failure):
    agent = bridge["AutomationBenchOfficialAgent"]()
    trial = uuid4()
    agent.logs_dir = tmp_path
    context = SimpleNamespace()
    seal(tmp_path, str(trial))
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as stream:
        stream.write(b"offline-placeholder")
    monkeypatch.setenv("AE_PIER_KEY_FD", str(reader))
    # Windows runners have no /tmp. The real worker uses the private Linux /tmp.
    temp = bridge["tempfile"]
    create = temp.NamedTemporaryFile
    monkeypatch.setattr(temp, "NamedTemporaryFile", lambda **kw: create(dir=tmp_path))
    env = SimpleNamespace(
        upload_file=AsyncMock(),
        exec=AsyncMock(
            side_effect=[SimpleNamespace(return_code=int(failure)), SimpleNamespace(return_code=0)]
        ),
    )

    class Trial:
        _agent = agent
        result = SimpleNamespace(id=trial)

        async def _execute_agent(self):
            await self._agent.run("unused", env, context)

    bridge["bind_trial"](Trial)
    if failure:
        with pytest.raises(RuntimeError, match="did not complete"):
            await Trial()._execute_agent()
    else:
        await Trial()._execute_agent()
        assert (context.n_input_tokens, context.n_output_tokens) == (0, 12)
    assert "AE_PIER_KEY_FD" not in os.environ
    assert "offline-placeholder" not in str(env.exec.await_args_list)
    start, stop = env.exec.await_args_list
    args = shlex.split(start.args[0])
    assert args[args.index("--trial-id") + 1] == str(trial)
    assert "automationbench_adapter stop" in stop.args[0]
    assert start.kwargs["env"]["AE_ACCEPTANCE_MAX_REQUESTS"] == "32"
    config = json.loads(args[-1])
    assert config["base_url"] == "https://api.deepseek.com"
    assert config["sampling_args"]["extra_body"]["max_tokens"] == 8192
    assert not env.upload_file.await_args.args[0].exists()


def _official_params(tmp_path):
    return {
        "api_base": "https://api.example.org/v1",
        "model_names": ["flash"],
        "agent_env": {
            "AE_AUTOMATION_MAX_REQUESTS": "28",
            "AE_AUTOMATION_MAX_OUTPUT_TOKENS": "8192",
        },
        "task_names": ["sample"],
        "path": str(tmp_path),
    }


@pytest.mark.parametrize(
    "override",
    [
        {"max_retries": 1},
        {"n_attempts": 2},
        {"api_base": "http://example.org"},
        {"api_base": "https://user@example.org"},
        {"environment_env": {"PYTHONPATH": "/other"}},
        {"agent_env": {"AE_AUTOMATION_MAX_OUTPUT_TOKENS": "65537"}},
        {"agent_env": {"AE_AUTOMATION_MAX_OUTPUT_TOKENS": "0"}},
        {"agent_env": {"AE_AUTOMATION_MAX_REQUESTS": "33"}},
        {"agent_env": {"AE_AUTOMATION_MAX_REQUESTS": "0"}},
        {"agent_env": {"OPENAI_API_BASE": "https://other.example.org"}},
    ],
)
def test_official_config_rejects_untrusted_overrides(tmp_path, override):
    from autoeval_runtime import planning_runtime as rt

    with pytest.raises(rt.AutomationSamplingMismatch):
        rt.automation_pier_settings({**_official_params(tmp_path), **override})


def test_official_runtime_freezes_selection_and_reuses_image(tmp_path, monkeypatch):
    from autoeval.planning.planning_transport import runtime_files
    from autoeval_runtime import planning_runtime as rt

    assert "automation_pier.py" in runtime_files()
    params = _official_params(tmp_path)
    folder = tmp_path / "sample"
    folder.mkdir()
    toml = '[task]\nname = "automationbench/sample"\n[environment]\ncpus = 1\n'
    (folder / "task.toml").write_text(toml)
    for file in (
        "tests/test.sh",
        "tests/evaluation_input.json",
        "environment/runtime_input.json",
        "environment/official_record.json",
    ):
        path = folder / file
        path.parent.mkdir(exist_ok=True)
        path.touch()
    dockerfile = folder / "environment/Dockerfile"
    dockerfile.write_text(
        "FROM worker:local\nCOPY runtime_input.json official_record.json /opt/task/\nWORKDIR /opt/task\n"
    )
    with pytest.raises(ValueError, match="selection"):
        rt.automation_pier_tasks(params, ["other"])
    monkeypatch.setenv("AE_PIER_TASK_IMAGE", "unexpected:tag")
    with pytest.raises(ValueError, match="frozen template"):
        rt.automation_pier_tasks(params, ["sample"])
    monkeypatch.setenv("AE_PIER_TASK_IMAGE", "worker:local")
    import shutil

    other = shutil.copytree(folder, tmp_path / "second")
    (other / "task.toml").write_text(toml.replace("/sample", "/second"))
    params["task_names"] = ["sample", "second"]
    for ids in (["sample"], ["sample", "sample"], ["sample", "unknown"]):
        with pytest.raises(ValueError, match="selection"):
            rt.automation_pier_tasks(params, ids)
    with pytest.raises(ValueError, match="selection"):
        rt.automation_pier_tasks({**params, "task_names": ["sample"] * 2}, ["sample"] * 2)
    calls = []
    monkeypatch.setattr(rt.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    env = {}
    command = rt.configure_automation_pier(
        params,
        {"case_ids": ["second", "sample"]},
        tmp_path / "secret",
        env,
        tmp_path,
        ["autoeval-adaptor", "--config", "private", "--local", "--python", "/pier/python"],
    )
    assert "AutomationBenchOfficialAgent" in command[2]
    assert command[3:] == ["--config", "private", "--local", "--python", "/pier/python"]
    assert params["task_names"] == ["second", "sample"]
    assert calls == [["docker", "image", "inspect", "worker:local"]] * 2
    assert env["AE_ACCEPTANCE_MAX_REQUESTS"] == "28"
    assert env["AE_ACCEPTANCE_MODEL"] == "flash"
    assert env["AE_ACCEPTANCE_API_BASE"] == "https://api.example.org/v1"
    assert "bind_trial" in (tmp_path / "sitecustomize.py").read_text()
    assert (folder / "task.toml").read_text() == toml
    assert (
        'docker_image = "worker:local"' in (Path(params["path"]) / "sample/task.toml").read_text()
    )
    dockerfile.write_text("FROM other\nRUN false\n")
    with pytest.raises(ValueError, match="image"):
        rt.automation_pier_tasks(_official_params(tmp_path), ["sample"])


@pytest.mark.parametrize("output_limit", [None, "8192", "32768", "65536"])
async def test_official_web_worker_private_input(bridge, tmp_path, monkeypatch, output_limit):
    from autoeval_runtime.planning_runtime import automation_pier_settings

    agent = bridge["AutomationBenchOfficialAgent"]()
    agent.logs_dir = tmp_path
    agent.trial_id = str(uuid4())
    agent._parsed_model_name = "deepseek-flash"
    seal(tmp_path, agent.trial_id)
    secret = tmp_path / "private.json"
    secret.write_text(json.dumps({"value": "offline-placeholder"}))
    for name, value in bridge["ENV"].items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AE_PIER_CREDENTIAL_FILE", str(secret))
    monkeypatch.setenv("AE_ACCEPTANCE_API_BASE", "https://api.example.org/v1")
    params = _official_params(tmp_path)
    params["model_names"] = ["deepseek-flash"]
    if output_limit is None:
        params["agent_env"].pop("AE_AUTOMATION_MAX_OUTPUT_TOKENS")
    else:
        params["agent_env"]["AE_AUTOMATION_MAX_OUTPUT_TOKENS"] = output_limit
    for key in ("AE_ACCEPTANCE_MAX_REQUESTS", "AE_ACCEPTANCE_MAX_OUTPUT_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in automation_pier_settings(params).items():
        monkeypatch.setenv(key, value)
    temp = bridge["tempfile"]
    create = temp.NamedTemporaryFile
    monkeypatch.setattr(temp, "NamedTemporaryFile", lambda **kw: create(dir=tmp_path))
    env = SimpleNamespace(
        environment_dir=tmp_path,
        capabilities=SimpleNamespace(mounted=True),
        upload_file=AsyncMock(),
        exec=AsyncMock(return_value=SimpleNamespace(return_code=0)),
    )
    await agent.setup(env)
    await agent.run("unused", env, SimpleNamespace())
    assert [c.args[1] for c in env.upload_file.await_args_list[:2]] == [
        "/opt/task/runtime_input.json",
        "/opt/task/official_record.json",
    ]
    start = env.exec.await_args_list[-2]
    assert "offline-placeholder" not in str(env.exec.await_args_list)
    assert start.kwargs["env"]["AE_ACCEPTANCE_MAX_REQUESTS"] == "28"
    assert "https://api.example.org/v1" in start.args[0]
    expected = int(output_limit or "8192")
    assert start.kwargs["env"]["AE_ACCEPTANCE_MAX_OUTPUT_TOKENS"] == str(expected)
    sampling = json.loads(shlex.split(start.args[0])[-1])["sampling_args"]
    assert sampling["max_tokens"] == sampling["extra_body"]["max_tokens"] == expected
    assert sampling["extra_body"]["reasoning_effort"] == "high"
    assert sampling["extra_body"]["thinking"] == {"type": "enabled"}
    assert not env.upload_file.await_args.args[0].exists()



def test_pier_job_timeout_needs_matching_terminal_evidence(tmp_path):
    from autoeval_runtime import planning_runtime as rt

    result = tmp_path / "adaptor_result.json"
    native = {"status": "timeout", "exit_code": 124, "subcommand": "pier_agent"}
    for change, code in [
        ({"status": "failed"}, 124),
        ({"exit_code": 1}, 124),
        ({"subcommand": "harbor_agent"}, 124),
        ({}, 1),
    ]:
        result.write_text(json.dumps(native | change))
        with pytest.raises(ValueError) as error:
            rt.read_job_result(tmp_path, "", "pier_agent", code)
        assert rt.controlled_failure_reason({}, error.value) == "native_unified_result_missing_or_ambiguous"
    with pytest.raises(rt.AdaptorTimeout) as error:
        rt.read_job_result(tmp_path, "", "pier_agent", 124)
    assert rt.controlled_failure_reason({}, error.value) == "adaptor_timeout"
    partial = {"cases": [{"score": 0}]}
    (tmp_path / "unified_result.json").write_text(json.dumps(partial))
    assert rt.read_job_result(tmp_path, "", "pier_agent", 124)[0] == partial
