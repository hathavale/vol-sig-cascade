"""F06: golden values captured by running legacy/market_data.py on fixed inputs."""
from datetime import datetime, timezone

import pytest

from optracker.pricing import av, models

CASES = [  # (args, q, american, european, delta)
    (("call", 100, 100, 0.5, 0.04, 0.3), 0.02, 8.824034361548977, 8.823114734063829, 0.5553014000604275),
    (("put", 100, 110, 0.25, 0.04, 0.35), 0.0, 12.733452975728133, 12.581647048438782, -0.6554168589757383),
    (("put", 50, 60, 1.0, 0.05, 0.4), 0.01, 13.2663589925068, 12.75384724936075, -0.556315138539628),
    (("call", 200, 180, 0.1, 0.04, 0.25), 0.03, 20.737139418864167, 20.736600248347685, 0.9142108696806496),
    (("put", 100, 100, 0.0, 0.04, 0.3), 0.0, 0.0, 0.0, 0.0),
]


@pytest.mark.parametrize("args,q,amer,euro,delta", CASES)
def test_F06_price_matches_legacy(args, q, amer, euro, delta):
    assert models.price_option(*args, q=q) == pytest.approx(amer, rel=1e-12)
    assert models.price_option(*args, q=q, american=False) == pytest.approx(euro, rel=1e-12)
    assert models.bs_delta(*args, q=q) == pytest.approx(delta, rel=1e-12)


def test_F06_implied_vol_roundtrip():
    px = models.price_option("put", 100, 110, 0.25, 0.04, 0.35)
    assert models.implied_vol_from_price("put", px, 100, 110, 0.25, 0.04) == pytest.approx(0.35000006154179564, rel=1e-9)


def test_F06_yang_zhang_matches_legacy():
    bars = [(100 + i * 0.3, 101 + i * 0.3 + 0.5, 99 + i * 0.3 - 0.4, 100.4 + i * 0.3) for i in range(21)]
    assert av._yang_zhang_var(bars) == pytest.approx(0.00033794404562710373, rel=1e-12)


def test_F06_parity_spot_matches_legacy():
    chain = [{"strike": "100", "expiration": "2030-01-18", "type": "call", "bid": "10", "ask": "10.2"},
             {"strike": "100", "expiration": "2030-01-18", "type": "put", "bid": "3", "ask": "3.2"}]
    now = datetime(2029, 12, 1, tzinfo=timezone.utc)
    assert av.spot_from_parity(chain, 0.04, 0.01, now=now) == pytest.approx(106.60847302195042, rel=1e-12)


def test_F06_bad_inputs_and_mid_fallback():
    assert models.price_option("call", -1, 100, 0.5, 0.04, 0.3) is None
    assert av.mid_from_row({"mark": "1.5", "bid": "1", "ask": "2"}) == 1.5
    assert av.mid_from_row({"bid": "1", "ask": "2.0003"}) == 1.5002
    assert av.match_quote([{"type": "Call", "strike": "100.0"}], "call", 100) is not None
