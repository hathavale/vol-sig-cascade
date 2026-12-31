import os
import sys
import threading

os.environ["JOBS_ENABLED"] = "false"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from werkzeug.serving import make_server

import app as web
import mcp_server

KEY = "test-key"


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("BYPASS_AUTH", "False")
    monkeypatch.setenv("MCP_API_KEY", KEY)
    web.app._db_ready = True
    monkeypatch.setattr(web.db, "list_contracts", lambda: [])
    monkeypatch.setattr(web.db, "create_contract",
                        lambda *a, **k: {"id": 1, "strategy": a[0], "label": "x"})
    monkeypatch.setattr(web.db, "delete_contract", lambda pk: pk == 1)
    monkeypatch.setattr(web, "run_scan", lambda force=False: {"forced": force})
    monkeypatch.setattr(web.backfill, "run_backfill", lambda: {"inserted": 3})
    monkeypatch.setattr(web.backfill, "run_gamma_backfill", lambda symbols=None: None)
    monkeypatch.setattr(web.db, "get_active_contracts", lambda: [])
    monkeypatch.setattr(web.backfill_queue, "enqueue", lambda rows: None)
    srv = make_server("127.0.0.1", 0, web.app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPTIONS_TRACKER_MCP_URL", f"http://127.0.0.1:{srv.server_port}")
    yield web.app.test_client()
    srv.shutdown()


def test_tools_reach_the_app_without_login(server):
    leg = {"symbol": "spy", "option_type": "put", "strike": 500, "expiration": "2027-01-15"}
    assert mcp_server.list_contracts() == []
    assert mcp_server.add_contracts([leg])["added"][0]["id"] == 1
    assert mcp_server.delete_contract(1) == {"deleted": True}
    assert mcp_server.force_scan()["scan"] == {"forced": True}
    assert mcp_server.backfill()["backfill"] == {"inserted": 3}


def test_invalid_item_adds_nothing(server):
    out = mcp_server.add_contracts([{"symbol": "SPY", "option_type": "put",
                                     "strike": 500, "expiration": "Jan 15"}])
    assert out["added"] == [] and out["errors"]


def test_key_is_limited(server, monkeypatch):
    assert server.get("/api/contracts").status_code == 401
    assert server.get("/api/contracts", headers={"X-MCP-Key": "bad"}).status_code == 401
    assert server.delete("/api/contracts/all", headers={"X-MCP-Key": KEY}).status_code == 401
    monkeypatch.setenv("MCP_API_KEY", "")
    assert server.get("/api/contracts", headers={"X-MCP-Key": ""}).status_code == 401
