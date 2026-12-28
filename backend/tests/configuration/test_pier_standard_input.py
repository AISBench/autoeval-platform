"""Pier（pier/pier_agent）标准输入编译契约。"""

import copy
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoeval.catalog.adaptor_versions import PIER_ADAPTOR
from autoeval.catalog.standard_compilation import (
    compile_config,
    discover,
    validate_config,
)
from autoeval.catalog.standard_inputs import Bundle, CompileInput
from autoeval.planning.routes import CompilationCopy, apply_copy_changes, copy_changes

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


def _bundle(standard=None, benchmark="DeepSWE"):
    raw = json.dumps(standard or STANDARD)
    return Bundle(
        revision="87ce00512fd838cc6e6cd279d6e3a8fe45401463",
        files={f"Fixture/{benchmark}/standard_config.json": raw},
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


def test_automation_pier_compilation_isolated_from_harbor(monkeypatch):
    from autoeval.catalog import standard_environment
    from autoeval.resources.dataset_catalog import DEFAULT_CONTRACTS
    from autoeval.resources.deployment_templates import scenario_for_benchmark

    node = uuid.uuid4()
    config = {str(node): {"datasets": {"AutomationBench": []}, "executors": {}}}
    monkeypatch.setattr(standard_environment, "planning_config", lambda settings: config)
    entry = discover(_bundle(benchmark="AutomationBench"))[0]
    body = _body(resource_ids=[node])
    history = [
        {
            "config": {"subcommand": "harbor_agent", "params": {"ais_bench_root": "/other"}},
            "runtime_config": {"execution": "docker", "resource_ids": [str(node)]},
        }
    ]
    with pytest.raises(ValueError, match="Pier"):
        standard_environment.repository_environment(entry, body, None, [node], history)
    contract = DEFAULT_CONTRACTS[("AutomationBench", "pier")]
    config[str(node)]["executors"]["pier@" + contract["revision"]] = {"image_id": "image"}
    resolved = standard_environment.repository_environment(entry, body, None, [node], history)
    assert resolved.tool_root is None
    assert scenario_for_benchmark("AutomationBench") == ("AutomationBench", "harbor_agent")
    assert scenario_for_benchmark("AutomationBench", entry["subcommand"]) == (
        "AutomationBench",
        "pier_agent",
    )
    result = compile_config(entry, resolved, _target())
    assert result["input_ready"] and result["adaptor_revision"] == PIER_ADAPTOR
    assert result["config"]["subcommand"] == "pier_agent"
    assert "ais_bench_root" not in result["config"]["params"]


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
        validate_config({"tool": "pier", "subcommand": "harbor_agent", "params": {}})
    validate_config({"tool": "pier", "subcommand": "pier_agent", "params": {}})


@pytest.mark.parametrize(
    "params",
    [
        {"max_num_workers": 1},
        {"deps_path": "/opt/autoeval/agent-deps"},
        {"n_concurrent_trials": 1},
        {"agent_name": "mini-swe-agent"},
        {"datasets": ["GPQA_Diamond"]},
    ],
)
def test_pier_compile_rejects_harbor_and_accuracy_fields(params):
    with pytest.raises(ValueError, match="Unknown adaptor parameters"):
        validate_config({"tool": "pier", "subcommand": "pier_agent", "params": params})
    entry = discover(_bundle())[0]
    with pytest.raises(ValueError, match="Unknown adaptor parameters"):
        compile_config(
            entry,
            _body(adjustments={"params": params}),
            _target(),
        )


def test_pier_compile_rejects_harbor_fields_and_adapter_prepare_accepts_compiled(monkeypatch):
    entry = discover(_bundle())[0]
    compiled = compile_config(entry, _body(), _target())
    params = compiled["config"]["params"]
    assert "ais_bench_root" not in params
    assert "max_num_workers" not in params

    adaptor_src = Path(__file__).resolve().parents[3] / "adaptor" / "src"
    if str(adaptor_src) not in sys.path:
        sys.path.insert(0, str(adaptor_src))
    from autoeval_adaptor.tools.pier.pier_agent import PierAgentAdapter

    prepared = PierAgentAdapter().prepare(params)
    assert prepared.tool == "pier"
    assert prepared.subcommand == "pier_agent"
    assert prepared.summary["n_concurrent"] == 1
    assert prepared.summary["path"].replace("\\", "/") == "/data/pier/tasks"


def test_pier_copy_without_tool_root_passes_preflight_contract():
    entry = discover(_bundle())[0]
    compiled = compile_config(entry, _body(), _target())
    payload = copy.deepcopy(compiled)
    # 历史副本残留的 AISBench 源码根应被清掉且不得再写入
    payload["config"]["params"]["ais_bench_root"] = "/benchmark"
    payload.setdefault("runtime_config", {})["ais_bench_root"] = "/benchmark"
    body = CompilationCopy(
        name="Pier 副本",
        execution="docker",
        directory="/data/pier/tasks",
        concurrency=1,
    )
    changes = copy_changes(payload, body, uuid.uuid4())
    apply_copy_changes(payload, changes)
    validate_config(payload["config"])
    params = payload["config"]["params"]
    assert "ais_bench_root" not in params
    assert "ais_bench_root" not in payload["runtime_config"]
    assert params["path"] == "/data/pier/tasks"
    assert params["n_concurrent"] == 1

    adaptor_src = Path(__file__).resolve().parents[3] / "adaptor" / "src"
    if str(adaptor_src) not in sys.path:
        sys.path.insert(0, str(adaptor_src))
    from autoeval_adaptor.tools.pier.pier_agent import PierAgentAdapter

    prepared = PierAgentAdapter().prepare(params)
    assert prepared.summary["n_concurrent"] == 1
    assert prepared.summary["path"].replace("\\", "/") == "/data/pier/tasks"
