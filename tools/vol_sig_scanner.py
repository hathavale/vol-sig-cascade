#!/usr/bin/env python3
"""Vol Sig Scanner — pulls Daily OHLCV + earnings via Alpha Vantage,
computes RVOL/MFI/OBV+SMA/CMF/VROC/VPVR per ticker, scores, and writes
a Markdown report to the Obsidian vault.

Usage:
    python3 vol_sig_scanner.py SYM1 SYM2 ...
    python3 vol_sig_scanner.py --from-tv-watchlist   # uses cached file

The TradingView watchlist is not read here — pass tickers explicitly or
write them to tools/watchlist.txt (one per line) and pass --watchlist-file.
"""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ENV_FILE = Path('/Users/herambhathavale/claude-code-folder/.env')
OBSIDIAN_DIR = Path(
    '/Users/herambhathavale/Library/Mobile Documents/'
    'iCloud~md~obsidian/Documents/Obsidian-Vault-One/T-For-Trading-View'
)
BASE = 'https://www.alphavantage.co/query'


def load_api_key():
    if 'ALPHA_VANTAGE_API_KEY' in os.environ:
        return os.environ['ALPHA_VANTAGE_API_KEY']
    txt = ENV_FILE.read_text()
    m = re.search(r'ALPHA_VANTAGE_API_KEY\s*=\s*"?([A-Za-z0-9]+)"?', txt)
    if not m:
        raise RuntimeError(f'API key not found in {ENV_FILE}')
    return m.group(1)


API_KEY = load_api_key()


def http_get(params: dict, retries: int = 3) -> str:
    params = {**params, 'apikey': API_KEY}
    last_err = None
    for attempt in range(retries):
        try:
            r = requests.get(BASE, params=params, timeout=30)
            r.raise_for_status()
            return r.text
        except Exception as e:
            last_err = e
            time.sleep(1 + attempt)
    raise RuntimeError(f'AV fetch failed for {params.get("function")}/{params.get("symbol","")}: {last_err}')


def get_daily(symbol: str):
    raw = http_get({
        'function': 'TIME_SERIES_DAILY',
        'symbol': symbol,
        'outputsize': 'compact',
        'datatype': 'json',
    })
    j = json.loads(raw)
    if 'Time Series (Daily)' not in j:
        return None, j.get('Note') or j.get('Information') or j.get('Error Message') or raw[:200]
    series = j['Time Series (Daily)']
    bars = []
    for d, v in sorted(series.items()):
        bars.append({
            'date': d,
            'open': float(v['1. open']),
            'high': float(v['2. high']),
            'low': float(v['3. low']),
            'close': float(v['4. close']),
            'volume': float(v['5. volume']),
        })
    return bars, None


EVENT_PAT = re.compile(
    r'\b(acquir(?:e|es|ing|ed|ition)|merger|merg(?:e|es|ing|ed)|buyout|'
    r'take[-.\s]?private|going[-.\s]?private|tender offer|to be acquired|'
    r'agreed to acquire|all[-.\s]?cash deal|definitive agreement|deal to (?:acquire|buy)|'
    r'stockholders? to receive)\b',
    re.I,
)


def get_news_events(tickers: list, days_back: int = 14) -> dict:
    """Return {ticker: {'count': N, 'headlines': [str, ...]}} for tickers with M&A news."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
    time_from = cutoff.strftime('%Y%m%dT0000')
    try:
        # AV NEWS_SENTIMENT — topic filter narrows to M&A only, comma-sep tickers
        raw = http_get({
            'function': 'NEWS_SENTIMENT',
            'tickers': ','.join(tickers),
            'topics': 'mergers_and_acquisitions',
            'time_from': time_from,
            'sort': 'LATEST',
            'limit': 200,
        })
        j = json.loads(raw)
    except Exception as e:
        print(f'  NEWS_SENTIMENT failed: {e}', file=sys.stderr)
        return {}

    events: dict = {}
    for article in j.get('feed', []) or []:
        title = article.get('title', '') or ''
        if not EVENT_PAT.search(title):
            continue
        for ts in article.get('ticker_sentiment', []) or []:
            t = (ts.get('ticker') or '').upper()
            if t in tickers:
                rec = events.setdefault(t, {'count': 0, 'headlines': []})
                rec['count'] += 1
                if len(rec['headlines']) < 2:
                    rec['headlines'].append(title)
    return events


def load_exclusions(path: Path) -> dict:
    """Read tools/exclusions.txt. Format: TICKER [# reason]. Returns {ticker: reason}."""
    out: dict = {}
    if not path.exists():
        return out
    for ln in path.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln.startswith('#'):
            continue
        if '#' in ln:
            sym, _, reason = ln.partition('#')
            out[sym.strip().upper()] = reason.strip()
        else:
            out[ln.upper()] = 'manual exclusion'
    return out


def get_earnings_calendar(horizon: str = '3month') -> dict:
    """Return {SYMBOL: report_date(date)} for everything in the calendar."""
    raw = http_get({'function': 'EARNINGS_CALENDAR', 'horizon': horizon})
    out = {}
    reader = csv.DictReader(io.StringIO(raw))
    for row in reader:
        sym = (row.get('symbol') or '').strip().upper()
        d_s = (row.get('reportDate') or '').strip()
        if not sym or not d_s:
            continue
        try:
            out[sym] = datetime.strptime(d_s, '%Y-%m-%d').date()
        except ValueError:
            pass
    return out


def compute(bars):
    n = len(bars)
    closes = [b['close'] for b in bars]
    highs = [b['high'] for b in bars]
    lows = [b['low'] for b in bars]
    vols = [b['volume'] for b in bars]

    out = {'n_bars': n, 'last_close': closes[-1], 'last_date': bars[-1]['date']}

    # Historical Volatility — close-to-close, 10-bar lookback, annualized over
    # 252 trading days: 100 * stdev(ln(close/close[1]), 10) * sqrt(252).
    # ta.stdev is the population stdev (divide by N), so we do the same.
    # NOTE: TradingView's built-in HV uses sqrt(365); these values run ~17%
    # lower (sqrt(252/365) ≈ 0.83×) and won't match the chart's HV reading.
    hv_len = 10
    if n >= hv_len + 1:
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(n - hv_len, n)]
        mean = sum(rets) / hv_len
        var = sum((x - mean) ** 2 for x in rets) / hv_len
        out['hv'] = 100 * math.sqrt(var) * math.sqrt(252)
    else:
        out['hv'] = None

    # RVOL = today / avg of previous 20
    if n >= 21:
        out['rvol'] = vols[-1] / (sum(vols[-21:-1]) / 20)
    else:
        out['rvol'] = None

    # MFI(14)
    if n > 14:
        tp = [(highs[i] + lows[i] + closes[i]) / 3 for i in range(n)]
        pos = neg = 0.0
        for i in range(n - 14, n):
            mf = tp[i] * vols[i]
            if tp[i] > tp[i - 1]:
                pos += mf
            elif tp[i] < tp[i - 1]:
                neg += mf
        if neg == 0:
            out['mfi'] = 100.0
        elif pos == 0:
            out['mfi'] = 0.0
        else:
            out['mfi'] = 100 - 100 / (1 + pos / neg)
    else:
        out['mfi'] = None

    # OBV cumulative
    obv = [0.0]
    for i in range(1, n):
        if closes[i] > closes[i - 1]:
            obv.append(obv[-1] + vols[i])
        elif closes[i] < closes[i - 1]:
            obv.append(obv[-1] - vols[i])
        else:
            obv.append(obv[-1])
    out['obv'] = obv[-1]
    out['obv_sma'] = sum(obv[-20:]) / 20 if n >= 20 else None
    if n >= 10:
        price_chg = closes[-1] - closes[-10]
        obv_chg = obv[-1] - obv[-10]
        if obv_chg > 0:
            out['obv_trend'] = 'rising'
        elif obv_chg < 0:
            out['obv_trend'] = 'falling'
        else:
            out['obv_trend'] = 'flat'
        out['obv_bear_div'] = price_chg > 0 and obv_chg < 0
    else:
        out['obv_trend'] = 'n/a'
        out['obv_bear_div'] = False

    # CMF(20)
    if n >= 20:
        num = 0.0
        den = 0.0
        for i in range(n - 20, n):
            hl = highs[i] - lows[i]
            mfm = ((closes[i] - lows[i]) - (highs[i] - closes[i])) / hl if hl > 0 else 0
            num += mfm * vols[i]
            den += vols[i]
        out['cmf'] = num / den if den > 0 else None
    else:
        out['cmf'] = None

    # VROC(14) — percent change in volume vs 14 bars ago
    if n >= 15 and vols[-15] > 0:
        out['vroc'] = (vols[-1] - vols[-15]) / vols[-15] * 100
    else:
        out['vroc'] = None

    # Climax type if |VROC|>200
    if out['vroc'] is not None and abs(out['vroc']) > 200:
        bar = bars[-1]
        if bar['close'] > bar['open']:
            out['climax'] = 'buying'
        else:
            out['climax'] = 'selling'
    else:
        out['climax'] = None

    # VPVR over last 90 daily bars
    look = min(90, n)
    out['poc'] = out['vah'] = out['val'] = None
    out['lvn_nearby'] = False
    out['lvn_direction'] = None
    if look >= 20:
        sl = bars[-look:]
        hh = max(b['high'] for b in sl)
        ll = min(b['low'] for b in sl)
        bins = 50
        if hh > ll:
            bs = (hh - ll) / bins
            bin_vol = [0.0] * bins
            for b in sl:
                mid = (b['high'] + b['low']) / 2
                idx = max(0, min(bins - 1, int((mid - ll) / bs)))
                bin_vol[idx] += b['volume']
            poc_idx = max(range(bins), key=lambda i: bin_vol[i])
            poc = ll + bs * (poc_idx + 0.5)
            target = sum(bin_vol) * 0.70
            acc = bin_vol[poc_idx]
            up = dn = poc_idx
            while acc < target:
                uv = bin_vol[up + 1] if up + 1 < bins else -1
                dv = bin_vol[dn - 1] if dn - 1 >= 0 else -1
                if uv < 0 and dv < 0:
                    break
                if uv >= dv:
                    up += 1
                    acc += uv
                else:
                    dn -= 1
                    acc += dv
            out['poc'] = poc
            out['vah'] = ll + bs * (up + 0.5)
            out['val'] = ll + bs * (dn + 0.5)

            # LVN within 3 bins of current price
            cur_idx = max(0, min(bins - 1, int((closes[-1] - ll) / bs)))
            avg_vol = sum(bin_vol) / bins
            for off in range(1, 4):
                if cur_idx + off < bins and bin_vol[cur_idx + off] < avg_vol * 0.4:
                    out['lvn_nearby'] = True
                    out['lvn_direction'] = 'above'
                    break
                if cur_idx - off >= 0 and bin_vol[cur_idx - off] < avg_vol * 0.4:
                    out['lvn_nearby'] = True
                    out['lvn_direction'] = 'below'
                    break

    return out


def score(ind):
    s = 0
    notes = []

    rvol = ind.get('rvol')
    if rvol is None:
        rvol_tag = 'n/a'
    elif rvol > 2.0:
        s += 2; rvol_tag = f"{rvol:.2f} HIGH"
    elif rvol >= 1.3:
        s += 1; rvol_tag = f"{rvol:.2f} ELEVATED"
    else:
        s -= 1; rvol_tag = f"{rvol:.2f} LOW"

    # Price position vs POC
    if ind.get('poc') is not None:
        if ind['last_close'] > ind['poc'] and not (ind.get('lvn_nearby') and ind.get('lvn_direction') == 'above'):
            s += 1
            notes.append('above POC, clear path up')

    # MFI zones
    mfi = ind.get('mfi')
    if mfi is None:
        mfi_tag = 'n/a'
    elif mfi > 80:
        mfi_tag = f"{mfi:.1f} OB-dist risk"
    elif mfi >= 60:
        mfi_tag = f"{mfi:.1f} elevated"
    elif mfi >= 40:
        s += 1; mfi_tag = f"{mfi:.1f} ideal"
    elif mfi >= 20:
        s += 1; mfi_tag = f"{mfi:.1f} mild OS"
    else:
        s += 1; mfi_tag = f"{mfi:.1f} capit"

    # OBV
    obv_tag = ind.get('obv_trend', 'n/a')
    if ind.get('obv_sma') is not None:
        above = ind['obv'] > ind['obv_sma']
        obv_tag += '/above SMA' if above else '/below SMA'
        if above and ind['obv_trend'] == 'rising':
            s += 1
    if ind.get('obv_bear_div'):
        s -= 2
        notes.append('OBV bearish divergence')
        obv_tag += ' DIV'

    # CMF
    cmf = ind.get('cmf')
    if cmf is None:
        cmf_tag = 'n/a'
    elif cmf > 0.15:
        s += 1; cmf_tag = f"{cmf:+.2f} strong accum"
    elif cmf >= 0:
        cmf_tag = f"{cmf:+.2f} mild +"
    elif cmf >= -0.10:
        cmf_tag = f"{cmf:+.2f} mild dist"
    else:
        s -= 1; cmf_tag = f"{cmf:+.2f} dist"

    # VROC — selling-climax bonus only applies if flow is at least neutral.
    # Without this guard, a climax during ongoing distribution (CMF < 0 or OBV
    # falling) wrongly pushes score up while underlying flow disagrees.
    vroc = ind.get('vroc')
    if vroc is None:
        vroc_tag = 'n/a'
    elif abs(vroc) > 200:
        clx = ind.get('climax', '?')
        vroc_tag = f"{vroc:+.0f}% {clx} climax"
        if clx == 'selling':
            flow_ok = (ind.get('cmf') is None or ind.get('cmf') >= 0) and ind.get('obv_trend') != 'falling'
            if flow_ok:
                s += 2
            else:
                vroc_tag += ' (no bonus: flow bearish)'
        elif clx == 'buying':
            s -= 1
    elif abs(vroc) >= 100:
        vroc_tag = f"{vroc:+.0f}% elevated"
    else:
        vroc_tag = f"{vroc:+.0f}% normal"

    # Coherence override: if CMF negative OR OBV falling OR price below VAL,
    # downgrade the signal regardless of score. The bull-put-spread template
    # is only safe to suggest when flow agrees with the structure.
    cmf_bearish = (ind.get('cmf') is not None and ind['cmf'] < 0)
    obv_bearish = (ind.get('obv_trend') == 'falling')
    below_va = (ind.get('val') is not None and ind.get('last_close', 0) < ind['val'])
    flow_block = cmf_bearish or obv_bearish or below_va
    block_reasons = []
    if cmf_bearish: block_reasons.append(f"CMF {ind['cmf']:+.2f}")
    if obv_bearish: block_reasons.append('OBV falling')
    if below_va:    block_reasons.append(f"price < VAL ({ind['last_close']:.2f} < {ind['val']:.2f})")

    if s >= 5:
        signal = 'STRONG'
    elif s >= 3:
        signal = 'MODERATE'
    elif s >= 1:
        signal = 'WEAK'
    else:
        signal = 'NO SETUP'

    # Coherence downgrade: a STRONG/MODERATE signal with bearish flow is a trap.
    # Demote one notch and stash the reason for the renderer to suppress the
    # bull-put-spread template.
    coherence_downgrade = False
    if flow_block and signal in ('STRONG', 'MODERATE'):
        signal = 'MODERATE' if signal == 'STRONG' else 'WEAK'
        coherence_downgrade = True
        notes.append('flow-block: ' + ', '.join(block_reasons))

    return {
        'score': s, 'signal': signal,
        'rvol_tag': rvol_tag, 'mfi_tag': mfi_tag, 'obv_tag': obv_tag,
        'cmf_tag': cmf_tag, 'vroc_tag': vroc_tag, 'notes': notes,
        'flow_block': flow_block,
        'block_reasons': block_reasons,
        'coherence_downgrade': coherence_downgrade,
    }


def _watch_reasons(ind: dict) -> list:
    """Return list of near-miss reasons for tickers that didn't reach MODERATE."""
    out = []
    if ind.get('rvol') and ind['rvol'] > 2.0:
        out.append(f"RVOL {ind['rvol']:.2f}>2 (HIGH conviction session)")
    if ind.get('cmf') is not None and ind['cmf'] > 0.15:
        out.append(f"CMF +{ind['cmf']:.2f} strong accumulation")
    if ind.get('climax') == 'selling':
        out.append('VROC selling climax (reversal candidate)')
    if ind.get('mfi') is not None and ind['mfi'] < 20:
        out.append(f"MFI {ind['mfi']:.1f}<20 (capitulation)")
    return out


def render_report(rows, tickers_scanned, earnings_map, run_dt_et, events_map=None, exclusions_map=None):
    events_map = events_map or {}
    exclusions_map = exclusions_map or {}
    counts = {'STRONG': 0, 'MODERATE': 0, 'WEAK': 0, 'NO SETUP': 0, 'ERROR': 0}
    event_count = 0
    for r in rows:
        if r.get('error'):
            counts['ERROR'] += 1
        else:
            sig = r['score_obj']['signal']
            counts[sig] = counts.get(sig, 0) + 1
        t = r['ticker'].upper()
        if t in events_map or t in exclusions_map:
            event_count += 1

    lines = []
    lines.append('---')
    lines.append(f'date: {run_dt_et.strftime("%Y-%m-%d")}')
    lines.append(f'session_time_et: "{run_dt_et.strftime("%H:%M")}"')
    lines.append(f'tickers_scanned: {tickers_scanned}')
    lines.append(f'strong_count: {counts["STRONG"]}')
    lines.append(f'moderate_count: {counts["MODERATE"]}')
    lines.append(f'weak_count: {counts["WEAK"]}')
    lines.append(f'no_setup_count: {counts["NO SETUP"]}')
    if counts.get('ERROR'):
        lines.append(f'error_count: {counts["ERROR"]}')
    if event_count:
        lines.append(f'event_count: {event_count}')
    lines.append('tags: [vol-sig-scanner, daily-scan]')
    lines.append('---')
    lines.append('')
    lines.append(f'# Volume Signal Scan — {run_dt_et.strftime("%Y-%m-%d %H:%M")} ET')
    lines.append('')
    lines.append(f'Data source: Alpha Vantage TIME_SERIES_DAILY + EARNINGS_CALENDAR. All indicators computed locally.')
    lines.append('')
    lines.append('## Summary Table')
    lines.append('')
    lines.append('| Ticker | RVOL | MFI | OBV | CMF | VROC | HV | Earnings | Event | Score | Signal |')
    lines.append('|--------|------|-----|-----|-----|------|-----|----------|-------|-------|--------|')
    for r in rows:
        t = r['ticker'].upper()
        if r.get('error'):
            lines.append(f"| {r['ticker']} | — | — | — | — | — | — | — | — | — | ERROR: {r['error']} |")
            continue
        e = earnings_map.get(t)
        e_tag = ''
        if e:
            days = (e - run_dt_et.date()).days
            if 0 <= days <= 7:
                e_tag = f'**{e.isoformat()} ({days}d) PRE-EARNINGS**'
            else:
                e_tag = e.isoformat()
        ev_tag = ''
        if t in exclusions_map:
            ev_tag = f"⛔ {exclusions_map[t]}"
        elif t in events_map:
            ev_tag = f"⚠ M&A news ({events_map[t]['count']} hdl)"
        sc = r['score_obj']
        sig_cell = sc['signal']
        if 'PRE-EARNINGS' in e_tag:
            sig_cell += ' ⚠'
        if ev_tag:
            sig_cell += ' ⛔' if t in exclusions_map else ' 📰'
        hv = r['ind'].get('hv')
        hv_cell = f"{hv:.1f}" if hv is not None else 'n/a'
        lines.append(
            f"| {r['ticker']} | {sc['rvol_tag']} | {sc['mfi_tag']} | {sc['obv_tag']} | "
            f"{sc['cmf_tag']} | {sc['vroc_tag']} | {hv_cell} | {e_tag} | {ev_tag} | {sc['score']:+d} | {sig_cell} |"
        )

    # Shortlist — exclude tickers with active M&A news or manual exclusion
    def _excluded(r):
        t = r['ticker'].upper()
        return t in events_map or t in exclusions_map

    short = [
        r for r in rows
        if not r.get('error')
        and r['score_obj']['signal'] in ('STRONG', 'MODERATE')
        and not _excluded(r)
    ]
    short.sort(key=lambda r: -r['score_obj']['score'])

    # Tickers that WOULD have been in shortlist but got bumped by event/exclusion
    bumped = [
        r for r in rows
        if not r.get('error')
        and r['score_obj']['signal'] in ('STRONG', 'MODERATE')
        and _excluded(r)
    ]
    lines.append('')
    lines.append('## Ranked Shortlist (STRONG + MODERATE)')
    lines.append('')
    if not short:
        lines.append('_None._')
    for r in short:
        ind = r['ind']; sc = r['score_obj']
        e = earnings_map.get(r['ticker'].upper())
        pre_e = ''
        if e:
            days = (e - run_dt_et.date()).days
            if 0 <= days <= 7:
                pre_e = f' ⚠ PRE-EARNINGS {e.isoformat()} ({days}d)'
        lines.append(f"### {r['ticker']} — Score: {sc['score']:+d} — {sc['signal']}{pre_e}")
        poc = f"{ind['poc']:.2f}" if ind.get('poc') else 'n/a'
        vah = f"{ind['vah']:.2f}" if ind.get('vah') else 'n/a'
        val_ = f"{ind['val']:.2f}" if ind.get('val') else 'n/a'
        lvn = (f"LVN {ind['lvn_direction']}" if ind.get('lvn_nearby') else 'no LVN')
        lines.append(f"- Volume structure: POC {poc} · VAH {vah} · VAL {val_} · last {ind['last_close']:.2f} ({lvn})")
        bias = 'bullish' if sc['score'] >= 3 else 'neutral'
        if ind.get('cmf') and ind['cmf'] < 0:
            bias = 'neutral-to-bearish'
        lines.append(f"- Directional bias: {bias} (OBV {ind.get('obv_trend','?')}, CMF {ind.get('cmf'):+.2f})")
        mfi = ind.get('mfi')
        if mfi is not None:
            entry = 'open' if 20 <= mfi <= 60 else 'wait' if mfi > 80 else 'open (mild OS)' if mfi < 40 else 'caution'
        else:
            entry = 'n/a'
        lines.append(f"- Entry window: {entry}")
        for n in sc['notes']:
            lines.append(f"- Note: {n}")
        if pre_e:
            lines.append(f"- **Action: skip — pre-earnings window.**")
        elif sc.get('flow_block'):
            reasons = ', '.join(sc.get('block_reasons', [])) or 'flow bearish'
            lines.append(f"- **Action: skip — flow disagrees with score ({reasons}). Score reflects technicals only; do not sell short premium here.**")
        else:
            if ind.get('val'):
                lines.append(f"- Suggested action: bull put spread candidate — short strike near VAL {val_}, target POC {poc}; 50% GTC per standing rules.")
        lines.append('')

    # Bumped-from-shortlist by M&A or exclusion
    if bumped:
        lines.append('')
        lines.append('## Excluded from Shortlist (M&A / event)')
        lines.append('')
        lines.append("Tickers that scored STRONG or MODERATE but are flagged with active M&A news or a manual exclusion. Do NOT trade short premium here — pin risk and deal-break asymmetry make these inappropriate for credit spreads.")
        lines.append('')
        for r in bumped:
            t = r['ticker'].upper()
            reason = exclusions_map.get(t) or (
                f"M&A news in last 14d ({events_map[t]['count']} headlines)"
                if t in events_map else 'flagged'
            )
            lines.append(f"- **{r['ticker']}** — Score {r['score_obj']['score']:+d} {r['score_obj']['signal']} — {reason}")
            if t in events_map:
                for h in events_map[t]['headlines']:
                    lines.append(f"  - _{h}_")
        lines.append('')

    # Watch — near-misses (score < 3 but has at least one strong positive signal)
    watch = []
    short_tickers = {r['ticker'].upper() for r in short}
    bumped_tickers = {r['ticker'].upper() for r in bumped}
    for r in rows:
        if r.get('error'):
            continue
        t = r['ticker'].upper()
        if t in short_tickers or t in bumped_tickers:
            continue
        if r['score_obj']['signal'] in ('STRONG', 'MODERATE'):
            continue
        reasons = _watch_reasons(r['ind'])
        if not reasons:
            continue
        watch.append((r, reasons))

    if watch:
        lines.append('')
        lines.append('## Watch (near-misses)')
        lines.append('')
        lines.append("Score below MODERATE but at least one strong positive signal present. Worth tracking for tomorrow's scan — if the missing pieces fall into place, these become actionable.")
        lines.append('')
        # sort: STRONG signals first (climax, RVOL>2), then by score desc
        def _watch_key(item):
            r, reasons = item
            priority = 0
            if any('RVOL' in x for x in reasons): priority -= 2
            if any('climax' in x for x in reasons): priority -= 2
            if any('capitulation' in x for x in reasons): priority -= 1
            return (priority, -r['score_obj']['score'])
        watch.sort(key=_watch_key)
        for r, reasons in watch:
            sc = r['score_obj']
            lines.append(f"- **{r['ticker']}** — Score {sc['score']:+d} {sc['signal']} — " + '; '.join(reasons))
        lines.append('')

    # Session notes
    lines.append('## Session Notes')
    lines.append('')
    valid = [r for r in rows if not r.get('error') and r['ind'].get('rvol') is not None]
    if valid:
        high_rvol = sum(1 for r in valid if r['ind']['rvol'] > 1.3)
        pct = 100 * high_rvol / len(valid)
        lines.append(f"- RVOL > 1.3 share: {high_rvol}/{len(valid)} ({pct:.0f}%)")
    cmf_vals = [r['ind']['cmf'] for r in rows if not r.get('error') and r['ind'].get('cmf') is not None]
    if cmf_vals:
        pos = sum(1 for c in cmf_vals if c > 0)
        lines.append(f"- CMF positive across {pos}/{len(cmf_vals)} ({100*pos/len(cmf_vals):.0f}%)")
    climaxes = [r['ticker'] for r in rows if not r.get('error') and r['ind'].get('climax') == 'selling']
    if climaxes:
        lines.append(f"- Selling climaxes detected: {', '.join(climaxes)} — possible broad reversal cluster")
    elif any(not r.get('error') and r['ind'].get('climax') == 'buying' for r in rows):
        bclim = [r['ticker'] for r in rows if not r.get('error') and r['ind'].get('climax') == 'buying']
        lines.append(f"- Buying climaxes: {', '.join(bclim)} — distribution risk")
    lines.append('')
    lines.append('## Run metadata')
    lines.append('')
    lines.append(f"- Run timestamp: {run_dt_et.isoformat()} ET")
    lines.append(f"- Tickers scanned: {tickers_scanned}")
    lines.append(f"- Last bar date (most tickers): {rows[0]['ind']['last_date'] if rows and not rows[0].get('error') else 'n/a'}")

    # ── Ranked HV snapshot (appended) ───────────────────────────────────
    lines.append('')
    lines.append('## Ranked HV Snapshot')
    lines.append('')
    lines.append("Historical Volatility — close-to-close, 10-bar lookback, annualized "
                 "over 252 trading days (×√252). Runs ~17% below TradingView's "
                 "built-in HV, which uses √365. Ranked high → low.")
    lines.append('')
    hv_rows = [r for r in rows if not r.get('error') and r['ind'].get('hv') is not None]
    hv_rows.sort(key=lambda r: -r['ind']['hv'])
    if not hv_rows:
        lines.append('_No HV data._')
    else:
        lines.append('| Rank | Ticker | HV % | Last |')
        lines.append('|------|--------|------|------|')
        for i, r in enumerate(hv_rows, 1):
            ind = r['ind']
            lines.append(f"| {i} | {r['ticker']} | {ind['hv']:.2f} | {ind['last_close']:.2f} |")
        missing = [r['ticker'] for r in rows
                   if not r.get('error') and r['ind'].get('hv') is None]
        if missing:
            lines.append('')
            lines.append(f"_Insufficient bars for HV: {', '.join(missing)}_")

    return '\n'.join(lines) + '\n'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('tickers', nargs='*', help='Symbols to scan')
    ap.add_argument('--watchlist-file', help='File with one ticker per line')
    ap.add_argument('--out-dir', default=str(OBSIDIAN_DIR))
    args = ap.parse_args()

    tickers = list(args.tickers)
    if args.watchlist_file:
        with open(args.watchlist_file) as f:
            tickers += [ln.strip() for ln in f if ln.strip() and not ln.startswith('#')]
    if not tickers:
        print('No tickers provided.', file=sys.stderr)
        sys.exit(2)
    # de-dup, normalize
    tickers = list(dict.fromkeys(t.upper().split(':')[-1] for t in tickers))

    # ET timestamp
    run_utc = datetime.now(timezone.utc)
    # ET = UTC-4 in DST (Mar–Nov), UTC-5 standard. Simple month-based heuristic.
    et_offset = -4 if 3 <= run_utc.month <= 11 else -5
    run_et = (run_utc + timedelta(hours=et_offset)).replace(tzinfo=None)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fname_base = f'VolSigScan_{run_et.strftime("%Y-%m-%d_%H%M")}-ET'
    out_path = out_dir / f'{fname_base}.md'
    suffix = 2
    while out_path.exists():
        out_path = out_dir / f'{fname_base}-{suffix}.md'
        suffix += 1

    print(f'Loading earnings calendar...', file=sys.stderr)
    earnings = get_earnings_calendar()
    print(f'  {len(earnings)} symbols in 3mo calendar', file=sys.stderr)

    print(f'Scanning M&A news (last 14d)...', file=sys.stderr)
    events = get_news_events(tickers, days_back=14)
    print(f'  {len(events)} tickers with M&A news', file=sys.stderr)

    exclusions_path = Path(__file__).resolve().parent / 'exclusions.txt'
    exclusions = load_exclusions(exclusions_path)
    if exclusions:
        print(f'  {len(exclusions)} manual exclusions from {exclusions_path.name}', file=sys.stderr)

    rows = []
    for i, t in enumerate(tickers, 1):
        print(f'[{i}/{len(tickers)}] {t}...', file=sys.stderr, end=' ', flush=True)
        try:
            bars, err = get_daily(t)
            if err or not bars:
                rows.append({'ticker': t, 'error': err or 'no data'})
                print(f'ERR: {err}', file=sys.stderr)
                continue
            ind = compute(bars)
            sc = score(ind)
            rows.append({'ticker': t, 'ind': ind, 'score_obj': sc})
            print(f"{sc['signal']} ({sc['score']:+d})", file=sys.stderr)
        except Exception as e:
            rows.append({'ticker': t, 'error': str(e)})
            print(f'EXCEPTION: {e}', file=sys.stderr)
        time.sleep(0.15)  # ~400/min — comfortably under 600/min cap

    report = render_report(rows, len(tickers), earnings, run_et,
                           events_map=events, exclusions_map=exclusions)
    out_path.write_text(report)
    print(f'\nSaved → {out_path}', file=sys.stderr)


if __name__ == '__main__':
    main()
