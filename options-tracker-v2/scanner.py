"""Scan logic, independent of Flask; run in-process by the app scheduler."""
import statistics
from collections import defaultdict
from datetime import datetime, timezone

import db
import gamma_cushion as gc
import market_data as md

GAMMA_MIN_GAP_S = 1800   # a full 1-45 DTE chain is heavy; refresh per symbol every 30 min
_gamma_last = {}


def _update_gamma(symbols, spots, rate, qs, errors, force):
    """Compute and store today's Gamma Cushion row per symbol. Non-fatal."""
    now = datetime.now(md.ET)
    for sym in symbols:
        last = _gamma_last.get(sym)
        if not force and last and (now - last).total_seconds() < GAMMA_MIN_GAP_S:
            continue
        try:
            chain = md.fetch_chain_window(sym, gc.MAX_DTE)
            m = gc.compute_snapshot(chain, spots.get(sym), now.date(), rate, qs.get(sym) or 0.0)
            if m is None:
                errors.append(f"{sym} gamma: no usable chain")
                continue
            db.upsert_gamma_daily(sym, now.date(), m)
            _gamma_last[sym] = now
        except Exception as e:
            errors.append(f"{sym} gamma: {e}")


def _bs_inputs(symbol, errors):
    """Fetch the per-symbol pricing inputs: underlying spot (set from the
    tracked-strike chain in run_scan, EOD close as last resort), realized vol and
    dividend yield. Failures are non-fatal — they just leave the model line
    blank (spot/vol) or price without a dividend yield."""
    inputs = {"spot": None, "sigma": None, "q": None}
    try:
        inputs["sigma"] = md.fetch_realized_vol(symbol)
    except Exception as e:
        errors.append(f"{symbol} vol: {e}")
    try:
        inputs["q"] = md.fetch_dividend_yield(symbol)
    except Exception as e:
        errors.append(f"{symbol} div yield: {e}")
    return inputs


def run_scan(force=False):
    """Fetch a fresh quote for every active contract and store a snapshot row.

    All rows in one cycle share a single ``scanned_at`` timestamp so combined
    volume aligns on the time axis. Returns a summary dict.
    """
    db.init_db()  # idempotent; makes the cron process self-sufficient
    open_now = md.is_market_open(holidays=db.holiday_dates())
    if not force and not open_now:
        return {"skipped": True, "reason": "market closed", "market_open": open_now}

    contracts = db.get_active_contracts()
    if not contracts:
        return {"skipped": True, "reason": "no contracts", "market_open": open_now}

    # One API call per (symbol, expiration) group; match each tracked leg.
    groups = defaultdict(list)
    for c in contracts:
        groups[(c["symbol"], c["expiration"])].append(c)

    scanned_at = datetime.now(timezone.utc)
    # Live 3-month T-bill yield, one lookup per scan (env fallback inside).
    rate = md.risk_free_rate()
    rows, errors, matched = [], [], 0
    # Per-symbol pricing inputs (spot, realized vol, dividend yield), fetched
    # once per scan cycle and shared by every leg on that symbol.
    bs_cache = {}
    parity_tried = set()
    for (symbol, expiration), legs in groups.items():
        if symbol not in bs_cache:
            bs_cache[symbol] = _bs_inputs(symbol, errors)
        inputs = bs_cache[symbol]
        try:
            chain = md.fetch_option_chain(
                symbol, expiration, timeout=12, require_greeks=True,
                strikes={c["strike"] for c in legs})
        except Exception as e:
            errors.append(f"{symbol} {expiration}: {e}")
            continue
        # Spot: parity-implied (synchronized with quotes), sanity-checked
        # (+-10%) against the median IV-row underlying_price; if the narrow
        # chain has no parity pair use that median; EOD close as last resort.
        if symbol not in parity_tried:
            parity_tried.add(symbol)
            px = [p for p in (md._num(r.get("underlying_price")) for r in chain) if p]
            ref = statistics.median(px) if px else None
            p_spot = md.spot_from_parity(chain, rate, inputs["q"] or 0.0)
            if p_spot is not None and (ref is None or abs(p_spot - ref) / ref <= 0.1):
                inputs["spot"] = p_spot
            elif ref is not None:
                inputs["spot"] = ref
            else:
                try:
                    inputs["spot"] = md.fetch_underlying(symbol)
                except Exception as e:
                    errors.append(f"{symbol} spot: {e}")
        for c in legs:
            row = md.match_quote(chain, c["option_type"], c["strike"])
            if not row:
                errors.append(f"no quote for {c['label']}")
                continue
            if row.get("contractID") and row["contractID"] != c["contract_id"]:
                db.set_contract_id(c["id"], row["contractID"])
            rows.append({
                "contract_pk": c["id"],
                "scanned_at": scanned_at,
                "mid": md.mid_from_row(row),
                "bid": md._num(row.get("bid")),
                "ask": md._num(row.get("ask")),
                "volume": int(md._num(row.get("volume")) or 0),
                "open_interest": int(md._num(row.get("open_interest")) or 0),
                "underlying": inputs["spot"],
                "sigma": inputs["sigma"],
                "sigma_iv": md._num(row.get("implied_volatility")),
                "div_yield": inputs["q"],
                "rate": rate,
            })
            matched += 1

    db.insert_snapshots(rows)
    _update_gamma(sorted(bs_cache), {k: v["spot"] for k, v in bs_cache.items()},
                  rate, {k: v["q"] for k, v in bs_cache.items()}, errors, force)
    return {
        "skipped": False,
        "market_open": open_now,
        "scanned_at": scanned_at.isoformat(),
        "contracts": len(contracts),
        "matched": matched,
        "errors": errors,
    }
