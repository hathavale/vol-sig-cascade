from datetime import datetime

from optracker.market.clock import ET, is_market_open
from optracker.market.holidays import MARKET_HOLIDAYS, holiday_dates, seed_holidays


def at(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=ET)


def test_F02_holiday_closed_at_10am(pool):
    hol = holiday_dates(pool)
    assert "2026-12-25" in hol
    assert not is_market_open(at(2026, 12, 25, 10, 0), hol)


def test_F02_weekday_hours_inclusive():
    assert is_market_open(at(2026, 11, 23, 9, 30)) and is_market_open(at(2026, 11, 23, 16, 0))
    assert not is_market_open(at(2026, 11, 23, 9, 29)) and not is_market_open(at(2026, 11, 23, 16, 1))


def test_F02_weekend_closed():
    assert not is_market_open(at(2026, 11, 21, 12, 0))


def test_F02_seed_idempotent_and_complete(pool):
    seed_holidays(pool)
    seed_holidays(pool)
    assert len(MARKET_HOLIDAYS) == 29
    assert {d for d, _ in MARKET_HOLIDAYS} <= holiday_dates(pool)


def test_F02_api_holidays_upcoming_sorted(authed):
    h = authed.get("/api/holidays").json["holidays"]
    dates = [x["date"] for x in h]
    assert dates == sorted(dates) and {"date", "name"} == set(h[0]) if h else True
    assert all(d >= datetime.now(ET).strftime("%Y-%m-%d") for d in dates)
