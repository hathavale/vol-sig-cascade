"""Options Position Tracker — Flask app.

Track a set of options contracts, scan them every few minutes while the US
market is open, store each scan's mid price + volume, and chart the mid price
per contract overlaid with the combined (summed) leg volume.
"""
import json
import os
import re
import threading
from datetime import datetime
import traceback

import anthropic
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import backfill
import backfill_queue
import db
import gamma_cushion as gc
import market_data as md
import scanner
import skew_api
import vol_skew
from auth import auth_bp, is_authenticated, is_mcp_request, PUBLIC_PATHS

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
SCAN_INTERVAL_MIN = int(os.getenv("SCAN_INTERVAL_MIN", "5"))  # until one is saved
SCAN_INTERVALS = (1, 5)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret")
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    # Set on HTTPS deployments; off by default so plain-http local use works.
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "").lower() == "true",
)
# Behind a local reverse proxy (Tailscale Funnel) the caller's address arrives in
# X-Forwarded-For. Only enable when the app is not reachable except via the proxy.
if os.getenv("TRUST_PROXY", "").lower() == "true":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)
app.register_blueprint(auth_bp)
# Public, key-authenticated read API for the skew analytics (see skew_api.py).
app.register_blueprint(skew_api.bp)

# Shared scanner state (also surfaced by /api/status).
_state = {"last_run": None, "last_result": None, "last_error": None}


@app.before_request
def _require_auth():
    """Gate the whole app behind login, except the auth pages and static files."""
    if request.endpoint == "static" or request.path in PUBLIC_PATHS:
        return
    # The versioned public API authenticates itself (API key, or the session
    # when the Help tab runs an example), so it is not gated on the session here.
    if request.path.startswith(skew_api.bp.url_prefix + "/"):
        return
    if is_authenticated() or is_mcp_request():
        return
    if request.path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("auth.login"))


@app.before_request
def _ensure_db():
    if not getattr(app, "_db_ready", False):
        db.init_db()
        app._db_ready = True


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------
def run_scan(force=False):
    """Run a scan (see scanner.run_scan) and record it in the in-memory state
    surfaced by /api/status. /api/status falls back to the DB for the last-scan time
    after a restart."""
    result = scanner.run_scan(force=force)
    if not result.get("skipped"):
        _state["last_run"] = result["scanned_at"]
        _state["last_result"] = result
        _state["last_error"] = "; ".join(result["errors"]) if result["errors"] else None
    return result


def _scheduled_scan():
    try:
        run_scan(force=False)
    except Exception:
        traceback.print_exc()
        _state["last_error"] = traceback.format_exc().splitlines()[-1]


def scan_interval():
    """Minutes between scans: the saved choice, else SCAN_INTERVAL_MIN."""
    try:
        saved = db.get_setting("scan_interval_min")
    except Exception:
        traceback.print_exc()
        saved = None
    return int(saved) if saved else SCAN_INTERVAL_MIN


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", interval=scan_interval())


# ---------------------------------------------------------------------------
# Contracts API
# ---------------------------------------------------------------------------
def _json(payload, status=200):
    return Response(json.dumps(payload, default=str), status=status,
                    mimetype="application/json")


@app.route("/api/contracts", methods=["GET"])
def api_list_contracts():
    return _json({"contracts": db.list_contracts()})


@app.route("/api/contracts", methods=["POST"])
def api_add_contract():
    p = request.get_json(silent=True) or {}
    symbol = (p.get("symbol") or "").strip().upper()
    option_type = (p.get("option_type") or "").strip().lower()
    strike = p.get("strike")
    expiration = (p.get("expiration") or "").strip()
    if not symbol:
        return _json({"error": "symbol is required"}, 400)
    if option_type not in ("call", "put"):
        return _json({"error": "option_type must be 'call' or 'put'"}, 400)
    if not expiration:
        return _json({"error": "expiration (YYYY-MM-DD) is required"}, 400)
    try:
        strike = float(strike)
    except (TypeError, ValueError):
        return _json({"error": "strike must be a number"}, 400)
    strategy = (p.get("strategy") or "").strip()
    side = (p.get("side") or "long").strip().lower()
    quantity = p.get("quantity") or 1
    row = db.create_contract(symbol, option_type, strike, expiration,
                             strategy=strategy, side=side, quantity=quantity)
    backfill_queue.enqueue([row])
    return _json({"contract": row})


@app.route("/api/contracts/bulk", methods=["POST"])
def api_bulk_contracts():
    """Add multiple contracts (used after snapshot import confirmation)."""
    p = request.get_json(silent=True) or {}
    items = p.get("contracts") or []
    group_strategy = (p.get("strategy") or "").strip()
    added = []
    for it in items:
        try:
            if (it.get("option_type") or "").lower() not in ("call", "put"):
                continue
            # A brokerage screenshot's signed quantity encodes direction.
            raw_qty = it.get("quantity")
            try:
                qn = float(raw_qty)
            except (TypeError, ValueError):
                qn = 1.0
            side = (it.get("side") or ("short" if qn < 0 else "long")).strip().lower()
            row = db.create_contract(
                (it.get("symbol") or "").strip().upper(),
                (it.get("option_type") or "").strip().lower(),
                float(it.get("strike")),
                (it.get("expiration") or "").strip(),
                strategy=(it.get("strategy") or group_strategy or "").strip(),
                side=side, quantity=abs(qn) or 1,
            )
            added.append(row)
        except Exception:
            continue
    backfill_queue.enqueue(added)
    return _json({"added": len(added)})


@app.route("/api/strategy/cost-basis", methods=["POST"])
def api_save_cost_basis():
    """Save the single cost basis for each strategy from the Tracked Contracts
    pane. Each item: {strategy, cost_basis}. Empty/None clears it."""
    p = request.get_json(silent=True) or {}
    updated = 0
    for it in (p.get("items") or []):
        name = (it.get("strategy") or "").strip()
        if not name:
            continue
        cb = it.get("cost_basis")
        cb = None if cb in (None, "") else float(cb)
        if db.set_strategy_cost_basis(name, cb):
            updated += 1
    return _json({"updated": updated})


@app.route("/api/contracts/<int:pk>", methods=["DELETE"])
def api_delete_contract(pk):
    return _json({"deleted": db.delete_contract(pk)})


@app.route("/api/contracts/all", methods=["DELETE"])
def api_purge_contracts():
    return _json({"deleted": db.delete_all_contracts()})


# ---------------------------------------------------------------------------
# Snapshot import (Claude Vision) — options only
# ---------------------------------------------------------------------------
SNAPSHOT_PROMPT = """You are an expert at reading brokerage OPTIONS positions from screenshots.
Analyze this screenshot of a brokerage account (Schwab / TDAmeritrade / Fidelity / Robinhood / etc.).

Extract EVERY *options* contract visible (ignore plain stock/ETF share positions).
For each option contract return:
- symbol: underlying ticker (uppercase)
- option_type: "call" or "put"
- strike: strike price as a number
- expiration: expiration date as "YYYY-MM-DD"
- quantity: number of contracts, SIGNED — positive if long/bought, NEGATIVE if
  short/sold/written. Infer the sign from a leading "-", "Short", "Sell to Open",
  a red quantity, or a negative market value. If direction is unclear, use +1.

Return ONLY a valid JSON array, e.g.:
[{"symbol":"AAPL","option_type":"call","strike":200,"expiration":"2026-08-15","quantity":2},
 {"symbol":"AAPL","option_type":"call","strike":220,"expiration":"2026-08-15","quantity":-2}]

If no options are visible, return an empty array []."""


@app.route("/api/import-screenshot", methods=["POST"])
def api_import_screenshot():
    if not ANTHROPIC_API_KEY:
        return _json({"error": "ANTHROPIC_API_KEY not set"}, 500)
    data = request.get_json(silent=True) or {}
    image_data = data.get("image")
    if not image_data:
        return _json({"error": "No image data provided"}, 400)

    if image_data.startswith("data:"):
        header, b64 = image_data.split(",", 1)
        media_type = header.split(":")[1].split(";")[0]
    else:
        b64, media_type = image_data, "image/png"
    if len(b64) > 14_000_000:
        return _json({"error": "Image too large (max ~10MB)"}, 400)

    text = ""
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-sonnet-5",
            max_tokens=2000,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": media_type, "data": b64}},
                    {"type": "text", "text": SNAPSHOT_PROMPT},
                ],
            }],
        )
        for block in resp.content:
            if hasattr(block, "text"):
                text += block.text
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        text = text.strip()
        # Be lenient: pull the JSON array out even if wrapped in prose.
        try:
            contracts = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("["), text.rfind("]")
            if start == -1 or end <= start:
                return _json({"contracts": []})  # no options found
            contracts = json.loads(text[start:end + 1])
        if not isinstance(contracts, list):
            contracts = []
        return _json({"contracts": contracts})
    except json.JSONDecodeError:
        return _json({"error": "Could not parse contracts from screenshot", "raw": text}, 422)
    except Exception as e:
        return _json({"error": str(e)}, 500)


# ---------------------------------------------------------------------------
# Scan + series + status
# ---------------------------------------------------------------------------
@app.route("/api/scan", methods=["POST"])
def api_scan():
    # Non-forced: never hit Theta when the market is closed, even from a
    # manual "Scan now" click. Scans only when the market is actually open.
    try:
        return _json(run_scan(force=False))
    except Exception as e:
        traceback.print_exc()
        return _json({"error": str(e)}, 500)


_force_lock = threading.Lock()


def _gamma_backfill_bg():
    try:
        for symbol in sorted({c["symbol"] for c in db.get_active_contracts()}):
            with backfill_queue.lock:  # per symbol, so others can take a turn
                backfill.run_gamma_backfill([symbol])
    except Exception:
        traceback.print_exc()


def _run_backfills():
    # Gamma history takes ~1 min per symbol, longer than a web request may
    # live, so it runs in the background and fills the charts as it goes.
    with backfill_queue.lock:
        result = backfill.run_backfill()
    threading.Thread(target=_gamma_backfill_bg, daemon=True).start()
    return {"backfill": result, "gamma": "started in background"}


@app.route("/api/backfill", methods=["POST"])
def api_backfill():
    """Theta historical backfill only, without a fresh scan."""
    if not _force_lock.acquire(blocking=False):
        return _json({"error": "A forced scan or backfill is already running"}, 409)
    try:
        return _json(_run_backfills())
    except Exception as e:
        traceback.print_exc()
        return _json({"error": str(e)}, 500)
    finally:
        _force_lock.release()


@app.route("/api/backfill/status")
def api_backfill_status():
    """In-memory only, so the page can poll it often without touching Theta."""
    return _json(backfill_queue.status())


@app.route("/api/scan/force", methods=["POST"])
def api_scan_force():
    """Forced scan (works with the market closed) + Theta historical backfill."""
    if not _force_lock.acquire(blocking=False):
        return _json({"error": "A forced scan is already running"}, 409)
    try:
        scan = run_scan(force=True)
        return _json({"scan": scan, **_run_backfills()})
    except Exception as e:
        traceback.print_exc()
        return _json({"error": str(e)}, 500)
    finally:
        _force_lock.release()


@app.route("/api/series")
def api_series():
    range_key = request.args.get("range", "5d")
    return _json(db.get_series(range_key))


@app.route("/api/surface")
def api_surface():
    """Price surface per position: net model value over spot × date.

    Optional query params: ``strategy`` recomputes just that position (used
    by the vol slider), ``vol_shift`` applies a parallel shift to every leg's
    pricing vol, in decimal vol points (0.05 = +5 points), clamped to ±1."""
    strategy = request.args.get("strategy") or None
    try:
        vol_shift = float(request.args.get("vol_shift") or 0.0)
    except ValueError:
        vol_shift = 0.0
    vol_shift = max(-1.0, min(1.0, vol_shift))
    return _json(db.get_surface(strategy=strategy, vol_shift=vol_shift))


@app.route("/api/gamma")
def api_gamma():
    """Gamma Cushion history for a symbol plus the latest regime.

    Query: ``symbol`` (required), ``short`` (short strike, optional),
    ``days`` (default 60)."""
    sym = db.clean_symbol(request.args.get("symbol") or "")
    if not sym:
        return _json({"error": "symbol required"}, 400)
    try:
        days = max(1, min(365, int(request.args.get("days") or 60)))
        short = float(request.args["short"]) if request.args.get("short") else None
    except ValueError:
        return _json({"error": "bad days/short"}, 400)
    rows = db.get_gamma_history(sym, days)
    latest = rows[-1] if rows else None
    out = {"symbol": sym, "history": rows, "latest": None}
    if latest:
        pcs = [r["pc_vol"] for r in rows]
        margin = gc.strike_margin(short, latest["flip"], latest["spot"])
        out["latest"] = {
            **latest, "strike_margin": margin,
            "regime": gc.regime(latest["cushion"], margin),
            "pc_avg20": (sum(x for x in pcs[-20:] if x is not None) /
                         max(1, len([x for x in pcs[-20:] if x is not None]))) if pcs else None,
            "pc_z": gc.zscore(latest["pc_vol"], pcs[-21:-1]),
        }
    opex = gc.next_monthly_opex(datetime.now(md.ET).date())
    out["next_opex"] = opex.isoformat()
    return _json(out)


@app.route("/api/interval", methods=["POST"])
def api_set_interval():
    minutes = (request.get_json(silent=True) or {}).get("minutes")
    if type(minutes) is not int or minutes not in SCAN_INTERVALS:
        return _json({"error": "minutes must be 1 or 5"}, 400)
    changed = minutes != scan_interval()
    db.set_setting("scan_interval_min", minutes)
    # Rescheduling restarts the countdown, so leave an unchanged job alone.
    if changed and _scheduler:
        _scheduler.reschedule_job("scan", trigger="interval", minutes=minutes)
    return _json({"interval_min": minutes})


@app.route("/api/status")
def api_status():
    return _json({
        "market_open": md.is_market_open(holidays=db.holiday_dates()),
        "theta_ok": md.theta_ok(),
        "interval_min": scan_interval(),
        "last_run": _state["last_run"] or (
            db.last_scan_time().isoformat() if db.last_scan_time() else None),
        "last_result": _state["last_result"],
        "last_error": _state["last_error"],
    })


@app.route("/api/holidays")
def api_holidays():
    return _json({"holidays": db.list_holidays(upcoming_only=True)})


# ---------------------------------------------------------------------------
# Volatility skew
# ---------------------------------------------------------------------------
# Cap on the analyzed watchlist: each symbol is one REALTIME_OPTIONS call, and
# eight is also the number of distinguishable series the comparison charts
# have colors for. Shared with the public API so both enforce one number.
MAX_SKEW_SYMBOLS = skew_api.MAX_SYMBOLS


@app.route("/api/skew/symbols", methods=["GET"])
def api_skew_symbols():
    return _json({"symbols": db.list_skew_symbols()})


@app.route("/api/skew/symbols", methods=["POST"])
def api_add_skew_symbols():
    """Add tickers to the skew watchlist. Accepts a list or a free-text blob
    ("AAPL, MSFT NVDA") so a pasted watchlist just works."""
    p = request.get_json(silent=True) or {}
    raw = p.get("symbols")
    if isinstance(raw, str):
        raw = re.split(r"[\s,;]+", raw)
    if not isinstance(raw, list):
        return _json({"error": "symbols must be a list or a delimited string"}, 400)
    added, rejected = db.add_skew_symbols(raw)
    if not added and rejected:
        return _json({"error": "no valid tickers in: " + ", ".join(rejected[:5])}, 400)
    return _json({"added": added, "rejected": rejected,
                  "symbols": db.list_skew_symbols()})


@app.route("/api/skew/symbols/<symbol>", methods=["DELETE"])
def api_delete_skew_symbol(symbol):
    return _json({"deleted": db.delete_skew_symbol(symbol)})


@app.route("/api/skew/symbols/all", methods=["DELETE"])
def api_purge_skew_symbols():
    return _json({"deleted": db.delete_all_skew_symbols()})


@app.route("/api/skew")
def api_skew():
    """Skew analytics for the watchlist (or an explicit ``symbols`` list).

    ``refresh=1`` bypasses the per-symbol chain cache; ``expiries`` caps how
    many expirations each curve keeps. Each analyzed symbol's front-expiry
    measures are appended to the history (rate-limited in ``db.record_skew``),
    which is what the history chart plots."""
    arg = request.args.get("symbols")
    if arg:
        symbols = [s for s in re.split(r"[\s,;]+", arg) if s]
    else:
        symbols = [r["symbol"] for r in db.list_skew_symbols()]
    if not symbols:
        return _json({"symbols": [], "as_of": None})
    if len(symbols) > MAX_SKEW_SYMBOLS:
        return _json({"error": f"at most {MAX_SKEW_SYMBOLS} symbols at a time"}, 400)
    try:
        max_expiries = max(2, min(12, int(request.args.get("expiries") or 8)))
    except ValueError:
        max_expiries = 8
    refresh = request.args.get("refresh") in ("1", "true", "yes")
    try:
        result = vol_skew.analyze(symbols, max_expiries=max_expiries,
                                  refresh=refresh)
    except Exception as e:
        traceback.print_exc()
        return _json({"error": str(e)}, 500)
    try:
        db.record_skew(result["symbols"])
    except Exception:
        traceback.print_exc()  # history is a nice-to-have; never fail the read
    return _json(result)


@app.route("/api/skew/history")
def api_skew_history():
    arg = request.args.get("symbols")
    symbols = [s for s in re.split(r"[\s,;]+", arg) if s] if arg else None
    try:
        days = max(1, min(365, int(request.args.get("days") or 30)))
    except ValueError:
        days = 30
    return _json(db.get_skew_history(symbols, days=days))


def _start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(daemon=True, timezone="UTC")
    try:
        db.init_db()  # the saved interval may be read before any request
    except Exception:
        traceback.print_exc()
    scheduler.add_job(_scheduled_scan, "interval", minutes=scan_interval(),
                      id="scan", max_instances=1, coalesce=True)
    scheduler.start()
    return scheduler


@app.route("/healthz")
def healthz():
    return "ok"


# Start once at import (gunicorn --workers 1); the guard stops the dev
# reloader / repeated imports from creating a second scheduler.
_scheduler = None
if os.getenv("JOBS_ENABLED", "true").lower() != "false":
    _scheduler = _start_scheduler()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5001"))
    app.run(host="127.0.0.1", port=port, debug=True, use_reloader=False)
