"""场景注册表：每个 ``tool/scenario`` 的运行时版本、架构与兼容数据集。

同一 ``runtime_version/os/arch`` 的兼容数据集共享一个完整镜像 ID；数据集只参与
资产绑定，不参与选镜像。架构与数据集清单在此集中登记，供平台查询与节点复核。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..docker_env import DEFAULT_BENCHMARK_VERSION, DEFAULT_BASE_REPO, DEFAULT_OS_TAG
from .descriptor import normalize_arch
from .protocol import ContractError, ErrorCode

MIN_NODE_PROTOCOL_VERSION = "1.0"
DEFAULT_OS = "linux"
_VERSION_RE = re.compile(r"^[0-9A-Za-z._-]+$")


@dataclass(frozen=True)
class Scenario:
    tool: str
    scenario: str
    runtime_version: str
    architectures: tuple[str, ...]
    datasets: tuple[str, ...]
    image_repo: str
    isolation: str
    python: str
    os: str = DEFAULT_OS
    os_tag: str = DEFAULT_OS_TAG
    base_image_repo: str = DEFAULT_BASE_REPO
    min_node_protocol_version: str = MIN_NODE_PROTOCOL_VERSION

    @property
    def key(self) -> str:
        return f"{self.tool}/{self.scenario}"

    def supports(self, arch: str) -> bool:
        return normalize_arch(arch) in self.architectures

    def image_tag(self, runtime_version: str, arch: str) -> str:
        return f"{runtime_version}-{self.os_tag}-{normalize_arch(arch)}"

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "tool": self.tool,
            "scenario": self.scenario,
            "runtime_version": self.runtime_version,
            "os": self.os,
            "os_tag": self.os_tag,
            "architectures": list(self.architectures),
            "datasets": list(self.datasets),
            "image_repo": self.image_repo,
            "base_image_repo": self.base_image_repo,
            "isolation": self.isolation,
            "python": self.python,
            "min_node_protocol_version": self.min_node_protocol_version,
        }


SCENARIOS: dict[tuple[str, str], Scenario] = {
    ("ais_bench", "llm_accuracy"): Scenario(
        tool="ais_bench",
        scenario="llm_accuracy",
        runtime_version="v3.1-20261207-master",
        architectures=("x86_64", "aarch64"),
        datasets=("gpqa", "mmmu_pro"),
        image_repo="autoeval/ais_bench-llm_accuracy",
        isolation="none",
        python="python3.11",
        os_tag="openeuler24.03-py311",
        base_image_repo="ghcr.io/aisbench/aisbench_benchmark",
    ),
    ("ais_bench", "harbor_agent"): Scenario(
        tool="ais_bench",
        scenario="harbor_agent",
        runtime_version="v3.1-20261119-master",
        architectures=("x86_64", "aarch64"),
        datasets=("deepswe", "automation_bench"),
        image_repo="autoeval/ais_bench-harbor_agent",
        isolation="socket",
        python="/opt/venvs/harbor/bin/python",
        os_tag="ubuntu24.04-py312",
        base_image_repo="ghcr.io/aisbench/agent-runtime",
    ),
    # Pier 0.3.1 + DeepSeek dsh-minimal.patch；只注册 x86_64，只支持 DeepSWE
    ("pier", "pier_agent"): Scenario(
        tool="pier",
        scenario="pier_agent",
        runtime_version="0.3.1-ds41-patch",
        architectures=("x86_64",),
        datasets=("deepswe",),
        image_repo="autoeval/pier-pier_agent",
        isolation="socket",
        python="/opt/venvs/pier/bin/python",
        os_tag="ubuntu24.04-py312",
        base_image_repo="ghcr.io/aisbench/agent-runtime",
    ),
}


def list_scenarios(tool: str | None = None) -> tuple[Scenario, ...]:
    return tuple(
        scenario
        for (scenario_tool, _), scenario in sorted(SCENARIOS.items())
        if tool is None or scenario_tool == tool
    )


def get_scenario(tool: str, scenario: str) -> Scenario:
    item = SCENARIOS.get((tool, scenario))
    if item is None:
        raise ContractError(
            ErrorCode.SCENARIO_UNKNOWN,
            f"未注册的场景: {tool}/{scenario}",
            {
                "tool": tool,
                "scenario": scenario,
                "supported": [key for key in sorted(f"{t}/{s}" for t, s in SCENARIOS)],
            },
        )
    return item


def resolve_runtime(
    tool: str,
    scenario: str,
    arch: str,
    runtime_version: str | None = None,
) -> dict:
    """按场景版本与目标架构解析镜像与底座；数据集不参与选择。"""
    item = get_scenario(tool, scenario)
    normalized_arch = normalize_arch(arch)
    if normalized_arch not in item.architectures:
        raise ContractError(
            ErrorCode.ARCH_UNSUPPORTED,
            f"{item.key} 无 {normalized_arch} 架构产物",
            {
                "tool": tool,
                "scenario": scenario,
                "requested": normalized_arch,
                "supported": list(item.architectures),
            },
        )

    version = runtime_version or item.runtime_version
    if not _VERSION_RE.fullmatch(version):
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"runtime_version 只能是字母、数字与 ._-: {version!r}",
            {"runtime_version": version},
        )

    tag = item.image_tag(version, normalized_arch)
    return {
        "tool": item.tool,
        "scenario": item.scenario,
        "runtime_version": version,
        "os": item.os,
        "arch": normalized_arch,
        "image": f"{item.image_repo}:{tag}",
        "base_image": f"{item.base_image_repo}:{tag}",
        "isolation": item.isolation,
        "python": item.python,
        "datasets": list(item.datasets),
    }


def check_node_protocol(node_version: str, required: str = MIN_NODE_PROTOCOL_VERSION) -> None:
    """节点协议版本必须不低于场景要求。"""
    if _parse_version(node_version) < _parse_version(required):
        raise ContractError(
            ErrorCode.PROTOCOL_UNSUPPORTED,
            f"节点协议版本 {node_version} 低于要求的 {required}",
            {"node_protocol_version": node_version, "required": required},
        )


def _parse_version(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(value).strip().split("."))
    except ValueError:
        raise ContractError(
            ErrorCode.INVALID_REQUEST,
            f"协议版本格式非法: {value!r}",
            {"value": value},
        ) from None
