"""数据集部署后自动登记样本范围的纯逻辑测试。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from autoeval.resources.dataset_catalog import (
    DATASET_CATALOG,
    DEFAULT_CONTRACTS,
    PROFILE_DATASET_NAMES,
    SCENARIO_FAMILIES,
    _ensure_profile,
    _profile_contract_matches,
    full_dataset_manifest_versions,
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


@pytest.mark.asyncio
async def test_full_dataset_manifest_versions_ranks_by_manifest_registration_time():
    class Session:
        async def execute(self, _statement):
            rows = [
                ("DeepSWE", "deepswe-20261020-113", {}, datetime(2026, 11, 24, tzinfo=UTC)),
                (
                    "DeepSWE",
                    "v1.1-0b9fab",
                    {"deployment_dataset_versions": ["0b9fabb"]},
                    datetime(2026, 12, 21, tzinfo=UTC),
                ),
            ]
            return SimpleNamespace(all=lambda: rows)

    result = await full_dataset_manifest_versions(Session(), ["deepswe"])
    assert result == {"deepswe": ["0b9fabb"]}


def test_profile_contract_match_requires_declared_family_and_scorer():
    declared = {"family": "aisbench", "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py"}
    assert _profile_contract_matches(
        {"family": "aisbench", "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py"},
        declared,
    )
    assert not _profile_contract_matches(
        {"family": "aisbench", "scorer_reference": "ais_bench/benchmark/datasets/gpqa.py"},
        declared,
    )
    assert not _profile_contract_matches(
        {"family": "harbor", "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py"},
        declared,
    )
    assert _profile_contract_matches({"family": "anything"}, None)


@pytest.mark.asyncio
async def test_ensure_profile_does_not_reuse_legacy_profile_with_wrong_scorer():
    legacy = SimpleNamespace(
        contract={
            "family": "aisbench",
            "scorer_reference": "ais_bench/benchmark/datasets/gpqa.py",
        }
    )
    declared = {
        "family": "aisbench",
        "source_url": "https://github.com/AISBench/benchmark",
        "revision": "525ed1779f50a8ac068b8638771f633a151e769f",
        "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py",
        "scorer_sha256": "0" * 64,
        "parallelism_owner": "tool",
    }

    class Session:
        def __init__(self):
            self.scalars = 0
            self.added = []

        async def scalar(self, _statement):
            self.scalars += 1
            if self.scalars == 1:
                return legacy
            if self.scalars == 2:
                return legacy
            return None

        def add(self, row):
            self.added.append(row)

        async def flush(self):
            for row in self.added:
                if getattr(row, "id", None) is None:
                    row.id = uuid.uuid4()

    session = Session()
    full = SimpleNamespace(id=uuid.uuid4(), sha256="a" * 64)
    profile = await _ensure_profile(
        session,
        SimpleNamespace(scenario="llm_accuracy"),
        asset=SimpleNamespace(asset_key="MMMU-Pro", name="MMMU-Pro"),
        full=full,
        lite=None,
        entry={"platform": {"contract": declared}},
    )
    assert profile is not legacy
    assert session.added == [profile]
    assert profile.contract == declared
    assert profile.version.startswith("manifest-" + "a" * 16 + "-")
    assert len(profile.version.rsplit("-", 1)[-1]) == 8


@pytest.mark.asyncio
async def test_ensure_profile_reuses_matching_default_profile():
    declared = {
        "family": "aisbench",
        "scorer_reference": "ais_bench/benchmark/datasets/mmmu_pro.py",
    }
    existing = SimpleNamespace(contract=declared)

    class Session:
        async def scalar(self, _statement):
            return existing

        def add(self, _row):
            raise AssertionError("should reuse existing profile")

        async def flush(self):
            pass

    profile = await _ensure_profile(
        Session(),
        SimpleNamespace(scenario="llm_accuracy"),
        asset=SimpleNamespace(asset_key="MMMU-Pro", name="MMMU-Pro"),
        full=SimpleNamespace(id=uuid.uuid4(), sha256="a" * 64),
        lite=None,
        entry={"platform": {"contract": declared}},
    )
    assert profile is existing
