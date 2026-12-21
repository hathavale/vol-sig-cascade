import os, sys
from datetime import date
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import gamma_cushion as gc

ASOF = date(2026, 12, 18)


def _c(typ, K, oi, iv=0.5, exp="2027-01-15", vol=100):
    return {"type": typ, "strike": K, "open_interest": oi, "implied_volatility": iv,
            "expiration": exp, "bid": 1.0, "volume": vol}


def test_bs_gamma_reference():
    # S=K=100, T=1, r=0, sigma=0.2 -> phi(0.1)/(100*0.2)
    assert abs(gc.bs_gamma(100, 100, 1, 0, 0.2) - 0.019848) < 1e-5
    assert gc.bs_gamma(100, 100, 0, 0, 0.2) == 0.0


def test_filter_drops_bad_rows():
    bad = [_c("call", 100, 5), _c("call", 100, 500, iv=6.0), _c("call", 100, 500, iv=0),
           _c("call", 100, 500, exp="2026-12-18"), _c("call", 100, 500, exp="2027-06-18"),
           dict(_c("call", 100, 500), bid=0)]
    out = gc.filter_chain(bad + [_c("put", 100, 500)], ASOF)
    assert len(out) == 1 and out[0]["type"] == "put"


def test_flip_on_synthetic_chain():
    cs = gc.filter_chain([_c("put", 90, 20000), _c("call", 110, 20000)], ASOF)
    assert 90 < gc.find_flip(cs, 100) < 110
    assert gc.net_gex_at(cs, 125) > 0 > gc.net_gex_at(cs, 75)


def test_flip_none_when_all_calls():
    assert gc.find_flip(gc.filter_chain([_c("call", 100, 5000)], ASOF), 100) is None


def test_regime_and_margin():
    assert gc.regime(0.095, -0.01) == "yellow"   # BE Dec 18 example
    assert gc.regime(0.095, 0.01) == "green"
    assert gc.regime(0.02) == "yellow"
    assert gc.regime(-0.01, 0.1) == "red"
    assert gc.regime(None) is None
    assert round(gc.cushion(212.87, 192.7), 3) == 0.095
    assert round(gc.strike_margin(190, 192.7, 212.87), 4) == -0.0127


def test_pc_zscore_opex():
    cs = gc.filter_chain([_c("call", 100, 500, vol=200), _c("put", 100, 500, vol=100)], ASOF)
    assert gc.pc_volume_ratio(cs)[0] == 0.5
    assert gc.zscore(2, [1, 1, 1, 1]) is None
    assert gc.zscore(3, [1, 2, 1, 2, 1, 2]) == 3.0
    assert gc.next_monthly_opex(date(2026, 12, 20)) == date(2027, 1, 15)
    assert gc.next_monthly_opex(date(2026, 12, 1)) == date(2026, 12, 18)
