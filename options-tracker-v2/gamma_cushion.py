"""Gamma Cushion indicator (v1) — pure functions, no I/O.

Spec: Gamma_Cushion_Indicator_Handoff_Spec.md. Dealer convention is the
standard (long calls / short puts); the regime thresholds are uncalibrated
placeholders. This is a risk-awareness read-out, not a trade signal.
"""
import math
import statistics
from datetime import date, datetime

MIN_DTE, MAX_DTE = 1, 45
MIN_OI = 10
MAX_IV = 5.0
GRID_LO, GRID_HI, GRID_STEP = 0.6, 1.4, 0.0025   # fractions of spot
GREEN_CUSHION = 0.05


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def bs_gamma(S, K, T, r, sigma, q=0.0):
    """Black-Scholes gamma (same for calls and puts). 0.0 if inputs unusable."""
    if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        return 0.0
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / sq
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    return math.exp(-q * T) * pdf / (S * sq)


def dollar_gamma(gamma, oi, S):
    """Dollars of stock to trade per 1% move: gamma * OI * 100 * S^2 * 1%."""
    return gamma * oi * 100 * S * S * 0.01


def filter_chain(chain, asof, min_dte=MIN_DTE, max_dte=MAX_DTE):
    """Keep usable contracts in the DTE window; attach ``T`` (years).
    Drops bad IV, tiny OI, and zero-bid contracts (spec §5.3)."""
    out = []
    for c in chain:
        try:
            dte = (date.fromisoformat(c["expiration"]) - asof).days
        except (KeyError, TypeError, ValueError):
            continue
        if not (min_dte <= dte <= max_dte):
            continue
        iv, oi, K = _num(c.get("implied_volatility")), _num(c.get("open_interest")), _num(c.get("strike"))
        if iv is None or not (0 < iv <= MAX_IV) or oi is None or oi < MIN_OI or not K:
            continue
        if not (_num(c.get("bid")) or 0) > 0:
            continue
        typ = str(c.get("type", "")).lower()
        if typ not in ("call", "put"):
            continue
        out.append({"type": typ, "K": K, "iv": iv, "oi": oi, "T": dte / 365.0,
                    "volume": _num(c.get("volume")) or 0.0, "exp": c["expiration"]})
    return out


def net_gex_at(contracts, S, r=0.0, q=0.0):
    """NetGEX($ per 1%) = Σ call DG − Σ put DG with gamma re-evaluated at S."""
    tot = 0.0
    for c in contracts:
        dg = dollar_gamma(bs_gamma(S, c["K"], c["T"], r, c["iv"], q), c["oi"], S)
        tot += dg if c["type"] == "call" else -dg
    return tot


def find_flip(contracts, spot, r=0.0, q=0.0):
    """Spot level where NetGEX changes sign (nearest crossing to spot), or None."""
    n = int(round((GRID_HI - GRID_LO) / GRID_STEP))
    xs = [spot * (GRID_LO + i * GRID_STEP) for i in range(n + 1)]
    ys = [net_gex_at(contracts, x, r, q) for x in xs]
    flips = []
    for i in range(n):
        a, b = ys[i], ys[i + 1]
        if a == 0:
            flips.append(xs[i])
        elif a * b < 0:
            flips.append(xs[i] + (xs[i + 1] - xs[i]) * (-a) / (b - a))
    return min(flips, key=lambda f: abs(f - spot)) if flips else None


def cushion(spot, flip):
    return None if flip is None or not spot else (spot - flip) / spot


def strike_margin(short_strike, flip, spot):
    return None if flip is None or short_strike is None or not spot else (short_strike - flip) / spot


def pc_volume_ratio(contracts):
    cv = sum(c["volume"] for c in contracts if c["type"] == "call")
    pv = sum(c["volume"] for c in contracts if c["type"] == "put")
    return (pv / cv if cv > 0 else None), cv, pv


def zscore(value, history):
    h = [x for x in history if x is not None]
    if value is None or len(h) < 5:
        return None
    sd = statistics.pstdev(h)
    return None if sd == 0 else (value - statistics.mean(h)) / sd


def regime(cush, margin=None):
    """green / yellow / red per spec §3.3 (uncalibrated). None if no flip."""
    if cush is None:
        return None
    if cush < 0:
        return "red"
    if cush >= GREEN_CUSHION and (margin is None or margin >= 0):
        return "green"
    return "yellow"


def next_monthly_opex(today):
    """Third Friday of this month, or next month if already past."""
    def third_friday(y, m):
        d = date(y, m, 1)
        return date(y, m, 1 + (4 - d.weekday()) % 7 + 14)
    d = third_friday(today.year, today.month)
    if d < today:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        d = third_friday(y, m)
    return d


def compute_snapshot(chain, spot, asof, r=0.0, q=0.0):
    """Daily metrics for one underlying, or None if nothing usable."""
    if not spot or spot <= 0:
        return None
    cs = filter_chain(chain, asof)
    if not cs:
        return None
    flip = find_flip(cs, spot, r, q)
    pc, cv, pv = pc_volume_ratio(cs)
    return {"spot": spot, "flip": flip, "cushion": cushion(spot, flip),
            "net_gex": net_gex_at(cs, spot, r, q) / 1e6,
            "pc_vol": pc, "call_vol": cv, "put_vol": pv, "n_contracts": len(cs)}
