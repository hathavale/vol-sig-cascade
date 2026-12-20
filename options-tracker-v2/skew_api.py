"""Public, read-only HTTP API for the volatility-skew analytics.

The browser UI's own ``/api/skew*`` routes ride on the login session, so they
are only usable from a logged-in tab. This blueprint exposes the same
analytics — computed by :mod:`vol_skew` and recorded by :mod:`db` — under a
stable, versioned prefix (``/api/v1``) that an external client can call with an
**API key**, which is what the Help tab documents.

Design notes:

* **Read only.** Every route is a GET. Editing the watchlist stays in the UI,
  so a leaked key can read analytics but cannot change what the app tracks or
  spend Theta load on new symbols.
* **Authentication** is an API key from ``SKEW_API_KEYS`` (comma/whitespace
  separated), presented as ``X-API-Key``, ``Authorization: Bearer …`` or
  ``?api_key=``. A logged-in browser session is also accepted so the Help tab
  can run its live examples without a key.
* **Cost.** Each *uncached* symbol is one ``REALTIME_OPTIONS`` call. Chains are
  cached for ``SKEW_CACHE_MIN`` minutes, so ordinary polling is free; only
  ``refresh=1`` forces a new call. A fixed-window rate limit
  (``SKEW_API_RATE_PER_MIN``, default 60/min per key) keeps a runaway client
  from burning the quota.
* **Shape.** Responses are the same objects the UI charts, so anything visible
  in the Vol skew tab is reachable here; ``format=csv`` flattens the tabular
  ones for spreadsheets and pandas.
"""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
from functools import wraps
from threading import Lock

from flask import Blueprint, Response, g, request

import db
import vol_skew
from auth import is_authenticated

API_VERSION = "v1"
bp = Blueprint("skew_api", __name__, url_prefix="/api/" + API_VERSION)

# Same cap the UI enforces: one option-chain call per symbol per refresh.
MAX_SYMBOLS = 8
DEFAULT_EXPIRIES, MIN_EXPIRIES, MAX_EXPIRIES = 8, 2, 12
DEFAULT_HISTORY_DAYS, MAX_HISTORY_DAYS = 30, 365

_SPLIT = re.compile(r"[\s,;]+")


class ApiError(Exception):
    """An error with an HTTP status and a machine-readable code."""

    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------
def _json(payload, status=200, headers=None):
    resp = Response(json.dumps(payload, default=str), status=status,
                    mimetype="application/json")
    resp.headers["X-API-Version"] = API_VERSION
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _csv(rows, fields, filename):
    """Flatten ``rows`` (dicts) to CSV, keeping ``fields`` in that order."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["X-API-Version"] = API_VERSION
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


def _wants_csv():
    fmt = (request.args.get("format") or "json").strip().lower()
    if fmt not in ("json", "csv"):
        raise ApiError(400, "bad_request", "format must be 'json' or 'csv'")
    return fmt == "csv"


@bp.errorhandler(ApiError)
def _handle_api_error(e):
    return _json({"error": e.message, "code": e.code}, e.status, e.headers)


# ---------------------------------------------------------------------------
# Authentication + rate limiting
# ---------------------------------------------------------------------------
def _configured_keys():
    return [k for k in _SPLIT.split(os.getenv("SKEW_API_KEYS", "") or "") if k]


def _presented_key():
    """The key from the header, bearer token or query string, in that order."""
    header = (request.headers.get("X-API-Key") or "").strip()
    if header:
        return header
    authorization = (request.headers.get("Authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return (request.args.get("api_key") or "").strip()


def _match_key(presented):
    """The configured key equal to ``presented``, compared in constant time."""
    for key in _configured_keys():
        if hmac.compare_digest(key, presented):
            return key
    return None


# Fixed-window counters, per identity, per wall-clock minute. In-process only:
# with several web workers the effective limit is per worker, which is fine for
# what this guards (the Theta terminal load, itself protected by the chain
# cache) and keeps the API dependency-free.
_RATE_LOCK = Lock()
_RATE = {}


def _rate_limit_per_min():
    try:
        return int(os.getenv("SKEW_API_RATE_PER_MIN", "60"))
    except ValueError:
        return 60


def _check_rate(identity):
    """Count this request; return seconds to wait if the caller is over."""
    limit = _rate_limit_per_min()
    if limit <= 0:            # 0 or negative disables the limit
        return None
    now = time.time()
    window = int(now // 60)
    with _RATE_LOCK:
        w, n = _RATE.get(identity, (window, 0))
        if w != window:
            w, n = window, 0
        n += 1
        _RATE[identity] = (w, n)
        if len(_RATE) > 4096:  # drop last window's entries, bounding memory
            for k, v in list(_RATE.items()):
                if v[0] != window:
                    _RATE.pop(k, None)
    return max(1, int((window + 1) * 60 - now)) if n > limit else None


def require_key(f):
    """Accept a valid API key, or a logged-in browser session (which is how
    the Help tab's live examples run), then apply the rate limit."""
    @wraps(f)
    def decorated(*args, **kwargs):
        presented = _presented_key()
        keys = _configured_keys()
        if presented:
            matched = _match_key(presented)
            if not matched:
                raise ApiError(401, "unauthorized", "invalid API key")
            # Identify the key by a digest so no secret reaches a log or a
            # rate-limit key.
            g.api_identity = "key:" + hashlib.sha256(
                matched.encode()).hexdigest()[:16]
        elif is_authenticated():
            g.api_identity = "session"
        elif keys:
            raise ApiError(401, "unauthorized",
                           "an API key is required: send X-API-Key, "
                           "Authorization: Bearer <key>, or ?api_key=")
        else:
            raise ApiError(503, "not_configured",
                           "no API keys are configured on this deployment — "
                           "set SKEW_API_KEYS to enable programmatic access")
        retry_after = _check_rate(g.api_identity)
        if retry_after:
            raise ApiError(429, "rate_limited",
                           f"rate limit of {_rate_limit_per_min()} requests/min "
                           "exceeded", {"Retry-After": str(retry_after)})
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------
def _int_arg(name, default, lo, hi):
    raw = request.args.get(name)
    if raw in (None, ""):
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        raise ApiError(400, "bad_request", f"{name} must be an integer")


def _clean(symbol):
    """Normalize one ticker, rejecting anything that is not one before it can
    cost an upstream call."""
    cleaned = db.clean_symbol(symbol)
    if not cleaned:
        raise ApiError(400, "bad_request",
                       f"{symbol!r} does not look like a ticker")
    return cleaned


def _requested_symbols():
    """``?symbols=`` (list or delimited string) if given, else the watchlist."""
    arg = request.args.get("symbols") or request.args.get("symbol")
    if arg:
        symbols = [_clean(s) for s in _SPLIT.split(arg) if s]
    else:
        symbols = [r["symbol"] for r in db.list_skew_symbols()]
    if len(symbols) > MAX_SYMBOLS:
        raise ApiError(400, "too_many_symbols",
                       f"at most {MAX_SYMBOLS} symbols at a time")
    return symbols


def _refresh():
    return (request.args.get("refresh") or "").lower() in ("1", "true", "yes")


def analyze(symbols):
    """Run the analytics and append the front-expiry measures to the history,
    exactly as the UI's own route does — so an API-driven poll keeps the
    history chart filling in."""
    if not symbols:
        return {"symbols": [], "as_of": None}
    max_expiries = _int_arg("expiries", DEFAULT_EXPIRIES, MIN_EXPIRIES, MAX_EXPIRIES)
    try:
        result = vol_skew.analyze(symbols, max_expiries=max_expiries,
                                  refresh=_refresh())
    except Exception as e:
        raise ApiError(502, "upstream_error", str(e))
    try:
        db.record_skew(result["symbols"])
    except Exception:
        pass  # history is a nice-to-have; never fail the read
    return result


def _one(symbol):
    """Analytics for a single symbol, or the symbol's own error as a 502."""
    result = analyze([_clean(symbol)])
    payload = (result.get("symbols") or [None])[0]
    if payload is None:
        raise ApiError(400, "bad_request", "a symbol is required")
    if payload.get("error"):
        raise ApiError(502, "upstream_error", payload["error"])
    return payload


# ---------------------------------------------------------------------------
# Flattening helpers (shared by the JSON "summary" shape and CSV output)
# ---------------------------------------------------------------------------
SUMMARY_FIELDS = ["symbol", "spot", "as_of", "shape", "expiration", "dte",
                  "atm_iv", "iv25p", "iv25c", "rr25", "fly25", "slope",
                  "term_slope", "total_oi", "total_volume", "cached", "error"]

CURVE_FIELDS = ["symbol", "expiration", "dte", "type", "strike", "moneyness",
                "log_moneyness", "iv", "delta", "bid", "ask", "mid",
                "spread_pct", "volume", "open_interest"]

HISTORY_FIELDS = ["symbol", "t", "spot", "atm_iv", "iv25p", "iv25c", "rr25",
                  "fly25", "term_slope"]


def _summary_rows(result):
    rows = []
    for p in result.get("symbols", []):
        front = p.get("front") or {}
        rows.append({
            "symbol": p.get("symbol"), "spot": p.get("spot"),
            "as_of": p.get("as_of"), "shape": p.get("shape"),
            "expiration": front.get("expiration"), "dte": front.get("dte"),
            "atm_iv": front.get("atm_iv"), "iv25p": front.get("iv25p"),
            "iv25c": front.get("iv25c"), "rr25": front.get("rr25"),
            "fly25": front.get("fly25"), "slope": front.get("slope"),
            "term_slope": p.get("term_slope"),
            "total_oi": front.get("total_oi"),
            "total_volume": front.get("total_volume"),
            "cached": p.get("cached"), "error": p.get("error"),
        })
    return rows


def _pick_expiry(payload, requested):
    """The requested expiration, the front curve by default, or a 404."""
    expiries = payload.get("expiries") or []
    if not expiries:
        raise ApiError(404, "not_found",
                       f"no fitted expirations for {payload.get('symbol')}")
    if not requested:
        front_exp = (payload.get("front") or {}).get("expiration")
        return next((e for e in expiries if e["expiration"] == front_exp),
                    expiries[0])
    match = next((e for e in expiries if e["expiration"] == requested), None)
    if not match:
        raise ApiError(404, "not_found",
                       f"expiration {requested} is not among the fitted dates: "
                       + ", ".join(e["expiration"] for e in expiries))
    return match


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@bp.route("/meta")
def api_meta():
    """What this deployment allows — no data, so no key needed. The Help tab
    reads it to show whether programmatic access is switched on."""
    try:
        cache_min = float(os.getenv("SKEW_CACHE_MIN", "10"))
    except ValueError:
        cache_min = 10.0
    return _json({
        "api_version": API_VERSION,
        "base_path": bp.url_prefix,
        "key_auth_configured": bool(_configured_keys()),
        "rate_limit_per_min": _rate_limit_per_min(),
        "max_symbols": MAX_SYMBOLS,
        "expiries": {"default": DEFAULT_EXPIRIES, "min": MIN_EXPIRIES,
                     "max": MAX_EXPIRIES},
        "history_days": {"default": DEFAULT_HISTORY_DAYS, "max": MAX_HISTORY_DAYS},
        "chain_cache_min": cache_min,
        "formats": ["json", "csv"],
        "read_only": True,
    })


@bp.route("/skew/symbols")
@require_key
def api_symbols():
    """The watchlist — the default symbol set for every other route."""
    rows = db.list_skew_symbols()
    return _json({"symbols": [{"symbol": r["symbol"],
                               "added_at": r["added_at"]} for r in rows]})


@bp.route("/skew/summary")
@require_key
def api_summary():
    """One row per symbol: the front expiry's shape measures. The compact
    shape to poll — same numbers as the UI's summary table."""
    as_csv = _wants_csv()
    result = analyze(_requested_symbols())
    rows = _summary_rows(result)
    if as_csv:
        return _csv(rows, SUMMARY_FIELDS, "skew_summary.csv")
    return _json({"as_of": result.get("as_of"), "rows": rows})


@bp.route("/skew/history")
@require_key
def api_history():
    """Recorded front-expiry measures over time. Reads the stored history
    only — no option-chain call, so it is free and always fast."""
    as_csv = _wants_csv()
    arg = request.args.get("symbols") or request.args.get("symbol")
    symbols = [s for s in _SPLIT.split(arg) if s] if arg else None
    days = _int_arg("days", DEFAULT_HISTORY_DAYS, 1, MAX_HISTORY_DAYS)
    history = db.get_skew_history(symbols, days=days)["history"]
    if as_csv:
        rows = [{**point, "symbol": sym}
                for sym, points in sorted(history.items()) for point in points]
        return _csv(rows, HISTORY_FIELDS, "skew_history.csv")
    return _json({"days": days, "history": history})


@bp.route("/skew")
@require_key
def api_skew():
    """Full analytics for every requested symbol: each fitted expiry's curve
    points and measures, the term structure, the IV surface grid and the
    classified shape. The largest response — prefer /skew/summary to poll."""
    result = analyze(_requested_symbols())
    return _json(result)


@bp.route("/skew/<symbol>")
@require_key
def api_symbol(symbol):
    """Full analytics for one symbol."""
    return _json(_one(symbol))


@bp.route("/skew/<symbol>/curve")
@require_key
def api_curve(symbol):
    """One expiry's out-of-the-money IV curve — the per-strike points behind
    the skew-curve chart. ``expiration=YYYY-MM-DD`` selects a date; the front
    expiry is the default."""
    as_csv = _wants_csv()
    payload = _one(symbol)
    expiry = _pick_expiry(payload, (request.args.get("expiration") or "").strip())
    points = [{**p, "symbol": payload["symbol"],
               "expiration": expiry["expiration"], "dte": expiry["dte"]}
              for p in expiry["points"]]
    if as_csv:
        return _csv(points, CURVE_FIELDS,
                    f"{payload['symbol']}_{expiry['expiration']}_curve.csv")
    return _json({
        "symbol": payload["symbol"], "spot": payload["spot"],
        "as_of": payload["as_of"], "cached": payload.get("cached"),
        "expiration": expiry["expiration"], "dte": expiry["dte"],
        "metrics": {k: expiry.get(k) for k in
                    ("atm_iv", "iv25p", "iv25c", "rr25", "fly25", "slope",
                     "n_puts", "n_calls", "total_oi", "total_volume")},
        "available_expirations": [e["expiration"] for e in payload["expiries"]],
        "points": expiry["points"],
    })


@bp.route("/skew/<symbol>/term")
@require_key
def api_term(symbol):
    """ATM implied vol by maturity, plus the back-less-front term slope."""
    payload = _one(symbol)
    return _json({
        "symbol": payload["symbol"], "spot": payload["spot"],
        "as_of": payload["as_of"], "cached": payload.get("cached"),
        "term_slope": payload.get("term_slope"), "term": payload.get("term", []),
    })


@bp.route("/skew/<symbol>/surface")
@require_key
def api_surface(symbol):
    """The IV surface grid: ``iv[expiry][moneyness]`` over a shared moneyness
    axis, or 404 when the fitted expiries overlap too little to build one."""
    payload = _one(symbol)
    surface = payload.get("surface")
    if not surface:
        raise ApiError(404, "not_found",
                       "the fitted expirations do not overlap enough in "
                       "moneyness to build a surface")
    return _json({"symbol": payload["symbol"], "spot": payload["spot"],
                  "as_of": payload["as_of"], "cached": payload.get("cached"),
                  "surface": surface})


# ---------------------------------------------------------------------------
# Machine-readable description
# ---------------------------------------------------------------------------
_P_SYMBOLS = {"name": "symbols", "in": "query", "required": False,
              "schema": {"type": "string"},
              "description": "Tickers, comma- or space-separated (\"AAPL, SPY\"). "
                             f"Defaults to the saved watchlist. Max {MAX_SYMBOLS}."}
_P_EXPIRIES = {"name": "expiries", "in": "query", "required": False,
               "schema": {"type": "integer", "default": DEFAULT_EXPIRIES,
                          "minimum": MIN_EXPIRIES, "maximum": MAX_EXPIRIES},
               "description": "How many expirations to keep per symbol, sampled "
                              "across the term (the front two are always kept)."}
_P_REFRESH = {"name": "refresh", "in": "query", "required": False,
              "schema": {"type": "boolean", "default": False},
              "description": "Bypass the chain cache. Costs one Theta "
                             "call per symbol — leave it off for polling."}
_P_FORMAT = {"name": "format", "in": "query", "required": False,
             "schema": {"type": "string", "enum": ["json", "csv"],
                        "default": "json"},
             "description": "Response format."}
_P_SYMBOL_PATH = {"name": "symbol", "in": "path", "required": True,
                  "schema": {"type": "string"}, "description": "Ticker, e.g. AAPL."}


def _op(summary, description, params, tag="skew", auth=True):
    op = {"tags": [tag], "summary": summary, "description": description,
          "parameters": params,
          "responses": {
              "200": {"description": "OK"},
              "400": {"description": "Invalid parameters"},
              "429": {"description": "Rate limit exceeded"},
              "502": {"description": "The upstream quote provider failed"},
          }}
    if auth:
        op["security"] = [{"ApiKeyHeader": []}, {"BearerToken": []},
                          {"ApiKeyQuery": []}]
        op["responses"]["401"] = {"description": "Missing or invalid API key"}
    else:
        op["security"] = []
    return op


@bp.route("/openapi.json")
def api_openapi():
    """OpenAPI 3.1 description of this API — no key needed, so a client can
    generate bindings before it has one."""
    base = request.url_root.rstrip("/") + bp.url_prefix
    spec = {
        "openapi": "3.1.0",
        "info": {
            "title": "Options Tracker — Volatility Skew API",
            "version": API_VERSION,
            "description":
                "Read-only access to the volatility-skew analytics: the "
                "out-of-the-money implied-vol curve per expiration, its 25-delta "
                "shape measures, the ATM term structure, the IV surface and the "
                "recorded history. All volatility figures are decimals "
                "(0.2431 = 24.31 vol points).",
        },
        "servers": [{"url": base}],
        "components": {"securitySchemes": {
            "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            "BearerToken": {"type": "http", "scheme": "bearer"},
            "ApiKeyQuery": {"type": "apiKey", "in": "query", "name": "api_key"},
        }},
        "security": [{"ApiKeyHeader": []}, {"BearerToken": []}, {"ApiKeyQuery": []}],
        "paths": {
            "/meta": {"get": _op(
                "Deployment limits",
                "Rate limit, symbol cap, cache TTL and whether key auth is "
                "configured. Open — no key required.", [], "meta", auth=False)},
            "/openapi.json": {"get": _op(
                "This document", "The OpenAPI description itself.", [], "meta",
                auth=False)},
            "/skew/symbols": {"get": _op(
                "Watchlist",
                "The saved watchlist, which is the default symbol set "
                "everywhere else. Read-only: edit it in the app.", [])},
            "/skew/summary": {"get": _op(
                "Front-expiry measures",
                "One row per symbol — ATM IV, 25-delta risk reversal and "
                "butterfly, near-the-money slope, term slope and the classified "
                "shape. The compact shape to poll.",
                [_P_SYMBOLS, _P_EXPIRIES, _P_REFRESH, _P_FORMAT])},
            "/skew": {"get": _op(
                "Full analytics",
                "Every fitted expiration per symbol with its curve points and "
                "measures, the term structure, the surface grid and the shape.",
                [_P_SYMBOLS, _P_EXPIRIES, _P_REFRESH])},
            "/skew/{symbol}": {"get": _op(
                "Full analytics for one symbol", "As /skew, for a single ticker.",
                [_P_SYMBOL_PATH, _P_EXPIRIES, _P_REFRESH])},
            "/skew/{symbol}/curve": {"get": _op(
                "One expiry's IV curve",
                "The per-strike out-of-the-money points behind the skew-curve "
                "chart. Defaults to the front expiry.",
                [_P_SYMBOL_PATH,
                 {"name": "expiration", "in": "query", "required": False,
                  "schema": {"type": "string", "format": "date"},
                  "description": "Expiration to return (YYYY-MM-DD). Defaults "
                                 "to the front expiry."},
                 _P_EXPIRIES, _P_REFRESH, _P_FORMAT])},
            "/skew/{symbol}/term": {"get": _op(
                "ATM term structure",
                "ATM implied vol by maturity plus the back-less-front term "
                "slope.", [_P_SYMBOL_PATH, _P_EXPIRIES, _P_REFRESH])},
            "/skew/{symbol}/surface": {"get": _op(
                "IV surface grid",
                "Implied vol over a shared moneyness axis × maturity, as "
                "iv[expiry][moneyness].",
                [_P_SYMBOL_PATH, _P_EXPIRIES, _P_REFRESH])},
            "/skew/history": {"get": _op(
                "Recorded history",
                "Stored front-expiry measures over time. Reads the database "
                "only — no option-chain call.",
                [_P_SYMBOLS,
                 {"name": "days", "in": "query", "required": False,
                  "schema": {"type": "integer", "default": DEFAULT_HISTORY_DAYS,
                             "minimum": 1, "maximum": MAX_HISTORY_DAYS},
                  "description": "Look-back window in days."},
                 _P_FORMAT])},
        },
    }
    return _json(spec)
