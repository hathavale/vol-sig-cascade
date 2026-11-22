import pytest

from optracker.config import ConfigError, load_config
from optracker.db.migrations import BASELINE, migrate


def test_F14_missing_env_fails_fast_naming_var():
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        load_config({})


def test_F14_pool_capped_at_five():
    assert load_config({"DATABASE_URL": "x", "DB_POOL_MAX": "50"}).pool_max == 5


def test_F14_jobs_disabled_by_default():
    assert load_config({"DATABASE_URL": "x"}).jobs_enabled is False


def test_F14_healthz_ok_with_db_check(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json == {"status": "ok", "db": "ok"}


def test_F14_healthz_503_when_db_down(client):
    class Dead:
        def connection(self, **kw):
            raise OSError("down")

    client.application.config["POOL"] = Dead()
    r = client.get("/healthz")
    assert r.status_code == 503 and r.json["status"] == "error"


def test_F14_baseline_recorded_without_ddl_and_idempotent(pool):
    migrate(pool, "optracker")
    assert migrate(pool, "optracker") == []
    with pool.connection() as c:
        names = [r[0] for r in c.execute("SELECT name FROM optracker_new_migrations")]
    assert BASELINE in names
