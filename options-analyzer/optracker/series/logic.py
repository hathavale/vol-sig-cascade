"""F05: series chart data + status helpers (legacy db.py:448-461,730-915)."""
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row

from optracker.contracts.logic import list_contracts
from optracker.market.clock import ET
from optracker.market.holidays import holiday_dates
from optracker.series.projection import _bs_leg, _project_strategy


def last_scan_time(pool):
    with pool.connection() as conn:
        return conn.execute("SELECT max(scanned_at) FROM optracker_snapshots").fetchone()[0]


def _cutoff(range_key):
    now = datetime.now(timezone.utc)
    return {
        "1d": now - timedelta(days=1),
        "5d": now - timedelta(days=5),
        "30d": now - timedelta(days=30),
    }.get(range_key)  # None => all history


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


def get_series(pool, range_key="5d"):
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
    contracts = list_contracts(pool)
    meta = {c["id"]: c for c in contracts}
    where, params = "", []
    if cutoff is not None:
        where = "WHERE s.scanned_at >= %s"
        params = [cutoff]

    with pool.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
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
    holidays = holiday_dates(pool)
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
                })
                st["leg_ids"].add(c["id"])
                # Cost basis is a single per-strategy value (stored on one leg);
                # take it as-entered — no quantity scaling.
                if c["cost_basis"] is not None and st["_cb_raw"] is None:
                    st["_cb_raw"] = float(c["cost_basis"])

    last_us = {}          # contract id -> latest pricing inputs (see below)
    last_scan_dt = None   # newest scan time across all snapshots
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
            st["_combined"][t] = st["_combined"].get(t, 0) + int(s["volume"])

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
