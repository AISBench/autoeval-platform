import os

import pytest

from autoeval.infrastructure.config import get_settings


@pytest.fixture
def isolated_database_url():
    url = os.getenv("AE_INFRA_DATABASE_URL")
    if os.getenv("AE_INFRA_TEST") != "1" or not url:
        pytest.skip("Requires AE_INFRA_TEST=1 and AE_INFRA_DATABASE_URL for an isolated PostgreSQL")
    return url


@pytest.fixture
def core_postgres_url(monkeypatch):
    if os.getenv("AE_CORE_POSTGRES_TEST") == "1":
        url = os.getenv("AE_DATABASE_URL")
    elif os.getenv("AE_INFRA_TEST") == "1":
        url = os.getenv("AE_INFRA_DATABASE_URL") or os.getenv("AE_DATABASE_URL")
    else:
        pytest.skip("Requires AE_CORE_POSTGRES_TEST=1 and a disposable PostgreSQL database")
    if not url:
        pytest.fail("Set AE_DATABASE_URL explicitly to a disposable migrated PostgreSQL database")
    # API factories and workers resolve this setting independently of the test session.
    monkeypatch.setenv("AE_DATABASE_URL", url)
    get_settings.cache_clear()
    try:
        yield url
    finally:
        get_settings.cache_clear()
