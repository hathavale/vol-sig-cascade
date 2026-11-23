"""F09: /api/import-screenshot error cases and parsing (legacy app.py:212-267). Anthropic is faked."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from optracker.factory import create_app


def app_with_key(cfg, pool, key="k"):
    return create_app(replace(cfg, bypass_auth=True, anthropic_api_key=key), pool).test_client()


def fake_anthropic(monkeypatch, text=None, exc=None):
    calls = []

    class Client:
        def __init__(self, api_key):
            self.messages = SimpleNamespace(create=self.create)

        def create(self, **kw):
            calls.append(kw)
            if exc:
                raise exc
            return SimpleNamespace(content=[SimpleNamespace(text=text)])

    monkeypatch.setattr("optracker.screenshot.logic.anthropic.Anthropic", Client)
    return calls


def test_F09_no_key_500(authed):
    r = authed.post("/api/import-screenshot", json={"image": "abc"})
    assert r.status_code == 500 and r.get_json() == {"error": "ANTHROPIC_API_KEY not set"}


def test_F09_no_image_400(cfg, pool):
    c = app_with_key(cfg, pool)
    r = c.post("/api/import-screenshot", json={})
    assert r.status_code == 400 and r.get_json() == {"error": "No image data provided"}


def test_F09_too_large_400(cfg, pool):
    c = app_with_key(cfg, pool)
    r = c.post("/api/import-screenshot", json={"image": "A" * 14_000_001})
    assert r.status_code == 400 and r.get_json() == {"error": "Image too large (max ~10MB)"}


def test_F09_parse_failure_422(cfg, pool, monkeypatch):
    fake_anthropic(monkeypatch, text="[{bad json]")
    r = app_with_key(cfg, pool).post("/api/import-screenshot", json={"image": "abc"})
    assert r.status_code == 422
    assert r.get_json()["error"] == "Could not parse contracts from screenshot" and "raw" in r.get_json()


def test_F09_valid_data_url_returns_contracts(cfg, pool, monkeypatch):
    calls = fake_anthropic(monkeypatch, text='```json\n[{"symbol":"AAPL","option_type":"call","strike":200,'
                                              '"expiration":"2026-08-15","quantity":-2}]\n```')
    r = app_with_key(cfg, pool).post("/api/import-screenshot", json={"image": "data:image/jpeg;base64,QUJD"})
    assert r.status_code == 200 and r.get_json()["contracts"][0]["quantity"] == -2
    src = calls[0]["messages"][0]["content"][0]["source"]
    assert src["media_type"] == "image/jpeg" and src["data"] == "QUJD"
    assert calls[0]["model"] == "claude-sonnet-5" and calls[0]["max_tokens"] == 2000


@pytest.mark.parametrize("text,expected", [
    ('Here you go: [{"symbol":"X"}] done', [{"symbol": "X"}]),  # prose-wrapped
    ("no options here", []),                                     # no array
    ('{"a": 1}', []),                                            # not a list
])
def test_F09_lenient_parsing(cfg, pool, monkeypatch, text, expected):
    fake_anthropic(monkeypatch, text=text)
    r = app_with_key(cfg, pool).post("/api/import-screenshot", json={"image": "abc"})
    assert r.status_code == 200 and r.get_json() == {"contracts": expected}


def test_F09_api_exception_500(cfg, pool, monkeypatch):
    fake_anthropic(monkeypatch, exc=RuntimeError("boom"))
    r = app_with_key(cfg, pool).post("/api/import-screenshot", json={"image": "abc"})
    assert r.status_code == 500 and r.get_json() == {"error": "boom"}
