"""样本范围按当前执行镜像/部署资产版本收窄的回归。"""

import uuid
from types import SimpleNamespace

import pytest

from autoeval.catalog.profiles import allowed_manifest_ids


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, *, runtime=True, assets=(), profiles=(), manifest_rows=()):
        self.runtime = runtime
        self.assets = list(assets)
        self.profiles = list(profiles)
        self.manifest_rows = list(manifest_rows)

    async def scalar(self, statement):
        sql = str(statement).lower()
        if "runtime_inventory" in sql:
            return uuid.uuid4() if self.runtime else None
        raise AssertionError(sql)

    async def scalars(self, statement):
        sql = str(statement).lower()
        if "asset_inventory" in sql:
            return list(self.assets)
        if "evaluation_profile" in sql:
            return list(self.profiles)
        raise AssertionError(sql)

    async def execute(self, statement):
        sql = str(statement).lower()
        assert "dataset_manifest" in sql
        return Result(self.manifest_rows)


def _profile(dataset, family, full, lite=None):
    return SimpleNamespace(
        contract={"family": family},
        dataset_name=dataset,
        full_manifest_id=full,
        lite_manifest_id=lite,
    )


def _manifest_row(manifest_id, version_id, version, metadata=None):
    return SimpleNamespace(
        id=manifest_id,
        dataset_version_id=version_id,
        version=version,
        metadata_json=metadata or {},
    )


@pytest.mark.asyncio
async def test_scoped_manifests_only_include_deployed_dataset_version():
    node = str(uuid.uuid4())
    current_version = uuid.uuid4()
    old_version = uuid.uuid4()
    current_full, current_lite, old_full = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session = FakeSession(
        runtime=True,
        assets=[SimpleNamespace(dataset_key="deepswe", dataset_version="0b9fabb")],
        profiles=[
            _profile("DeepSWE", "pier", current_full, current_lite),
            _profile("DeepSWE", "pier", old_full),
            _profile("DeepSWE", "harbor", current_full, current_lite),
            _profile("DeepSWE", "pier", current_full, current_lite),
        ],
        manifest_rows=[
            _manifest_row(current_full, current_version, "v1.1-0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea"),
            _manifest_row(current_lite, current_version, "v1.1-0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea"),
            _manifest_row(old_full, old_version, "deepswe-20261020-113"),
        ],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="DeepSWE",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "pier_agent"},
        runtime_config={"resource_ids": [node]},
    )
    assert allowed == {str(current_full), str(current_lite)}


@pytest.mark.asyncio
async def test_scoped_manifests_empty_when_image_has_no_matching_dataset_asset():
    node = str(uuid.uuid4())
    version = uuid.uuid4()
    manifest_id = uuid.uuid4()
    session = FakeSession(
        runtime=True,
        assets=[],
        profiles=[_profile("DeepSWE", "harbor", manifest_id)],
        manifest_rows=[_manifest_row(manifest_id, version, "v1.1-0b9fabb")],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="DeepSWE",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "harbor_agent"},
        runtime_config={"resource_ids": [node]},
    )
    assert allowed == set()


@pytest.mark.asyncio
async def test_scoped_manifests_switch_with_dataset_asset_version():
    node = str(uuid.uuid4())
    v1, v2 = uuid.uuid4(), uuid.uuid4()
    m1, m2 = uuid.uuid4(), uuid.uuid4()
    for deployed, expected in (("v1", m1), ("v2", m2)):
        session = FakeSession(
            runtime=True,
            assets=[SimpleNamespace(dataset_key="deepswe", dataset_version=deployed)],
            profiles=[_profile("DeepSWE", "pier", m1), _profile("DeepSWE", "pier", m2)],
            manifest_rows=[_manifest_row(m1, v1, "v1"), _manifest_row(m2, v2, "v2")],
        )
        allowed = await allowed_manifest_ids(
            session,
            dataset_name="DeepSWE",
            compilation_id=uuid.uuid4(),
            config={"subcommand": "pier_agent"},
            runtime_config={"resource_ids": [node]},
        )
        assert allowed == {str(expected)}


@pytest.mark.asyncio
async def test_legacy_environment_keeps_profile_fallback_but_filters_family():
    version = uuid.uuid4()
    full, lite = uuid.uuid4(), uuid.uuid4()
    session = FakeSession(
        runtime=False,
        assets=[],
        profiles=[
            _profile("GPQA", "aisbench", full, lite),
            _profile("GPQA", "harbor", full, lite),
        ],
        manifest_rows=[_manifest_row(full, version, "smoke-v1"), _manifest_row(lite, version, "smoke-v1")],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="GPQA",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "llm_accuracy"},
        runtime_config={"resource_ids": [str(uuid.uuid4())]},
    )
    assert allowed == {str(full), str(lite)}
