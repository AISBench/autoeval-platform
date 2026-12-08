"""The console must only offer manifest/profile pairs accepted by preflight."""

import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from autoeval.catalog.models import DatasetManifest, EvaluationProfile
from autoeval.catalog.profiles import resolve_profile
from autoeval.catalog.standard_inputs import StandardInputCompilation, StandardInputVersion
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database
from autoeval.planning.routes import options


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("AE_DATABASE_URL"), reason="Requires migrated PostgreSQL")
async def test_manifest_options_follow_profile_scope_across_pages():
    settings = get_settings()
    engine, _ = create_database(settings)
    try:
        async with engine.begin() as conn:
            for table in (
                "standard_input_version",
                "standard_input_compilation",
                "evaluation_profile",
                "dataset_manifest",
                "planning_artifact",
            ):
                await conn.execute(
                    text(
                        f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS) ON COMMIT DROP"
                    )
                )
            sessions = async_sessionmaker(
                conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            request = SimpleNamespace(
                app=SimpleNamespace(state=SimpleNamespace(settings=settings, sessions=sessions)),
                state=SimpleNamespace(request_id="test"),
            )
            async with sessions.begin() as session:
                old, new, empty = [uuid.uuid4() for _ in range(3)]
                for compilation, benchmark in (
                    (old, "DeepSWE"),
                    (new, "DeepSWE"),
                    (empty, "GPQA_Diamond"),
                ):
                    source = StandardInputVersion(
                        id=uuid.uuid4(),
                        repository="test",
                        revision=compilation.hex,
                        benchmark=benchmark,
                        source_model="test",
                        content_sha256="a" * 64,
                        payload={},
                    )
                    session.add(source)
                    session.add(
                        StandardInputCompilation(
                            id=compilation,
                            input_id=source.id,
                            sha256=compilation.hex * 2,
                            payload={"config": {}},
                        )
                    )
                full, lite1, lite5 = [uuid.uuid4() for _ in range(3)]
                for mid, count in ((full, 10), (lite1, 1), (lite5, 5)):
                    session.add(
                        DatasetManifest(
                            id=mid,
                            dataset_version_id=uuid.uuid4(),
                            manifest_key=str(mid),
                            scope="full" if mid == full else "lite",
                            parent_id=None if mid == full else full,
                            sha256="b" * 64,
                            object_key=str(mid),
                            sample_count=count,
                        )
                    )
                for binding, lite in ((None, lite1), (old, lite5)):
                    session.add(
                        EvaluationProfile(
                            profile_key=str(lite),
                            version="1",
                            dataset_name="DeepSWE",
                            full_manifest_id=full,
                            lite_manifest_id=lite,
                            compilation_id=binding,
                            contract={"revision": "a" * 40},
                            sha256="c" * 64,
                        )
                    )

            async def read_options():
                by_compilation = {}
                offset = 0
                while offset is not None:
                    page = await options(request, offset=offset, limit=1)
                    for row in page["data"]["compilations"]:
                        by_compilation[row["id"]] = set(row["runtime_config"]["manifest_ids"])
                    offset = page["next_offset"]
                return by_compilation

            listed = await read_options()
            assert listed == {
                str(old): {str(full), str(lite5)},
                str(new): {str(full), str(lite1)},
                str(empty): set(),
            }
            async with sessions.begin() as session:
                assert await resolve_profile(session, "DeepSWE", lite5, new) is None
                for lite in (lite1, lite5):
                    session.add(
                        EvaluationProfile(
                            profile_key=f"new-{lite}",
                            version="1",
                            dataset_name="DeepSWE",
                            full_manifest_id=full,
                            lite_manifest_id=lite,
                            compilation_id=new,
                            contract={"revision": "a" * 40},
                            sha256="d" * 64,
                        )
                    )
            assert (await read_options())[str(new)] == {str(full), str(lite1), str(lite5)}
            async with sessions() as session:
                assert await resolve_profile(session, "DeepSWE", lite5, new) is not None
    finally:
        await engine.dispose()
