"""MCP server (stdio) for the Options Tracker.

A thin client of the web app's API, so it acts on the same database and Theta
connection the app uses. If MCP_API_KEY is set it is sent in place of a login.
"""
import os
from datetime import date

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
load_dotenv(os.path.join(HERE, "..", ".env"))

mcp = FastMCP("options-tracker")


def _call(method, path, body=None, timeout=60):
    base = os.getenv("OPTIONS_TRACKER_MCP_URL", "http://127.0.0.1:5001").rstrip("/")
    key = os.getenv("MCP_API_KEY", "")
    r = requests.request(method, base + path, json=body, timeout=timeout,
                         headers={"X-MCP-Key": key} if key else {},
                         allow_redirects=False)
    if r.status_code == 401:
        raise RuntimeError(f"{base} rejected the key: set the same MCP_API_KEY on "
                           "the server and deploy the version that supports it")
    if r.status_code == 404 and path == "/api/backfill":
        raise RuntimeError("the deployed app has no /api/backfill yet: deploy the "
                           "new version, or use force_scan, which also backfills")
    if not r.ok:
        raise RuntimeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _clean(c):
    """Validate one contract before sending; raises ValueError."""
    symbol = str(c.get("symbol") or "").strip().upper()
    option_type = str(c.get("option_type") or "").strip().lower()
    side = str(c.get("side") or "long").strip().lower()
    strike = float(c.get("strike") or 0)
    quantity = float(c.get("quantity") or 1)
    expiration = date.fromisoformat(str(c.get("expiration") or "")).isoformat()
    if not symbol:
        raise ValueError("symbol is required")
    if option_type not in ("call", "put"):
        raise ValueError("option_type must be 'call' or 'put'")
    if side not in ("long", "short"):
        raise ValueError("side must be 'long' or 'short'")
    if strike <= 0 or quantity <= 0:
        raise ValueError("strike and quantity must be positive")
    return {"symbol": symbol, "option_type": option_type, "side": side,
            "strike": strike, "quantity": quantity, "expiration": expiration,
            "strategy": str(c.get("strategy") or "").strip()}


@mcp.tool()
def list_contracts() -> list[dict]:
    """List the tracked option contracts."""
    keys = ("id", "strategy", "label", "active")
    return [{k: c.get(k) for k in keys}
            for c in _call("GET", "/api/contracts")["contracts"]]


@mcp.tool()
def add_contracts(contracts: list[dict]) -> dict:
    """Add option contracts to the tracker.

    Each item: symbol, option_type ("call"/"put"), strike, expiration
    (YYYY-MM-DD), and optionally side ("long"/"short", default long), quantity
    (default 1) and strategy (name that groups legs of one position).
    Nothing is added if any item is invalid. Re-adding a leg updates it.
    """
    cleaned, errors = [], []
    for i, c in enumerate(contracts):
        try:
            cleaned.append(_clean(c))
        except (ValueError, TypeError) as e:
            errors.append(f"item {i}: {e}")
    if errors:
        return {"added": [], "errors": errors}
    added = []
    for c in cleaned:
        try:
            row = _call("POST", "/api/contracts", c)["contract"]
            added.append({k: row.get(k) for k in ("id", "strategy", "label")})
        except (RuntimeError, requests.RequestException) as e:
            errors.append(f"{c['symbol']} {c['strike']:g}: {e}")
    return {"added": added, "errors": errors}


@mcp.tool()
def delete_contract(contract_id: int) -> dict:
    """Permanently delete one tracked contract by its id (see list_contracts)."""
    return _call("DELETE", f"/api/contracts/{int(contract_id)}")


@mcp.tool()
def force_scan() -> dict:
    """Scan all active contracts now, even with the market closed, then backfill
    history (same as the web app's force button). Can take a few minutes."""
    return _call("POST", "/api/scan/force", timeout=600)


@mcp.tool()
def backfill() -> dict:
    """Backfill price history for all active contracts without a new scan.
    Gamma history continues in the background on the server."""
    return _call("POST", "/api/backfill", timeout=600)


@mcp.tool()
def set_scan_interval(minutes: int) -> dict:
    """Set how often the server scans Theta while the market is open: 1 or 5
    minutes. The current value is interval_min in status."""
    return _call("POST", "/api/interval", {"minutes": int(minutes)})


@mcp.tool()
def status() -> dict:
    """Market open, Theta reachability, last scan time and last error."""
    return _call("GET", "/api/status")


if __name__ == "__main__":
    mcp.run()
