import os, sys
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import market_data as md

C = {"strike": 100.0, "right": "CALL", "expiration": "2099-01-15", "symbol": "X"}


def _resp(data, status=200):
    m = mock.Mock(status_code=status)
    m.json.return_value = {"response": [{"contract": C, "data": [data]}]}
    return m


def _fake_get(url, params=None, timeout=None):
    if "472" in (params or {}).get("symbol", ""):
        return mock.Mock(status_code=472)
    if url.endswith("/quote"):
        return _resp({"bid": 1.0, "ask": 1.2})
    if url.endswith("/ohlc"):
        return _resp({"volume": 55, "close": 1.1})
    if url.endswith("/open_interest"):
        return _resp({"open_interest": 300})
    return _resp({"implied_vol": 0.33, "underlying_price": 101.5, "bid": 9, "ask": 9})


def test_chain_merge():
    with mock.patch("requests.get", _fake_get):
        (row,) = md.fetch_option_chain("X", "2099-01-15")
    assert (row["type"], row["strike"], row["bid"], row["ask"]) == ("call", 100.0, 1.0, 1.2)
    assert (row["volume"], row["open_interest"], row["implied_volatility"]) == (55, 300, 0.33)
    assert md.mid_from_row(row) == 1.1


def test_chain_rows_carry_underlying_price():
    with mock.patch("requests.get", _fake_get):
        assert md.fetch_option_chain("X", "2099-01-15")[0]["underlying_price"] == 101.5


def test_472_is_empty():
    with mock.patch("requests.get", _fake_get):
        assert md.fetch_option_chain("472", "2099-01-15") == []


def test_narrow_chain_always_sends_strike():
    calls = []
    def g(url, params=None, timeout=None):
        calls.append(params)
        return _fake_get(url, params, timeout)
    with mock.patch("requests.get", g):
        md.fetch_option_chain("X", "2099-01-15", strikes=[724.0])
    assert len(calls) == 4 and all(p.get("strike") == "724" for p in calls)


def test_backfill_skips_blank_expiration():
    import backfill
    c = {"id": 1, "symbol": "X", "label": "l", "expiration": "", "strike": 1, "option_type": "call"}
    with mock.patch.object(backfill.db, "snapshot_times", return_value=set()):
        out = backfill.run_backfill([c], set())
    assert out["errors"] and out["inserted"] == 0
