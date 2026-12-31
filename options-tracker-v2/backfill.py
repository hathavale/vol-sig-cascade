"""Backfill historical option snapshots from ThetaData Terminal v3 (5m quotes)."""
from concurrent.futures import ThreadPoolExecutor
import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import db
import gamma_cushion as gc
import market_data as md

ET = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)
TRADING_DAYS = int(os.environ.get("BACKFILL_DAYS", "30"))


def trading_days(today, holidays, expiration, n=TRADING_DAYS):
    """Last n trading days up to today, not past the contract's expiration."""
    out, d = [], min(today, datetime.strptime(str(expiration)[:10], "%Y-%m-%d").date())
    while len(out) < n and (today - d).days < 50:
        if d.weekday() < 5 and d.strftime("%Y-%m-%d") not in holidays:
            out.append(d)
        d -= timedelta(days=1)
    return out


def fetch_day(c, day):
    """Raw Theta rows for one contract/day; 472 (no data) -> []."""
    r = requests.get(f"{md._base()}/v3/option/history/quote", params={
        "symbol": c["symbol"], "expiration": str(c["expiration"])[:10],
        "strike": f"{float(c['strike']):.2f}", "right": c["option_type"].lower(),
        "date": day.strftime("%Y%m%d"), "interval": "5m", "format": "json"}, timeout=60)
    if r.status_code == 472:
        return []
    r.raise_for_status()
    p = r.json()
    rows = p if isinstance(p, list) else (p.get("response") or p.get("data") or [])
    if rows and all(isinstance(i, dict) and isinstance(i.get("data"), list) for i in rows):
        rows = [x for i in rows for x in i["data"]]
    return rows


def fetch_volume_day(c, day):
    """30m OHLC bars for one contract/day (for volume); 472 -> []."""
    r = requests.get(f"{md._base()}/v3/option/history/ohlc", params={
        "symbol": c["symbol"], "expiration": str(c["expiration"])[:10],
        "strike": f"{float(c['strike']):.2f}", "right": c["option_type"].lower(),
        "date": day.strftime("%Y%m%d"), "interval": "30m", "format": "json"}, timeout=60)
    if r.status_code == 472:
        return []
    r.raise_for_status()
    p = r.json()
    rows = p if isinstance(p, list) else (p.get("response") or p.get("data") or [])
    if rows and all(isinstance(i, dict) and isinstance(i.get("data"), list) for i in rows):
        rows = [x for i in rows for x in i["data"]]
    return rows


def cumulative_volume(bars):
    """{(date, hour, half): cumulative day volume at that 30-min bar's end}.
    Bars are keyed by start time; the quote bucket holding the bar's last quote
    is the same 30-min slot, so keys line up with thin()."""
    out, run = {}, {}
    parsed = []
    for b in bars:
        try:
            ts = datetime.fromisoformat(str(b["timestamp"]))
            parsed.append((ts.replace(tzinfo=ET) if ts.tzinfo is None else ts.astimezone(ET),
                           int(b.get("volume") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    for ts, v in sorted(parsed):
        run[ts.date()] = run.get(ts.date(), 0) + v
        out[(ts.date(), ts.hour, ts.minute // 30)] = run[ts.date()]
    return out


def thin(rows, pk, vols=None):
    """Regular-hours rows with bid/ask > 0, keeping the last quote per 30-min bucket."""
    buckets = {}
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["timestamp"]))
            bid, ask = float(r["bid"]), float(r["ask"])
        except (KeyError, TypeError, ValueError):
            continue
        ts = ts.replace(tzinfo=ET) if ts.tzinfo is None else ts.astimezone(ET)
        if bid <= 0 or ask <= 0 or not OPEN <= ts.time() <= CLOSE:
            continue
        key = (ts.date(), ts.hour, ts.minute // 30)
        if key not in buckets or ts >= buckets[key][0]:
            buckets[key] = (ts, bid, ask)
    vols = vols or {}
    return [{"contract_pk": pk, "scanned_at": ts.astimezone(timezone.utc), "bid": b,
             "ask": a, "mid": round((b + a) / 2, 4),
             "volume": vols.get((ts.date(), ts.hour, ts.minute // 30))}
            for ts, b, a in sorted(buckets.values())]


def run_backfill(contracts=None, holidays=None):
    contracts = db.get_active_contracts() if contracts is None else contracts
    holidays = db.holiday_dates() if holidays is None else holidays
    today = datetime.now(ET).date()
    errors, per, jobs = [], {}, []
    for c in contracts:
        try:
            jobs += [(c, d) for d in trading_days(today, holidays, c["expiration"])]
        except (ValueError, TypeError):
            errors.append(f"{c.get('symbol')} {c.get('label')}: bad expiration {c.get('expiration')!r}")

    def work(job):
        c, d = job
        try:
            try:
                vols = cumulative_volume(fetch_volume_day(c, d))
            except Exception:
                vols = {}  # volume is best-effort; keep price rows
            return c, thin(fetch_day(c, d), c["id"], vols), None
        except Exception as e:
            return c, [], f"{c['symbol']} {d}: {e}"

    with ThreadPoolExecutor(max_workers=3) as ex:
        for c, rows, err in ex.map(work, jobs):
            per.setdefault(c["id"], []).extend(rows)
            if err and len(errors) < 10:
                errors.append(err)
    inserted = updated = 0
    for pk, rows in per.items():
        try:
            have = db.snapshot_times(pk)
            inserted += db.insert_backfill_snapshots([r for r in rows if r["scanned_at"] not in have])
            updated += db.update_backfill_volume([r for r in rows if r["scanned_at"] in have])
        except Exception as e:  # e.g. deleted mid-run; still save the others
            errors.append(f"contract {pk}: {e}")
    return {"contracts": len(contracts), "inserted": inserted, "updated": updated,
            "errors": errors}


# ---------------------------------------------------------------------------
# Gamma Cushion history (daily EOD greeks + open interest from Theta)
# ---------------------------------------------------------------------------
GAMMA_DAYS = int(os.environ.get("GAMMA_BACKFILL_DAYS", "30"))


def _range_rows(path, symbol, expiration, start, end):
    """One expiry, all strikes, [start, end] — flat rows tagged with their date."""
    rows = md._get(path, {"symbol": symbol, "expiration": expiration, "strike": "*",
                          "start_date": start.strftime("%Y%m%d"),
                          "end_date": end.strftime("%Y%m%d")}, timeout=180)
    for r in rows:
        r["_date"] = str(r.get("timestamp") or r.get("created") or "")[:10]
    return rows


def build_day_chains(greek_rows, oi_rows):
    """{date: (spot, [chain rows])} from greeks/eod + open_interest rows.

    Spot is the median underlying_price Theta stamped on that day's rows."""
    oi = {(r["_date"], r.get("strike"), str(r.get("right")).lower(), r.get("expiration")):
          r.get("open_interest") for r in oi_rows}
    days, spots = {}, {}
    for r in greek_rows:
        d, right = r["_date"], str(r.get("right")).lower()
        up = md._num(r.get("underlying_price"))
        if up:
            spots.setdefault(d, []).append(up)
        days.setdefault(d, []).append({
            "type": right, "strike": r.get("strike"), "expiration": r.get("expiration"),
            "bid": md._num(r.get("bid")), "volume": md._num(r.get("volume")),
            "implied_volatility": md._num(r.get("implied_vol")),
            "open_interest": oi.get((d, r.get("strike"), right, r.get("expiration")))})
    return {d: (sorted(spots[d])[len(spots[d]) // 2], rows)
            for d, rows in days.items() if d in spots}


def run_gamma_backfill(symbols=None, days=GAMMA_DAYS, holidays=None):
    """Compute and store daily Gamma Cushion rows for the last ``days`` calendar
    days. Existing rows for a date are overwritten (same formula as the scan)."""
    if symbols is None:
        symbols = sorted({c["symbol"] for c in db.get_active_contracts()})
    holidays = db.holiday_dates() if holidays is None else holidays
    today = datetime.now(ET).date()
    start = today - timedelta(days=days)
    rate = md.risk_free_rate()
    out, errors = {}, []
    for sym in symbols:
        try:
            limit = (today + timedelta(days=gc.MAX_DTE)).strftime("%Y-%m-%d")
            exps = [r["expiration"] for r in md._get("/v3/option/list/expirations", {"symbol": sym})
                    if start.strftime("%Y-%m-%d") < r["expiration"] <= limit]

            def work(e):
                return (_range_rows("/v3/option/history/greeks/eod", sym, e, start, today),
                        _range_rows("/v3/option/history/open_interest", sym, e, start, today))
            greeks, oi = [], []
            with ThreadPoolExecutor(max_workers=3) as ex:
                for g, o in ex.map(work, sorted(exps)):
                    greeks += g
                    oi += o
            n = 0
            q = md.fetch_dividend_yield(sym)
            for d, (spot, chain) in sorted(build_day_chains(greeks, oi).items()):
                day = datetime.strptime(d, "%Y-%m-%d").date()
                if day.weekday() >= 5 or d in holidays or day >= today:  # today is the live scan's row
                    continue
                m = gc.compute_snapshot(chain, spot, day, rate, q)
                if m:
                    db.upsert_gamma_daily(sym, day, m)
                    n += 1
            out[sym] = n
        except Exception as e:
            errors.append(f"{sym}: {e}")
    return {"symbols": out, "errors": errors}
