"""F05: /api/series and /api/status (legacy db.py:455-915, app.py:284-315)."""
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)


def add_leg(pool, strategy, typ, strike, side="long", exp="2099-01-15", cb=None):
    with pool.connection() as c:
        return c.execute(
            "INSERT INTO optracker_contracts (strategy,symbol,option_type,strike,expiration,label,side,cost_basis)"
            " VALUES (%s,'XYZ',%s,%s,%s,%s,%s,%s) RETURNING id",
            (strategy, typ, strike, exp, f"{typ}{strike}", side, cb)).fetchone()[0]


def snap(pool, pk, when, mid, bid=None, ask=None, vol=5):
    with pool.connection() as c:
        c.execute("INSERT INTO optracker_snapshots (contract_pk,scanned_at,mid,bid,ask,volume) VALUES (%s,%s,%s,%s,%s,%s)",
                  (pk, when, mid, bid, ask, vol))


def series(client, q=""):
    r = client.get("/api/series" + q)
    assert r.status_code == 200
    return {s["name"]: s for s in r.get_json()["strategies"]}


def test_F05_net_price_4dp_sign_and_volume(authed, pool, clean):
    a = add_leg(pool, "S1", "call", 100, "long")
    b = add_leg(pool, "S1", "call", 110, "short", cb=2)
    t = NOW - timedelta(hours=1)
    snap(pool, a, t, 3.123456, 3.1, 3.2)
    snap(pool, b, t, 1.0, 0.9, 1.1)
    s = series(authed)["S1"]
    p = s["price"][0]
    assert p["mid"] == 2.1235 and p["buy"] == pytest.approx(2.3) and p["sell"] == pytest.approx(2.0)
    assert s["combined_volume"][0]["vol"] == 10
    assert s["cost_basis"] == 2.0  # debit => positive sign


def test_F05_credit_cost_basis_negative(authed, pool, clean):
    b = add_leg(pool, "CR", "put", 90, "short", cb=1.5)
    snap(pool, b, NOW - timedelta(hours=1), 1.0, 0.9, 1.1)
    assert series(authed)["CR"]["cost_basis"] == -1.5


def test_F05_ranges_and_default_5d(authed, pool, clean):
    a = add_leg(pool, "R", "call", 100)
    for days in (0.5, 3, 10, 40):
        snap(pool, a, NOW - timedelta(days=days), 1.0, 1.0, 1.0)
    n = lambda q: len(series(authed, q)["R"]["price"])  # noqa: E731
    assert (n("?range=1d"), n("?range=5d"), n("?range=30d"), n("?range=all"), n("")) == (1, 2, 3, 4, 2)


def test_F05_four_legs_split_and_incomplete_excluded(authed, pool, clean):
    ids = [add_leg(pool, "IC", "put", 80), add_leg(pool, "IC", "put", 90, "short"),
           add_leg(pool, "IC", "call", 110, "short"), add_leg(pool, "IC", "call", 120)]
    t = NOW - timedelta(hours=2)
    for i in ids:
        snap(pool, i, t, 1.0, 1.0, 1.0)
    snap(pool, ids[0], t + timedelta(minutes=5), 1.0, 1.0, 1.0)  # lone leg: spread incomplete
    out = series(authed)
    assert set(out) == {"IC — Put spread", "IC — Call spread"}
    assert len(out["IC — Put spread"]["price"]) == 1


def test_F05_holiday_snapshots_dropped(authed, pool, clean):
    a = add_leg(pool, "H", "call", 100)
    with pool.connection() as c:
        c.execute("INSERT INTO optracker_holidays (holiday_date,name) VALUES (%s,'Test') ON CONFLICT DO NOTHING",
                  (NOW.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date(),))
    try:
        snap(pool, a, NOW, 1.0, 1.0, 1.0)
        assert series(authed)["H"]["price"] == []
    finally:
        with pool.connection() as c:
            c.execute("DELETE FROM optracker_holidays WHERE name='Test'")


def test_F05_status_shape(authed, pool, clean):
    d = authed.get("/api/status").get_json()
    assert set(d) == {"market_open", "interval_min", "last_run", "last_result", "last_error"}
    assert d["interval_min"] == 5
