"""Database layer for the Options Tracker.

Everything lives in a dedicated ``optracker`` schema so nothing else in the
shared database is touched. Schema creation is fully idempotent.

Two tables:
  * ``optracker_contracts``  — the options legs the user is tracking.
  * ``optracker_snapshots``  — the time series of mid price + volume per scan.
    All contracts scanned in one cycle share the same ``scanned_at`` value so
    that combined volume (sum across legs) aligns cleanly on the time axis.
"""
import math
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

from market_data import price_option

SCHEMA = os.getenv("DB_SCHEMA", "optracker2")
ET = ZoneInfo("America/New_York")  # US markets run on Eastern time

# Fallback risk-free rate for the model fair-value guide (annualized decimal).
# Snapshots normally carry the live 3-month T-bill yield captured at scan time;
# this constant only prices rows that predate the ``rate`` column.
RISK_FREE_RATE = float(os.getenv("RISK_FREE_RATE", "0.04"))

# Full-day NYSE/Nasdaq closures. Half-days (e.g. day after Thanksgiving) are
# excluded since the market is open. "(observed)" marks a weekend holiday moved
# to the adjacent weekday.
MARKET_HOLIDAYS = [
    ("2026-01-01", "New Year's Day"),
    ("2026-01-19", "Martin Luther King, Jr. Day"),
    ("2026-02-16", "Washington's Birthday"),
    ("2026-04-03", "Good Friday"),
    ("2026-05-25", "Memorial Day"),
    ("2026-06-19", "Juneteenth National Independence Day"),
    ("2026-07-03", "Independence Day (observed)"),
    ("2026-09-07", "Labor Day"),
    ("2026-11-26", "Thanksgiving Day"),
    ("2026-12-25", "Christmas Day"),
    ("2027-01-01", "New Year's Day"),
    ("2027-01-18", "Martin Luther King, Jr. Day"),
    ("2027-02-15", "Washington's Birthday"),
    ("2027-03-26", "Good Friday"),
    ("2027-05-31", "Memorial Day"),
    ("2027-06-18", "Juneteenth National Independence Day (observed)"),
    ("2027-07-05", "Independence Day (observed)"),
    ("2027-09-06", "Labor Day"),
    ("2027-11-25", "Thanksgiving Day"),
    ("2027-12-24", "Christmas Day (observed)"),
    ("2028-01-17", "Martin Luther King, Jr. Day"),
    ("2028-02-21", "Washington's Birthday"),
    ("2028-04-14", "Good Friday"),
    ("2028-05-29", "Memorial Day"),
    ("2028-06-19", "Juneteenth National Independence Day"),
    ("2028-07-04", "Independence Day"),
    ("2028-09-04", "Labor Day"),
    ("2028-11-23", "Thanksgiving Day"),
    ("2028-12-25", "Christmas Day"),
]


def has_database_config() -> bool:
    return bool(os.getenv("DATABASE_URL"))


def _dsn() -> str:
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return dsn


@contextmanager
def get_conn():
    conn = psycopg.connect(_dsn(), row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create the schema and tables if they do not already exist."""
    with psycopg.connect(_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_contracts (
                    id          BIGSERIAL PRIMARY KEY,
                    strategy    TEXT NOT NULL DEFAULT '',  -- user-named group of legs
                    symbol      TEXT NOT NULL,
                    option_type TEXT NOT NULL,           -- 'call' | 'put'
                    strike      DECIMAL NOT NULL,
                    expiration  TEXT NOT NULL,           -- 'YYYY-MM-DD'
                    contract_id TEXT DEFAULT '',         -- OCC id, learned on first scan
                    label       TEXT NOT NULL DEFAULT '',
                    active      BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            # Migrate tables created before the strategy column existed, and make
            # leg-uniqueness scoped to the strategy so a leg can live in two.
            cur.execute(
                "ALTER TABLE optracker_contracts "
                "ADD COLUMN IF NOT EXISTS strategy TEXT NOT NULL DEFAULT ''"
            )
            # Per-leg direction + size, needed to compute the net strategy price.
            cur.execute(
                "ALTER TABLE optracker_contracts "
                "ADD COLUMN IF NOT EXISTS side TEXT NOT NULL DEFAULT 'long'"
            )
            cur.execute(
                "ALTER TABLE optracker_contracts "
                "ADD COLUMN IF NOT EXISTS quantity DECIMAL NOT NULL DEFAULT 1"
            )
            # Optional per-leg cost basis (price paid/received per contract).
            cur.execute(
                "ALTER TABLE optracker_contracts "
                "ADD COLUMN IF NOT EXISTS cost_basis DECIMAL"
            )
            cur.execute(
                "ALTER TABLE optracker_contracts DROP CONSTRAINT IF EXISTS "
                "optracker_contracts_symbol_option_type_strike_expiration_key"
            )
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_contract_leg "
                "ON optracker_contracts (strategy, symbol, option_type, strike, expiration)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_snapshots (
                    id            BIGSERIAL PRIMARY KEY,
                    contract_pk   BIGINT NOT NULL
                        REFERENCES optracker_contracts(id) ON DELETE CASCADE,
                    scanned_at    TIMESTAMPTZ NOT NULL,
                    mid           DECIMAL,
                    bid           DECIMAL,
                    ask           DECIMAL,
                    volume        BIGINT,
                    open_interest BIGINT
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_snap_contract_time "
                "ON optracker_snapshots (contract_pk, scanned_at)"
            )
            # 'scan' = live scanner; 'backfill' = historical rows loaded by
            # the companion optracker-backfill app. Lets backfills be
            # purged/redone without touching live data.
            cur.execute(
                "ALTER TABLE optracker_snapshots "
                "ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'scan'"
            )
            # Pricing-model inputs captured at scan time: underlying spot, the
            # underlying's annualized realized volatility, the leg's own
            # implied volatility from the chain, the underlying's dividend
            # yield and the risk-free rate in effect. Older rows keep NULLs
            # and fall back to realized vol / RISK_FREE_RATE / no dividend.
            for col in ("underlying", "sigma", "sigma_iv", "div_yield", "rate"):
                cur.execute(
                    "ALTER TABLE optracker_snapshots "
                    f"ADD COLUMN IF NOT EXISTS {col} DECIMAL"
                )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_holidays (
                    holiday_date DATE PRIMARY KEY,
                    name         TEXT NOT NULL
                )
                """
            )
            # Seed / top up the holiday calendar (idempotent).
            cur.executemany(
                "INSERT INTO optracker_holidays (holiday_date, name) VALUES (%s, %s) "
                "ON CONFLICT (holiday_date) DO NOTHING",
                MARKET_HOLIDAYS,
            )
            # ── Volatility skew ──────────────────────────────────────
            # The watchlist of underlyings whose skew is charted. Kept
            # separate from optracker_contracts: a symbol can be watched for
            # its skew without any position being tracked on it.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_skew_symbols (
                    symbol   TEXT PRIMARY KEY,
                    added_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            # Front-expiry skew measures, appended each time the tab is
            # loaded, so the shape has a history to be charted against.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_skew_snapshots (
                    id          BIGSERIAL PRIMARY KEY,
                    symbol      TEXT NOT NULL,
                    captured_at TIMESTAMPTZ NOT NULL,
                    spot        DECIMAL,
                    expiration  TEXT,
                    dte         DECIMAL,
                    atm_iv      DECIMAL,
                    iv25p       DECIMAL,
                    iv25c       DECIMAL,
                    rr25        DECIMAL,
                    fly25       DECIMAL,
                    slope       DECIMAL,
                    term_slope  DECIMAL
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_skew_symbol_time "
                "ON optracker_skew_snapshots (symbol, captured_at)"
            )
            # One Gamma Cushion row per symbol per ET trading day; each scan
            # overwrites today's row, so the last scan of the day is the close.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_gamma_daily (
                    symbol     TEXT NOT NULL,
                    trade_date DATE NOT NULL,
                    spot       DECIMAL,
                    flip       DECIMAL,
                    cushion    DECIMAL,
                    net_gex    DECIMAL,   -- $M per 1% move
                    call_vol   DECIMAL,
                    put_vol    DECIMAL,
                    pc_vol     DECIMAL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (symbol, trade_date)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS optracker_settings (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
        conn.commit()


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------
def _occ_id(symbol, option_type, strike, expiration) -> str:
    """Build the standard OCC option symbol, e.g. IBM260702C00130000."""
    try:
        y, m, d = expiration.split("-")
        cp = "C" if option_type.lower() == "call" else "P"
        strike_int = int(round(float(strike) * 1000))
        return f"{symbol.upper()}{y[2:]}{m}{d}{cp}{strike_int:08d}"
    except Exception:
        return ""


def make_label(symbol, option_type, strike, expiration, side="long", quantity=1) -> str:
    sgn = "+" if side == "long" else "-"
    qty = f"{sgn}{float(quantity):g} " if float(quantity) != 1 or side == "short" else ""
    return f"{qty}{symbol.upper()} {expiration} {float(strike):g}{option_type[0].upper()}"


def list_contracts():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM optracker_contracts "
            "ORDER BY strategy, symbol, expiration, strike, option_type"
        )
        return cur.fetchall()


def get_active_contracts():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM optracker_contracts WHERE active ORDER BY symbol")
        return cur.fetchall()


# Cap for auto-named (blank-strategy) groups: once a group on a symbol reaches
# this many legs, a new leg starts a fresh group (SYM, SYM 2, ...) instead of
# merging — so two separately entered spreads on the same stock stay separate.
# Two matches the common vertical spread so a bear call spread and a bull put
# spread on the same symbol never fold into one another.
_AUTO_GROUP_MAX_LEGS = 2


def _resolve_auto_strategy(cur, symbol, option_type, strike, expiration):
    """Pick the auto-group name for a blank-strategy leg on ``symbol``.

    Auto groups are named ``SYM``, ``SYM 2``, ``SYM 3``, .... The new leg joins
    the most recent auto group that still has room (< ``_AUTO_GROUP_MAX_LEGS``
    legs); if the exact leg already lives in one of those groups it re-uses that
    group (so re-adding updates in place). When every auto group is full a new
    numbered group is started.
    """
    cur.execute(
        f"""
        SELECT strategy, count(*) AS n,
               bool_or(option_type = %s AND strike = %s AND expiration = %s)
                   AS has_leg
        FROM optracker_contracts
        WHERE symbol = %s AND strategy LIKE %s
        GROUP BY strategy
        """,
        (option_type, strike, expiration, symbol, f"{symbol}%"),
    )
    pat = re.compile(rf"^{re.escape(symbol)}( (\d+))?$")
    groups = []  # (num, name, n, has_leg)
    for row in cur.fetchall():
        m = pat.match(row["strategy"])
        if not m:
            continue
        num = int(m.group(2)) if m.group(2) else 1
        groups.append((num, row["strategy"], row["n"], row["has_leg"]))

    if not groups:
        return symbol
    groups.sort()
    # Re-adding an existing leg updates it in place within its group.
    for _num, name, _n, has_leg in groups:
        if has_leg:
            return name
    # Otherwise join the newest group that still has room, else start a new one.
    last = groups[-1]
    if last[2] < _AUTO_GROUP_MAX_LEGS:
        return last[1]
    return f"{symbol} {last[0] + 1}"


def create_contract(symbol, option_type, strike, expiration, label="", strategy="",
                    side="long", quantity=1):
    symbol = symbol.upper().strip()
    option_type = option_type.lower().strip()
    side = "short" if str(side).lower().strip() in ("short", "sell", "-1") else "long"
    quantity = abs(float(quantity or 1)) or 1
    strategy = (strategy or "").strip()
    label = label or make_label(symbol, option_type, strike, expiration, side, quantity)
    contract_id = _occ_id(symbol, option_type, strike, expiration)
    with get_conn() as conn, conn.cursor() as cur:
        # No explicit strategy → auto-group on the symbol, but cap group size so
        # a fresh spread doesn't silently merge into an earlier one.
        if not strategy:
            strategy = _resolve_auto_strategy(
                cur, symbol, option_type, strike, expiration)
        cur.execute(
            """
            INSERT INTO optracker_contracts
                (strategy, symbol, option_type, strike, expiration, contract_id,
                 label, side, quantity)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (strategy, symbol, option_type, strike, expiration)
            DO UPDATE SET active = TRUE, side = EXCLUDED.side,
                          quantity = EXCLUDED.quantity, label = EXCLUDED.label
            RETURNING *
            """,
            (strategy, symbol, option_type, strike, expiration, contract_id,
             label, side, quantity),
        )
        return cur.fetchone()


# A strategy groups legs by (strategy, falling back to symbol when unnamed).
_GROUP_KEY = "COALESCE(NULLIF(strategy, ''), symbol)"


def set_strategy_cost_basis(name, cost_basis):
    """Cost basis is a single value per strategy. Store it on the strategy's
    first leg (lowest id) and clear it from all the others."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT min(id) AS m FROM optracker_contracts WHERE {_GROUP_KEY} = %s",
            (name,),
        )
        row = cur.fetchone()
        if not row or row["m"] is None:
            return False
        cur.execute(
            f"UPDATE optracker_contracts SET cost_basis = NULL WHERE {_GROUP_KEY} = %s",
            (name,),
        )
        cur.execute(
            "UPDATE optracker_contracts SET cost_basis = %s WHERE id = %s",
            (cost_basis, row["m"]),
        )
        return True


def set_contract_id(pk, contract_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE optracker_contracts SET contract_id = %s WHERE id = %s",
            (contract_id, pk),
        )


def delete_contract(pk):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM optracker_contracts WHERE id = %s", (pk,))
        return cur.rowcount > 0


def delete_all_contracts():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM optracker_contracts")
        return cur.rowcount


# ---------------------------------------------------------------------------
# Market holidays
# ---------------------------------------------------------------------------
def holiday_dates():
    """Return the set of market-holiday dates as 'YYYY-MM-DD' strings."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT holiday_date FROM optracker_holidays")
        return {r["holiday_date"].strftime("%Y-%m-%d") for r in cur.fetchall()}


def list_holidays(upcoming_only=True):
    """Return holidays [{date, name}] ordered by date (future ones if upcoming_only)."""
    with get_conn() as conn, conn.cursor() as cur:
        if upcoming_only:
            cur.execute(
                "SELECT holiday_date, name FROM optracker_holidays "
                "WHERE holiday_date >= (now() AT TIME ZONE 'America/New_York')::date "
                "ORDER BY holiday_date"
            )
        else:
            cur.execute(
                "SELECT holiday_date, name FROM optracker_holidays ORDER BY holiday_date"
            )
        return [{"date": r["holiday_date"].strftime("%Y-%m-%d"), "name": r["name"]}
                for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def get_setting(key):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT value FROM optracker_settings WHERE key = %s", (key,))
        row = cur.fetchone()
        return row["value"] if row else None


def set_setting(key, value):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO optracker_settings (key, value) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, str(value)))


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------
def insert_snapshots(rows):
    """rows = list of dicts with keys contract_pk, scanned_at, mid, bid, ask,
    volume, open_interest, underlying, sigma, sigma_iv, div_yield, rate."""
    if not rows:
        return 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO optracker_snapshots
                (contract_pk, scanned_at, mid, bid, ask, volume, open_interest,
                 underlying, sigma, sigma_iv, div_yield, rate)
            VALUES (%(contract_pk)s, %(scanned_at)s, %(mid)s, %(bid)s, %(ask)s,
                    %(volume)s, %(open_interest)s, %(underlying)s, %(sigma)s,
                    %(sigma_iv)s, %(div_yield)s, %(rate)s)
            """,
            rows,
        )
        return len(rows)


def last_scan_time():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT max(scanned_at) AS t FROM optracker_snapshots")
        row = cur.fetchone()
        return row["t"] if row else None


def _cutoff(range_key):
    now = datetime.now(timezone.utc)
    return {
        "1d": now - timedelta(days=1),
        "5d": now - timedelta(days=5),
        "30d": now - timedelta(days=30),
    }.get(range_key)  # None => all history


def _bs_leg(contract, scanned_at, underlying, sigma, sigma_iv=None,
            div_yield=None, rate=None):
    """Model fair value (American exercise, Barone-Adesi-Whaley) for one leg
    at a scan time, or None if not computable.

    Prefers the leg's own implied volatility captured from the chain; falls
    back to the underlying's realized vol. The dividend yield and risk-free
    rate captured at scan time are used when present (older rows fall back to
    no dividend / RISK_FREE_RATE). Time to expiry is measured from the scan to
    the expiration's market close (16:00 ET), in calendar years (ACT/365)."""
    vol = sigma_iv if (sigma_iv is not None and sigma_iv > 0) else sigma
    if underlying is None or vol is None or vol <= 0:
        return None
    try:
        exp = datetime.strptime(contract["expiration"], "%Y-%m-%d")
    except (ValueError, TypeError, KeyError):
        return None
    exp = exp.replace(hour=16, minute=0, tzinfo=ET)
    T = (exp - scanned_at).total_seconds() / (365.0 * 86400.0)
    return price_option(contract["option_type"], underlying,
                        float(contract["strike"]), T,
                        RISK_FREE_RATE if rate is None else rate, vol,
                        q=div_yield or 0.0)


# Z-scores for the projection band: 15 points spanning ±1σ. Spread values are
# not monotonic in the underlying (an iron condor peaks near flat), so the
# band must be evaluated on a grid — the ±1σ endpoints alone can miss the
# extremes and even exclude the flat value.
_PROJ_GRID = [i / 7.0 for i in range(-7, 8)]


def _project_strategy(legs, last_us, last_scan_dt, max_days=60):
    """Forward projection of the net model value past the last scan.

    Each leg is priced with the American-exercise model at its latest captured
    inputs — spot, implied vol (falling back to realized vol), dividend yield
    and rate — while time-to-expiry decays day by day. ``proj`` is the
    flat-underlying (pure theta) value; ``proj_lo``/``proj_hi`` bound the net
    value across underlying moves within ±1σ of the drifted lognormal
    distribution over the horizon, evaluated on a spot grid. Underlying moves
    use the realized vol (the underlying's own dynamics); option repricing
    uses the implied vol. Weekends are skipped and the horizon ends at the
    latest leg expiry. Returns [] if any leg lacks inputs.
    """
    if not legs or last_scan_dt is None:
        return []
    parsed = []
    for c in legs:
        us = last_us.get(c["id"])
        if us is None:
            return []
        vol_price = us["iv"] if (us["iv"] or 0) > 0 else us["rv"]  # reprice legs
        vol_under = us["rv"] if (us["rv"] or 0) > 0 else us["iv"]  # move the spot
        if not vol_price or vol_price <= 0 or not vol_under or vol_under <= 0:
            return []
        rate = us["r"] if us["r"] is not None else RISK_FREE_RATE
        try:
            exp = datetime.strptime(c["expiration"], "%Y-%m-%d").replace(
                hour=16, minute=0, tzinfo=ET)
        except (ValueError, TypeError, KeyError):
            return []
        sign = 1.0 if c["side"] == "long" else -1.0
        parsed.append((c["option_type"], us["S"], vol_price, vol_under,
                       float(c["strike"]), exp, sign, rate, us["q"] or 0.0))

    now = datetime.now(timezone.utc)
    end = max(p[5] for p in parsed)
    if end <= last_scan_dt:
        return []
    out = []
    day = (last_scan_dt.astimezone(ET) + timedelta(days=1)).replace(
        hour=16, minute=0, second=0, microsecond=0)
    steps = 0
    while day <= end and steps < max_days:
        if day.weekday() < 5:  # trading days only
            t_ahead = max((day - now).total_seconds() / (365.0 * 86400.0), 0.0)
            flat = 0.0
            grid = [0.0] * len(_PROJ_GRID)
            ok = True
            for otype, S, vol_p, vol_u, K, exp, sign, rate, q in parsed:
                texp = (exp - day).total_seconds() / (365.0 * 86400.0)
                pf = price_option(otype, S, K, texp, rate, vol_p, q=q)
                if pf is None:
                    ok = False
                    break
                flat += sign * pf
                # ±1σ quantiles of the drifted lognormal terminal spot.
                drift = (rate - q - 0.5 * vol_u * vol_u) * t_ahead
                sq = vol_u * math.sqrt(t_ahead)
                for gi, z in enumerate(_PROJ_GRID):
                    pg = price_option(otype, S * math.exp(drift + z * sq),
                                      K, texp, rate, vol_p, q=q)
                    if pg is None:
                        ok = False
                        break
                    grid[gi] += sign * pg
                if not ok:
                    break
            if ok:
                out.append({"t": day.isoformat(), "proj": round(flat, 4),
                            "proj_lo": round(min(min(grid), flat), 4),
                            "proj_hi": round(max(max(grid), flat), 4)})
        day += timedelta(days=1)
        steps += 1
    return out


# A leg's pricing vol can never reach the theoretical minimum of 0 — floor
# any vol-shifted value here (1% annualized).
_MIN_VOL = 0.01


def _surface_strategy(name, legs, latest, holidays, now, spot_steps, max_cols,
                      vol_shift=0.0):
    """Build one strategy's price surface: net per-unit model value on a grid
    of underlying spots (rows) × future dates (columns). Pricing follows
    ``_project_strategy``: American model, leg implied vol preferred over
    realized vol, rate/dividend yield as captured at the last scan. The final
    column is the last expiry's close, so the surface ends at the payoff.

    ``vol_shift`` (decimal vol points, e.g. 0.05 = +5 points) is applied as a
    parallel shift to every leg's pricing vol — leg-to-leg skew is preserved —
    with each leg floored at _MIN_VOL. The spot grid is sized from the
    *unshifted* vols so the axes stay put while a vol slider moves. The
    payload's ``vol`` is the position's unshifted mean pricing vol (the
    slider's center/reset value).

    Returns {"name", "legs", "error"} when inputs are missing."""
    leg_meta = [{"label": c["label"], "side": c["side"],
                 "option_type": c["option_type"], "strike": float(c["strike"]),
                 "expiration": c["expiration"]} for c in legs]

    def err(msg):
        return {"name": name, "legs": leg_meta, "error": msg}

    parsed = []
    for c in legs:
        snap = latest.get(c["id"])
        if not snap or snap["underlying"] is None:
            return err("no pricing inputs captured yet — run a scan first")
        S = float(snap["underlying"])
        rv = float(snap["sigma"]) if snap["sigma"] is not None else None
        iv = float(snap["sigma_iv"]) if snap["sigma_iv"] is not None else None
        vol_price = iv if (iv or 0) > 0 else rv   # reprice the leg
        vol_under = rv if (rv or 0) > 0 else iv   # size the spot range
        if not vol_price or vol_price <= 0 or not vol_under or vol_under <= 0:
            return err("no volatility captured yet — run a scan first")
        rate = float(snap["rate"]) if snap["rate"] is not None else RISK_FREE_RATE
        q = float(snap["div_yield"]) if snap["div_yield"] is not None else 0.0
        try:
            exp = datetime.strptime(c["expiration"], "%Y-%m-%d").replace(
                hour=16, minute=0, tzinfo=ET)
        except (ValueError, TypeError):
            return err(f"bad expiration on {c['label']}")
        sign = 1.0 if c["side"] == "long" else -1.0
        parsed.append((c["option_type"], S, vol_price, vol_under,
                       float(c["strike"]), exp, sign, rate, q))

    vol0 = sum(p[2] for p in parsed) / len(parsed)  # unshifted position vol
    end = max(p[5] for p in parsed)
    if end <= now:
        return err("all legs expired")

    # Time axis: now, then every future trading day's close through the last
    # expiry (holidays skipped), evenly subsampled to at most max_cols while
    # always keeping the first and last columns.
    cols = [now]
    day = (now.astimezone(ET) + timedelta(days=1)).replace(
        hour=16, minute=0, second=0, microsecond=0)
    while day <= end:
        if day.weekday() < 5 and day.strftime("%Y-%m-%d") not in holidays:
            cols.append(day)
        day += timedelta(days=1)
    if cols[-1] < end:  # expiry-day / weekend-only windows
        cols.append(end)
    if len(cols) > max_cols:
        keep = {round(i * (len(cols) - 1) / (max_cols - 1))
                for i in range(max_cols)}
        cols = [cols[i] for i in sorted(keep)]

    # Spot axis: log-spaced around the (first leg's) spot, wide enough for a
    # ±2.5σ move over the whole horizon, clamped to [±15%, −50%/+100%]. Legs
    # on other symbols (rare) get the same relative move applied to their own
    # spot, mirroring the projection band's coherent-shock assumption.
    s0 = parsed[0][1]
    t_end = max((end - now).total_seconds() / (365.0 * 86400.0), 0.0)
    width = max(0.15, 2.5 * max(p[3] for p in parsed) * math.sqrt(t_end))
    width = min(width, 0.7)
    mults = [math.exp(width * (2.0 * i / (spot_steps - 1) - 1.0))
             for i in range(spot_steps)]

    values = []
    for m in mults:
        row = []
        for col in cols:
            net = 0.0
            for otype, S, vol_p, _vol_u, K, exp, sign, rate, q in parsed:
                texp = (exp - col).total_seconds() / (365.0 * 86400.0)
                v = price_option(otype, S * m, K, texp, rate,
                                 max(_MIN_VOL, vol_p + vol_shift), q=q)
                if v is None:
                    return err("pricing failed")
                net += sign * v
            row.append(round(net, 4))
        values.append(row)

    # First column is "now" (with time, in ET); the rest are plain dates —
    # both parse on a Plotly date axis.
    dates = ([cols[0].astimezone(ET).strftime("%Y-%m-%d %H:%M")]
             + [c.strftime("%Y-%m-%d") for c in cols[1:]])
    return {
        "name": name,
        "legs": leg_meta,
        "spot": round(s0, 4),
        "vol": round(vol0, 4),
        "min_vol": _MIN_VOL,
        "spots": [round(s0 * m, 4) for m in mults],
        "dates": dates,
        "values": values,
        "strikes": sorted({p[4] for p in parsed}),
    }


def get_surface(spot_steps=41, max_cols=45, strategy=None, vol_shift=0.0):
    """Model-value surface for every position (full base strategy — no
    four-leg splitting here; a surface shows a condor whole).

        {"strategies": [{name, legs, spot, vol, min_vol, spots[41],
                         dates[<=45], values[41][<=45], strikes}
                        | {name, legs, error}]}

    Values are net per-unit (long +, short −, quantity ignored), matching the
    charts' sign convention: positive = debit, negative = credit.

    ``strategy`` filters to one position by name (used by the vol slider so a
    single move doesn't reprice every position); ``vol_shift`` is a parallel
    shift in decimal vol points applied to every leg's pricing vol (see
    ``_surface_strategy``)."""
    contracts = list_contracts()
    by_base = {}
    for c in contracts:
        by_base.setdefault(c["strategy"] or c["symbol"], []).append(c)
    if strategy is not None:
        by_base = {k: v for k, v in by_base.items() if k == strategy}
    if not by_base:
        return {"strategies": []}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (contract_pk) contract_pk, underlying, sigma,
                   sigma_iv, div_yield, rate
            FROM optracker_snapshots
            ORDER BY contract_pk, scanned_at DESC
            """
        )
        latest = {r["contract_pk"]: r for r in cur.fetchall()}
    holidays = holiday_dates()
    now = datetime.now(timezone.utc)
    return {"strategies": [
        _surface_strategy(name, legs, latest, holidays, now,
                          spot_steps, max_cols, vol_shift=vol_shift)
        for name, legs in sorted(by_base.items())
    ]}


def _split_into_subgroups(legs):
    """Split a strategy's legs into charting sub-groups so no chart ever shows
    four legs. A four-leg strategy is always broken into two two-leg spreads;
    e.g. an iron condor (short put + long put + short call + long call) becomes
    a put spread and a call spread. Strategies with 1–3 legs are left whole.

    ``legs`` is a list of contract rows. Returns a list of (suffix, [legs])
    tuples; an empty suffix means "don't rename" (single sub-group).
    """
    if len(legs) != 4:
        return [("", list(legs))]

    puts = [c for c in legs if c["option_type"].lower().startswith("p")]
    calls = [c for c in legs if c["option_type"].lower().startswith("c")]

    # Iron-condor / iron-butterfly shape: two puts + two calls -> put & call spread.
    if len(puts) == 2 and len(calls) == 2:
        return [("Put spread", puts), ("Call spread", calls)]

    # Otherwise pair the four legs by adjacent strike into two vertical spreads
    # (e.g. a condor or box built from all calls or all puts).
    ordered = sorted(legs, key=lambda c: (float(c["strike"]), c["option_type"]))
    return [("Lower spread", ordered[:2]), ("Upper spread", ordered[2:])]


def get_series(range_key="5d"):
    """Return chart data grouped by strategy — the NET price of the whole
    strategy per scan, not the individual legs.

    For each scan timestamp the net price is the signed sum across legs
    (long = +, short = -), one contract per leg — quantity is ignored:

        net_mid  = Σ sign*mid                         (theoretical mark)
        net_buy  = Σ sign*(ask if long else bid)      (price to BUY/open now)
        net_sell = Σ sign*(bid if long else ask)      (price to SELL/close now)

    A positive value is a net debit (you pay); negative is a net credit
    (you receive). Only timestamps where *every* leg has a quote contribute,
    so a partial scan never produces a misleading net.

    Four-leg strategies are split into two two-leg spreads (see
    ``_split_into_subgroups``) so a chart never plots four legs at once; e.g.
    an iron condor is charted as a separate put spread and call spread.

        {"strategies": [
            {"name": str,
             "legs": [{id, label, side, quantity}],
             "price": [{"t": iso, "mid": f, "buy": f, "sell": f, "model": f}],
             "projection": [{"t": iso, "proj": f, "proj_lo": f, "proj_hi": f}],
             "combined_volume": [{"t": iso, "vol": int}]},
            ...
        ]}
    """
    cutoff = _cutoff(range_key)
    contracts = list_contracts()
    meta = {c["id"]: c for c in contracts}
    where, params = "", []
    if cutoff is not None:
        where = "WHERE s.scanned_at >= %s"
        params = [cutoff]

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT s.contract_pk, s.scanned_at, s.mid, s.bid, s.ask, s.volume,
                   s.underlying, s.sigma, s.sigma_iv, s.div_yield, s.rate
            FROM optracker_snapshots s
            {where}
            ORDER BY s.scanned_at ASC
            """,
            params,
        )
        snaps = cur.fetchall()

    # Never plot data captured on a market holiday (the market date is the ET
    # calendar date of the scan).
    holidays = holiday_dates()
    if holidays:
        snaps = [s for s in snaps
                 if s["scanned_at"].astimezone(ET).strftime("%Y-%m-%d") not in holidays]

    # Group contracts by their base strategy, then split any four-leg strategy
    # into two two-leg spreads so a chart never shows four legs at once.
    by_base = {}
    for c in contracts:
        by_base.setdefault(c["strategy"] or c["symbol"], []).append(c)

    strategies = {}      # sub-strategy name -> aggregation dict
    sub_of = {}          # contract id -> sub-strategy name
    for base, legs in by_base.items():
        subgroups = _split_into_subgroups(legs)
        for suffix, sub_legs in subgroups:
            name = f"{base} — {suffix}" if suffix and len(subgroups) > 1 else base
            st = strategies.setdefault(name, {
                "name": name, "legs": [], "leg_ids": set(), "_pts": {},
                "_combined": {}, "_cb_raw": None,
            })
            for c in sub_legs:
                sub_of[c["id"]] = name
                st["legs"].append({
                    "id": c["id"], "label": c["label"],
                    "side": c["side"], "quantity": float(c["quantity"]),
                    "symbol": c["symbol"], "option_type": c["option_type"],
                    "strike": float(c["strike"]), "expiration": c["expiration"],
                })
                st["leg_ids"].add(c["id"])
                # Cost basis is a single per-strategy value (stored on one leg);
                # take it as-entered — no quantity scaling.
                if c["cost_basis"] is not None and st["_cb_raw"] is None:
                    st["_cb_raw"] = float(c["cost_basis"])

    last_us = {}          # contract id -> latest pricing inputs (see below)
    last_scan_dt = None   # newest scan time across all snapshots
    last_vol = {}         # contract id -> (ET date, cumulative volume)
    for s in snaps:
        c = meta.get(s["contract_pk"])
        if c is None:
            continue
        st = strategies[sub_of[c["id"]]]
        t = s["scanned_at"].isoformat()
        # Long/short is honored via the sign; quantity is intentionally ignored
        # (the net price is per-unit, one contract of each leg).
        sign = 1.0 if c["side"] == "long" else -1.0
        mid = float(s["mid"]) if s["mid"] is not None else None
        bid = float(s["bid"]) if s["bid"] is not None else mid
        ask = float(s["ask"]) if s["ask"] is not None else mid
        # Accumulate this leg into the strategy's net for timestamp t.
        acc = st["_pts"].setdefault(t, {"mid": 0.0, "buy": 0.0, "sell": 0.0,
                                        "model": 0.0, "model_n": 0, "n": 0})
        # Latest pricing inputs per leg (snaps are ASC, so the last write
        # wins) — used to project the model forward past today.
        und = float(s["underlying"]) if s["underlying"] is not None else None
        vol = float(s["sigma"]) if s["sigma"] is not None else None
        iv = float(s["sigma_iv"]) if s["sigma_iv"] is not None else None
        dq = float(s["div_yield"]) if s["div_yield"] is not None else None
        rt = float(s["rate"]) if s["rate"] is not None else None
        if und is not None and (vol is not None or iv is not None):
            last_us[c["id"]] = {"S": und, "rv": vol, "iv": iv, "q": dq, "r": rt}
        if last_scan_dt is None or s["scanned_at"] > last_scan_dt:
            last_scan_dt = s["scanned_at"]
        if mid is None:
            acc["n"] = -999  # mark incomplete; excluded below
        else:
            acc["mid"] += sign * mid
            # BUY the strategy: pay ask on longs, receive bid on shorts.
            acc["buy"] += sign * (ask if c["side"] == "long" else bid)
            # SELL the strategy: receive bid on longs, pay ask on shorts.
            acc["sell"] += sign * (bid if c["side"] == "long" else ask)
            acc["n"] += 1
            # Model fair value (American) from the inputs captured at scan
            # time; T from scan-to-expiry in calendar years.
            model = _bs_leg(c, s["scanned_at"], und, vol, iv, dq, rt)
            if model is not None:
                acc["model"] += sign * model
                acc["model_n"] += 1
        if s["volume"] is not None:
            # Stored volume is cumulative per ET day; chart per-interval deltas.
            day = s["scanned_at"].astimezone(ET).date()
            prev = last_vol.get(c["id"])
            cur_v = int(s["volume"])
            delta = cur_v if prev is None or prev[0] != day else max(cur_v - prev[1], 0)
            last_vol[c["id"]] = (day, cur_v)
            st["_combined"][t] = st["_combined"].get(t, 0) + delta

    out = []
    for st in strategies.values():
        n_legs = len(st["leg_ids"])
        price = []
        for t, acc in sorted(st["_pts"].items()):
            if acc["n"] == n_legs:  # every leg quoted at this timestamp
                # Model is charted only when every leg had a computable BS value.
                model = round(acc["model"], 4) if acc["model_n"] == n_legs else None
                price.append({"t": t, "mid": round(acc["mid"], 4),
                              "buy": round(acc["buy"], 4), "sell": round(acc["sell"], 4),
                              "model": model})
        # Plot the cost basis with the strategy's debit/credit sign: a net-long
        # (debit) strategy trades at a positive net price, a net-short (credit)
        # one at a negative net price. Match that sign so the cost-basis line
        # sits on the correct side; the magnitude is exactly what the user typed.
        cb = st["_cb_raw"]
        if cb is not None:
            direction = 1.0 if (not price or price[-1]["mid"] >= 0) else -1.0
            cb = round(direction * abs(cb), 4)
        out.append({
            "name": st["name"],
            "legs": st["legs"],
            "price": price,
            "cost_basis": cb,
            "projection": _project_strategy(
                [meta[i] for i in st["leg_ids"]], last_us, last_scan_dt),
            "combined_volume": [
                {"t": t, "vol": v} for t, v in sorted(st["_combined"].items())
            ],
        })
    return {"strategies": out}


# ---------------------------------------------------------------------------
# Volatility skew: watchlist + measured history
# ---------------------------------------------------------------------------
def _f(v):
    """Postgres DECIMAL -> float, preserving NULL as None."""
    return None if v is None else float(v)


# Only plausible ticker shapes reach the API: letters, digits, dot and dash
# (BRK.B, RDS-A), 1–10 characters.
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

# Don't append a history row if one for the same symbol landed this recently.
# Reloading the tab a few times should not stipple the history chart.
SKEW_HISTORY_MIN_GAP_MIN = 5


def clean_symbol(raw):
    """Normalize one ticker, or None if it doesn't look like one."""
    s = (raw or "").strip().upper()
    return s if _SYMBOL_RE.match(s) else None


def list_skew_symbols():
    """Watchlist symbols, oldest first (so the list is stable as it grows)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, added_at FROM optracker_skew_symbols "
            "ORDER BY added_at, symbol"
        )
        return cur.fetchall()


def add_skew_symbols(raw_symbols):
    """Add symbols to the watchlist. Returns (added, rejected) — ``added`` are
    the ones now on the list (already-present symbols included, so the caller
    can treat the call as idempotent), ``rejected`` failed ``clean_symbol``."""
    added, rejected = [], []
    for raw in raw_symbols:
        sym = clean_symbol(raw)
        if sym:
            added.append(sym)
        elif (raw or "").strip():
            rejected.append((raw or "").strip())
    if added:
        with get_conn() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO optracker_skew_symbols (symbol) VALUES (%s) "
                "ON CONFLICT (symbol) DO NOTHING",
                [(s,) for s in added],
            )
    return added, rejected


def delete_skew_symbol(symbol):
    """Remove one symbol from the watchlist. Its measured history is kept, so
    re-adding the symbol picks the chart back up."""
    sym = clean_symbol(symbol)
    if not sym:
        return 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM optracker_skew_symbols WHERE symbol = %s", (sym,))
        return cur.rowcount


def delete_all_skew_symbols():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM optracker_skew_symbols")
        return cur.rowcount


def record_skew(payloads, min_gap_min=SKEW_HISTORY_MIN_GAP_MIN):
    """Append each analyzed symbol's front-expiry measures to the history.

    Skips symbols that errored, that have no 25-delta measures to record, and
    that were already recorded within ``min_gap_min`` minutes. Returns the
    number of rows written."""
    rows = []
    for p in payloads:
        front = p.get("front") or {}
        if p.get("error") or front.get("rr25") is None:
            continue
        rows.append({
            "symbol": p["symbol"],
            "captured_at": p.get("as_of") or datetime.now(timezone.utc).isoformat(),
            "spot": p.get("spot"),
            "expiration": front.get("expiration"),
            "dte": front.get("dte"),
            "atm_iv": front.get("atm_iv"),
            "iv25p": front.get("iv25p"),
            "iv25c": front.get("iv25c"),
            "rr25": front.get("rr25"),
            "fly25": front.get("fly25"),
            "slope": front.get("slope"),
            "term_slope": p.get("term_slope"),
        })
    if not rows:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=min_gap_min)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, max(captured_at) AS t FROM optracker_skew_snapshots "
            "WHERE symbol = ANY(%s) GROUP BY symbol",
            ([r["symbol"] for r in rows],),
        )
        recent = {r["symbol"] for r in cur.fetchall()
                  if r["t"] is not None and r["t"] > cutoff}
        rows = [r for r in rows if r["symbol"] not in recent]
        if not rows:
            return 0
        cur.executemany(
            """
            INSERT INTO optracker_skew_snapshots
                (symbol, captured_at, spot, expiration, dte, atm_iv, iv25p,
                 iv25c, rr25, fly25, slope, term_slope)
            VALUES (%(symbol)s, %(captured_at)s, %(spot)s, %(expiration)s,
                    %(dte)s, %(atm_iv)s, %(iv25p)s, %(iv25c)s, %(rr25)s,
                    %(fly25)s, %(slope)s, %(term_slope)s)
            """,
            rows,
        )
    return len(rows)


def get_skew_history(symbols=None, days=30):
    """Measured skew history per symbol, oldest first:

        {"history": {"AAPL": [{t, spot, atm_iv, rr25, fly25, term_slope}, …]}}
    """
    where, params = ["captured_at >= %s"], [
        datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))]
    clean = [s for s in (clean_symbol(x) for x in (symbols or [])) if s]
    if clean:
        where.append("symbol = ANY(%s)")
        params.append(clean)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT symbol, captured_at, spot, atm_iv, iv25p, iv25c, rr25,
                   fly25, term_slope
            FROM optracker_skew_snapshots
            WHERE {' AND '.join(where)}
            ORDER BY symbol, captured_at
            """,
            params,
        )
        out = {}
        for r in cur.fetchall():
            out.setdefault(r["symbol"], []).append({
                "t": r["captured_at"].isoformat(),
                "spot": _f(r["spot"]), "atm_iv": _f(r["atm_iv"]),
                "iv25p": _f(r["iv25p"]), "iv25c": _f(r["iv25c"]),
                "rr25": _f(r["rr25"]), "fly25": _f(r["fly25"]),
                "term_slope": _f(r["term_slope"]),
            })
    return {"history": out}


def snapshot_times(contract_pk):
    """Set of existing scanned_at datetimes for one contract (backfill dedupe)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT scanned_at FROM optracker_snapshots WHERE contract_pk = %s",
                    (contract_pk,))
        return {r["scanned_at"] for r in cur.fetchall()}


def insert_backfill_snapshots(rows):
    """rows = dicts with contract_pk, scanned_at, bid, ask, mid. Other columns NULL."""
    if not rows:
        return 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO optracker_snapshots (contract_pk, scanned_at, mid, bid, ask, volume, source) "
            "VALUES (%(contract_pk)s, %(scanned_at)s, %(mid)s, %(bid)s, %(ask)s, %(volume)s, 'backfill')",
            [{**r, "volume": r.get("volume")} for r in rows],
        )
        return len(rows)


def update_backfill_volume(rows):
    """Fill volume on existing backfill rows that still have NULL volume."""
    rows = [r for r in rows if r.get("volume") is not None]
    if not rows:
        return 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.executemany(
            "UPDATE optracker_snapshots SET volume = %(volume)s WHERE contract_pk = %(contract_pk)s "
            "AND scanned_at = %(scanned_at)s AND source = 'backfill' AND volume IS NULL",
            rows,
        )
        return len(rows)


# ---------------------------------------------------------------------------
# Gamma Cushion daily history
# ---------------------------------------------------------------------------
def upsert_gamma_daily(symbol, trade_date, m):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO optracker_gamma_daily
                (symbol, trade_date, spot, flip, cushion, net_gex,
                 call_vol, put_vol, pc_vol, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
            ON CONFLICT (symbol, trade_date) DO UPDATE SET
                spot=EXCLUDED.spot, flip=EXCLUDED.flip, cushion=EXCLUDED.cushion,
                net_gex=EXCLUDED.net_gex, call_vol=EXCLUDED.call_vol,
                put_vol=EXCLUDED.put_vol, pc_vol=EXCLUDED.pc_vol, updated_at=now()
            """,
            (symbol, trade_date, m["spot"], m["flip"], m["cushion"], m["net_gex"],
             m["call_vol"], m["put_vol"], m["pc_vol"]),
        )
        conn.commit()


def get_gamma_history(symbol, days=60):
    """Daily rows for one symbol, oldest first."""
    since = datetime.now(ET).date() - timedelta(days=max(1, int(days)))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, spot, flip, cushion, net_gex, call_vol, put_vol, pc_vol
            FROM optracker_gamma_daily
            WHERE symbol = %s AND trade_date >= %s ORDER BY trade_date
            """,
            (symbol, since),
        )
        return [{"date": r["trade_date"].isoformat(), "spot": _f(r["spot"]),
                 "flip": _f(r["flip"]), "cushion": _f(r["cushion"]),
                 "net_gex": _f(r["net_gex"]), "call_vol": _f(r["call_vol"]),
                 "put_vol": _f(r["put_vol"]), "pc_vol": _f(r["pc_vol"])}
                for r in cur.fetchall()]
