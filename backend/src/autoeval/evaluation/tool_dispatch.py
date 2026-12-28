"""Tool capabilities used for admission and resource scheduling."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolDispatch:
    name: str
    concurrency_field: str
    uses_trials: bool = False
    # The unified v1 output contract uses a different tool label from the
    # runtime adapter name (notably Harbor emits the ais_bench unified schema).
    # Keep the mapping next to each tool capability so adding a new adapter
    # only requires updating this registry.
    unified_tool: str | None = None


TOOLS = {
    "llm_accuracy": ToolDispatch("aisbench", "batch_size", unified_tool="ais_bench"),
    "harbor_agent": ToolDispatch(
        "harbor", "n_concurrent_trials", uses_trials=True, unified_tool="ais_bench"
    ),
    "pier_agent": ToolDispatch(
        "pier", "n_concurrent", uses_trials=True, unified_tool="pier"
    ),
    "peir": ToolDispatch("peir", "concurrency"),
    "llm_perf": ToolDispatch("llm_perf", "concurrency"),
    "agentx": ToolDispatch("agentx", "concurrency"),
}

# 需要节点 Docker socket、按 trial 计并发并挂载任务目录的 Agent 子命令
AGENT_SUBCOMMANDS = frozenset({"harbor_agent", "pier_agent"})
AGENT_FAMILIES = frozenset({"harbor", "pier"})


def _subcommand_for(task):
    config = (task.get("compilation") or {}).get("config") or {}
    subcommand = config.get("subcommand")
    if subcommand is None:
        # Older frozen allocations carried only params and dataset identity.
        subcommand = (
            "harbor_agent" if task.get("dataset") in {"DeepSWE", "AutomationBench"} else "llm_accuracy"
        )
    return subcommand


def tool_for(task):
    return TOOLS[_subcommand_for(task)]


def unified_contract_for(task):
    """Resolve the effective subcommand and unified contract label together."""
    subcommand = _subcommand_for(task)
    dispatch = TOOLS.get(subcommand)
    return subcommand, (dispatch.unified_tool if dispatch is not None else None)


def unified_tool_for(task):
    """Return the unified contract tool label, or None for non-unified tools."""
    return unified_contract_for(task)[1]
