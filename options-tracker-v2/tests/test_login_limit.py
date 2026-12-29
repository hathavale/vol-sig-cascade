import os
import sys

os.environ["JOBS_ENABLED"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import app as web
import auth


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("BYPASS_AUTH", "False")
    monkeypatch.setenv("CREDENTIALS_JSON", '{"u": "5f4dcc3b5aa765d61d8327deb882cf99"}')
    web.app._db_ready = True
    auth._failures.clear()
    yield web.app.test_client()
    auth._failures.clear()


def login(client, password, addr="1.1.1.1"):
    return client.post("/auth/login", json={"username": "u", "password": password},
                       environ_base={"REMOTE_ADDR": addr})


def test_blocks_after_five_failures_even_with_right_password(client):
    for _ in range(auth.LOGIN_MAX_PER_IP):
        assert login(client, "bad").status_code == 401
    r = login(client, "password")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert login(client, "password", "2.2.2.2").status_code == 200


def test_success_clears_count(client):
    for _ in range(2):
        for _ in range(auth.LOGIN_MAX_PER_IP - 1):
            assert login(client, "bad").status_code == 401
        assert login(client, "password").status_code == 200


def test_total_cap_and_ipv6_grouping(client):
    for i in range(auth.LOGIN_MAX_PER_IP):
        login(client, "bad", f"2001:db8::{i + 1}")
    assert login(client, "bad", "2001:db8::99").status_code == 429
    for i in range(auth.LOGIN_MAX_TOTAL - auth.LOGIN_MAX_PER_IP):
        assert login(client, "bad", f"10.0.0.{i}").status_code == 401
    assert login(client, "password", "3.3.3.3").status_code == 429


def test_window_expires(client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: now[0])
    for _ in range(auth.LOGIN_MAX_PER_IP):
        login(client, "bad")
    now[0] += auth.LOGIN_WINDOW_S + 1
    assert login(client, "password").status_code == 200
