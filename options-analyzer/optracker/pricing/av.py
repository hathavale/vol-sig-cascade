"""F06: Alpha Vantage client + pricing inputs (legacy market_data.py:9-270). Logic copied; key read at call time."""
import math
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

AV_BASE = "https://www.alphavantage.co/query"
ET = ZoneInfo("America/New_York")


def _api_key() -> str:
    key = os.getenv("ALPHAVANTAGE_API_KEY", "")
    if not key:
        raise RuntimeError("ALPHAVANTAGE_API_KEY is not set.")
    return key


def fetch_option_chain(symbol, expiration=None, timeout=20, require_greeks=False):
    """Return the list of contract dicts for a symbol (optionally one expiry).

    With ``require_greeks`` each row also carries Alpha Vantage's computed
    greeks and ``implied_volatility`` — same API call, bigger payload."""
    params = {
        "function": "REALTIME_OPTIONS",
        "symbol": symbol.upper(),
        "apikey": _api_key(),
    }
    if expiration:
        params["expiration"] = expiration
    if require_greeks:
        params["require_greeks"] = "true"
    r = requests.get(AV_BASE, params=params, timeout=timeout)
    r.raise_for_status()
    payload = r.json()
    if payload.get("message") != "success":
        # Surface rate-limit / entitlement notes.
        note = payload.get("Information") or payload.get("Note") or payload.get("message")
        raise RuntimeError(f"Alpha Vantage error: {note}")
    return payload.get("data", [])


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
    """Memoize ``fetch()`` per ET calendar day. Rates and dividend yields move
    slowly, so one lookup a day is plenty (the cron scan runs in a fresh
    process each time, so this mostly helps the long-lived web process)."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    hit = _DAILY_CACHE.get(key)
    if hit is not None and hit[0] == today:
        return hit[1]
    val = fetch()
    _DAILY_CACHE[key] = (today, val)
    return val


def fetch_underlying(symbol, timeout=20):
    """Return the underlying's current spot price via GLOBAL_QUOTE (or None)."""
    params = {"function": "GLOBAL_QUOTE", "symbol": symbol.upper(), "apikey": _api_key()}
    r = requests.get(AV_BASE, params=params, timeout=timeout)
    r.raise_for_status()
    quote = r.json().get("Global Quote", {}) or {}
    return _num(quote.get("05. price"))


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


def fetch_treasury_yield(maturity="3month", timeout=20):
    """Latest US Treasury yield as an annualized decimal (TREASURY_YIELD)."""
    params = {
        "function": "TREASURY_YIELD",
        "interval": "daily",
        "maturity": maturity,
        "apikey": _api_key(),
    }
    r = requests.get(AV_BASE, params=params, timeout=timeout)
    r.raise_for_status()
    payload = r.json() or {}
    note = payload.get("Information") or payload.get("Note")
    if note:
        raise RuntimeError(f"Alpha Vantage error: {note}")
    for row in payload.get("data", []):  # newest first; skip "." placeholders
        v = _num(row.get("value"))
        if v is not None:
            return v / 100.0
    raise RuntimeError("TREASURY_YIELD returned no usable data")


def risk_free_rate():
    """Risk-free rate for pricing: the live 3-month T-bill yield, cached per
    ET day, falling back to the RISK_FREE_RATE env var (default 0.04) whenever
    the API is unavailable."""
    try:
        return _daily_cached(("risk_free",), fetch_treasury_yield)
    except Exception:
        return float(os.getenv("RISK_FREE_RATE", "0.04"))


def fetch_dividend_yield(symbol, timeout=20):
    """Continuous-dividend-yield proxy from COMPANY_OVERVIEW's DividendYield,
    cached per symbol per ET day. Returns a decimal (e.g. 0.0125), or 0.0 when
    the endpoint reports no yield for the symbol (ETFs, non-payers). Raises on
    transport / rate-limit errors."""
    def _fetch():
        params = {"function": "OVERVIEW", "symbol": symbol.upper(),
                  "apikey": _api_key()}
        r = requests.get(AV_BASE, params=params, timeout=timeout)
        r.raise_for_status()
        payload = r.json() or {}
        note = payload.get("Information") or payload.get("Note")
        if note:
            raise RuntimeError(f"Alpha Vantage error: {note}")
        y = _num(payload.get("DividendYield"))
        return y if y is not None and y >= 0 else 0.0
    return _daily_cached(("div_yield", symbol.upper()), _fetch)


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
    """Annualized realized volatility of the underlying over ``window`` days.

    Uses the Yang-Zhang OHLC estimator on TIME_SERIES_DAILY bars —
    drift-independent and several times more statistically efficient than
    close-to-close, which matters at a 20-observation window. Falls back to
    zero-mean close-to-close log returns when OHLC fields are unusable.
    Returns a decimal (e.g. 0.32 for 32%) or None."""
    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": symbol.upper(),
        "outputsize": "compact",
        "apikey": _api_key(),
    }
    r = requests.get(AV_BASE, params=params, timeout=timeout)
    r.raise_for_status()
    series = r.json().get("Time Series (Daily)", {}) or {}
    # Most recent window+1 rows, oldest first.
    bars = [
        (_num(v.get("1. open")), _num(v.get("2. high")),
         _num(v.get("3. low")), _num(v.get("4. close")))
        for _, v in sorted(series.items(), reverse=True)[: window + 1]
    ][::-1]
    closes = [b[3] for b in bars if b[3] is not None]
    if len(closes) < 3:
        return None
    var = _yang_zhang_var(bars)
    if var is None:
        # Close-to-close fallback. Zero-mean: at this window length the
        # sample drift is mostly noise, so it is not subtracted.
        rets = [math.log(closes[i + 1] / closes[i]) for i in range(len(closes) - 1)]
        var = sum(x * x for x in rets) / len(rets)
    return math.sqrt(var * 252.0)  # annualize from daily

