"""F07: scan logic (legacy scanner.py), independent of Flask. Shared by /api/scan and scan.py."""
from collections import defaultdict
from datetime import datetime, timezone

from optracker.contracts.logic import list_contracts
from optracker.market.clock import is_market_open
from optracker.market.holidays import holiday_dates
from optracker.pricing import av

# In-memory state for /api/status (legacy app.py:35). Cron runs in another process, so status falls back to the DB.
STATE = {"last_run": None, "last_result": None, "last_error": None}


def _bs_inputs(symbol, errors):
    """Per-symbol pricing inputs; failures are non-fatal (legacy scanner.py:14-32)."""
    inputs = {"spot": None, "sigma": None, "q": None}
    for key, label, fn in (("spot", "spot", av.fetch_underlying), ("sigma", "vol", av.fetch_realized_vol),
                           ("q", "div yield", av.fetch_dividend_yield)):
        try:
            inputs[key] = fn(symbol)
        except Exception as e:
            errors.append(f"{symbol} {label}: {e}")
    return inputs


def _insert_snapshots(pool, rows):
    if not rows:
        return
    with pool.connection() as conn:
        conn.cursor().executemany(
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


def _set_contract_id(pool, pk, contract_id):
    with pool.connection() as conn:
        conn.execute("UPDATE optracker_contracts SET contract_id = %s WHERE id = %s", (contract_id, pk))


def run_scan(pool, force=False):
    """Fetch a fresh quote for every active contract and store one batch of snapshots (shared scanned_at)."""
    open_now = is_market_open(holidays=holiday_dates(pool))
    if not force and not open_now:
        return {"skipped": True, "reason": "market closed", "market_open": open_now}

    contracts = [c for c in list_contracts(pool) if c["active"]]
    if not contracts:
        return {"skipped": True, "reason": "no contracts", "market_open": open_now}

    groups = defaultdict(list)
    for c in contracts:
        groups[(c["symbol"], c["expiration"])].append(c)

    scanned_at = datetime.now(timezone.utc)
    rate = av.risk_free_rate()
    rows, errors, matched = [], [], 0
    bs_cache, parity_tried = {}, set()
    for (symbol, expiration), legs in groups.items():
        if symbol not in bs_cache:
            bs_cache[symbol] = _bs_inputs(symbol, errors)
        inputs = bs_cache[symbol]
        try:
            chain = av.fetch_option_chain(symbol, expiration, require_greeks=True)
        except Exception as e:
            errors.append(f"{symbol} {expiration}: {e}")
            continue
        # Parity-implied spot is synchronized with the option quotes; accepted only within 10% of the quote.
        if symbol not in parity_tried:
            parity_tried.add(symbol)
            p_spot = av.spot_from_parity(chain, rate, inputs["q"] or 0.0)
            quote = inputs["spot"]
            if p_spot is not None and (quote is None or abs(p_spot - quote) / quote <= 0.1):
                inputs["spot"] = p_spot
        for c in legs:
            row = av.match_quote(chain, c["option_type"], c["strike"])
            if not row:
                errors.append(f"no quote for {c['label']}")
                continue
            if row.get("contractID") and row["contractID"] != c["contract_id"]:
                _set_contract_id(pool, c["id"], row["contractID"])
            rows.append({
                "contract_pk": c["id"], "scanned_at": scanned_at,
                "mid": av.mid_from_row(row),
                "bid": av._num(row.get("bid")), "ask": av._num(row.get("ask")),
                "volume": int(av._num(row.get("volume")) or 0),
                "open_interest": int(av._num(row.get("open_interest")) or 0),
                "underlying": inputs["spot"], "sigma": inputs["sigma"],
                "sigma_iv": av._num(row.get("implied_volatility")),
                "div_yield": inputs["q"], "rate": rate,
            })
            matched += 1

    _insert_snapshots(pool, rows)
    return {"skipped": False, "market_open": open_now, "scanned_at": scanned_at.isoformat(),
            "contracts": len(contracts), "matched": matched, "errors": errors}


def run_and_record(pool, force=False):
    """run_scan + update the in-memory status (legacy app.py:62-73)."""
    result = run_scan(pool, force=force)
    if not result.get("skipped"):
        STATE["last_run"] = result["scanned_at"]
        STATE["last_result"] = result
        STATE["last_error"] = "; ".join(result["errors"]) if result["errors"] else None
    return result
