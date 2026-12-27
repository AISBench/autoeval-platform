"""部署合成执行模板的纯逻辑测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from autoeval.evaluation import freeze
from autoeval.planning.planning_transport import current_template_matches
from autoeval.resources.deployment_templates import (
    dataset_asset_key,
    scenario_for_benchmark,
    template_from_selection,
)

SELECTION = {
    "runtime": {
        "runtime_version": "v3.1-20261119-master-r2",
        "arch": "x86_64",
        "manifest_sha256": "a" * 64,
        "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "a" * 64,
        "resolved_from": "default",
    },
    "datasets": [
        {
            "dataset_key": "deepswe",
            "dataset_version": "0b9fabb",
            "manifest_sha256": "b" * 64,
            "node_path": "/home/yanhe/datasets/deep-swe/tasks",
            "bindings": {"tasks": "/home/yanhe/datasets/deep-swe/tasks"},
        }
    ],
}


def test_template_uses_inventory_image_and_asset_mount():
    template = template_from_selection(
        SELECTION, family="harbor", revision="c" * 40, dataset="DeepSWE"
    )
    # 执行模板记录可核对的镜像身份，发布引用留在 deployed_runtime
    assert template["image_id"] == "sha256:" + "a" * 64
    assert template["deployed_runtime"]["image_reference"] == SELECTION["runtime"]["image_id"]
    assert template["revision"] == "c" * 40
    assert template["environment"] == {
        "BFCL_PROJECT_ROOT": "/tmp/autoeval-bfcl",
        "AE_VALIDATED_DATASETS": "DeepSWE",
    }
    assert template["host_docker_socket"] is True
    assert template["python_executable"] == "/opt/venvs/harbor/bin/python"
    assert template["readonly_mounts"] == [
        {
            "source": "/home/yanhe/datasets/deep-swe/tasks",
            "target": "/home/yanhe/datasets/deep-swe/tasks",
        }
    ]
    assert template["deployed_runtime"]["dataset_key"] == "deepswe"
    assert template["deployed_runtime"]["asset_manifest_sha256"] == "b" * 64


def test_template_honours_container_target_override():
    template = template_from_selection(
        SELECTION,
        family="harbor",
        revision="c" * 40,
        dataset="DeepSWE",
        mount_target="/tasks",
    )
    assert template["readonly_mounts"] == [
        {"source": "/home/yanhe/datasets/deep-swe/tasks", "target": "/tasks"}
    ]


def test_template_requires_runtime_and_matching_asset():
    assert template_from_selection({"runtime": None, "datasets": SELECTION["datasets"]}, family="harbor", revision=None) is None
    assert template_from_selection({"runtime": SELECTION["runtime"], "datasets": []}, family="harbor", revision=None) is None
    assert (
        template_from_selection(SELECTION, family="aisbench", revision=None, dataset="GPQA")
        is None
    )


def test_dataset_and_scenario_mapping():
    assert dataset_asset_key("DeepSWE") == "deepswe"
    assert dataset_asset_key("GPQA") == "gpqa"
    assert dataset_asset_key("Unknown") is None
    assert scenario_for_benchmark("DeepSWE") == ("DeepSWE", "harbor_agent")
    assert scenario_for_benchmark("GPQA_Diamond")[1] == "llm_accuracy"


def test_aisbench_default_mounts_to_in_image_datasets_dir():
    selection = {
        "runtime": SELECTION["runtime"],
        "datasets": [
            {
                "dataset_key": "gpqa",
                "dataset_version": "smoke-v1",
                "manifest_sha256": "b" * 64,
                "node_path": "/home/yanhe/runtime-build/smoke/data/gpqa",
                "bindings": {"root": "/home/yanhe/runtime-build/smoke/data/gpqa"},
            }
        ],
    }
    template = template_from_selection(
        selection, family="aisbench", revision="c" * 40, dataset="GPQA"
    )
    # 精度场景不使用节点 Docker：只有 BFCL 可写目录与已验证数据集声明，无 socket 标记
    assert template["environment"] == {
        "BFCL_PROJECT_ROOT": "/tmp/autoeval-bfcl",
        "AE_VALIDATED_DATASETS": "GPQA",
    }
    assert "host_docker_socket" not in template
    assert "python_executable" not in template
    # 镜像内数据目录约定：数据集资产根目录挂到 /benchmark/ais_bench/datasets/<dataset_key>
    assert template["readonly_mounts"] == [
        {
            "source": "/home/yanhe/runtime-build/smoke/data/gpqa",
            "target": "/benchmark/ais_bench/datasets/gpqa",
        }
    ]


def test_aisbench_mmmu_mounts_images_binding():
    selection = {
        "runtime": SELECTION["runtime"],
        "datasets": [
            {
                "dataset_key": "mmmu_pro",
                "dataset_version": "smoke-v1",
                "manifest_sha256": "b" * 64,
                "node_path": "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1",
                "bindings": {
                    "root": "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1",
                    "images": "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1/img",
                },
            }
        ],
    }
    template = template_from_selection(
        selection,
        family="aisbench",
        revision="c" * 40,
        dataset="MMMU-Pro",
        mount_target="/benchmark/ais_bench/datasets",
    )
    assert template["readonly_mounts"] == [
        {
            "source": "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1",
            "target": "/benchmark/ais_bench/datasets/mmmu_pro",
        },
        {
            "source": "/home/yanhe/assets/llm_accuracy/mmmu_pro/smoke-v1/img",
            "target": "/smoke/img",
        },
    ]


@pytest.mark.asyncio
async def test_deployed_template_rechecks_inventory_instead_of_planning_config(monkeypatch):
    """部署合成的模板不能从规划配置重算，改按冻结身份与当前库存比较。"""
    task = {
        "assigned_resource_id": "node",
        "execution_template": {
            "family": "harbor",
            "image_id": "sha256:" + "a" * 64,
            "deployed_runtime": {"dataset_key": "deepswe", "dataset_version": "0b9fabb"},
        },
    }
    monkeypatch.setattr(freeze, "frozen_drift", AsyncMock(return_value=[]))
    assert await current_template_matches(MagicMock(), None, task) is True
    monkeypatch.setattr(
        freeze, "frozen_drift", AsyncMock(return_value=[{"field": "runtime.image_id"}])
    )
    assert await current_template_matches(MagicMock(), None, task) is False


def test_template_mounts_deployed_host_assets():
    selection = {
        **SELECTION,
        "host_assets": [
            {
                "asset_key": "mini-swe-agent",
                "asset_version": "debian-12-x86_64",
                "sha256": "d" * 64,
                "node_path": "/home/yanhe/agent-deps/mini-swe-agent",
            },
            {
                "asset_key": "unknown-agent",
                "asset_version": "v1",
                "sha256": "e" * 64,
                "node_path": "/home/yanhe/agent-deps/unknown",
            },
        ],
    }
    template = template_from_selection(
        selection, family="harbor", revision="c" * 40, dataset="DeepSWE"
    )
    assert template["readonly_mounts"] == [
        {
            "source": "/home/yanhe/datasets/deep-swe/tasks",
            "target": "/home/yanhe/datasets/deep-swe/tasks",
        },
        {
            "source": "/home/yanhe/agent-deps/mini-swe-agent",
            "target": "/opt/autoeval/agent-deps",
        },
    ]
    (host,) = template["host_assets"]
    assert host["asset_key"] == "mini-swe-agent"
    assert host["target"] == "/opt/autoeval/agent-deps"


def test_template_uses_binding_container_target_from_release_metadata():
    selection = {
        "runtime": SELECTION["runtime"],
        "datasets": [
            {
                "dataset_key": "mmmu_pro",
                "dataset_version": "custom-version",
                "manifest_sha256": "b" * 64,
                "node_path": "/home/yanhe/assets/llm_accuracy/mmmu_pro/custom-version",
                "bindings": {
                    "root": "/home/yanhe/assets/llm_accuracy/mmmu_pro/custom-version",
                    "images": "/home/yanhe/assets/llm_accuracy/mmmu_pro/custom-version/img",
                },
                "container_targets": {"images": "/custom/img"},
            }
        ],
    }
    template = template_from_selection(
        selection,
        family="aisbench",
        revision="c" * 40,
        dataset="MMMU-Pro",
        mount_target="/benchmark/ais_bench/datasets",
    )
    assert template["readonly_mounts"][1] == {
        "source": "/home/yanhe/assets/llm_accuracy/mmmu_pro/custom-version/img",
        "target": "/custom/img",
    }


def test_template_prefers_full_asset_over_smoke_when_both_present():
    assets = [
        {
            "dataset_key": "gpqa",
            "dataset_version": "smoke-v1",
            "manifest_sha256": "1" * 64,
            "node_path": "/data/gpqa-smoke",
            "bindings": {"root": "/data/gpqa-smoke"},
        },
        {
            "dataset_key": "gpqa",
            "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
            "manifest_sha256": "2" * 64,
            "node_path": "/data/gpqa-full",
            "bindings": {"root": "/data/gpqa-full"},
        },
    ]
    template = template_from_selection(
        {"runtime": SELECTION["runtime"], "datasets": assets},
        family="aisbench",
        revision="c" * 40,
        dataset="GPQA",
    )
    assert template["deployed_runtime"]["dataset_version"] == "41d1213cd7a49986-7dc0ce231c63"
    assert template["readonly_mounts"][0]["source"] == "/data/gpqa-full"


def test_template_selects_dataset_version_and_host_assets_deterministically():
    assets = [
        {
            "dataset_key": "gpqa",
            "dataset_version": "v1",
            "manifest_sha256": "1" * 64,
            "node_path": "/data/gpqa-v1",
            "bindings": {"root": "/data/gpqa-v1"},
        },
        {
            "dataset_key": "gpqa",
            "dataset_version": "v2",
            "manifest_sha256": "2" * 64,
            "node_path": "/data/gpqa-v2",
            "bindings": {"root": "/data/gpqa-v2"},
        },
    ]
    host_assets = [
        {
            "asset_key": "mini-swe-agent",
            "asset_version": "v1",
            "sha256": "a" * 64,
            "node_path": "/opt/deps/v1",
        },
        {
            "asset_key": "mini-swe-agent",
            "asset_version": "v2",
            "sha256": "b" * 64,
            "node_path": "/opt/deps/v2",
        },
    ]
    first = template_from_selection(
        {"runtime": SELECTION["runtime"], "datasets": assets, "host_assets": host_assets},
        family="harbor",
        revision="c" * 40,
        dataset="GPQA",
    )
    second = template_from_selection(
        {"runtime": SELECTION["runtime"], "datasets": list(reversed(assets)), "host_assets": list(reversed(host_assets))},
        family="harbor",
        revision="c" * 40,
        dataset="GPQA",
    )
    assert first == second
    assert first["deployed_runtime"]["dataset_version"] == "v2"
    assert [mount["source"] for mount in first["readonly_mounts"]] == [
        "/data/gpqa-v2",
        "/opt/deps/v2",
    ]
    assert len(first["host_assets"]) == 1
    assert first["host_assets"][0]["asset_version"] == "v2"


def test_selection_from_template_matches_template_image_for_freeze():
    from autoeval.resources.runtime_selection import selection_from_template

    template = template_from_selection(
        SELECTION, family="harbor", revision="c" * 40, dataset="DeepSWE"
    )
    selection = selection_from_template(template)
    task = {
        "execution_mode": "harbor_agent",
        "tool": {"family": "harbor", "revision": "c" * 40},
        "execution_template": template,
        "runtime_selection": selection,
        "samples": [{"sample_id": "s1", "sha256": "d" * 64}],
    }
    identity = freeze.build_frozen_identity(task)
    assert identity["runtime"]["image_id"] == template["deployed_runtime"]["image_reference"]
    assert identity["assets"][0]["dataset_version"] == "0b9fabb"


def test_template_respects_manifest_asset_version_when_versions_coexist():
    assets = [
        {
            "dataset_key": "gpqa",
            "dataset_version": "v1",
            "manifest_sha256": "1" * 64,
            "node_path": "/data/gpqa-v1",
            "bindings": {"root": "/data/gpqa-v1"},
        },
        {
            "dataset_key": "gpqa",
            "dataset_version": "v2",
            "manifest_sha256": "2" * 64,
            "node_path": "/data/gpqa-v2",
            "bindings": {"root": "/data/gpqa-v2"},
        },
    ]
    selection = {"runtime": SELECTION["runtime"], "datasets": assets}
    first = template_from_selection(
        selection, family="aisbench", revision="c" * 40, dataset="GPQA", dataset_version="v1"
    )
    assert first["deployed_runtime"]["dataset_version"] == "v1"
    assert first["readonly_mounts"][0]["source"] == "/data/gpqa-v1"
    # 目录版本与部署版本不同（如 v1.1-0b9fabb... ↔ 0b9fabb）时使用显式映射
    mapped = template_from_selection(
        selection,
        family="aisbench",
        revision="c" * 40,
        dataset="GPQA",
        dataset_version="catalog-v1",
        dataset_version_metadata={"deployment_dataset_versions": ["v1"]},
    )
    assert mapped["deployed_runtime"]["dataset_version"] == "v1"
    assert mapped["readonly_mounts"][0]["source"] == "/data/gpqa-v1"
    # 节点只有不同版本时不得回退到最新版本
    assert (
        template_from_selection(
            selection,
            family="aisbench",
            revision="c" * 40,
            dataset="GPQA",
            dataset_version="v9",
        )
        is None
    )
