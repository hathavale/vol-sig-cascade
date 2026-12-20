"""Volatility-skew analytics from Theta option chains.

One REALTIME_OPTIONS call per symbol returns the whole chain with greeks and
implied volatility. From that this module builds, per expiration, the **OTM
implied-volatility curve** — puts below spot, calls above, the side where each
quote is all time value and therefore where the market actually prices skew —
and reduces each curve to the standard shape measures:

  * ``atm_iv``  — IV interpolated at log-moneyness 0.
  * ``rr25``    — 25-delta risk reversal, IV(25Δ put) − IV(25Δ call). Positive
                  means downside puts are bid over equidistant calls: the
                  ordinary equity-index "smirk".
  * ``fly25``   — 25-delta butterfly, mean(25Δ wings) − ATM. Positive means a
                  convex smile: both tails bid relative to the body.
  * ``slope``   — dIV/d(log-moneyness), least squares near the money. The
                  local steepness ``rr25`` summarizes at one delta pair.

Across expirations those give the term structure of ATM IV (contango when far
dates carry more vol than near) and an IV surface over moneyness × maturity.

Chains are cached per symbol for ``SKEW_CACHE_MIN`` minutes (default 10) since
each symbol costs an API call and skew moves slowly relative to price.
"""
import math
import os
from datetime import datetime, timezone

import market_data as md
from market_data import ET

# Quote hygiene. A chain row has to clear all of these before it can shape a
# curve: two-sided market, uncrossed, a plausible IV, and a spread that is not
# wider than the option itself (the usual signature of a stale far-wing quote).
_MIN_IV, _MAX_IV = 0.01, 5.0
_MAX_REL_SPREAD = 1.0

# Expiry selection: skip the last few days (pin risk and a collapsing curve
# make sub-3-day skew mostly noise) and anything past two years.
_MIN_DTE, _MAX_DTE = 3, 730

# A curve needs enough usable strikes on both sides of spot to be worth fitting.
_MIN_POINTS, _MIN_PER_SIDE = 6, 2

# Near-the-money window for the least-squares slope, in log-moneyness, with a
# wider fallback for thin chains.
_SLOPE_WINDOWS = (0.15, 0.30)

_TARGET_DELTA = 0.25

# Moneyness grid for the IV surface, clipped to this range.
_SURFACE_MIN_M, _SURFACE_MAX_M = 0.70, 1.30
_SURFACE_STEPS = 25
_SURFACE_MIN_WIDTH = 0.08


# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------
def _interp(pts, x0):
    """Linear interpolation of y at ``x0`` over (x, y) pairs, or None when
    ``x0`` falls outside the data. Deliberately does not extrapolate: a wing
    that does not reach 25 delta should report "no value", not a guess."""
    pts = sorted(p for p in pts if p[0] is not None and p[1] is not None)
    if len(pts) < 2 or x0 < pts[0][0] or x0 > pts[-1][0]:
        return None
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x0 <= x2:
            if x2 == x1:
                return (y1 + y2) / 2.0
            w = (x0 - x1) / (x2 - x1)
            return y1 + w * (y2 - y1)
    return None


def _ols_slope(pairs):
    """Least-squares slope of y on x, or None if x has no spread."""
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(p[0] for p in pairs) / n
    my = sum(p[1] for p in pairs) / n
    sxx = sum((p[0] - mx) ** 2 for p in pairs)
    if sxx < 1e-12:
        return None
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pairs)
    return sxy / sxx


def _years_to(expiration, now):
    """ACT/365 years from ``now`` to the expiration's 16:00 ET close, or None."""
    try:
        exp = datetime.strptime(expiration, "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    exp = exp.replace(hour=16, minute=0, tzinfo=ET)
    return (exp - now).total_seconds() / (365.0 * 86400.0)


# ---------------------------------------------------------------------------
# Curve construction
# ---------------------------------------------------------------------------
def _point(row, spot, T, rate, q):
    """Turn one chain row into a curve point, or None if it fails hygiene.

    Only the out-of-the-money side is kept: puts strictly below spot, calls at
    or above. In-the-money quotes carry intrinsic value, so their IV is the
    same information with worse conditioning — including both sides would draw
    two overlapping curves rather than one.
    """
    otype = (row.get("type") or "").lower()
    strike = md._num(row.get("strike"))
    if otype not in ("call", "put") or not strike or strike <= 0:
        return None
    if (otype == "put") != (strike < spot):   # keep the OTM side only
        return None

    bid, ask = md._num(row.get("bid")), md._num(row.get("ask"))
    if not bid or not ask or bid <= 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    spread = ask - bid
    if mid <= 0 or spread / mid > _MAX_REL_SPREAD:
        return None

    iv = md._num(row.get("implied_volatility"))
    if iv is None or not (_MIN_IV <= iv <= _MAX_IV):
        # No usable IV from the feed — invert the mid against the same
        # American model the rest of the app prices with.
        iv = md.implied_vol_from_price(otype, mid, spot, strike, T, rate, q=q)
        if iv is None or not (_MIN_IV <= iv <= _MAX_IV):
            return None

    delta = md._num(row.get("delta"))
    if delta is None or not (0.0 < abs(delta) < 1.0):
        delta = md.bs_delta(otype, spot, strike, T, rate, iv, q=q)
    if delta is None or not (0.0 < abs(delta) < 1.0):
        return None

    return {
        "type": otype,
        "strike": round(strike, 4),
        "moneyness": round(strike / spot, 6),
        "log_moneyness": round(math.log(strike / spot), 6),
        "iv": round(iv, 6),
        "delta": round(delta, 4),
        "bid": bid,
        "ask": ask,
        "mid": round(mid, 4),
        "spread_pct": round(spread / mid, 4),
        "volume": int(md._num(row.get("volume")) or 0),
        "open_interest": int(md._num(row.get("open_interest")) or 0),
    }


def _curve_metrics(points):
    """Reduce one expiry's OTM curve to ATM IV, the 25-delta measures and the
    near-the-money slope. Any measure whose inputs are missing comes back None
    rather than extrapolated."""
    puts = [p for p in points if p["type"] == "put"]
    calls = [p for p in points if p["type"] == "call"]

    atm_iv = _interp([(p["log_moneyness"], p["iv"]) for p in points], 0.0)
    # Both wings are indexed by |delta|, which runs 0 (far OTM) → ~0.5 (ATM),
    # so 25 delta is the same distance-from-the-money on either side.
    iv25p = _interp([(abs(p["delta"]), p["iv"]) for p in puts], _TARGET_DELTA)
    iv25c = _interp([(abs(p["delta"]), p["iv"]) for p in calls], _TARGET_DELTA)

    rr25 = fly25 = None
    if iv25p is not None and iv25c is not None:
        rr25 = iv25p - iv25c
        if atm_iv is not None:
            fly25 = (iv25p + iv25c) / 2.0 - atm_iv

    slope = None
    for window in _SLOPE_WINDOWS:
        near = [(p["log_moneyness"], p["iv"]) for p in points
                if abs(p["log_moneyness"]) <= window]
        slope = _ols_slope(near)
        if slope is not None:
            break

    def r(v, nd=6):
        return None if v is None else round(v, nd)

    return {
        "atm_iv": r(atm_iv), "iv25p": r(iv25p), "iv25c": r(iv25c),
        "rr25": r(rr25), "fly25": r(fly25), "slope": r(slope, 4),
        "n_puts": len(puts), "n_calls": len(calls),
    }


def _build_expiry(expiration, rows, spot, now, rate, q):
    """Build one expiration's curve + metrics, or None if it is not usable."""
    T = _years_to(expiration, now)
    if T is None or T <= 0:
        return None
    dte = T * 365.0
    if not (_MIN_DTE <= dte <= _MAX_DTE):
        return None
    points = [pt for pt in (_point(r, spot, T, rate, q) for r in rows) if pt]
    points.sort(key=lambda p: p["strike"])
    if len(points) < _MIN_POINTS:
        return None
    if (sum(1 for p in points if p["type"] == "put") < _MIN_PER_SIDE
            or sum(1 for p in points if p["type"] == "call") < _MIN_PER_SIDE):
        return None
    out = {
        "expiration": expiration,
        "dte": round(dte, 2),
        "t": round(T, 6),
        "points": points,
        "total_oi": sum(p["open_interest"] for p in points),
        "total_volume": sum(p["volume"] for p in points),
    }
    out.update(_curve_metrics(points))
    return out


def _pick_expiries(expiries, limit):
    """Keep at most ``limit`` expirations, spread across the term.

    Chains routinely carry 20+ dates. The near ones are where skew is
    sharpest, so the front two are always kept; the rest are sampled evenly by
    index so the term structure still spans out to the back month."""
    if len(expiries) <= limit:
        return expiries
    keep = {0, 1, len(expiries) - 1}
    remaining = limit - len(keep)
    if remaining > 0:
        step = (len(expiries) - 1) / (remaining + 1)
        keep.update(min(len(expiries) - 1, round(step * (i + 1)))
                    for i in range(remaining))
    return [expiries[i] for i in sorted(keep)][:limit]


def _surface(expiries):
    """IV over a common moneyness grid × maturity, for the 3D surface.

    The grid spans the moneyness range every selected expiry actually covers
    (their intersection), so the surface is complete rather than pocked with
    holes where one date's strikes ran out. Returns None when the expiries
    have too little overlap — e.g. a weekly listed in $1 strikes beside a LEAP
    listed in $20 ones."""
    usable = [e for e in expiries if len(e["points"]) >= _MIN_POINTS]
    if len(usable) < 2:
        return None
    lo = max(max(e["points"][0]["moneyness"] for e in usable), _SURFACE_MIN_M)
    hi = min(min(e["points"][-1]["moneyness"] for e in usable), _SURFACE_MAX_M)
    if hi - lo < _SURFACE_MIN_WIDTH:
        return None
    step = (hi - lo) / (_SURFACE_STEPS - 1)
    grid = [round(lo + step * i, 6) for i in range(_SURFACE_STEPS)]
    rows = []
    for e in usable:
        curve = [(p["moneyness"], p["iv"]) for p in e["points"]]
        rows.append([None if (v := _interp(curve, m)) is None else round(v, 6)
                     for m in grid])
    return {
        "moneyness": grid,
        "dte": [e["dte"] for e in usable],
        "expirations": [e["expiration"] for e in usable],
        "iv": rows,   # iv[expiry][moneyness]
    }


def _classify(front):
    """Name the front curve's shape, using the same thresholds the UI legend
    documents: 2 vol points of asymmetry or convexity."""
    if not front:
        return "n/a"
    rr, fly = front.get("rr25"), front.get("fly25")
    if rr is None:
        return "n/a"
    if fly is not None and fly >= 0.02 and abs(rr) < 0.02:
        return "smile"
    if rr >= 0.02:
        return "put skew"
    if rr <= -0.02:
        return "call skew"
    return "flat"


# ---------------------------------------------------------------------------
# Per-symbol analysis, with a short-lived chain cache
# ---------------------------------------------------------------------------
_CACHE = {}


def _cache_seconds():
    try:
        return max(0.0, float(os.getenv("SKEW_CACHE_MIN", "10")) * 60.0)
    except ValueError:
        return 600.0


def _resolve_spot(symbol, chain, rate, q, errors):
    """Spot synchronized with the option quotes: put-call parity first (it is
    struck off the same chain), GLOBAL_QUOTE as the fallback."""
    spot = md.spot_from_parity(chain, rate, q)
    if spot and spot > 0:
        return spot
    try:
        spot = md.fetch_underlying(symbol)
    except Exception as e:
        errors.append(f"spot: {e}")
        return None
    return spot if spot and spot > 0 else None


def analyze_symbol(symbol, max_expiries=8, refresh=False, rate=None, now=None):
    """Full skew analytics for one symbol.

    Returns ``{"symbol", "spot", "as_of", "cached", "expiries", "front",
    "term", "surface", "shape", "errors"}``; on failure the same shape with
    ``"error"`` set, so one bad symbol never sinks a whole watchlist."""
    symbol = symbol.strip().upper()
    now = now or datetime.now(timezone.utc)
    ttl = _cache_seconds()
    hit = _CACHE.get((symbol, max_expiries))
    if hit and not refresh and (now - hit["as_of_dt"]).total_seconds() < ttl:
        return {**hit["payload"], "cached": True}

    errors = []
    try:
        chain = md.fetch_option_chain(symbol, require_greeks=True)
    except Exception as e:
        return {"symbol": symbol, "error": str(e), "expiries": [], "term": [],
                "errors": [], "as_of": now.isoformat(), "cached": False}
    if not chain:
        return {"symbol": symbol, "error": "no option chain returned",
                "expiries": [], "term": [], "errors": [],
                "as_of": now.isoformat(), "cached": False}

    rate = md.risk_free_rate() if rate is None else rate
    try:
        q = md.fetch_dividend_yield(symbol)
    except Exception as e:
        errors.append(f"dividend yield: {e}")
        q = 0.0
    spot = _resolve_spot(symbol, chain, rate, q, errors)
    if not spot:
        return {"symbol": symbol, "error": "could not determine the spot price",
                "expiries": [], "term": [], "errors": errors,
                "as_of": now.isoformat(), "cached": False}

    by_exp = {}
    for row in chain:
        exp = row.get("expiration")
        if exp:
            by_exp.setdefault(exp, []).append(row)

    built = []
    for exp in sorted(by_exp):
        e = _build_expiry(exp, by_exp[exp], spot, now, rate, q)
        if e:
            built.append(e)
    if not built:
        return {"symbol": symbol,
                "error": "no expiration had enough two-sided quotes to fit a curve",
                "expiries": [], "term": [], "errors": errors, "spot": round(spot, 4),
                "as_of": now.isoformat(), "cached": False}

    expiries = _pick_expiries(built, max_expiries)
    term = [{"dte": e["dte"], "expiration": e["expiration"], "atm_iv": e["atm_iv"]}
            for e in expiries if e["atm_iv"] is not None]
    # Contango (+) or backwardation (−): back-month ATM vol less front-month.
    term_slope = (round(term[-1]["atm_iv"] - term[0]["atm_iv"], 6)
                  if len(term) >= 2 else None)
    front = next((e for e in expiries if e["rr25"] is not None), expiries[0])

    payload = {
        "symbol": symbol,
        "spot": round(spot, 4),
        "rate": round(rate, 6),
        "div_yield": round(q or 0.0, 6),
        "as_of": now.isoformat(),
        "cached": False,
        "expiries": expiries,
        "front": {k: front.get(k) for k in
                  ("expiration", "dte", "atm_iv", "iv25p", "iv25c", "rr25",
                   "fly25", "slope", "total_oi", "total_volume")},
        "term": term,
        "term_slope": term_slope,
        "surface": _surface(expiries),
        "shape": _classify(front),
        "errors": errors,
    }
    _CACHE[(symbol, max_expiries)] = {"as_of_dt": now, "payload": payload}
    return payload


def analyze(symbols, max_expiries=8, refresh=False):
    """Analyze several symbols. The risk-free rate is fetched once and shared;
    each symbol is independent, so one failure is reported in place."""
    try:
        rate = md.risk_free_rate()
    except Exception:
        rate = float(os.getenv("RISK_FREE_RATE", "0.04"))
    now = datetime.now(timezone.utc)
    out = []
    seen = set()
    for sym in symbols:
        sym = (sym or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        try:
            out.append(analyze_symbol(sym, max_expiries=max_expiries,
                                      refresh=refresh, rate=rate, now=now))
        except Exception as e:
            out.append({"symbol": sym, "error": str(e), "expiries": [],
                        "term": [], "errors": [], "as_of": now.isoformat(),
                        "cached": False})
    return {"symbols": out, "as_of": now.isoformat()}
