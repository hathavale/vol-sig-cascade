"""F07: scanner, /api/scan, scan.py gate."""
import runpy
import subprocess
import sys

import pytest

from optracker.pricing import av
from optracker.scanner import logic
from tests.test_F05_series import add_leg

ROW = {"type": "call", "strike": "100", "mark": "2.5", "bid": "2.4", "ask": "2.6", "volume": "7",
       "open_interest": "9", "implied_volatility": "0.3", "contractID": "XYZ990115C00100000"}


@pytest.fixture()
def fake_av(monkeypatch):
    monkeypatch.setattr(av, "fetch_underlying", lambda s: 100.0)
    monkeypatch.setattr(av, "fetch_realized_vol", lambda s: 0.25)
    monkeypatch.setattr(av, "fetch_dividend_yield", lambda s: 0.01)
    monkeypatch.setattr(av, "risk_free_rate", lambda: 0.04)
    monkeypatch.setattr(av, "spot_from_parity", lambda *a, **k: None)
    monkeypatch.setattr(av, "fetch_option_chain", lambda *a, **k: [ROW])


def test_F07_market_closed_skips(pool, clean, monkeypatch):
    monkeypatch.setattr(logic, "is_market_open", lambda **k: False)
    add_leg(pool, "S", "call", 100)
    assert logic.run_scan(pool)["reason"] == "market closed"


def test_F07_no_contracts(pool, clean, monkeypatch):
    monkeypatch.setattr(logic, "is_market_open", lambda **k: True)
    assert logic.run_scan(pool) == {"skipped": True, "reason": "no contracts", "market_open": True}


def test_F07_force_writes_one_batch(pool, clean, monkeypatch, fake_av):
    monkeypatch.setattr(logic, "is_market_open", lambda **k: False)
    add_leg(pool, "S", "call", 100)
    add_leg(pool, "S", "call", 105)  # no quote in chain -> error, not fatal
    r = logic.run_scan(pool, force=True)
    assert (r["skipped"], r["matched"], r["contracts"]) == (False, 1, 2) and len(r["errors"]) == 1
    with pool.connection() as c:
        rows = c.execute("SELECT mid, volume, underlying, sigma, sigma_iv, div_yield, rate, scanned_at FROM optracker_snapshots").fetchall()
        cid = c.execute("SELECT contract_id FROM optracker_contracts WHERE strike=100").fetchone()[0]
    assert len(rows) == 1 and float(rows[0][0]) == 2.5 and rows[0][1] == 7 and float(rows[0][2]) == 100.0
    assert cid == "XYZ990115C00100000"


def test_F07_api_scan_closed_and_status(authed, pool, clean, monkeypatch):
    monkeypatch.setattr(logic, "is_market_open", lambda **k: False)
    assert authed.post("/api/scan").get_json()["reason"] == "market closed"


def test_F07_scan_py_noop_without_jobs(monkeypatch, test_url):
    env = {"DATABASE_URL": test_url, "JOBS_ENABLED": "false", "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "scan.py", "--force"], env=env, capture_output=True, text=True)
    assert out.returncode == 0 and "JOBS_ENABLED" in out.stdout


def test_F07_scan_py_exit1_on_errors(monkeypatch, test_url, capsys):
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("JOBS_ENABLED", "true")
    monkeypatch.setattr(logic, "run_scan", lambda pool, force=False: {"errors": ["x"]})
    monkeypatch.setattr(sys, "argv", ["scan.py", "--force"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path("scan.py", run_name="__main__")
    assert e.value.code == 1
