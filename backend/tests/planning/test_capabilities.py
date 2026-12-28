"""规划能力注册表与平台执行能力一致性测试。"""

import pytest

from autoeval_planner.capabilities import (
    CAPABILITY_REVISION,
    capability_for,
    capability_for_task_type,
    concurrency_field_for_task_type,
    history_alias_for,
    is_agent_task_type,
    resource_defaults,
    suggested_override_field,
    supported_capabilities,
    supported_task_pairs,
)
from autoeval_planner.resources import TOOL_DEFAULTS


def test_capability_registry_exact_entries():
    assert CAPABILITY_REVISION == "capabilities-1"
    assert supported_task_pairs() == (
        ("ais_bench", "llm_accuracy"),
        ("ais_bench", "harbor_agent"),
        ("pier", "pier_agent"),
    )
    assert [capability.task_type for capability in supported_capabilities()] == [
        "ais_bench/llm_accuracy",
        "ais_bench/harbor_agent",
        "pier/pier_agent",
    ]
    llm = capability_for("ais_bench", "llm_accuracy")
    assert llm is not None
    assert (llm.workload, llm.parser, llm.selection) == (
        "llm",
        "accuracy",
        "accuracy_range",
    )
    assert (llm.concurrency.field, llm.concurrency.write_max_num_workers) == (
        "batch_size",
        True,
    )
    assert (llm.concurrency.minimum, llm.concurrency.maximum) == (1, 256)
    assert llm.concurrency.override_field is None
    assert llm.resources.__dict__ == {
        "cpu_base": 1.0,
        "mem_mb_base": 1024,
        "cpu_per_case": 0.02,
        "mem_mb_per_case": 16,
        "networks_per_case": 0,
        "disk_gb_per_case": 0.0,
        "source": "default",
    }
    harbor = capability_for_task_type("ais_bench/harbor_agent")
    assert harbor is not None
    assert (harbor.parser, harbor.selection, harbor.workload) == (
        "harbor",
        "agent_names",
        "agent",
    )
    assert (
        harbor.concurrency.field,
        harbor.concurrency.write_max_num_workers,
    ) == ("n_concurrent_trials", True)
    assert harbor.resources.__dict__ == {
        "cpu_base": 0.5,
        "mem_mb_base": 256,
        "cpu_per_case": 2.0,
        "mem_mb_per_case": 8192,
        "networks_per_case": 1,
        "disk_gb_per_case": 20.0,
        "source": "default",
    }
    pier = capability_for("pier", "pier_agent")
    assert pier is not None
    assert (pier.parser, pier.selection, pier.workload) == (
        "pier",
        "agent_names",
        "agent",
    )
    assert (pier.concurrency.field, pier.concurrency.write_max_num_workers) == (
        "n_concurrent",
        False,
    )
    assert pier.resources.__dict__ == {
        "cpu_base": 0.5,
        "mem_mb_base": 256,
        "cpu_per_case": 0.75,
        "mem_mb_per_case": 2048,
        "networks_per_case": 1,
        "disk_gb_per_case": 4.0,
        "source": "default",
    }


def test_registry_derived_read_queries_and_resource_defaults():
    assert capability_for("ais_bench", "unknown") is None
    assert capability_for_task_type("unknown/task") is None
    assert resource_defaults("pier", "pier_agent") is not None
    assert resource_defaults("unknown", "task") is None
    assert set(TOOL_DEFAULTS) == {
        ("ais_bench", "llm_accuracy"),
        ("ais_bench", "harbor_agent"),
        ("pier", "pier_agent"),
    }
    for (tool, subcommand), profile in TOOL_DEFAULTS.items():
        defaults = resource_defaults(tool, subcommand)
        assert defaults is not None
        assert profile.cpu_base == defaults.cpu_base
        assert profile.mem_mb_base == defaults.mem_mb_base
        assert profile.cpu_per_case == defaults.cpu_per_case
        assert profile.mem_mb_per_case == defaults.mem_mb_per_case
        assert profile.networks_per_case == defaults.networks_per_case
        assert profile.disk_gb_per_case == defaults.disk_gb_per_case
        assert profile.source == defaults.source == "default"


def test_suggested_override_fields_for_registered_tools():
    assert suggested_override_field("ais_bench/llm_accuracy") == "batch_size"
    assert suggested_override_field("ais_bench/harbor_agent") == "n_concurrent_trials"
    assert suggested_override_field("pier/pier_agent") == "n_concurrent"


def test_unknown_task_type_legacy_fallbacks():
    assert is_agent_task_type("custom/harbor_agent") is True
    assert is_agent_task_type("custom/pier_agent") is True
    assert is_agent_task_type("custom/llm_accuracy") is False
    assert concurrency_field_for_task_type("custom/unknown") == "n_concurrent_trials"
    assert suggested_override_field("custom/unknown") == "batch_size"


def test_history_alias_for_preserves_existing_rules():
    accuracy = capability_for("ais_bench", "llm_accuracy")
    harbor = capability_for("ais_bench", "harbor_agent")
    pier = capability_for("pier", "pier_agent")
    assert accuracy is not None and harbor is not None and pier is not None
    assert history_alias_for(accuracy, {"datasets": ["gpqa_gen"]}, "GPQA") == "gpqa_gen"
    assert history_alias_for(harbor, {"dataset_abbr": "deepswe-v1"}, "DeepSWE") == "deepswe-v1"
    assert history_alias_for(harbor, {}, "DeepSWE") == "DeepSWE"
    assert history_alias_for(pier, {"dataset_abbr": "pier-ds"}, "DeepSWE") == "pier-ds"
    assert history_alias_for(pier, {}, "DeepSWE") == "DeepSWE"


def test_tool_dispatch_matches_planner_capabilities():
    from autoeval.evaluation.tool_dispatch import TOOLS

    planner_tools = {
        "llm_accuracy": ("ais_bench", "llm_accuracy"),
        "harbor_agent": ("ais_bench", "harbor_agent"),
        "pier_agent": ("pier", "pier_agent"),
    }
    allowlist = {"peir", "llm_perf", "agentx"}
    for subcommand, dispatch in TOOLS.items():
        if subcommand in planner_tools:
            tool, capability_subcommand = planner_tools[subcommand]
            capability = capability_for(tool, capability_subcommand)
            assert capability is not None
            assert dispatch.concurrency_field == capability.concurrency.field
        else:
            assert subcommand in allowlist, f"平台新增子命令 {subcommand} 尚未登记 Planner 能力"


@pytest.mark.parametrize(
    ("tool", "subcommand"),
    [("ais_bench", "llm_accuracy"), ("ais_bench", "harbor_agent"), ("pier", "pier_agent")],
)
def test_registered_tools_have_nonzero_resource_profile(tool, subcommand):
    defaults = resource_defaults(tool, subcommand)
    assert defaults is not None
    assert defaults.cpu_per_case > 0 and defaults.mem_mb_per_case > 0
