"""F10: price surface (legacy db.py:577-720). Logic copied; only DB access adapted to the pool."""
import math
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row

from optracker.contracts.logic import list_contracts
from optracker.market.clock import ET
from optracker.market.holidays import holiday_dates
from optracker.pricing.models import price_option
from optracker.series.projection import RISK_FREE_RATE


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


def get_surface(pool, spot_steps=41, max_cols=45, strategy=None, vol_shift=0.0):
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
    contracts = list_contracts(pool)
    by_base = {}
    for c in contracts:
        by_base.setdefault(c["strategy"] or c["symbol"], []).append(c)
    if strategy is not None:
        by_base = {k: v for k, v in by_base.items() if k == strategy}
    if not by_base:
        return {"strategies": []}
    with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (contract_pk) contract_pk, underlying, sigma,
                   sigma_iv, div_yield, rate
            FROM optracker_snapshots
            ORDER BY contract_pk, scanned_at DESC
            """
        )
        latest = {r["contract_pk"]: r for r in cur.fetchall()}
    holidays = holiday_dates(pool)
    now = datetime.now(timezone.utc)
    return {"strategies": [
        _surface_strategy(name, legs, latest, holidays, now,
                          spot_steps, max_cols, vol_shift=vol_shift)
        for name, legs in sorted(by_base.items())
    ]}


