import os
import sys

os.environ["JOBS_ENABLED"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import app as web


class FakeScheduler:
    def __init__(self):
        self.calls = []

    def reschedule_job(self, job_id, trigger, minutes):
        self.calls.append((job_id, minutes))


@pytest.fixture
def setup(monkeypatch):
    saved, sched = {}, FakeScheduler()
    monkeypatch.setenv("BYPASS_AUTH", "False")
    monkeypatch.setenv("MCP_API_KEY", "k")
    web.app._db_ready = True
    monkeypatch.setattr(web.db, "get_setting", saved.get)
    monkeypatch.setattr(web.db, "set_setting",
                        lambda k, v: saved.__setitem__(k, str(v)))
    monkeypatch.setattr(web, "_scheduler", sched)
    return web.app.test_client(), sched


def post(client, minutes, key="k"):
    return client.post("/api/interval", json={"minutes": minutes},
                       headers={"X-MCP-Key": key})


def test_toggle_saves_and_reschedules_only_on_change(setup):
    client, sched = setup
    assert web.scan_interval() == web.SCAN_INTERVAL_MIN
    assert post(client, 1).get_json() == {"interval_min": 1}
    post(client, 1)
    post(client, 5)
    assert sched.calls == [("scan", 1), ("scan", 5)]
    assert web.scan_interval() == 5


def test_rejects_other_values_and_no_auth(setup):
    client, sched = setup
    for bad in (0, 2, 10, "1", 1.0, True, None):
        assert post(client, bad).status_code == 400
    assert post(client, 1, key="wrong").status_code == 401
    assert sched.calls == []
