"""F10: /api/surface; golden values come from running legacy/db.py _surface_strategy on the same inputs."""
from datetime import datetime, timezone

from optracker.surface.logic import _surface_strategy

LEGS = [{"id": 1, "label": "C100", "side": "long", "option_type": "call", "strike": 100, "expiration": "2026-12-18"},
        {"id": 2, "label": "C110", "side": "short", "option_type": "call", "strike": 110, "expiration": "2026-12-18"}]
LATEST = {1: {"underlying": 102, "sigma": 0.3, "sigma_iv": 0.35, "div_yield": 0.01, "rate": 0.04},
          2: {"underlying": 102, "sigma": 0.3, "sigma_iv": 0.32, "div_yield": 0.01, "rate": 0.04}}
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


def surf(vs=0.0):
    return _surface_strategy("S", LEGS, LATEST, {"2026-11-26"}, NOW, 41, 45, vol_shift=vs)


def test_F10_grid_matches_legacy_golden():
    s = surf()
    assert (s["vol"], s["spot"], len(s["dates"]), len(s["spots"])) == (0.335, 102.0, 19, 41)
    assert s["dates"][:2] == ["2026-11-23 10:00", "2026-11-24"]
    assert (s["values"][0][0], s["values"][20][0], s["values"][40][-1]) == (0.0902, 3.9691, 10.0)
    assert s["strikes"] == [100.0, 110.0]


def test_F10_vol_shift_reprices_but_keeps_axes():
    a, b = surf(), surf(0.05)
    assert b["values"][0][0] == 0.1826 and b["values"][20][0] == 4.0856
    assert a["spots"] == b["spots"] and a["vol"] == b["vol"]


def test_F10_missing_inputs_error():
    s = _surface_strategy("S", LEGS, {}, set(), NOW, 41, 45)
    assert s["error"] == "no pricing inputs captured yet — run a scan first"


def test_F10_endpoint_empty_and_clamp(authed, clean):
    assert authed.get("/api/surface").get_json() == {"strategies": []}
    assert authed.get("/api/surface?vol_shift=abc&strategy=nope").get_json() == {"strategies": []}


def test_F10_endpoint_clamps_vol_shift(authed, pool, clean, monkeypatch):
    seen = []
    monkeypatch.setattr("optracker.surface.routes.get_surface",
                        lambda p, strategy=None, vol_shift=0.0: seen.append((strategy, vol_shift)) or {"strategies": []})
    authed.get("/api/surface?vol_shift=5&strategy=A")
    authed.get("/api/surface?vol_shift=-9")
    authed.get("/api/surface?vol_shift=oops")
    assert seen == [("A", 1.0), (None, -1.0), (None, 0.0)]


def test_F10_endpoint_no_scan_yet(authed, pool, clean):
    with pool.connection() as c:
        c.execute("INSERT INTO optracker_contracts (strategy,symbol,option_type,strike,expiration,label,side)"
                  " VALUES ('S1','XYZ','call',100,'2099-01-15','c100','long')")
    s = authed.get("/api/surface").get_json()["strategies"][0]
    assert s["name"] == "S1" and "run a scan first" in s["error"]


def test_F10_tab_wired(authed):
    html = authed.get("/").get_data(as_text=True)
    assert 'data-v="surface"' in html and 'id="view-surface"' in html and "surface.js" in html
