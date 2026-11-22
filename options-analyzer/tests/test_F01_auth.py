import hashlib
from dataclasses import replace

from optracker.factory import create_app


def _client(cfg, pool, **kw):
    return create_app(replace(cfg, **kw), pool).test_client()


def _creds():
    return '{"alice": "%s"}' % hashlib.md5(b"pw").hexdigest()


def test_F01_login_success_sets_session(cfg, pool):
    c = _client(cfg, pool, credentials_json=_creds())
    r = c.post("/auth/login", json={"username": "alice", "password": "pw"})
    assert r.status_code == 200 and r.json == {"success": True, "message": "Login successful"}
    assert c.get("/api/contracts").status_code == 200


def test_F01_bad_credentials_401(cfg, pool):
    c = _client(cfg, pool, credentials_json=_creds())
    r = c.post("/auth/login", json={"username": "alice", "password": "nope"})
    assert r.status_code == 401 and r.json["message"] == "Invalid username or password"


def test_F01_missing_field_400(cfg, pool):
    c = _client(cfg, pool, credentials_json=_creds())
    r = c.post("/auth/login", json={"username": "alice"})
    assert r.status_code == 400 and r.json["message"] == "Username and password are required"


def test_F01_unauth_api_401_json_and_page_redirect(client):
    r = client.get("/api/x")
    assert r.status_code == 401 and r.json == {"error": "Unauthorized"}
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")


def test_F01_public_paths_and_static_bypass_gate(client):
    assert client.get("/login").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/static/anything.css").status_code == 404  # reached routing, not the gate


def test_F01_logout_clears_session(cfg, pool):
    c = _client(cfg, pool, credentials_json=_creds())
    c.post("/auth/login", json={"username": "alice", "password": "pw"})
    assert c.get("/logout").status_code == 302
    assert c.get("/api/contracts").status_code == 401


def test_F01_bypass_auth_and_python_literal_creds(cfg, pool):
    assert _client(cfg, pool, bypass_auth=True).get("/api/contracts").status_code == 200
    c = _client(cfg, pool, credentials_json="{'alice': '%s'}" % hashlib.md5(b"pw").hexdigest())
    assert c.post("/auth/login", json={"username": "alice", "password": "pw"}).status_code == 200
