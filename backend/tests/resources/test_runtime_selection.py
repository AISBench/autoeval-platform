"""场景 Runtime 与数据集库存解析（预检接入）的纯逻辑测试。"""

from __future__ import annotations

from autoeval.resources.runtime_selection import asset_key_for, select_runtime

HARBOR = {
    "runtime_version": "v3.1-20261119-master-r2",
    "arch": "x86_64",
    "manifest_sha256": "a" * 64,
    "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "a" * 64,
    "is_default": True,
    "state": "installed",
}
HARBOR_OLD = {
    "runtime_version": "v3.1-20261119-master",
    "arch": "x86_64",
    "manifest_sha256": "b" * 64,
    "image_id": "autoeval/ais_bench-harbor_agent@sha256:" + "b" * 64,
    "is_default": False,
    "state": "installed",
}
DEEPSWE = {
    "dataset_key": "deepswe",
    "dataset_version": "0b9fabb",
    "manifest_sha256": "c" * 64,
    "node_path": "/home/yanhe/datasets/deep-swe/tasks",
    "bindings": {"tasks": "/home/yanhe/datasets/deep-swe/tasks"},
    "state": "ready",
}


def test_default_runtime_is_preferred_and_dataset_ready():
    parsed = select_runtime(
        [HARBOR_OLD, HARBOR],
        [DEEPSWE],
        tool="ais_bench",
        scenario="harbor_agent",
        dataset_keys=["deepswe"],
    )
    assert parsed["ready"] is True
    assert parsed["resolved_from"] == "default"
    assert parsed["runtime"]["runtime_version"] == HARBOR["runtime_version"]
    assert parsed["runtime"]["image_id"] == HARBOR["image_id"]
    assert parsed["datasets"][0]["manifest_sha256"] == "c" * 64
    assert parsed["datasets"][0]["bindings"] == DEEPSWE["bindings"]
    assert parsed["warnings"] == []


def test_explicit_version_wins_and_missing_version_blocks():
    old = dict(HARBOR_OLD)
    parsed = select_runtime(
        [HARBOR_OLD, old],
        [],
        tool="ais_bench",
        scenario="harbor_agent",
        runtime_version="v3.1-20261119-master",
    )
    assert parsed["resolved_from"] == "explicit"
    assert parsed["runtime"]["runtime_version"] == "v3.1-20261119-master"

    missing = select_runtime(
        [HARBOR],
        [],
        tool="ais_bench",
        scenario="harbor_agent",
        runtime_version="v9.9",
    )
    assert missing["ready"] is False
    assert missing["runtime"] is None
    assert missing["blockers"][0]["code"] == "runtime_not_installed"
    assert missing["blockers"][0]["details"]["available"] == [HARBOR["runtime_version"]]


def test_latest_installed_used_with_warning_when_default_missing():
    unset = dict(HARBOR, is_default=False)
    parsed = select_runtime(
        [dict(HARBOR_OLD, is_default=False), unset],
        [],
        tool="ais_bench",
        scenario="harbor_agent",
    )
    assert parsed["resolved_from"] == "latest"
    assert parsed["runtime"]["runtime_version"] == HARBOR["runtime_version"]
    assert "未设置默认" in parsed["warnings"][0]


def test_missing_runtime_and_arch_mismatch_block():
    empty = select_runtime([], [], tool="ais_bench", scenario="harbor_agent")
    assert empty["runtime"] is None
    assert empty["blockers"][0]["code"] == "runtime_not_installed"

    wrong_arch = select_runtime(
        [HARBOR],
        [],
        tool="ais_bench",
        scenario="harbor_agent",
        arch="aarch64",
    )
    assert wrong_arch["blockers"][0]["code"] == "arch_unsupported"
    assert wrong_arch["blockers"][0]["details"] == {
        "requested": "aarch64",
        "installed": "x86_64",
    }


def test_unprepared_dataset_blocks_with_available_keys():
    pending = dict(DEEPSWE, state="preparing")
    parsed = select_runtime(
        [HARBOR],
        [pending],
        tool="ais_bench",
        scenario="harbor_agent",
        dataset_keys=["deepswe", "automation_bench"],
    )
    assert parsed["ready"] is False
    codes = [item["code"] for item in parsed["blockers"]]
    assert codes == ["dataset_asset_not_prepared", "dataset_asset_not_prepared"]
    assert parsed["blockers"][0]["details"]["dataset_key"] == "deepswe"
    assert parsed["blockers"][0]["details"]["available"] == ["deepswe"]


def test_asset_keys_map_display_names():
    assert asset_key_for("GPQA") == "gpqa"
    assert asset_key_for("MMMU-Pro") == "mmmu_pro"
    assert asset_key_for("DeepSWE") == "deepswe"
    assert asset_key_for("AutomationBench") == "automation_bench"
    assert asset_key_for("Squad") is None


def test_version_ordering_prefers_newer_without_default():
    newer = {
        "runtime_version": "v3.1-20261207-master",
        "arch": "x86_64",
        "manifest_sha256": "d" * 64,
        "image_id": "x@sha256:" + "d" * 64,
        "is_default": False,
        "state": "installed",
    }
    parsed = select_runtime(
        [dict(HARBOR_OLD, is_default=False), newer],
        [],
        tool="ais_bench",
        scenario="harbor_agent",
    )
    assert parsed["runtime"]["runtime_version"] == newer["runtime_version"]
    assert parsed["resolved_from"] == "latest"


def test_multiple_asset_versions_select_deterministically():
    base = {
        "dataset_key": "gpqa",
        "state": "ready",
        "node_path": "/data/gpqa",
        "bindings": {"data": "/data/gpqa"},
    }
    first = {**base, "dataset_version": "v1", "manifest_sha256": "a" * 64}
    second = {**base, "dataset_version": "v2", "manifest_sha256": "b" * 64}
    runtime = [HARBOR_OLD]
    one = select_runtime(runtime, [first, second], tool="ais_bench", scenario="harbor_agent", dataset_keys=["gpqa"])
    two = select_runtime(runtime, [second, first], tool="ais_bench", scenario="harbor_agent", dataset_keys=["gpqa"])
    assert one["datasets"] == two["datasets"]
    assert one["datasets"][0]["dataset_version"] == "v2"


def test_full_asset_preferred_over_smoke_when_both_prepared():
    base = {
        "dataset_key": "gpqa",
        "state": "ready",
        "node_path": "/data/gpqa",
        "bindings": {"root": "/data/gpqa"},
    }
    smoke = {
        **base,
        "dataset_version": "smoke-v1",
        "manifest_sha256": "a" * 64,
        "node_path": "/data/gpqa-smoke",
    }
    full = {
        **base,
        "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        "manifest_sha256": "b" * 64,
        "node_path": "/data/gpqa-full",
    }
    parsed = select_runtime(
        [HARBOR],
        [
            {**smoke, "asset_scope": "smoke"},
            {**full, "asset_scope": "full"},
        ],
        tool="ais_bench",
        scenario="llm_accuracy",
        dataset_keys=["gpqa"],
    )
    assert parsed["ready"] is True
    assert parsed["datasets"][0]["dataset_version"] == full["dataset_version"]
    assert parsed["datasets"][0]["node_path"] == full["node_path"]
    assert parsed["datasets"][0]["asset_scope"] == "full"
    assert parsed["datasets"][0]["is_smoke"] is False


def test_full_asset_publication_blocker_lists_missing_versions():
    from autoeval.resources.runtime_selection import full_asset_publication_blockers

    blockers = full_asset_publication_blockers(
        {
            "assets": [
                {
                    "tool": "ais_bench",
                    "scenario": "llm_accuracy",
                    "dataset_key": "gpqa",
                    "dataset_version": "smoke-v1",
                }
            ]
        },
        tool="ais_bench",
        scenario="llm_accuracy",
        dataset_keys=["gpqa"],
        full_versions_by_key={"gpqa": ["41d1213cd7a49986-7dc0ce231c63"]},
    )
    assert len(blockers) == 1
    assert blockers[0].code == "full_dataset_asset_not_published"
    assert blockers[0].details["missing"] == [
        {
            "dataset_key": "gpqa",
            "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
        }
    ]
    assert blockers[0].details["published_versions"] == ["smoke-v1"]

    published = full_asset_publication_blockers(
        {
            "assets": [
                {
                    "tool": "ais_bench",
                    "scenario": "llm_accuracy",
                    "dataset_key": "gpqa",
                    "dataset_version": "41d1213cd7a49986-7dc0ce231c63",
                }
            ]
        },
        tool="ais_bench",
        scenario="llm_accuracy",
        dataset_keys=["gpqa"],
        full_versions_by_key={"gpqa": ["41d1213cd7a49986-7dc0ce231c63"]},
    )
    assert published == []

    other_full = full_asset_publication_blockers(
        {
            "assets": [
                {
                    "tool": "ais_bench",
                    "scenario": "llm_accuracy",
                    "dataset_key": "gpqa",
                    "dataset_version": "v1",
                    "asset_scope": "full",
                }
            ]
        },
        tool="ais_bench",
        scenario="llm_accuracy",
        dataset_keys=["gpqa"],
        full_versions_by_key={"gpqa": ["v2"]},
    )
    assert len(other_full) == 1
    assert other_full[0].details["missing"] == [
        {"dataset_key": "gpqa", "dataset_version": "v2"}
    ]


def test_exact_frozen_versions_ignore_default_switch_and_newer_asset():
    from autoeval.resources.runtime_selection import dataset_version_matches

    base = {
        "dataset_key": "gpqa",
        "state": "ready",
        "node_path": "/data/gpqa-v1",
        "bindings": {"root": "/data/gpqa-v1"},
    }
    frozen_asset = {**base, "dataset_version": "v1", "manifest_sha256": "a" * 64}
    newer_asset = {
        **base,
        "dataset_version": "v2",
        "manifest_sha256": "b" * 64,
        "node_path": "/data/gpqa-v2",
        "bindings": {"root": "/data/gpqa-v2"},
    }
    frozen_runtime = dict(HARBOR_OLD, is_default=False)
    switched_default = dict(HARBOR, is_default=True)
    parsed = select_runtime(
        [frozen_runtime, switched_default],
        [frozen_asset, newer_asset],
        tool="ais_bench",
        scenario="harbor_agent",
        dataset_keys=["gpqa"],
        runtime_version=frozen_runtime["runtime_version"],
        runtime_manifest_sha256=frozen_runtime["manifest_sha256"],
        asset_versions={"gpqa": "v1"},
        asset_manifest_sha256s={"gpqa": "a" * 64},
    )
    assert parsed["ready"] is True
    assert parsed["runtime"]["runtime_version"] == frozen_runtime["runtime_version"]
    assert parsed["runtime"]["manifest_sha256"] == frozen_runtime["manifest_sha256"]
    assert parsed["datasets"][0]["dataset_version"] == "v1"
    assert parsed["datasets"][0]["node_path"] == "/data/gpqa-v1"

    missing = select_runtime(
        [switched_default],
        [newer_asset],
        tool="ais_bench",
        scenario="harbor_agent",
        dataset_keys=["gpqa"],
        runtime_version=frozen_runtime["runtime_version"],
        runtime_manifest_sha256=frozen_runtime["manifest_sha256"],
        asset_versions={"gpqa": "v1"},
        asset_manifest_sha256s={"gpqa": "a" * 64},
    )
    assert missing["ready"] is False
    assert {item["code"] for item in missing["blockers"]} == {
        "runtime_not_installed",
        "dataset_asset_not_prepared",
    }
    assert dataset_version_matches("v1.1-0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea", {}, "0b9fabb")
    assert not dataset_version_matches("v1.1-0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea", {}, "v2")
