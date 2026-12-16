"""场景注册与运行时解析契约测试。"""

from __future__ import annotations

import pytest

from autoeval_adaptor.environment import ErrorCode, ContractError
from autoeval_adaptor.environment.scenarios import (
    SCENARIOS,
    check_node_protocol,
    get_scenario,
    list_scenarios,
    resolve_runtime,
)


def test_registry_covers_first_batch_scenarios():
    keys = [scenario.key for scenario in list_scenarios()]
    assert keys == ["ais_bench/harbor_agent", "ais_bench/llm_accuracy", "pier/pier_agent"]
    accuracy = get_scenario("ais_bench", "llm_accuracy")
    harbor = get_scenario("ais_bench", "harbor_agent")
    pier = get_scenario("pier", "pier_agent")
    assert accuracy.datasets == ("gpqa", "mmmu_pro")
    assert harbor.datasets == ("deepswe", "automation_bench")
    assert pier.datasets == ("deepswe",)
    assert pier.architectures == ("x86_64",)
    assert pier.python == "/opt/venvs/pier/bin/python"
    assert accuracy.architectures == ("x86_64", "aarch64")


def test_list_scenarios_filters_by_tool():
    assert [item.key for item in list_scenarios("ais_bench")] == [
        "ais_bench/harbor_agent",
        "ais_bench/llm_accuracy",
    ]
    assert list_scenarios("other") == ()


def test_unknown_scenario_reports_supported_keys():
    with pytest.raises(ContractError) as excinfo:
        get_scenario("ais_bench", "unknown")
    assert excinfo.value.code is ErrorCode.SCENARIO_UNKNOWN
    assert "ais_bench/llm_accuracy" in excinfo.value.details["supported"]


def test_resolve_runtime_builds_image_and_base_for_arch():
    runtime = resolve_runtime("ais_bench", "llm_accuracy", "amd64")
    assert runtime["arch"] == "x86_64"
    assert runtime["os"] == "linux"
    assert runtime["runtime_version"] == "v3.1-20261207-master"
    assert runtime["image"] == (
        "autoeval/ais_bench-llm_accuracy:"
        f"{runtime['runtime_version']}-openeuler24.03-py311-x86_64"
    )
    assert runtime["base_image"] == (
        "ghcr.io/aisbench/aisbench_benchmark:"
        f"{runtime['runtime_version']}-openeuler24.03-py311-x86_64"
    )
    assert runtime["datasets"] == ["gpqa", "mmmu_pro"]

    arm = resolve_runtime("ais_bench", "harbor_agent", "aarch64")
    assert arm["image"] == (
        "autoeval/ais_bench-harbor_agent:"
        f"{arm['runtime_version']}-ubuntu24.04-py312-aarch64"
    )
    assert arm["isolation"] == "socket"


def test_resolve_runtime_honours_version_override_and_rejects_bad_one():
    runtime = resolve_runtime("ais_bench", "llm_accuracy", "x86_64", runtime_version="v9.9")
    assert runtime["image"].startswith("autoeval/ais_bench-llm_accuracy:v9.9-")

    with pytest.raises(ContractError) as excinfo:
        resolve_runtime("ais_bench", "llm_accuracy", "x86_64", runtime_version="v9 9")
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST


def test_resolve_runtime_blocks_arch_without_release(monkeypatch):
    scenario = get_scenario("ais_bench", "llm_accuracy")
    monkeypatch.setitem(
        SCENARIOS,
        ("ais_bench", "llm_accuracy"),
        type(scenario)(**{**scenario.__dict__, "architectures": ("x86_64",)}),
    )
    with pytest.raises(ContractError) as excinfo:
        resolve_runtime("ais_bench", "llm_accuracy", "aarch64")
    assert excinfo.value.code is ErrorCode.ARCH_UNSUPPORTED
    assert excinfo.value.details["supported"] == ["x86_64"]


def test_check_node_protocol_compatibility():
    check_node_protocol("1.0")
    check_node_protocol("1.2")

    with pytest.raises(ContractError) as excinfo:
        check_node_protocol("0.9")
    assert excinfo.value.code is ErrorCode.PROTOCOL_UNSUPPORTED

    with pytest.raises(ContractError) as excinfo:
        check_node_protocol("1.x")
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST
