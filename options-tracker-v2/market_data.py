"""ThetaData Terminal v3 market data access + US market-hours helper."""
import math
import os
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
MAX_EXPIRIES = 12

# Regular US equity/options session (ignores half-days and holidays — "for now").
_OPEN = time(9, 30)
_CLOSE = time(16, 0)


def _base() -> str:
    return os.getenv("THETA_TERMINAL_URL", "http://100.94.195.62:25503").rstrip("/")


def is_market_open(now=None, holidays=None) -> bool:
    now = now or datetime.now(ET)
    if now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    now = now.astimezone(ET)
    if now.weekday() >= 5:  # Sat/Sun
        return False
    if holidays and now.strftime("%Y-%m-%d") in holidays:  # market holiday
        return False
    return _OPEN <= now.time() <= _CLOSE


def _get(path, params, timeout=12):
    """GET a Theta endpoint and return flattened rows: each item's data[0]
    merged with its contract fields. HTTP 472 (no data) -> []."""
    r = requests.get(f"{_base()}{path}", params={**params, "format": "json"},
                     timeout=timeout)
    if r.status_code == 472:
        return []
    r.raise_for_status()
    items = (r.json() or {}).get("response") or []
    out = []
    for it in items:
        data = it.get("data")
        if isinstance(data, list):
            row = dict(data[0]) if data else {}
            row.update(it.get("contract") or {})
        else:
            row = dict(it)
        out.append(row)
    return out


def theta_ok(timeout=3) -> bool:
    """Cheap reachability check of the Theta Terminal."""
    try:
        r = requests.get(f"{_base()}/v3/option/list/expirations",
                         params={"symbol": "SPY", "format": "json"}, timeout=timeout)
        return r.status_code in (200, 472)
    except Exception:
        return False


def _list_expirations(symbol, timeout=20):
    today = datetime.now(ET).strftime("%Y-%m-%d")
    rows = _get("/v3/option/list/expirations", {"symbol": symbol}, timeout)
    return sorted({r["expiration"] for r in rows
                   if r.get("expiration") and r["expiration"] >= today})


_ENDPOINTS = ("quote", "ohlc", "open_interest", "greeks/implied_volatility")


def _snap(symbol, exp, ep, strike, timeout):
    p = {"symbol": symbol, "expiration": exp}
    if strike is not None:
        p["strike"] = f"{float(strike):g}"  # no `right`: both CALL and PUT return
    return _get(f"/v3/option/snapshot/{ep}", p, timeout)


def _merge_chain(symbol, exp0, by_ep):
    """Merge per-endpoint row lists ({endpoint: rows}) into contract dicts."""
    merged = {}
    for ep, rows in by_ep.items():
        for r in rows:
            k = (r.get("strike"), r.get("right"), r.get("expiration"))
            slot = merged.setdefault(k, {})
            for f, v in r.items():
                if f in ("bid", "ask") and ep != "quote":
                    continue  # IV endpoint's bid/ask can differ; keep the quote's
                slot[f] = v
    out = []
    for (strike, right, exp), r in merged.items():
        bid, ask = _num(r.get("bid")), _num(r.get("ask"))
        out.append({
            "symbol": symbol, "type": str(right or "").lower(), "strike": strike,
            "expiration": exp, "bid": bid, "ask": ask,
            "mark": round((bid + ask) / 2, 4) if bid is not None and ask is not None else None,
            "last": r.get("close"), "volume": r.get("volume"),
            "open_interest": r.get("open_interest"),
            "implied_volatility": r.get("implied_vol"),
            "underlying_price": r.get("underlying_price"),
        })
    return out


def _chains(symbol, exps, timeout, strikes=None):
    """One flat pool (<=4 workers) over every (expiration, endpoint, strike)."""
    sk = sorted({float(s) for s in strikes}) if strikes else [None]
    jobs = [(e, ep, k) for e in exps for ep in _ENDPOINTS for k in sk]
    with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
        res = list(ex.map(lambda j: _snap(symbol, j[0], j[1], j[2], timeout), jobs))
    by = {e: {ep: [] for ep in _ENDPOINTS} for e in exps}
    for (e, ep, _), rows in zip(jobs, res):
        by[e][ep].extend(rows)
    return [row for e in exps for row in _merge_chain(symbol, e, by[e])]


def fetch_option_chain(symbol, expiration=None, timeout=20, require_greeks=False,
                       strikes=None):
    """Return contract dicts for a symbol (one expiry, or the nearest
    MAX_EXPIRIES). Rows carry bid/ask/mark/volume/open_interest/
    implied_volatility; delta is left to the callers' bs_delta fallback.
    ``strikes`` limits requests to those strikes (both rights)."""
    symbol = symbol.upper()
    exps = [expiration] if expiration else _list_expirations(symbol, timeout)[:MAX_EXPIRIES]
    if not exps:
        return []
    return _chains(symbol, exps, timeout, strikes)


def fetch_chain_window(symbol, max_dte=45, timeout=20):
    """All contracts expiring within ``max_dte`` calendar days (Gamma Cushion
    needs the whole 1-45 DTE window, not just the nearest MAX_EXPIRIES)."""
    symbol = symbol.upper()
    limit = (datetime.now(ET) + timedelta(days=max_dte)).strftime("%Y-%m-%d")
    exps = [e for e in _list_expirations(symbol, timeout) if e <= limit]
    if not exps:
        return []
    return _chains(symbol, exps, timeout)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def match_quote(chain, option_type, strike):
    """Find the row in a chain matching an option_type + strike."""
    want_type = option_type.lower()
    want_strike = round(float(strike), 4)
    for row in chain:
        if (row.get("type", "").lower() == want_type
                and _num(row.get("strike")) is not None
                and round(_num(row.get("strike")), 4) == want_strike):
            return row
    return None


def mid_from_row(row):
    """Prefer the reported mark; fall back to (bid+ask)/2."""
    mark = _num(row.get("mark"))
    if mark is not None:
        return mark
    bid, ask = _num(row.get("bid")), _num(row.get("ask"))
    if bid is not None and ask is not None:
        return round((bid + ask) / 2, 4)
    return _num(row.get("last"))


# ---------------------------------------------------------------------------
# Pricing-model inputs: spot, realized vol, risk-free rate, dividend yield
# ---------------------------------------------------------------------------
_DAILY_CACHE = {}


def _daily_cached(key, fetch):
    """Memoize ``fetch()`` per ET calendar day."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    hit = _DAILY_CACHE.get(key)
    if hit is not None and hit[0] == today:
        return hit[1]
    val = fetch()
    _DAILY_CACHE[key] = (today, val)
    return val


def _eod_bars(symbol, days, timeout):
    """Daily bars (oldest first) from stock EOD history, cached per ET day."""
    def _fetch():
        end = datetime.now(ET).date()
        start = end - timedelta(days=days)
        rows = _get("/v3/stock/history/eod",
                    {"symbol": symbol, "start_date": start.strftime("%Y%m%d"),
                     "end_date": end.strftime("%Y%m%d")}, timeout)
        rows = [r for r in rows if _num(r.get("close"))]
        rows.sort(key=lambda r: str(r.get("created") or r.get("last_trade") or ""))
        return rows
    return _daily_cached(("eod", symbol, days), _fetch)


def fetch_underlying(symbol, timeout=12):
    """Cheap spot fallback: last EOD close (no option-chain download). Scans
    prefer the underlying_price carried on tracked-strike IV rows."""
    bars = _eod_bars(symbol.upper(), 10, timeout)
    return _num(bars[-1].get("close")) if bars else None


def spot_from_parity(chain, r=0.0, q=0.0, now=None):
    """Infer the underlying spot from put-call parity on an option chain.

    Takes the call/put pair (same expiration and strike, both with a live
    bid/ask) whose mids are closest — the strike nearest the forward, where
    parity is most reliable — and inverts F = K + e^{rT}(C - P),
    S = F·e^{-(r-q)T}. Unlike GLOBAL_QUOTE this is synchronized with the
    option quotes themselves. Returns None if no usable pair exists."""
    now = now or datetime.now(timezone.utc)
    pairs = {}
    for row in chain:
        strike, exp = _num(row.get("strike")), row.get("expiration")
        bid, ask = _num(row.get("bid")), _num(row.get("ask"))
        typ = (row.get("type") or "").lower()
        if strike is None or not exp or typ not in ("call", "put"):
            continue
        if not bid or not ask or bid <= 0 or ask <= 0 or ask < bid:
            continue
        pairs.setdefault((exp, strike), {})[typ] = (bid + ask) / 2.0
    best = None
    for (exp, strike), cp in pairs.items():
        if "call" not in cp or "put" not in cp:
            continue
        try:
            expiry = datetime.strptime(exp, "%Y-%m-%d").replace(
                hour=16, minute=0, tzinfo=ET)
        except ValueError:
            continue
        T = (expiry - now).total_seconds() / (365.0 * 86400.0)
        if T <= 0:
            continue
        gap = abs(cp["call"] - cp["put"])
        if best is None or gap < best[0]:
            best = (gap, strike, cp["call"] - cp["put"], T)
    if best is None:
        return None
    _, strike, c_minus_p, T = best
    fwd = strike + math.exp(r * T) * c_minus_p
    spot = fwd * math.exp(-(r - q) * T)
    return spot if spot > 0 else None


def risk_free_rate():
    """Risk-free rate for pricing (env RISK_FREE_RATE, default 0.04; no network)."""
    return float(os.getenv("RISK_FREE_RATE", "0.04"))


def fetch_dividend_yield(symbol, timeout=20):
    """Continuous dividend yield (env DIVIDEND_YIELD_DEFAULT, default 0.0; no network)."""
    return float(os.getenv("DIVIDEND_YIELD_DEFAULT", "0.0"))


def _yang_zhang_var(bars):
    """Daily Yang-Zhang variance from oldest-first (O, H, L, C) bars, or None
    if any bar is missing a field or is internally inconsistent."""
    obs = []
    for i in range(1, len(bars)):
        o, h, low, c = bars[i]
        prev_c = bars[i - 1][3]
        if None in (o, h, low, c, prev_c) or min(o, h, low, c, prev_c) <= 0:
            return None
        if h < max(o, c) or low > min(o, c):
            return None
        obs.append((math.log(o / prev_c), math.log(c / o),
                    math.log(h / o), math.log(low / o)))
    n = len(obs)
    if n < 2:
        return None
    o_mean = sum(x[0] for x in obs) / n
    c_mean = sum(x[1] for x in obs) / n
    var_o = sum((x[0] - o_mean) ** 2 for x in obs) / (n - 1)
    var_c = sum((x[1] - c_mean) ** 2 for x in obs) / (n - 1)
    # Rogers-Satchell term (drift-independent range component).
    var_rs = sum(u * (u - c) + d * (d - c) for _, c, u, d in obs) / n
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    var = var_o + k * var_c + (1.0 - k) * var_rs
    return var if var > 0 else None


def fetch_realized_vol(symbol, window=20, timeout=20):
    """Annualized Yang-Zhang realized volatility over ``window`` days from
    Theta stock EOD bars (cached per ET day). Returns a decimal or None."""
    rows = _eod_bars(symbol.upper(), 60, timeout)[-(window + 1):]
    bars = [(_num(r.get("open")), _num(r.get("high")), _num(r.get("low")),
             _num(r.get("close"))) for r in rows]
    closes = [b[3] for b in bars if b[3] is not None]
    if len(closes) < 3:
        return None
    var = _yang_zhang_var(bars)
    if var is None:
        # Zero-mean close-to-close fallback.
        rets = [math.log(closes[i + 1] / closes[i]) for i in range(len(closes) - 1)]
        var = sum(x * x for x in rets) / len(rets)
    return math.sqrt(var * 252.0)  # annualize from daily


# ---------------------------------------------------------------------------
# Option pricing: European (Black-Scholes-Merton) and American
# (Barone-Adesi & Whaley 1987 quadratic approximation)
# ---------------------------------------------------------------------------
def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes(option_type, S, K, T, r, sigma):
    """Black-Scholes price for a European call/put (no dividends). Returns
    None if inputs are unusable. At/after expiry (T<=0) returns intrinsic
    value. Kept for backward compatibility — new code should call
    ``price_option``, which handles American exercise and dividend yield."""
    try:
        S, K, T, r, sigma = float(S), float(K), float(T), float(r), float(sigma)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0 or sigma <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0:
        return max((S - K) if is_call else (K - S), 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if is_call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def _bs_generalized(is_call, S, K, T, r, sigma, b):
    """European price under generalized Black-Scholes with cost of carry ``b``
    (b = r: no dividends; b = r - q: continuous dividend yield q)."""
    sqt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (b + 0.5 * sigma * sigma) * T) / sqt
    d2 = d1 - sqt
    if is_call:
        return (S * math.exp((b - r) * T) * _norm_cdf(d1)
                - K * math.exp(-r * T) * _norm_cdf(d2))
    return (K * math.exp(-r * T) * _norm_cdf(-d2)
            - S * math.exp((b - r) * T) * _norm_cdf(-d1))


def _baw_h(T, r, sigma):
    """The M/Kf term of the BAW quadratic, with its r→0 limit (M/Kf → 2/σ²T)
    so a zero rate doesn't divide by zero."""
    kf = 1.0 - math.exp(-r * T)
    if abs(kf) > 1e-12:
        return (2.0 * r / (sigma * sigma)) / kf
    return 2.0 / (sigma * sigma * T)


def _baw_solve(fval, lo, hi, decreasing):
    """Safeguarded Newton on a monotone boundary function, bracketed in
    [lo, hi]. ``fval(s)`` returns (f, f'). Converges in a handful of
    iterations; bisects whenever Newton steps out of the bracket."""
    s = 0.5 * (lo + hi)
    for _ in range(80):
        f, fp = fval(s)
        if (f > 0) != decreasing:  # f>0 on the lo side of the root
            hi = s
        else:
            lo = s
        ns = s - f / fp if abs(fp) > 1e-14 else 0.5 * (lo + hi)
        if not (lo < ns < hi):
            ns = 0.5 * (lo + hi)
        if abs(ns - s) <= 1e-9 * max(s, 1.0):
            return ns
        s = ns
    return s


def _baw_call(S, K, T, r, b, sigma, euro):
    sig2 = sigma * sigma
    sqt = sigma * math.sqrt(T)
    ebrt = math.exp((b - r) * T)
    nn = 2.0 * b / sig2
    q2 = 0.5 * (-(nn - 1.0) + math.sqrt((nn - 1.0) ** 2 + 4.0 * _baw_h(T, r, sigma)))
    if q2 <= 1.0:  # exercise boundary at infinity — effectively European
        return euro

    def fval(s):
        d1 = (math.log(s / K) + (b + 0.5 * sig2) * T) / sqt
        c = s * ebrt * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d1 - sqt)
        one = 1.0 - ebrt * _norm_cdf(d1)
        f = s - K - c - one * s / q2
        fp = one * (1.0 - 1.0 / q2) + ebrt * _norm_pdf(d1) / (sqt * q2)
        return f, fp

    # Bracket the critical price: f(K) < 0, f grows without bound above.
    lo, hi = K, 2.0 * K
    for _ in range(200):
        if fval(hi)[0] >= 0:
            break
        lo, hi = hi, hi * 2.0
    else:
        return euro
    s_star = _baw_solve(fval, lo, hi, decreasing=False)
    if S >= s_star:
        return S - K
    d1s = (math.log(s_star / K) + (b + 0.5 * sig2) * T) / sqt
    a2 = (s_star / q2) * (1.0 - ebrt * _norm_cdf(d1s))
    return euro + a2 * (S / s_star) ** q2


def _baw_put(S, K, T, r, b, sigma, euro):
    sig2 = sigma * sigma
    sqt = sigma * math.sqrt(T)
    ebrt = math.exp((b - r) * T)
    nn = 2.0 * b / sig2
    q1 = 0.5 * (-(nn - 1.0) - math.sqrt((nn - 1.0) ** 2 + 4.0 * _baw_h(T, r, sigma)))
    if q1 >= 0.0:
        return euro

    def fval(s):
        d1 = (math.log(s / K) + (b + 0.5 * sig2) * T) / sqt
        p = K * math.exp(-r * T) * _norm_cdf(sqt - d1) - s * ebrt * _norm_cdf(-d1)
        one = 1.0 - ebrt * _norm_cdf(-d1)
        f = K - s - p + one * s / q1
        fp = (-1.0 + ebrt * _norm_cdf(-d1)
              + (one + ebrt * _norm_pdf(d1) / sqt) / q1)
        return f, fp

    # Bracket: f > 0 near 0 (worth K(1-e^{-rT})), f(K) < 0.
    lo, hi = K / 2.0, K
    for _ in range(200):
        if fval(lo)[0] > 0:
            break
        lo /= 2.0
    else:
        return euro
    s_star = _baw_solve(fval, lo, hi, decreasing=True)
    if S <= s_star:
        return K - S
    d1s = (math.log(s_star / K) + (b + 0.5 * sig2) * T) / sqt
    a1 = -(s_star / q1) * (1.0 - ebrt * _norm_cdf(-d1s))
    return euro + a1 * (S / s_star) ** q1


def american_option(option_type, S, K, T, r, sigma, q=0.0):
    """American call/put price via the Barone-Adesi & Whaley quadratic
    approximation with continuous dividend yield ``q``. Collapses to the
    European price whenever early exercise cannot be optimal, and is always
    floored at both the European price and intrinsic value."""
    is_call = option_type.lower().startswith("c")
    intrinsic = max((S - K) if is_call else (K - S), 0.0)
    if T <= 0:
        return intrinsic
    b = r - q
    euro = _bs_generalized(is_call, S, K, T, r, sigma, b)
    if sigma * math.sqrt(T) < 1e-6:
        return max(euro, intrinsic)
    if is_call and b >= r:  # no dividends: American call = European
        return max(euro, intrinsic)
    if not is_call and r <= 0:  # r <= 0: American put = European
        return max(euro, intrinsic)
    if is_call:
        val = _baw_call(S, K, T, r, b, sigma, euro)
    else:
        val = _baw_put(S, K, T, r, b, sigma, euro)
    return max(val, euro, intrinsic)


def price_option(option_type, S, K, T, r, sigma, q=0.0, american=True):
    """Price one option leg. US equity options are American, so that is the
    default; ``american=False`` gives the European (Merton) price. Returns
    None if inputs are unusable; at/after expiry (T<=0) returns intrinsic."""
    try:
        S, K, T, r = float(S), float(K), float(T), float(r)
        sigma, q = float(sigma), float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0 or sigma <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0:
        return max((S - K) if is_call else (K - S), 0.0)
    if american:
        return american_option(option_type, S, K, T, r, sigma, q)
    return max(_bs_generalized(is_call, S, K, T, r, sigma, r - q), 0.0)


def bs_delta(option_type, S, K, T, r, sigma, q=0.0):
    """Black-Scholes-Merton delta (calls in [0,1], puts in [-1,0]), or None if
    the inputs are unusable. Used by the skew analytics when a chain row is
    missing a feed delta; at/after expiry it is the step
    function."""
    try:
        S, K, T, r = float(S), float(K), float(T), float(r)
        sigma, q = float(sigma), float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0 or sigma <= 0:
        itm = (S > K) if is_call else (S < K)
        return (1.0 if is_call else -1.0) if itm else 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    disc = math.exp(-q * T)
    return disc * _norm_cdf(d1) if is_call else -disc * _norm_cdf(-d1)


# Vol bracket for the implied-vol solver: 0.1% to 1000% annualized.
_IV_LO, _IV_HI = 0.001, 10.0


def implied_vol_from_price(option_type, price, S, K, T, r, q=0.0, american=True,
                           tol=1e-6, max_iter=100):
    """Invert ``price_option`` for the volatility that reproduces ``price``.

    Bisection on [0.1%, 1000%]: option value is strictly increasing in vol, so
    the bracket is safe and convergence is guaranteed (~40 iterations for 1e-6).
    Newton is not used — vega collapses to zero deep out of the money, exactly
    where a skew curve needs the wings. Returns None when the price is outside
    the model's attainable range (below intrinsic or above the bracket's top),
    which is how crossed or stale quotes get dropped rather than fitted."""
    try:
        price, S, K, T, r = float(price), float(S), float(K), float(T), float(r)
        q = float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    lo_px = price_option(option_type, S, K, T, r, _IV_LO, q=q, american=american)
    hi_px = price_option(option_type, S, K, T, r, _IV_HI, q=q, american=american)
    if lo_px is None or hi_px is None or not (lo_px <= price <= hi_px):
        return None
    lo, hi = _IV_LO, _IV_HI
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        px = price_option(option_type, S, K, T, r, mid, q=q, american=american)
        if px is None:
            return None
        if abs(px - price) < tol or (hi - lo) < tol:
            return mid
        if px < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)
