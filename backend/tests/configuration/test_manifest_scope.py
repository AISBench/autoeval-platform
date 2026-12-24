"""样本范围按当前执行镜像/部署资产版本收窄的回归。"""

import uuid
from types import SimpleNamespace

import pytest

from autoeval.catalog.profiles import allowed_manifest_ids, resolve_profile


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
        if "evaluation_profile" in sql:
            params = statement.compile().params
            requested = params.get("param_1")
            rows = []
            for profile in self.profiles:
                if profile.dataset_name != params.get("dataset_name_1"):
                    continue
                manifest_ids = {str(profile.full_manifest_id)}
                if profile.lite_manifest_id:
                    manifest_ids.add(str(profile.lite_manifest_id))
                wanted = {
                    str(value)
                    for key, value in params.items()
                    if key in {"full_manifest_id_1", "lite_manifest_id_1"}
                }
                if wanted and not manifest_ids & wanted:
                    continue
                family = (
                    profile.contract.get("family")
                    if isinstance(profile.contract, dict)
                    else None
                )
                if requested and family not in {None, "", requested}:
                    continue
                rows.append(profile)
            if requested:
                rows.sort(
                    key=lambda profile: 0
                    if isinstance(profile.contract, dict)
                    and profile.contract.get("family") == requested
                    else 1
                )
            return rows[0] if rows else None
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
    contract = {} if family is None else {"family": family}
    return SimpleNamespace(
        contract=contract,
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


@pytest.mark.asyncio
async def test_manifests_and_resolution_empty_when_only_other_family_profile():
    node = str(uuid.uuid4())
    version = uuid.uuid4()
    full, lite = uuid.uuid4(), uuid.uuid4()
    harbor_profile = _profile("DeepSWE", "harbor", full, lite)
    session = FakeSession(
        runtime=True,
        assets=[SimpleNamespace(dataset_key="deepswe", dataset_version="0b9fabb")],
        profiles=[harbor_profile],
        manifest_rows=[_manifest_row(full, version, "v1.1-0b9fabb")],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="DeepSWE",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "pier_agent"},
        runtime_config={"resource_ids": [node]},
    )
    assert allowed == set()
    resolved = await resolve_profile(
        session, "DeepSWE", str(full), uuid.uuid4(), family="pier"
    )
    assert resolved is None


@pytest.mark.asyncio
async def test_legacy_profile_without_family_remains_compatible():
    node = str(uuid.uuid4())
    version = uuid.uuid4()
    full, lite = uuid.uuid4(), uuid.uuid4()
    legacy = _profile("DeepSWE", None, full, lite)
    session = FakeSession(
        runtime=True,
        assets=[SimpleNamespace(dataset_key="deepswe", dataset_version="0b9fabb")],
        profiles=[_profile("DeepSWE", "harbor", full, lite), legacy],
        manifest_rows=[
            _manifest_row(full, version, "v1.1-0b9fabb"),
            _manifest_row(lite, version, "v1.1-0b9fabb"),
        ],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="DeepSWE",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "pier_agent"},
        runtime_config={"resource_ids": [node]},
    )
    assert allowed == {str(full), str(lite)}
    resolved = await resolve_profile(
        session, "DeepSWE", str(full), uuid.uuid4(), family="pier"
    )
    assert resolved is legacy
