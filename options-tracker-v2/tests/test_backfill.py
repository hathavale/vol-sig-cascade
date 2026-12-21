import os, sys
from datetime import date
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import backfill

def q(ts, bid, ask):
    return {"timestamp": ts, "bid": bid, "ask": ask}

def test_thin_one_per_30min_and_mid():
    rows = [q("2026-12-18T09:30:00", 1, 2), q("2026-12-18T09:55:00", 1.0, 1.2),
            q("2026-12-18T10:00:00", 2, 3), q("2026-12-18T08:00:00", 1, 2),
            q("2026-12-18T10:05:00", 0, 3)]
    out = backfill.thin(rows, 7)
    assert [r["mid"] for r in out] == [1.1, 2.5]
    assert out[0]["contract_pk"] == 7 and out[0]["bid"] == 1.0

def test_472_no_rows():
    c = {"symbol": "X", "expiration": "2099-01-15", "strike": 10, "option_type": "call"}
    with mock.patch("requests.get", return_value=mock.Mock(status_code=472)):
        assert backfill.fetch_day(c, date(2026, 12, 18)) == []

def test_trading_days_skip_weekend_holiday():
    d = backfill.trading_days(date(2026, 12, 21), {"2026-12-18"}, "2099-01-01", 3)
    assert d == [date(2026, 12, 21), date(2026, 12, 17), date(2026, 12, 16)]

def test_cumulative_volume_running_sum_per_day():
    bars = [{"timestamp": "2026-12-17T15:30:00", "volume": 4},
            {"timestamp": "2026-12-18T09:30:00", "volume": 3},
            {"timestamp": "2026-12-18T10:00:00", "volume": 2}]
    v = backfill.cumulative_volume(bars)
    assert v[(date(2026, 12, 17), 15, 1)] == 4
    assert [v[(date(2026, 12, 18), 9, 1)], v[(date(2026, 12, 18), 10, 0)]] == [3, 5]
    rows = backfill.thin([q("2026-12-18T10:05:00", 1, 2)], 1, v)
    assert rows[0]["volume"] == 5


def test_build_day_chains_joins_oi_and_median_spot():
    g = [{"_date": "2026-12-17", "strike": 100.0, "right": "PUT", "expiration": "2027-01-15",
          "bid": 1.0, "volume": 5, "implied_vol": 0.4, "underlying_price": p}
         for p in (99.0, 101.0, 100.0)]
    oi = [{"_date": "2026-12-17", "strike": 100.0, "right": "PUT",
           "expiration": "2027-01-15", "open_interest": 250}]
    spot, rows = backfill.build_day_chains(g, oi)["2026-12-17"]
    assert spot == 100.0 and rows[0]["open_interest"] == 250 and rows[0]["type"] == "put"
