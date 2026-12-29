import base64
import hashlib
import json
import os
import sys
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from starlette.testclient import TestClient

import mcp_remote

URL = "https://example.test"
PASSWORD = "p" * 32
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def client(tmp_path):
    server = mcp_remote.create_server(URL, PASSWORD, str(tmp_path / "s.json"))
    with TestClient(server.streamable_http_app(), base_url=URL) as c:
        yield c


def register(client, redirect=CALLBACK):
    return client.post("/register", json={
        "redirect_uris": [redirect], "client_name": "Claude",
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"]})


def start(client):
    cid = register(client).json()["client_id"]
    r = client.get("/authorize", follow_redirects=False, params={
        "client_id": cid, "redirect_uri": CALLBACK, "response_type": "code",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256",
        "state": "xyz", "resource": f"{URL}/mcp"})
    return cid, parse_qs(urlparse(r.headers["location"]).query)["txn"][0]


def sign_in(client):
    cid, txn = start(client)
    r = client.post("/consent", data={"txn": txn, "password": PASSWORD},
                    follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(CALLBACK) and q["state"] == ["xyz"]
    body = {"grant_type": "authorization_code", "client_id": cid,
            "code": q["code"][0], "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER, "resource": f"{URL}/mcp"}
    return cid, body, client.post("/token", data=body)


def rpc(client, token, method, params=None):
    return client.post("/mcp", headers={**HEADERS, "Authorization": f"Bearer {token}"},
                       json={"jsonrpc": "2.0", "id": 1, "method": method,
                             "params": params or {}})


def test_needs_token_and_advertises_metadata(client):
    r = client.post("/mcp", json={}, headers=HEADERS)
    assert r.status_code == 401
    assert "oauth-protected-resource/mcp" in r.headers["www-authenticate"]
    assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["registration_endpoint"] == f"{URL}/register"
    assert rpc(client, "made-up", "tools/list").status_code == 401


def test_only_claude_callbacks_register(client):
    assert register(client, "https://evil.test/cb").status_code == 400
    assert register(client).status_code == 201


def test_wrong_password_gets_no_code(client, monkeypatch):
    async def no_wait(_):
        pass
    monkeypatch.setattr(mcp_remote.anyio, "sleep", no_wait)
    _, txn = start(client)
    r = client.post("/consent", data={"txn": txn, "password": "nope"},
                    follow_redirects=False)
    assert r.status_code == 401 and "location" not in r.headers


def test_sign_in_tools_and_token_rotation(client, monkeypatch):
    monkeypatch.setattr(mcp_remote.local, "_call",
                        lambda *a, **k: {"theta_ok": True})
    cid, body, r = sign_in(client)
    assert r.status_code == 200
    tokens = r.json()
    assert client.post("/token", data=body).status_code == 400  # code is single use

    listed = rpc(client, tokens["access_token"], "tools/list").json()
    assert sorted(t["name"] for t in listed["result"]["tools"]) == [
        "add_contracts", "backfill", "force_scan", "list_contracts",
        "set_scan_interval", "status"]
    called = rpc(client, tokens["access_token"], "tools/call",
                 {"name": "status", "arguments": {}}).json()
    assert json.loads(called["result"]["content"][0]["text"]) == {"theta_ok": True}

    refresh = {"grant_type": "refresh_token", "client_id": cid,
               "refresh_token": tokens["refresh_token"]}
    assert client.post("/token", data=refresh).status_code == 200
    assert client.post("/token", data=refresh).status_code == 400  # rotated
