"""Tool capabilities used for admission and resource scheduling."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolDispatch:
    name: str
    concurrency_field: str
    uses_trials: bool = False


TOOLS = {
    "llm_accuracy": ToolDispatch("aisbench", "batch_size"),
    "harbor_agent": ToolDispatch("harbor", "n_concurrent_trials", uses_trials=True),
    "pier_agent": ToolDispatch("pier", "n_concurrent", uses_trials=True),
    "peir": ToolDispatch("peir", "concurrency"),
    "llm_perf": ToolDispatch("llm_perf", "concurrency"),
    "agentx": ToolDispatch("agentx", "concurrency"),
}

# 需要节点 Docker socket、按 trial 计并发并挂载任务目录的 Agent 子命令
AGENT_SUBCOMMANDS = frozenset({"harbor_agent", "pier_agent"})
AGENT_FAMILIES = frozenset({"harbor", "pier"})


def tool_for(task):
    config = task["compilation"]["config"]
    subcommand = config.get("subcommand")
    if subcommand is None:
        # Older frozen allocations carried only params and dataset identity.
        subcommand = (
            "harbor_agent" if task["dataset"] in {"DeepSWE", "AutomationBench"} else "llm_accuracy"
        )
    return TOOLS[subcommand]
