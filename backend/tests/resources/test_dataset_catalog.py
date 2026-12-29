"""数据集部署后自动登记样本范围的纯逻辑测试。"""

from __future__ import annotations

from autoeval.resources.dataset_catalog import (
    DATASET_CATALOG,
    DEFAULT_CONTRACTS,
    PROFILE_DATASET_NAMES,
    SCENARIO_FAMILIES,
    manifest_samples,
)


def test_manifest_samples_builds_deterministic_identity_from_cases():
    entry = {
        "dataset_key": "deepswe",
        "dataset_version": "0b9fabb",
        "cases": [
            {
                "case_id": "case-1",
                "reference": "registry/case:1",
                "image_id": "sha256:" + "a" * 64,
            },
            {
                "case_id": "case-2",
                "reference": "registry/case:2",
                "image_id": "sha256:" + "b" * 64,
            },
        ],
    }
    first = manifest_samples(entry)
    second = manifest_samples(entry)
    assert [item["sample_id"] for item in first] == ["case-1", "case-2"]
    assert first == second
    assert all(len(item["sha256"]) == 64 for item in first)
    assert first[0]["sha256"] != first[1]["sha256"]
    # 同一 case 的镜像身份变化会改变样本摘要
    changed = {
        **entry,
        "cases": [
            {**entry["cases"][0], "image_id": "sha256:" + "c" * 64},
            entry["cases"][1],
        ],
    }
    assert manifest_samples(changed)[0]["sha256"] != first[0]["sha256"]


def test_manifest_samples_deduplicates_and_skips_entries_without_cases():
    assert manifest_samples({"cases": []}) == []
    samples = manifest_samples(
        {"cases": [{"case_id": "a"}, {"case_id": "a"}, {"reference": "x"}]}
    )
    assert [item["sample_id"] for item in samples] == ["a"]


def test_catalog_and_profile_mappings_cover_named_datasets_and_scenarios():
    assert DATASET_CATALOG["deepswe"] == ("DeepSWE", "DeepSWE")
    assert PROFILE_DATASET_NAMES["gpqa-diamond"] == "GPQA"
    assert SCENARIO_FAMILIES["pier_agent"] == "pier"
    assert ("DeepSWE", "pier") in DEFAULT_CONTRACTS
    assert ("DeepSWE", "harbor") in DEFAULT_CONTRACTS
    pier = DEFAULT_CONTRACTS[("DeepSWE", "pier")]
    assert pier["family"] == "pier" and pier["source_url"].startswith("https://")
