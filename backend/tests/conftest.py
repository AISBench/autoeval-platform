import os

import pytest


@pytest.fixture
def isolated_database_url():
    url = os.getenv("AE_INFRA_DATABASE_URL")
    if os.getenv("AE_INFRA_TEST") != "1" or not url:
        pytest.skip("Requires AE_INFRA_TEST=1 and AE_INFRA_DATABASE_URL for an isolated PostgreSQL")
    return url
