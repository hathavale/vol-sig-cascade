import os
from urllib.parse import urlparse

import pytest

from optracker.config import Config
from optracker.db.pool import make_pool
from optracker.factory import create_app

LOCAL_URL = "postgresql://postgres@localhost:5433/optracker_test"


@pytest.fixture(scope="session")
def test_url():
    url = os.environ.get("TEST_DATABASE_URL", LOCAL_URL)
    # Guard: tests must never touch the shared DB.
    if urlparse(url).hostname not in ("localhost", "127.0.0.1"):
        pytest.exit("TEST_DATABASE_URL must be local; refusing to run.", returncode=2)
    return url


@pytest.fixture()
def cfg(test_url):
    return Config(test_url, "test", "optracker", 5, False)


@pytest.fixture()
def pool(cfg):
    p = make_pool(cfg)
    yield p
    p.close()


@pytest.fixture()
def client(cfg, pool):
    return create_app(cfg, pool).test_client()
