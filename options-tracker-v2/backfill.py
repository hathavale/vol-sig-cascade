"""Backfill historical option snapshots from ThetaData Terminal v3 (5m quotes)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import db
import market_data as md

ET = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)
TRADING_DAYS = 5


def trading_days(today, holidays, expiration, n=TRADING_DAYS):
    """Last n trading days up to today, not past the contract's expiration."""
    out, d = [], min(today, datetime.strptime(str(expiration)[:10], "%Y-%m-%d").date())
    while len(out) < n and (today - d).days < 30:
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


def thin(rows, pk):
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
    return [{"contract_pk": pk, "scanned_at": ts.astimezone(timezone.utc), "bid": b,
             "ask": a, "mid": round((b + a) / 2, 4)} for ts, b, a in sorted(buckets.values())]


def run_backfill(contracts=None, holidays=None):
    contracts = db.get_active_contracts() if contracts is None else contracts
    holidays = db.holiday_dates() if holidays is None else holidays
    today = datetime.now(ET).date()
    jobs = [(c, d) for c in contracts for d in trading_days(today, holidays, c["expiration"])]
    errors, per = [], {}

    def work(job):
        c, d = job
        try:
            return c, thin(fetch_day(c, d), c["id"]), None
        except Exception as e:
            return c, [], f"{c['symbol']} {d}: {e}"

    with ThreadPoolExecutor(max_workers=3) as ex:
        for c, rows, err in ex.map(work, jobs):
            per.setdefault(c["id"], []).extend(rows)
            if err and len(errors) < 10:
                errors.append(err)
    inserted = 0
    for pk, rows in per.items():
        have = db.snapshot_times(pk)
        inserted += db.insert_backfill_snapshots([r for r in rows if r["scanned_at"] not in have])
    return {"contracts": len(contracts), "inserted": inserted, "errors": errors}
