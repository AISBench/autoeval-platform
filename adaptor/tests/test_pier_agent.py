import re
from pathlib import Path

import pytest
from autoeval_adaptor.errors import ConfigError
from autoeval_adaptor.registry import get_adapter


def _tasks(tmp_path):
    task = tmp_path / "tasks" / "abs-module-cache-flags"
    task.mkdir(parents=True)
    (task / "task.toml").write_text("[task]\n", encoding="utf-8")
    return task


def _params(tmp_path, **extra):
    params = {
        "abbr": "deepswe-model",
        "path": str(tmp_path / "tasks"),
        "model_names": ["deepseek-flash"],
        "api_base": "http://127.0.0.1:8080/v1",
        "n_concurrent": 2,
        "work_dir": str(tmp_path / "run"),
    }
    params.update(extra)
    return params


def _value(command, flag):
    return command[command.index(flag) + 1]


def test_prepare_builds_pier_run_command(tmp_path):
    _tasks(tmp_path)
    prepared = get_adapter("pier", "pier_agent").prepare(_params(tmp_path))

    command = prepared.command
    assert command[0] == "/opt/venvs/pier/bin/pier"
    assert command[1] == "run"
    assert _value(command, "-p") == str(tmp_path / "tasks")
    assert _value(command, "--env") == "docker"
    assert _value(command, "--agent-import-path") == "local_pier_agent:ControllerMiniSwe"
    assert _value(command, "--model") == "openai/deepseek-flash"
    assert _value(command, "--job-name") == "pier_deepswe-model"
    assert _value(command, "--n-concurrent") == "2"
    assert _value(command, "--n-attempts") == "1"
    assert _value(command, "--max-retries") == "0"
    assert "--no-force-build" in command
    assert "--no-delete" in command
    assert command[-1] == "-y"

    jobs_dir = _value(command, "--jobs-dir")
    assert jobs_dir.startswith(str(tmp_path / "run"))
    stamp = Path(jobs_dir).parent.name
    assert re.fullmatch(r"\d{8}_\d{6}", stamp)
    assert Path(jobs_dir).name == "jobs"
    assert prepared.summary["job_name"] == "pier_deepswe-model"
    assert prepared.python_executable == "/opt/venvs/pier/bin/python"
    assert prepared.cwd == "/opt/pier-controller"


def test_model_with_slash_keeps_openai_prefix(tmp_path):
    _tasks(tmp_path)
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, model_names=["Qwen/Qwen3-32B"])
    )
    assert _value(prepared.command, "--model") == "openai/Qwen/Qwen3-32B"

    prefixed = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, model_names=["openai/Qwen/Qwen3-32B"])
    )
    assert _value(prefixed.command, "--model") == "openai/Qwen/Qwen3-32B"


def test_single_task_name_narrows_task_path(tmp_path):
    _tasks(tmp_path)
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, task_names=["abs-module-cache-flags"])
    )
    assert _value(prepared.command, "-p").endswith("abs-module-cache-flags")


def test_multiple_task_names_use_include_filter(tmp_path):
    _tasks(tmp_path)
    other = tmp_path / "tasks" / "other"
    other.mkdir()
    (other / "task.toml").write_text("[task]\n", encoding="utf-8")
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, task_names=["abs-module-cache-flags", "other"])
    )

    command = prepared.command
    assert _value(command, "-p") == str(tmp_path / "tasks")
    include = [
        command[index + 1]
        for index, token in enumerate(command)
        if token == "--include-task-name"
    ]
    assert include == ["abs-module-cache-flags", "other"]
    assert prepared.preflight_context["pier"]["task_names"] == [
        "abs-module-cache-flags",
        "other",
    ]


def test_missing_task_name_is_rejected(tmp_path):
    _tasks(tmp_path)
    with pytest.raises(ConfigError, match="任务目录不存在"):
        get_adapter("pier", "pier_agent").prepare(
            _params(tmp_path, task_names=["abs-module-cache-flags", "missing"])
        )


def test_model_names_require_exactly_one(tmp_path):
    _tasks(tmp_path)
    with pytest.raises(ConfigError, match="恰好一个模型名"):
        get_adapter("pier", "pier_agent").prepare(
            _params(tmp_path, model_names=["a", "b"])
        )


def test_proxy_is_stripped_and_bypass_kept(tmp_path, monkeypatch):
    _tasks(tmp_path)
    monkeypatch.setenv("HTTP_PROXY", "http://179.181.1.2:8899")
    monkeypatch.setenv("HTTPS_PROXY", "http://179.181.1.2:8899")
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, api_base="http://10.0.0.8:8000/v1", api_key="secret-key")
    )

    assert "HTTP_PROXY" not in prepared.env
    assert "HTTPS_PROXY" not in prepared.env
    assert "10.0.0.8" in prepared.env["NO_PROXY"]
    assert prepared.env["OPENAI_API_BASE"] == "http://10.0.0.8:8000/v1"
    assert prepared.env["OPENAI_API_KEY"] == "secret-key"
    assert prepared.env["MINI_VENV"] == "/opt/venvs/mini-swe-agent"
    assert "secret-key" not in " ".join(prepared.command)


def test_public_http_model_requires_explicit_allow_host(tmp_path):
    _tasks(tmp_path)
    with pytest.raises(ConfigError, match="已显式允许的模型主机"):
        get_adapter("pier", "pier_agent").prepare(
            _params(tmp_path, api_base="http://90.254.33.191:8000/v1")
        )


def test_public_http_model_allowed_by_extra_allowed_hosts(tmp_path):
    _tasks(tmp_path)
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(
            tmp_path,
            api_base="http://90.254.33.191:8000/v1",
            extra_allowed_hosts=["https://90.254.33.191:9443"],
        )
    )
    assert prepared.env["OPENAI_API_BASE"] == "http://90.254.33.191:8000/v1"
    assert "90.254.33.191" in prepared.env["NO_PROXY"]


def test_explicit_agent_env_proxy_is_kept(tmp_path, monkeypatch):
    _tasks(tmp_path)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    prepared = get_adapter("pier", "pier_agent").prepare(
        _params(tmp_path, agent_env={"HTTP_PROXY": "http://127.0.0.1:7890"})
    )
    assert prepared.env["HTTP_PROXY"] == "http://127.0.0.1:7890"


def test_preflight_reports_task_directory(tmp_path):
    _tasks(tmp_path)
    adapter = get_adapter("pier", "pier_agent")
    prepared = adapter.prepare(_params(tmp_path))
    report = adapter.preflight(prepared)
    assert report.ok
    assert any(check.name == "DeepSWE 任务目录" for check in report.checks)
