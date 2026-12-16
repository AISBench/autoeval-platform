"""Pier（pier/pier_agent）标准输入编译契约。"""

import json
import uuid
from types import SimpleNamespace

import pytest

from autoeval.catalog.adaptor_versions import PIER_ADAPTOR
from autoeval.catalog.standard_compilation import (
    compile_config,
    discover,
    validate_config,
)
from autoeval.catalog.standard_inputs import Bundle, CompileInput

STANDARD = {
    "tool": "pier",
    "subcommand": "pier_agent",
    "params": {
        "path": "/data/pier/tasks",
        "n_concurrent": 1,
        "n_attempts": 1,
        "max_retries": 0,
        "timeout": 21600,
    },
}


def _bundle(standard=None):
    raw = json.dumps(standard or STANDARD)
    return Bundle(
        revision="87ce00512fd838cc6e6cd279d6e3a8fe45401463",
        files={"Fixture/DeepSWE/standard_config.json": raw},
    )


def _target():
    return SimpleNamespace(
        id=uuid.uuid4(), remote_model="deepswe-model", base_url="https://example.com/v1"
    )


def _body(**extra):
    values = {
        "model_id": uuid.uuid4(),
        "input_policy": "repository",
        "template": {},
        "task_path": "/data/pier/tasks",
    }
    values.update(extra)
    return CompileInput(**values)


def test_discover_accepts_pier_subcommand_for_deepswe():
    entry = discover(_bundle())[0]
    assert entry["benchmark"] == "DeepSWE"
    assert entry["subcommand"] == "pier_agent"
    assert entry["mapping"]["subcommand"] == "harbor_agent"


def test_discover_rejects_unknown_subcommand():
    standard = {**STANDARD, "subcommand": "harbor_agent"}
    with pytest.raises(ValueError, match="tool/subcommand/params"):
        discover(_bundle(standard))


def test_discover_rejects_tool_subcommand_mismatch():
    standard = {**STANDARD, "tool": "ais_bench"}
    with pytest.raises(ValueError, match="tool/subcommand/params"):
        discover(_bundle(standard))


def test_compile_pier_config_keeps_tool_identity_and_path():
    entry = discover(_bundle())[0]
    result = compile_config(entry, _body(), _target())

    config = result["config"]
    assert config["tool"] == "pier"
    assert config["subcommand"] == "pier_agent"
    assert config["params"]["path"] == "/data/pier/tasks"
    assert config["params"]["model_names"] == ["deepswe-model"]
    assert config["params"]["api_base"] == "https://example.com/v1"
    assert "ais_bench_root" not in config["params"]
    assert result["adaptor_revision"] == PIER_ADAPTOR
    assert "tool_root_missing" not in result["blocking_reasons"]
    assert result["input_ready"] is True


def test_compile_pier_requires_task_path():
    standard = {
        "tool": "pier",
        "subcommand": "pier_agent",
        "params": {"n_concurrent": 1, "n_attempts": 1, "max_retries": 0},
    }
    entry = discover(_bundle(standard))[0]
    result = compile_config(entry, _body(task_path=None), _target())
    assert "task_path_missing" in result["blocking_reasons"]
    assert result["input_ready"] is False


def test_validate_config_rejects_cross_tool_subcommand():
    with pytest.raises(ValueError, match="tool/subcommand/params"):
        validate_config(
            {"tool": "pier", "subcommand": "harbor_agent", "params": {}}
        )
    validate_config({"tool": "pier", "subcommand": "pier_agent", "params": {}})
