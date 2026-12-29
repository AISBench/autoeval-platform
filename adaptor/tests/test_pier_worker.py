"""Pier MiniSwe 控制端对显式 NO_PROXY HTTP 模型主机的校验测试。"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

WORKER_PATH = (
    Path(__file__).resolve().parents[1]
    / "docker"
    / "pier"
    / "pier_agent"
    / "controller"
    / "worker.py"
)


def _load_worker():
    modules = {}

    def module(name, **attrs):
        item = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(item, key, value)
        modules[name] = item
        return item

    class DockerEnvironment:
        pass

    module("minisweagent")
    module("minisweagent.agents")
    module("minisweagent.agents.default", AgentConfig=object, DefaultAgent=object)
    module("minisweagent.config", get_config_from_spec=lambda *_: {})
    module("minisweagent.environments")
    module("minisweagent.environments.docker", DockerEnvironment=DockerEnvironment)
    module(
        "minisweagent.models",
        get_model=lambda *_: None,
        get_model_class=lambda *_: object,
    )
    saved = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        spec = importlib.util.spec_from_file_location("pier_worker_under_test", WORKER_PATH)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        return worker
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def _model_env(monkeypatch, api_base, **extra):
    monkeypatch.setenv("OPENAI_API_BASE", api_base)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    for key, value in extra.items():
        monkeypatch.setenv(key, value)


def test_validate_model_allows_http_host_listed_in_no_proxy(monkeypatch):
    worker = _load_worker()
    _model_env(
        monkeypatch,
        "http://90.254.33.191:8000/v1",
        NO_PROXY="api.deepseek.com,90.254.33.191",
    )
    worker.validate_model("openai/deepseek-flash")


def test_validate_model_rejects_plain_http_public_host_without_no_proxy(monkeypatch):
    worker = _load_worker()
    _model_env(monkeypatch, "http://90.254.33.191:8000/v1", NO_PROXY="api.deepseek.com")
    with pytest.raises(ValueError, match="Plain HTTP is supported only for a local model"):
        worker.validate_model("openai/deepseek-flash")


def test_validate_model_accepts_https_public_host(monkeypatch):
    worker = _load_worker()
    _model_env(monkeypatch, "https://90.254.33.191:8443/v1")
    worker.validate_model("openai/deepseek-flash")
