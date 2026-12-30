"""样本范围按当前执行镜像/部署资产版本收窄的回归。"""

import re
import uuid
from types import SimpleNamespace

import pytest

from autoeval.catalog.datasets import dataset_asset_aliases, manifest_dataset_matches
from autoeval.catalog.profiles import (
    allowed_manifest_ids,
    resolve_profile,
    visible_profile_clause,
)


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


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
            params = statement.compile().params
            pattern = next(
                (
                    value
                    for key, value in params.items()
                    if key.startswith("profile_key_") and isinstance(value, str)
                ),
                None,
            )
            rows = list(self.profiles)
            if pattern:
                rows = [
                    profile
                    for profile in rows
                    if not re.fullmatch(pattern, getattr(profile, "profile_key", ""))
                ]
            return rows
        raise AssertionError(sql)

    async def execute(self, statement):
        sql = str(statement).lower()
        assert "dataset_manifest" in sql
        params = statement.compile().params
        aliases = params.get("asset_key_1")
        if aliases is None:
            return Result(self.manifest_rows)
        return Result(
            [
                row
                for row in self.manifest_rows
                if getattr(row, "asset_key", None) is None
                or row.asset_key in set(aliases)
            ]
        )


def _profile(dataset, family, full, lite=None, profile_key="standard"):
    contract = {} if family is None else {"family": family}
    return SimpleNamespace(
        contract=contract,
        dataset_name=dataset,
        profile_key=profile_key,
        full_manifest_id=full,
        lite_manifest_id=lite,
    )


def _manifest_row(manifest_id, version_id, version, metadata=None, asset_key=None):
    return SimpleNamespace(
        id=manifest_id,
        dataset_version_id=version_id,
        version=version,
        metadata_json=metadata or {},
        **({"asset_key": asset_key} if asset_key is not None else {}),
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


@pytest.mark.asyncio
async def test_options_visible_profile_filter_excludes_test_profiles():
    node = str(uuid.uuid4())
    version = uuid.uuid4()
    regular_full, fixture_full = uuid.uuid4(), uuid.uuid4()
    regular = _profile("GPQA", "aisbench", regular_full, profile_key="standard-gpqa")
    fixture = _profile(
        "GPQA", "aisbench", fixture_full, profile_key="fixture-" + "a" * 32
    )
    session = FakeSession(
        runtime=True,
        assets=[SimpleNamespace(dataset_key="gpqa", dataset_version="smoke-v1")],
        profiles=[regular, fixture],
        manifest_rows=[
            _manifest_row(regular_full, version, "smoke-v1"),
            _manifest_row(fixture_full, version, "smoke-v1"),
        ],
    )
    filtered = await allowed_manifest_ids(
        session,
        dataset_name="GPQA",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "llm_accuracy"},
        runtime_config={"resource_ids": [node]},
        visible_profile=visible_profile_clause(False),
    )
    assert filtered == {str(regular_full)}
    unfiltered = await allowed_manifest_ids(
        session,
        dataset_name="GPQA",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "llm_accuracy"},
        runtime_config={"resource_ids": [node]},
        visible_profile=None,
    )
    assert unfiltered == {str(regular_full), str(fixture_full)}


@pytest.mark.asyncio
async def test_planning_options_hides_test_profile_manifests_unless_include_test():
    from autoeval.catalog.standard_inputs import STANDARD_REPO
    from autoeval.planning.routes import options as planning_options

    compilation_id = uuid.uuid4()
    input_id = uuid.uuid4()
    version_id = uuid.uuid4()
    manifest_id = uuid.uuid4()
    profile = _profile(
        "GPQA", "aisbench", manifest_id, profile_key="fixture-" + "a" * 32
    )
    profile.contract = {"family": "aisbench", "revision": "r" * 40}
    compilation = SimpleNamespace(
        id=compilation_id,
        input_id=input_id,
        sha256="c" * 64,
        payload={
            "config": {"subcommand": "llm_accuracy"},
            "runtime_config": {},
            "template_version": "auto.v1",
            "standard_version_name": "v1",
        },
    )
    source = SimpleNamespace(
        id=input_id,
        benchmark="GPQA_Diamond",
        revision="r" * 40,
        repository=STANDARD_REPO,
        source_model="fixture model",
    )
    manifest = SimpleNamespace(
        id=manifest_id, scope="lite", sample_count=1, sha256="b" * 64
    )

    class OptionsSession(FakeSession):
        def __init__(self):
            super().__init__(
                runtime=True,
                assets=[],
                profiles=[profile],
                manifest_rows=[
                    _manifest_row(
                        manifest_id, version_id, "smoke-v1", asset_key="gpqa"
                    )
                ],
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def scalars(self, statement):
            sql = str(statement).lower()
            if "compilation_display_name" in sql:
                return []
            if "planning_artifact" in sql:
                return []
            if "standard_input_version" in sql:
                return [source]
            if "dataset_manifest" in sql:
                params = statement.compile().params
                ids = next(
                    (
                        value
                        for key, value in params.items()
                        if key.startswith("id_") and isinstance(value, list)
                    ),
                    None,
                )
                return [] if ids is not None and not ids else [manifest]
            return await super().scalars(statement)

        async def execute(self, statement):
            sql = str(statement).lower()
            if "compilation_display_name" in sql:
                return Result([])
            if "standard_input_compilation" in sql and "evaluation_profile" in sql:
                return Result([(compilation_id, profile)])
            if "standard_input_compilation" in sql:
                return Result([(compilation, False)])
            return await super().execute(statement)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                sessions=OptionsSession,
                settings=SimpleNamespace(
                    archived_compilation_ids=[], archived_manifest_ids=[]
                ),
            )
        ),
        state=SimpleNamespace(request_id="fixture"),
    )
    hidden = await planning_options(request)
    assert hidden["data"]["compilations"][0]["runtime_config"]["manifest_ids"] == []
    assert hidden["data"]["manifests"] == []
    shown = await planning_options(request, include_test=True)
    assert shown["data"]["compilations"][0]["runtime_config"]["manifest_ids"] == [
        str(manifest_id)
    ]
    assert [item["id"] for item in shown["data"]["manifests"]] == [str(manifest_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("asset_key", ["gpqa", "GPQA_Diamond"])
async def test_gpqa_asset_key_aliases_consistent_across_scope_and_submit(asset_key):
    node = str(uuid.uuid4())
    version = uuid.uuid4()
    manifest_id = uuid.uuid4()
    assert manifest_dataset_matches("GPQA", asset_key)
    assert asset_key in dataset_asset_aliases("GPQA")
    session = FakeSession(
        runtime=True,
        assets=[SimpleNamespace(dataset_key=asset_key, dataset_version="smoke-v1")],
        profiles=[_profile("GPQA", "aisbench", manifest_id)],
        manifest_rows=[
            _manifest_row(manifest_id, version, "smoke-v1", asset_key=asset_key)
        ],
    )
    allowed = await allowed_manifest_ids(
        session,
        dataset_name="GPQA",
        compilation_id=uuid.uuid4(),
        config={"subcommand": "llm_accuracy"},
        runtime_config={"resource_ids": [node]},
    )
    assert allowed == {str(manifest_id)}


@pytest.mark.asyncio
async def test_pinned_profile_still_checks_deployed_assets_family_and_archival():
    full, lite, version = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    profile = _profile("DeepSWE", "pier", full, lite)
    session = FakeSession(
        runtime=True,
        profiles=[],
        assets=[SimpleNamespace(dataset_key="deepswe", dataset_version="0b9fabb")],
        manifest_rows=[
            _manifest_row(i, version, "v1.1-0b9fabbb63b9104d678fe965e1632f2dd9eaa2ea")
            for i in (full, lite)
        ],
    )
    args = {
        "dataset_name": "DeepSWE",
        "compilation_id": uuid.uuid4(),
        "config": {"subcommand": "pier_agent"},
        "runtime_config": {"resource_ids": [str(uuid.uuid4())], "manifest_ids": [str(lite)]},
        "pinned_profile": profile,
    }
    assert await allowed_manifest_ids(session, **args) == {str(lite)}
    assert not await allowed_manifest_ids(session, **args, archived_manifest_ids=[lite])
    profile.contract["family"] = "harbor"
    assert not await allowed_manifest_ids(session, **args)
    profile.contract["family"] = "pier"
    session.assets[0].dataset_version = "other"
    assert not await allowed_manifest_ids(session, **args)
