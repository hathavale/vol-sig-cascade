def leg(strike, **kw):
    return {"symbol": "ibm", "option_type": "call", "strike": strike, "expiration": "2026-07-02", **kw}


def rows(c):
    return c.get("/api/contracts").json["contracts"]


def test_F04_negative_qty_is_short_abs_and_zero_becomes_one(authed, clean):
    r = authed.post("/api/contracts/bulk", json={"contracts": [leg(100, quantity=-2), leg(110, quantity=0)]})
    assert r.json == {"added": 2}
    by = {c["strike"]: c for c in rows(authed)}
    assert by["100"]["side"] == "short" and by["100"]["quantity"] == "2"
    assert by["110"]["side"] == "long" and by["110"]["quantity"] == "1"


def test_F04_bad_items_skipped_count_returned(authed, clean):
    items = [leg(100), {"symbol": "X", "option_type": "future", "strike": 1}, leg("abc"), "junk", leg(120)]
    assert authed.post("/api/contracts/bulk", json={"contracts": items}).json == {"added": 2}


def test_F04_blank_strategy_autogroups_two_legs_then_new_group(authed, clean):
    authed.post("/api/contracts/bulk", json={"contracts": [leg(100), leg(110), leg(120)]})
    assert [c["strategy"] for c in rows(authed)] == ["IBM", "IBM", "IBM 2"]


def test_F04_group_strategy_applied(authed, clean):
    authed.post("/api/contracts/bulk", json={"strategy": "My BPS", "contracts": [leg(100), leg(110), leg(120)]})
    assert {c["strategy"] for c in rows(authed)} == {"My BPS"}


def test_F04_cost_basis_persists_on_first_leg_only(authed, clean):
    authed.post("/api/contracts/bulk", json={"contracts": [leg(100), leg(110)]})
    r = authed.post("/api/strategy/cost-basis", json={"items": [
        {"strategy": "IBM", "cost_basis": "1.25"}, {"strategy": "nope", "cost_basis": 1}, {"strategy": ""}]})
    assert r.json == {"updated": 1}
    cb = [c["cost_basis"] for c in sorted(rows(authed), key=lambda c: c["id"])]
    assert cb == ["1.25", None]
    authed.post("/api/strategy/cost-basis", json={"items": [{"strategy": "IBM", "cost_basis": ""}]})
    assert all(c["cost_basis"] is None for c in rows(authed))
