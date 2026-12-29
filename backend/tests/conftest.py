import os

import pytest

from autoeval.infrastructure.config import get_settings

SMOKE_GROUPS = ("offline", "postgres", "browser")


def pytest_addoption(parser):
    parser.addoption("--smoke", choices=SMOKE_GROUPS, help="Run one required smoke group")


def pytest_collection_modifyitems(config, items):
    group = config.getoption("smoke")
    if not group:
        return
    if group == "postgres" and (
        os.getenv("AE_CORE_POSTGRES_TEST") != "1" or not os.getenv("AE_DATABASE_URL")
    ):
        raise pytest.UsageError(
            "Set AE_CORE_POSTGRES_TEST=1 and AE_DATABASE_URL for a disposable migrated database"
        )

    selected, deselected = [], []
    for item in items:
        mark = item.get_closest_marker("smoke")
        if mark and (len(mark.args) != 1 or mark.args[0] not in SMOKE_GROUPS):
            raise pytest.UsageError(f"{item.nodeid}: choose one smoke group from {SMOKE_GROUPS}")
        if mark and mark.args[0] == group:
            selected.append(item)
        else:
            deselected.append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if item.config.getoption("smoke") and report.skipped:
        report.longrepr = f"Required smoke check skipped: {report.longrepr}"
        report.outcome = "failed"
    return report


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
