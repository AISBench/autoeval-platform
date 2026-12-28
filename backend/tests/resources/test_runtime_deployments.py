"""Runtime 部署编排的纯逻辑与鉴权契约测试（不依赖数据库）。"""

from __future__ import annotations

import inspect

import pytest
from fastapi.params import Depends as DependsParam

from autoeval.identity.guards import require_admin
from autoeval.resources.runtime_deployments import (
    DeploymentError,
    aggregate_status,
    apply_default,
    check_deployment_connectivity,
    component_view,
    create_deployment,
    dataset_assets_for,
    deployment_logs,
    get_deployment,
    list_asset_inventory,
    list_runtime_releases,
    plan_components,
    release_view,
    resolve_dataset_selection,
    resolve_runtime_selection,
    retry_deployment,
    retryable_components,
    select_release,
    select_releases,
    switch_default_runtime,
)

HEX_A = "a" * 64
HEX_B = "b" * 64
ASSETS = [
    {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": "gpqa",
        "dataset_version": "smoke-v1",
        "manifest_sha256": "1" * 64,
        "architectures": ["x86_64", "aarch64"],
        "bindings": [{"name": "root", "default_path": "/opt/autoeval/assets/gpqa"}],
        "files": [
            {"binding": "root", "path": "gpqa_diamond.csv", "size": 126, "sha256": "2" * 64}
        ],
        "directories": [],
        "cases": [],
        "case_count": 0,
        "file_count": 1,
        "loader": "gpqa loader",
        "source": "fixture",
        "available": True,
        "unavailable_reason": None,
    },
    {
        "tool": "ais_bench",
        "scenario": "harbor_agent",
        "dataset_key": "deepswe",
        "dataset_version": "0b9fabb",
        "manifest_sha256": "3" * 64,
        "architectures": ["x86_64"],
        "bindings": [{"name": "tasks", "default_path": "/opt/autoeval/assets/deepswe/tasks"}],
        "files": [],
        "directories": [{"binding": "tasks", "path": ".", "min_entries": 113}],
        "cases": [{"case_id": "c1", "reference": "registry/case:1", "image_id": "sha256:" + "4" * 64}],
        "case_count": 1,
        "file_count": 0,
        "loader": "harbor tasks",
        "source": "fixture",
        "available": True,
        "unavailable_reason": None,
    },
    {
        "tool": "ais_bench",
        "scenario": "harbor_agent",
        "dataset_key": "automation_bench",
        "dataset_version": "latest",
        "manifest_sha256": "5" * 64,
        "architectures": ["x86_64"],
        "bindings": [{"name": "tasks", "default_path": "/opt/autoeval/assets/automation/tasks"}],
        "files": [],
        "directories": [],
        "cases": [],
        "case_count": 0,
        "file_count": 0,
        "loader": "",
        "source": "",
        "available": False,
        "unavailable_reason": "未登记可信来源",
    },
]
INDEX = {
    "releases": [
        {
            "tool": "ais_bench",
            "scenario": "llm_accuracy",
            "runtime_version": "v3.1",
            "os": "linux",
            "arch": "x86_64",
            "manifest_sha256": HEX_A,
            "image_id": "autoeval/ais_bench-llm_accuracy@sha256:" + HEX_A,
            "package_bytes": 1024,
        },
        {
            "tool": "ais_bench",
            "scenario": "llm_accuracy",
            "runtime_version": "v3.1",
            "os": "linux",
            "arch": "aarch64",
            "manifest_sha256": HEX_B,
            "image_id": "autoeval/ais_bench-llm_accuracy@sha256:" + HEX_B,
            "package_bytes": 2048,
        },
        {
            "tool": "ais_bench",
            "scenario": "harbor_agent",
            "runtime_version": "v3.1",
            "os": "linux",
            "arch": "x86_64",
            "manifest_sha256": "c" * 64,
            "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "c" * 64,
            "package_bytes": 4096,
        },
    ],
    "assets": ASSETS,
}


def test_select_releases_filters_tool_and_scenario():
    # 同版本按架构名排序：aarch64 在 x86_64 之前
    assert [item["manifest_sha256"] for item in select_releases(INDEX, "ais_bench", "llm_accuracy")] == [
        HEX_B,
        HEX_A,
    ]
    assert select_releases(INDEX, "ais_bench", "unknown") == []


def test_select_release_by_manifest_and_arch():
    x86 = select_release(INDEX, "ais_bench", "llm_accuracy", arch="x86_64")
    assert x86["manifest_sha256"] == HEX_A
    chosen = select_release(INDEX, "ais_bench", "llm_accuracy", manifest_sha256=HEX_B)
    assert chosen["arch"] == "aarch64"


def test_select_release_reports_missing_and_arch_block():
    with pytest.raises(DeploymentError) as excinfo:
        select_release(INDEX, "ais_bench", "missing")
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "release_not_found"

    with pytest.raises(DeploymentError) as excinfo:
        select_release(INDEX, "ais_bench", "harbor_agent", arch="aarch64")
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "arch_unsupported"
    assert excinfo.value.details["supported"] == ["x86_64"]

    with pytest.raises(DeploymentError):
        select_release(INDEX, "ais_bench", "llm_accuracy", manifest_sha256="d" * 64)


def _resolved(key: str, version: str, digest: str, target: str = "/opt/autoeval/assets/x"):
    return {
        "dataset_key": key,
        "dataset_version": version,
        "manifest_sha256": digest,
        "target_dir": target,
        "bindings_resolved": {"root": target},
    }


def test_plan_components_queues_datasets_for_node_side_verification():
    """数据集组件一律入队：跳过由执行端按绑定目录与资产标记判断。"""
    runtime = {"manifest_sha256": HEX_A}
    datasets = [
        _resolved("gpqa", "v1", HEX_B),
        _resolved("mmmu_pro", "v1", HEX_A, "/srv/mmmu"),
    ]
    components = plan_components(runtime, datasets)
    assert [item["state"] for item in components] == ["queued", "queued", "queued"]
    assert components[0]["component_kind"] == "runtime"
    assert components[1]["component_key"] == "gpqa"
    assert components[1]["bindings"] == {"root": "/opt/autoeval/assets/x"}
    assert components[1]["manifest_sha256"] == HEX_B
    assert components[2]["target_dir"] == "/srv/mmmu"

    forced = plan_components(runtime, [dict(datasets[0], force=True)])
    assert forced[1]["force"] is True
    assert forced[1]["state"] == "queued"


def test_dataset_assets_for_marks_arch_block_and_unavailable():
    rows = {item["dataset_key"]: item for item in dataset_assets_for(INDEX, "ais_bench", "harbor_agent", "x86_64")}
    assert rows["deepswe"]["arch_supported"] is True
    assert rows["automation_bench"]["available"] is False

    blocked = dataset_assets_for(INDEX, "ais_bench", "harbor_agent", "aarch64")
    assert all(item["arch_supported"] is False for item in blocked)
    assert "x86_64" in blocked[0]["unsupported_reason"]


def test_resolve_dataset_selection_defaults_to_latest_version_and_bindings():
    resolved = resolve_dataset_selection(INDEX, "ais_bench", "harbor_agent", {"dataset_key": "deepswe"}, "x86_64")
    assert resolved["dataset_version"] == "0b9fabb"
    assert resolved["target_dir"] == "/opt/autoeval/assets/deepswe/tasks"
    assert resolved["bindings_resolved"] == {"tasks": "/opt/autoeval/assets/deepswe/tasks"}

    overridden = resolve_dataset_selection(
        INDEX,
        "ais_bench",
        "harbor_agent",
        {
            "dataset_key": "deepswe",
            "dataset_version": "0b9fabb",
            "bindings": [{"name": "tasks", "path": "/home/yanhe/datasets/deep-swe/tasks"}],
            "force": True,
        },
        "x86_64",
    )
    assert overridden["target_dir"] == "/home/yanhe/datasets/deep-swe/tasks"
    assert overridden["force"] is True


def test_resolve_dataset_selection_rejects_bad_selection():
    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(INDEX, "ais_bench", "llm_accuracy", {"dataset_key": "squad"}, "x86_64")
    assert excinfo.value.code == "dataset_not_found"
    assert excinfo.value.details["known"] == ["gpqa"]

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            INDEX, "ais_bench", "llm_accuracy", {"dataset_key": "gpqa", "dataset_version": "v9"}, "x86_64"
        )
    assert excinfo.value.code == "dataset_version_not_found"

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            INDEX, "ais_bench", "harbor_agent", {"dataset_key": "automation_bench"}, "x86_64"
        )
    assert excinfo.value.code == "dataset_unavailable"

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(INDEX, "ais_bench", "harbor_agent", {"dataset_key": "deepswe"}, "aarch64")
    assert excinfo.value.code == "arch_unsupported"
    assert excinfo.value.details["supported"] == ["x86_64"]

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            INDEX,
            "ais_bench",
            "llm_accuracy",
            {"dataset_key": "gpqa", "bindings": [{"name": "images", "path": "/tmp"}]},
            "x86_64",
        )
    assert excinfo.value.code == "invalid_binding"

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            INDEX,
            "ais_bench",
            "llm_accuracy",
            {"dataset_key": "gpqa", "bindings": [{"name": "root", "path": "relative/dir"}]},
            "x86_64",
        )
    assert excinfo.value.code == "invalid_binding_path"


def _llm_asset(key: str, version: str, digest: str, cases: int = 0, scope: str | None = None) -> dict:
    asset = {
        "tool": "ais_bench",
        "scenario": "llm_accuracy",
        "dataset_key": key,
        "dataset_version": version,
        "manifest_sha256": digest,
        "architectures": ["x86_64", "aarch64"],
        "bindings": [{"name": "root", "default_path": f"/opt/autoeval/assets/{key}/{version}"}],
        "files": [],
        "directories": [],
        "cases": [{"case_id": f"case-{index}"} for index in range(cases)],
        "case_count": cases,
        "file_count": 0,
        "loader": "llm_accuracy loader",
        "source": "fixture",
        "available": True,
        "unavailable_reason": None,
    }
    if scope is not None:
        asset["asset_scope"] = scope
    return asset


def test_resolve_dataset_selection_prefers_full_over_smoke_by_default():
    index = {
        "releases": [],
        "assets": [
            _llm_asset("gpqa", "smoke-v1", "1" * 64),
            _llm_asset("gpqa", "41d1213cd7a49986-7dc0ce231c63", "2" * 64, 198),
        ],
    }
    resolved = resolve_dataset_selection(
        index, "ais_bench", "llm_accuracy", {"dataset_key": "gpqa"}, "x86_64"
    )
    assert resolved["dataset_version"] == "41d1213cd7a49986-7dc0ce231c63"
    assert resolved["case_count"] == 198

    # 显式选择 smoke 仍允许，用于冒烟验证（即使已登记全量版本）
    smoke = resolve_dataset_selection(
        index,
        "ais_bench",
        "llm_accuracy",
        {"dataset_key": "gpqa", "dataset_version": "smoke-v1"},
        "x86_64",
        full_manifest_versions=["41d1213cd7a49986-7dc0ce231c63"],
    )
    assert smoke["dataset_version"] == "smoke-v1"


def test_resolve_dataset_selection_uses_declared_scope_not_version_name():
    index = {
        "releases": [],
        "assets": [
            _llm_asset("gpqa", "fixture-2026", "1" * 64, scope="smoke"),
            _llm_asset("gpqa", "release-candidate", "2" * 64, 198, scope="full"),
        ],
    }
    resolved = resolve_dataset_selection(
        index, "ais_bench", "llm_accuracy", {"dataset_key": "gpqa"}, "x86_64"
    )
    assert resolved["dataset_version"] == "release-candidate"


def test_resolve_dataset_selection_blocks_when_only_smoke_is_published():
    index = {
        "releases": [],
        "assets": [_llm_asset("gpqa", "smoke-v1", "1" * 64)],
    }
    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            index,
            "ais_bench",
            "llm_accuracy",
            {"dataset_key": "gpqa"},
            "x86_64",
            full_manifest_versions=["41d1213cd7a49986-7dc0ce231c63"],
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "full_dataset_asset_not_published"
    assert excinfo.value.details["missing"] == [
        {
            "dataset_key": "gpqa",
            "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        }
    ]
    assert excinfo.value.details["published_versions"] == ["smoke-v1"]

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            index,
            "ais_bench",
            "llm_accuracy",
            {
                "dataset_key": "gpqa",
                "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
            },
            "x86_64",
            full_manifest_versions=["41d1213cd7a49986-7dc0ce231c63"],
        )
    assert excinfo.value.code == "full_dataset_asset_not_published"


def test_resolve_dataset_selection_blocks_when_other_full_version_published():
    index = {
        "releases": [],
        "assets": [
            _llm_asset("gpqa", "v1", "1" * 64, 198, scope="full"),
        ],
    }
    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            index,
            "ais_bench",
            "llm_accuracy",
            {"dataset_key": "gpqa"},
            "x86_64",
            full_manifest_versions=["v2"],
        )
    assert excinfo.value.code == "full_dataset_asset_not_published"
    assert excinfo.value.details["missing"] == [
        {"dataset_key": "gpqa", "dataset_version": "v2"}
    ]
    assert excinfo.value.details["published_versions"] == ["v1"]

    with pytest.raises(DeploymentError) as excinfo:
        resolve_dataset_selection(
            index,
            "ais_bench",
            "llm_accuracy",
            {"dataset_key": "gpqa", "dataset_version": "v1"},
            "x86_64",
            full_manifest_versions=["v2"],
        )
    assert excinfo.value.code == "full_dataset_asset_not_published"
    assert excinfo.value.details["missing"] == [
        {"dataset_key": "gpqa", "dataset_version": "v2"}
    ]


HOST_ASSETS = {
    "asset_key": "mini-swe-agent",
    "asset_version": "debian-12-x86_64",
    "target_dir": "/home/yanhe/agent-deps/mini-swe-agent",
    "object": "host-assets.tar.zst",
    "size": 496 * 1024 * 1024,
    "sha256": "f" * 64,
}


def test_plan_components_adds_requested_host_asset_component():
    runtime = {"manifest_sha256": HEX_A, "host_assets": HOST_ASSETS}
    # 未勾选可选依赖时不生成组件
    assert [item["component_kind"] for item in plan_components(runtime, [])] == ["runtime"]

    components = plan_components(runtime, [], {}, ["mini-swe-agent"])
    assert [item["component_kind"] for item in components] == ["runtime", "host_asset"]
    host = components[1]
    assert host["component_key"] == "mini-swe-agent"
    assert host["dataset_version"] == "debian-12-x86_64"
    assert host["manifest_sha256"] == HOST_ASSETS["sha256"]
    assert host["object_name"] == "host-assets.tar.zst"
    assert host["target_dir"] == HOST_ASSETS["target_dir"]
    assert host["state"] == "queued"


def test_plan_components_rejects_unavailable_host_asset():
    runtime = {"manifest_sha256": HEX_A, "host_assets": HOST_ASSETS}
    with pytest.raises(DeploymentError) as excinfo:
        plan_components(runtime, [], {}, ["other-dep"])
    assert excinfo.value.code == "host_asset_not_available"

    with pytest.raises(DeploymentError) as excinfo:
        plan_components({"manifest_sha256": HEX_A}, [], {}, ["mini-swe-agent"])
    assert excinfo.value.code == "host_asset_not_available"


def test_plan_components_skips_installed_host_asset_and_honours_drift():
    runtime = {"manifest_sha256": HEX_A, "host_assets": HOST_ASSETS}
    installed = {("mini-swe-agent", "debian-12-x86_64"): {"state": "installed", "sha256": "f" * 64}}
    assert plan_components(runtime, [], installed, ["mini-swe-agent"])[1]["state"] == "skipped"

    drifted = {("mini-swe-agent", "debian-12-x86_64"): {"state": "installed", "sha256": HEX_B}}
    assert plan_components(runtime, [], drifted, ["mini-swe-agent"])[1]["state"] == "queued"

    failed = {("mini-swe-agent", "debian-12-x86_64"): {"state": "failed", "sha256": "f" * 64}}
    assert plan_components(runtime, [], failed, ["mini-swe-agent"])[1]["state"] == "queued"


def test_plan_components_uses_resolved_dataset_identity():
    components = plan_components(
        {"manifest_sha256": HEX_A}, [_resolved("gpqa", "smoke-v1", "1" * 64)]
    )
    assert components[1]["component_kind"] == "dataset"
    assert components[1]["dataset_version"] == "smoke-v1"
    # 数据集组件的行摘要是资产清单身份，不是 Runtime 清单摘要
    assert components[1]["manifest_sha256"] == "1" * 64
    assert components[1]["state"] == "queued"


def test_release_view_exposes_full_smoke_and_sample_count():
    index = {
        "releases": [],
        "assets": [
            _llm_asset("gpqa", "smoke-v1", "1" * 64),
            _llm_asset("gpqa", "41d1213cd7a49986-7dc0ce231c63", "2" * 64, 198),
        ],
    }
    view = release_view(
        {"tool": "ais_bench", "scenario": "llm_accuracy"},
        {},
        arch="x86_64",
        asset_entries=dataset_assets_for(index, "ais_bench", "llm_accuracy", "x86_64"),
    )
    assets = {item["dataset_version"]: item for item in view["dataset_assets"]}
    assert assets["smoke-v1"]["is_smoke"] is True
    assert assets["smoke-v1"]["case_count"] == 0
    full = assets["41d1213cd7a49986-7dc0ce231c63"]
    assert full["is_smoke"] is False
    assert full["case_count"] == 198
    assert full["sample_count"] == 198


def test_release_view_exposes_host_assets_and_dataset_assets():
    entry = dict(INDEX["releases"][2], host_assets=HOST_ASSETS)
    view = release_view(
        entry,
        {},
        arch="x86_64",
        asset_entries=dataset_assets_for(INDEX, "ais_bench", "harbor_agent", "x86_64"),
        prepared={
            ("deepswe", "0b9fabb"): {
                "state": "ready",
                "manifest_sha256": "3" * 64,
                "bindings": {"tasks": "/home/yanhe/datasets/deep-swe/tasks"},
            }
        },
    )
    assert view["host_assets"]["asset_key"] == "mini-swe-agent"
    assets = {item["dataset_key"]: item for item in view["dataset_assets"]}
    assert assets["deepswe"]["dataset_version"] == "0b9fabb"
    assert assets["deepswe"]["case_count"] == 1
    assert assets["deepswe"]["prepared"] is True
    # 上次成功准备的绑定路径随视图返回，页面据此回填
    assert assets["deepswe"]["prepared_bindings"] == {
        "tasks": "/home/yanhe/datasets/deep-swe/tasks"
    }
    assert assets["automation_bench"]["available"] is False
    assert assets["automation_bench"]["prepared_bindings"] is None
    assert "未登记可信来源" in assets["automation_bench"]["unavailable_reason"]


def test_release_view_falls_back_to_node_path_for_legacy_inventory():
    """旧库存行只有 node_path：按首个绑定名回填，不退回无关缺省目录。"""
    entry = dict(INDEX["releases"][2])
    view = release_view(
        entry,
        {},
        arch="x86_64",
        asset_entries=dataset_assets_for(INDEX, "ais_bench", "harbor_agent", "x86_64"),
        prepared={
            ("deepswe", "0b9fabb"): {
                "state": "ready",
                "manifest_sha256": "3" * 64,
                "node_path": "/home/yanhe/datasets/deep-swe/tasks",
                "bindings": None,
            }
        },
    )
    assets = {item["dataset_key"]: item for item in view["dataset_assets"]}
    assert assets["deepswe"]["prepared_bindings"] == {
        "tasks": "/home/yanhe/datasets/deep-swe/tasks"
    }


def test_release_view_prepared_bindings_scoped_by_tool_and_scenario():
    """同一 dataset_key/版本被 Harbor 与 Pier 共用时，已准备路径不能串用。"""
    harbor = dict(INDEX["releases"][2])
    pier = dict(harbor, tool="pier", scenario="pier_agent")
    prepared = {
        ("ais_bench", "harbor_agent", "deepswe", "0b9fabb"): {
            "state": "ready",
            "manifest_sha256": "3" * 64,
            "bindings": {"tasks": "/home/yanhe/assets/harbor_agent/deepswe/tasks"},
        },
        ("pier", "pier_agent", "deepswe", "0b9fabb"): {
            "state": "ready",
            "manifest_sha256": "6" * 64,
            "bindings": {"tasks": "/home/yanhe/assets/pier_agent/deepswe/tasks"},
        },
    }
    harbor_assets = release_view(
        harbor,
        {},
        arch="x86_64",
        asset_entries=[ASSETS[1]],
        prepared=prepared,
    )["dataset_assets"]
    pier_assets = release_view(
        pier,
        {},
        arch="x86_64",
        asset_entries=[dict(ASSETS[1], tool="pier", scenario="pier_agent", manifest_sha256="6" * 64)],
        prepared=prepared,
    )["dataset_assets"]
    assert harbor_assets[0]["prepared_bindings"] == {
        "tasks": "/home/yanhe/assets/harbor_agent/deepswe/tasks"
    }
    assert pier_assets[0]["prepared_bindings"] == {
        "tasks": "/home/yanhe/assets/pier_agent/deepswe/tasks"
    }


def test_plan_components_rejects_duplicate_dataset():
    with pytest.raises(DeploymentError) as excinfo:
        plan_components(
            {"manifest_sha256": HEX_A},
            [
                _resolved("gpqa", "v1", HEX_A),
                _resolved("gpqa", "v1", HEX_A),
            ],
            {},
        )
    assert excinfo.value.code == "duplicate_dataset"


def test_aggregate_status_transitions():
    assert aggregate_status([]) == "queued"
    assert aggregate_status(["queued", "succeeded"]) == "running"
    assert aggregate_status(["succeeded", "skipped"]) == "succeeded"
    assert aggregate_status(["failed", "failed"]) == "failed"
    assert aggregate_status(["failed", "succeeded"]) == "partial"
    assert aggregate_status(["needs_reconcile", "succeeded"]) == "partial"


def test_retryable_components_only_failed_items():
    components = [
        {"component_key": "runtime", "state": "succeeded"},
        {"component_key": "gpqa", "state": "failed"},
        {"component_key": "mmmu_pro", "state": "needs_reconcile"},
    ]
    selected = retryable_components(components, ["gpqa", "mmmu_pro"])
    assert [item["component_key"] for item in selected] == ["gpqa", "mmmu_pro"]

    with pytest.raises(DeploymentError) as excinfo:
        retryable_components(components, ["runtime"])
    assert excinfo.value.code == "component_not_retryable"
    assert excinfo.value.details["failed"] == ["gpqa", "mmmu_pro"]


def test_apply_default_keeps_single_default():
    values = [
        {"manifest_sha256": HEX_A, "is_default": False},
        {"manifest_sha256": HEX_B, "is_default": True},
    ]
    updated = apply_default(values, HEX_A)
    assert [(item["manifest_sha256"], item["is_default"]) for item in updated] == [
        (HEX_A, True),
        (HEX_B, False),
    ]
    with pytest.raises(DeploymentError) as excinfo:
        apply_default(updated, "f" * 64)
    assert excinfo.value.code == "inventory_not_found"


def test_apply_default_rejects_uninstalled_target_and_keeps_existing_default():
    values = [
        {"manifest_sha256": HEX_A, "is_default": True, "state": "installed"},
        {"manifest_sha256": HEX_B, "is_default": False, "state": "pending"},
        {"manifest_sha256": "c" * 64, "is_default": False, "state": "failed"},
    ]
    for bad in (HEX_B, "c" * 64):
        with pytest.raises(DeploymentError) as excinfo:
            apply_default(values, bad)
        assert excinfo.value.code == "runtime_not_installed"
        assert [(item["manifest_sha256"], item["is_default"]) for item in values] == [
            (HEX_A, True),
            (HEX_B, False),
            ("c" * 64, False),
        ]


def test_release_view_marks_arch_block_and_inventory_flags():
    installed = {HEX_A: {"state": "installed", "is_default": True}}
    view = release_view(INDEX["releases"][0], installed, arch="x86_64")
    assert view["deployable"] is True
    assert view["installed"] is True
    assert view["is_default"] is True
    assert view["unsupported_reason"] is None

    blocked = release_view(INDEX["releases"][0], {}, arch="aarch64")
    assert blocked["deployable"] is False
    assert "aarch64" in blocked["unsupported_reason"]


def test_component_view_exposes_receipt():
    class Row:
        component_kind = "runtime"
        component_key = "runtime"
        dataset_version = None
        manifest_sha256 = HEX_A
        object_name = "image.docker.tar.zst"
        target_dir = None
        bindings = None
        force = False
        state = "succeeded"
        stage = "verifying"
        attempt_id = "a" * 32
        transferred_bytes = 10
        error_code = None
        error_message = None
        receipt = {"kind": "runtime", "image_digest": "sha256:" + HEX_A}  # noqa: RUF012

    view = component_view(Row())
    assert view["receipt"]["image_digest"] == "sha256:" + HEX_A


@pytest.mark.parametrize(
    "handler",
    [
        list_runtime_releases,
        list_asset_inventory,
        resolve_runtime_selection,
        check_deployment_connectivity,
        create_deployment,
        get_deployment,
        retry_deployment,
        deployment_logs,
        switch_default_runtime,
    ],
)
def test_deployment_routes_require_admin(handler):
    default = inspect.signature(handler).parameters["principal"].default
    assert isinstance(default, DependsParam)
    assert default.dependency is require_admin
