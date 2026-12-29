"""Pier 子命令的调度能力表。"""

from autoeval.evaluation.tool_dispatch import AGENT_SUBCOMMANDS, tool_for


def test_pier_agent_dispatch():
    task = {
        "dataset": "DeepSWE",
        "compilation": {"config": {"subcommand": "pier_agent", "params": {"n_concurrent": 3}}},
    }
    dispatch = tool_for(task)
    assert dispatch.name == "pier"
    assert dispatch.concurrency_field == "n_concurrent"
    assert dispatch.uses_trials is True
    assert "pier_agent" in AGENT_SUBCOMMANDS


def test_harbor_agent_dispatch_unchanged():
    task = {
        "dataset": "DeepSWE",
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
    }
    assert tool_for(task).name == "harbor"
