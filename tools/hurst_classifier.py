#!/usr/bin/env python3
"""Cascade classifier — fuses Hurst regime detection with Vol Sig timing
into a single ranked shortlist.

Pipeline per ticker:
  1. Pull full daily OHLCV from Alpha Vantage.
  2. Pull 60min intraday for the last N months; aggregate to 2H and 4H.
  3. Compute Hurst exponent (R/S) on closes for 2H, 4H, Daily.
  4. Compute the 6 Vol Sig scouts + composite score (RVOL / VPVR / MFI / OBV
     / CMF / VROC) by reusing vol_sig_scanner.compute()/score().
  5. Apply the slide-6 Hurst label (regime gate).
  6. Apply cascade conviction = hurst_weight × vs_weight and derive a verdict
     ("BPS — full size", "Skip — pre-earnings", "Day-trade only", ...).
  7. Upsert into the extended hurst_readings table.
  8. Write CascadeShortlist_YYYY-MM-DD_HHMM-PT.md to the Obsidian vault.

Earnings calendar + M&A news are pulled once for the whole watchlist.
"""

import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import psycopg2
import requests

# Import the Vol Sig scoring engine.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from vol_sig_scanner import (  # noqa: E402
    compute as vs_compute,
    score as vs_score,
    get_earnings_calendar,
    get_news_events,
    load_exclusions as vs_load_exclusions,
)

ENV_FILE = Path('/Users/herambhathavale/claude-code-folder/.env')
WATCHLIST_FILE = Path('/Users/herambhathavale/claude-code-folder/tools/watchlist.txt')
EXCLUSIONS_FILE = Path('/Users/herambhathavale/claude-code-folder/tools/exclusions.txt')
OBSIDIAN_DIR = Path(
    '/Users/herambhathavale/Library/Mobile Documents/'
    'iCloud~md~obsidian/Documents/Obsidian-Vault-One/T-For-Trading-View'
)
BASE = 'https://www.alphavantage.co/query'

# Daily-rebalanced or otherwise statistically-broken instruments where Hurst
# R/S returns unreliable values. Excluded at the start of the run.
HURST_SKIP = {'TQQQ', 'SQQQ', 'SOXL', 'SOXS', 'TNA', 'TZA', 'SPXL', 'SPXS',
              'UVXY', 'SVXY'}

TREND_TH = 0.58
REVERT_TH = 0.45

# Implied-volatility thresholds (0–1 scale of IV rank / percentile).
IV_VERY_CHEAP = 0.20
IV_CHEAP      = 0.30
IV_RICH       = 0.50
IV_VERY_RICH  = 0.70

# Expected-move / historical-move ratio thresholds. >1 = market overpaying for vol.
EM_HM_OVERPRICED  = 1.30   # premium rich vs realized — sell vol
EM_HM_UNDERPRICED = 0.80   # premium cheap vs realized — buy vol (debit calls/puts)
# Backspread is a specialist tool — requires *strongly* underpriced vol AND a
# catalyst (earnings) to power an explosive move. Without a catalyst, a steady
# trender will land in the backspread's dead-zone (max loss at the long strike).
EM_HM_EXPLOSIVE   = 0.50   # only flip to backspread when ratio < this AND pre_earn

# DTE window for the ATM-IV pick — same horizon as the BPS template (30–60d).
IV_DTE_MIN = 20
IV_DTE_MAX = 55

# Minimum number of iv_snapshots before we trust an IVR. Below this we fall
# back to realized-vol rank as the IV proxy.
IV_SNAPSHOTS_MIN = 30

# Cascade weights — match the slide deck. The product is the conviction.
HURST_WEIGHT = {
    'ALL_TF_TRENDER':    3,
    'SWING_TRENDER':     2,
    'INTRADAY_TRENDER':  1,   # day-trade only, not a swing setup
    'MILD_TREND_LEAN':   1,
    'RANDOM_WALK':       0,
    'MILD_REVERT_LEAN':  1,   # iron condor side
    'INTRADAY_REVERTER': 2,
    'SWING_REVERTER':    2,
    'ALL_TF_REVERTER':   3,
    'REGIME_TRANSITION': 0,
    'INSUFFICIENT_DATA': 0,
}
VS_WEIGHT = {'STRONG': 3, 'MODERATE': 2, 'WEAK': 1, 'NO SETUP': 0}

TRENDER_LABELS = {'ALL_TF_TRENDER', 'SWING_TRENDER', 'INTRADAY_TRENDER',
                  'MILD_TREND_LEAN'}
REVERTER_LABELS = {'MILD_REVERT_LEAN', 'INTRADAY_REVERTER', 'SWING_REVERTER',
                   'ALL_TF_REVERTER'}


# ─── Env / API key ─────────────────────────────────────────────────────────

def load_api_key() -> str:
    if 'ALPHA_VANTAGE_API_KEY' in os.environ:
        return os.environ['ALPHA_VANTAGE_API_KEY']
    m = re.search(r'ALPHA_VANTAGE_API_KEY\s*=\s*"?([A-Za-z0-9]+)"?', ENV_FILE.read_text())
    if not m:
        raise RuntimeError(f'API key not found in {ENV_FILE}')
    return m.group(1)


def load_database_url() -> str:
    if 'DATABASE_URL' in os.environ:
        return os.environ['DATABASE_URL']
    txt = ENV_FILE.read_text() if ENV_FILE.exists() else ''
    m = re.search(r'DATABASE_URL\s*=\s*"?(postgresql://[^\s"]+)"?', txt)
    if m:
        return m.group(1)
    raise RuntimeError('DATABASE_URL not set in env or .env file')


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


# ─── Data fetchers ─────────────────────────────────────────────────────────

def get_daily_full_bars(symbol: str):
    """Pull TIME_SERIES_DAILY full and return list of OHLCV dicts in
    chronological order (compatible with vs_compute())."""
    raw = http_get({
        'function': 'TIME_SERIES_DAILY',
        'symbol': symbol,
        'outputsize': 'full',
        'datatype': 'json',
    })
    j = json.loads(raw)
    if 'Time Series (Daily)' not in j:
        return None, j.get('Note') or j.get('Information') or j.get('Error Message') or raw[:200]
    bars = []
    for d, v in sorted(j['Time Series (Daily)'].items()):
        bars.append({
            'date': d,
            'open': float(v['1. open']),
            'high': float(v['2. high']),
            'low': float(v['3. low']),
            'close': float(v['4. close']),
            'volume': float(v['5. volume']),
        })
    return bars, None


def get_intraday_60min_closes(symbol: str, months_back: int):
    """Return chronological [(timestamp, close), ...] from N months of 60min bars."""
    all_bars: list[tuple[datetime, float]] = []
    today = datetime.now(timezone.utc).date()
    cursor = date(today.year, today.month, 1)
    fetched = 0
    while fetched < months_back:
        month_str = cursor.strftime('%Y-%m')
        raw = http_get({
            'function': 'TIME_SERIES_INTRADAY',
            'symbol': symbol,
            'interval': '60min',
            'outputsize': 'full',
            'month': month_str,
            'datatype': 'json',
        })
        j = json.loads(raw)
        key = 'Time Series (60min)'
        if key in j:
            for ts_str, v in j[key].items():
                ts = datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S')
                all_bars.append((ts, float(v['4. close'])))
        if cursor.month == 1:
            cursor = date(cursor.year - 1, 12, 1)
        else:
            cursor = date(cursor.year, cursor.month - 1, 1)
        fetched += 1
        time.sleep(0.15)
    seen = {}
    for ts, c in all_bars:
        seen[ts] = c
    return sorted(seen.items())


def fetch_atm_iv(symbol: str, spot: float,
                 dte_min: int = IV_DTE_MIN, dte_max: int = IV_DTE_MAX):
    """Pull REALTIME_OPTIONS, find the most-liquid expiration in the DTE
    window, locate the strike closest to spot, return ATM IV (avg of call+put)
    plus context. Returns None when no usable contracts exist."""
    try:
        raw = http_get({
            'function': 'REALTIME_OPTIONS',
            'symbol': symbol,
            'require_greeks': 'true',
        })
        j = json.loads(raw)
    except Exception as e:
        return {'error': str(e)}

    data = j.get('data') or []
    if not data:
        return None

    today = datetime.now().date()
    by_exp = defaultdict(list)
    for c in data:
        try:
            exp = datetime.strptime(c['expiration'], '%Y-%m-%d').date()
            dte = (exp - today).days
            if dte_min <= dte <= dte_max:
                by_exp[(exp, dte)].append(c)
        except (KeyError, ValueError):
            continue

    if not by_exp:
        return None

    # Prefer the expiration with the most contracts (most liquid).
    (best_exp, best_dte), contracts = max(by_exp.items(), key=lambda kv: len(kv[1]))

    # Collect both IV and mark per (strike, side) so we can build a straddle.
    by_strike: dict[float, dict[str, dict[str, float]]] = defaultdict(lambda: {'call': {}, 'put': {}})
    for c in contracts:
        try:
            k = float(c['strike'])
            iv = float(c['implied_volatility'])
            t = c.get('type', '')
            if iv <= 0 or t not in ('call', 'put'):
                continue
            entry: dict[str, float] = {'iv': iv}
            # Mark first, fall back to (bid+ask)/2.
            try:
                m = float(c.get('mark', 0))
            except (TypeError, ValueError):
                m = 0
            if m <= 0:
                try:
                    b = float(c.get('bid', 0)); a = float(c.get('ask', 0))
                    if b > 0 and a > 0:
                        m = (a + b) / 2
                except (TypeError, ValueError):
                    pass
            if m > 0:
                entry['mark'] = m
            by_strike[k][t] = entry
        except (KeyError, ValueError):
            continue

    if not by_strike:
        return None

    atm_strike = min(by_strike.keys(), key=lambda s: abs(s - spot))
    sides = by_strike[atm_strike]
    ivs = [side['iv'] for side in sides.values() if side and 'iv' in side]
    if not ivs:
        return None
    atm_iv = sum(ivs) / len(ivs)

    call_mark = sides.get('call', {}).get('mark')
    put_mark  = sides.get('put', {}).get('mark')
    straddle_mid = (call_mark + put_mark) if (call_mark and put_mark) else None

    return {
        'atm_iv': float(atm_iv),
        'atm_strike': float(atm_strike),
        'dte': int(best_dte),
        'expiration': best_exp,
        'spot': float(spot),
        'call_mark': float(call_mark) if call_mark else None,
        'put_mark':  float(put_mark)  if put_mark  else None,
        'straddle_mid': float(straddle_mid) if straddle_mid else None,
    }


def realized_vol_rank(closes, window: int = 20, lookback: int = 252):
    """Rank today's N-day realized vol vs the trailing year. Used as an IV-rank
    proxy on first runs before iv_snapshots history accumulates."""
    arr = np.asarray(closes, dtype=float)
    if arr.size < window + lookback + 2:
        return None
    log_ret = np.diff(np.log(arr))
    if len(log_ret) < window + lookback:
        return None
    # Rolling annualised std of log returns.
    rv = np.array([log_ret[i - window:i].std(ddof=0) for i in range(window, len(log_ret) + 1)])
    rv = rv * np.sqrt(252)
    recent = rv[-lookback:]
    cur = float(recent[-1])
    lo, hi = float(recent.min()), float(recent.max())
    if hi <= lo:
        return None
    return (cur - lo) / (hi - lo)


def iv_rank_from_snapshots(conn, ticker: str, lookback_days: int = 252):
    """Compute true IV rank from iv_snapshots history. Returns (rank, percentile, n_days)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT atm_iv FROM iv_snapshots "
            "WHERE ticker = %s AND atm_iv IS NOT NULL "
            "  AND snap_date >= CURRENT_DATE - %s::int "
            "ORDER BY snap_date",
            (ticker, lookback_days),
        )
        ivs = [float(r[0]) for r in cur.fetchall()]
    n = len(ivs)
    if n < IV_SNAPSHOTS_MIN:
        return None, None, n
    cur_iv = ivs[-1]
    lo, hi = min(ivs), max(ivs)
    rank = (cur_iv - lo) / (hi - lo) if hi > lo else None
    pct = sum(1 for v in ivs if v <= cur_iv) / n
    return rank, pct, n


def upsert_iv_snapshot(conn, ticker: str, snap_date, atm_data: dict | None):
    if not atm_data or 'atm_iv' not in atm_data:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO iv_snapshots
                (ticker, snap_date, atm_iv, atm_strike, dte, spot, expiration,
                 call_mark, put_mark, straddle_mid)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ticker, snap_date) DO UPDATE SET
                atm_iv       = EXCLUDED.atm_iv,
                atm_strike   = EXCLUDED.atm_strike,
                dte          = EXCLUDED.dte,
                spot         = EXCLUDED.spot,
                expiration   = EXCLUDED.expiration,
                call_mark    = EXCLUDED.call_mark,
                put_mark     = EXCLUDED.put_mark,
                straddle_mid = EXCLUDED.straddle_mid
            """,
            (ticker, snap_date, atm_data['atm_iv'], atm_data['atm_strike'],
             atm_data['dte'], atm_data['spot'], atm_data['expiration'],
             atm_data.get('call_mark'), atm_data.get('put_mark'),
             atm_data.get('straddle_mid')),
        )
    conn.commit()


def expected_move(atm_data: dict | None):
    """Return (em_pct, em_dollars, source) — expected 1-sigma move over DTE.
    Prefers true straddle mid (incorporates skew/smile) over IV-derived."""
    if not atm_data:
        return None, None, None
    spot = atm_data.get('spot')
    if not spot or spot <= 0:
        return None, None, None
    if atm_data.get('straddle_mid') is not None:
        em_d = float(atm_data['straddle_mid'])
        return em_d / spot, em_d, 'STRADDLE_MID'
    iv = atm_data.get('atm_iv')
    dte = atm_data.get('dte')
    if iv and dte:
        em_pct = float(iv) * np.sqrt(float(dte) / 365.0)
        return em_pct, em_pct * spot, 'IV_DERIVED'
    return None, None, None


def historical_move(closes, dte: int, lookback: int = 252):
    """Typical N-day realized move (1 stdev, as fraction of price) over the
    trailing year. Computed from N-day log-return windows."""
    arr = np.asarray(closes, dtype=float)
    if arr.size < dte + lookback + 1:
        return None
    log_ret = np.diff(np.log(arr))
    n = len(log_ret)
    if n < dte + lookback:
        return None
    # Rolling N-day sum of log returns = log of N-day price ratio.
    cum = np.cumsum(np.insert(log_ret, 0, 0.0))
    n_day_log = cum[dte:] - cum[:-dte]
    recent = n_day_log[-lookback:]
    sigma = float(np.std(recent, ddof=0))
    return float(np.expm1(sigma))  # exp(sigma) - 1 ≈ fractional move


def aggregate_to_n_hour(bars_60m, n_hours: int):
    """Bucket 60min bars by trading day, then group every N within a day."""
    rm = [(ts, c) for ts, c in bars_60m if 9 <= ts.hour <= 16]
    if not rm:
        return []
    by_day = defaultdict(list)
    for ts, c in rm:
        by_day[ts.date()].append((ts, c))
    closes = []
    for day in sorted(by_day.keys()):
        day_bars = by_day[day]
        for i in range(0, len(day_bars), n_hours):
            block = day_bars[i:i + n_hours]
            if block:
                closes.append(block[-1][1])
    return closes


# ─── Hurst calculation ─────────────────────────────────────────────────────

def hurst_rs(series, min_lag: int = 8, max_lag: int | None = None,
             num_lags: int = 15):
    """Rescaled-range Hurst exponent via log-log slope of R/S vs lag."""
    arr = np.asarray(series, dtype=float)
    if arr.size < 50:
        return None
    log_ret = np.diff(np.log(arr))
    n = len(log_ret)
    if max_lag is None:
        max_lag = n // 2
    if max_lag <= min_lag:
        return None
    lags = np.unique(np.geomspace(min_lag, max_lag, num=num_lags).astype(int))
    pairs = []
    for lag in lags:
        if lag < 4 or lag > n // 2:
            continue
        windows = n // lag
        rs_vals = []
        for w in range(windows):
            seg = log_ret[w * lag:(w + 1) * lag]
            mean = seg.mean()
            adj = seg - mean
            cum = np.cumsum(adj)
            R = cum.max() - cum.min()
            S = seg.std(ddof=0)
            if S > 0 and R > 0:
                rs_vals.append(R / S)
        if len(rs_vals) >= 2:
            pairs.append((int(lag), float(np.mean(rs_vals))))
    if len(pairs) < 4:
        return None
    xs = np.log(np.array([p[0] for p in pairs]))
    ys = np.log(np.array([p[1] for p in pairs]))
    slope, _ = np.polyfit(xs, ys, 1)
    return float(slope)


def regime_of(h):
    if h is None: return None
    if h > TREND_TH: return 'TREND'
    if h < REVERT_TH: return 'REVERT'
    return 'NEUTRAL'


def hurst_label(h_2h, h_4h, h_daily):
    r2, r4, rd = regime_of(h_2h), regime_of(h_4h), regime_of(h_daily)
    regs = [r for r in (rd, r4, r2) if r is not None]
    if not regs:
        return 'INSUFFICIENT_DATA', r2, r4, rd
    t = regs.count('TREND'); rev = regs.count('REVERT')
    if len(regs) == 3 and t == 3:
        return 'ALL_TF_TRENDER', r2, r4, rd
    if len(regs) == 3 and rev == 3:
        return 'ALL_TF_REVERTER', r2, r4, rd
    if t == 0 and rev == 0:
        return 'RANDOM_WALK', r2, r4, rd
    if t > 0 and rev > 0:
        return 'REGIME_TRANSITION', r2, r4, rd
    if rd == 'TREND' and r4 == 'TREND' and r2 == 'NEUTRAL':
        return 'SWING_TRENDER', r2, r4, rd
    if r4 == 'TREND' and r2 == 'TREND' and rd == 'NEUTRAL':
        return 'INTRADAY_TRENDER', r2, r4, rd
    if rd == 'REVERT' and r4 == 'REVERT' and r2 == 'NEUTRAL':
        return 'SWING_REVERTER', r2, r4, rd
    if r4 == 'REVERT' and r2 == 'REVERT' and rd == 'NEUTRAL':
        return 'INTRADAY_REVERTER', r2, r4, rd
    if t >= 1:
        return 'MILD_TREND_LEAN', r2, r4, rd
    return 'MILD_REVERT_LEAN', r2, r4, rd


# ─── Cascade verdict ───────────────────────────────────────────────────────

def cascade_verdict(label: str, vs_signal: str, vs_flow_block: bool,
                    pre_earn: bool, ma_event: bool,
                    iv_value: float | None = None,
                    iv_source: str | None = None,
                    em_hm_ratio: float | None = None,
                    em_pct: float | None = None):
    """Return (verdict_str, conviction_int).

    Phase 2 adds em_hm_ratio (expected-move / historical-move) and em_pct
    (expected 1-sigma move as fraction of spot). Together they let us:
      - Confirm short-vol when premium is overpaid vs realized (ratio > 1.3)
      - Confirm long-vol when premium is underpriced (ratio < 0.8)
      - Surface expected-move dollars in the verdict for strike sizing
    """
    if ma_event:
        return 'SKIP — M&A event', 0
    if label == 'INSUFFICIENT_DATA':
        return 'SKIP — no data', 0

    h_w = HURST_WEIGHT.get(label, 0)
    v_w = VS_WEIGHT.get(vs_signal, 0)
    conv = h_w * v_w

    em_tag = f' · EM ±{em_pct*100:.1f}%' if em_pct is not None else ''
    em_overpriced  = em_hm_ratio is not None and em_hm_ratio > EM_HM_OVERPRICED
    em_underpriced = em_hm_ratio is not None and em_hm_ratio < EM_HM_UNDERPRICED
    em_explosive   = em_hm_ratio is not None and em_hm_ratio < EM_HM_EXPLOSIVE

    # ── PRE-EARNINGS BRANCH ─────────────────────────────────────────────
    # Standing rule: earnings hard stop for short-premium and directional
    # holdings. But pre-earnings + strongly underpriced vol IS the setup for
    # long-vol catalyst plays (backspread / long straddle) — you enter to
    # capture IV runup and close before the announcement.
    if pre_earn:
        if (label in TRENDER_LABELS and label != 'INTRADAY_TRENDER'
                and not vs_flow_block
                and vs_signal in ('STRONG', 'MODERATE')
                and em_explosive):
            return (f'CALL BACKSPREAD — pre-earnings + underpriced vol ({em_hm_ratio:.2f}×) '
                    f'· close before announcement{em_tag}', conv + 3)
        if em_underpriced and (label == 'REGIME_TRANSITION' or label in REVERTER_LABELS):
            return (f'LONG STRADDLE — pre-earnings + cheap vol '
                    f'· close before announcement{em_tag}', 5)
        # Default earnings hard stop for everything else.
        return 'SKIP — pre-earnings', 0

    # Regime transition: cheap IV + underpriced vol = long straddle.
    if label == 'REGIME_TRANSITION':
        if (iv_value is not None and iv_value < IV_VERY_CHEAP) or em_underpriced:
            return f'LONG STRADDLE — transition + cheap vol{em_tag}', 5
        return 'WAIT — regime in transition', 0

    if label == 'RANDOM_WALK':
        # Random walk + price near POC + overpriced vol = wide iron condor.
        # Phase 2 promotes this from blanket SKIP when premium is actually rich.
        if em_overpriced and iv_value is not None and iv_value > IV_RICH:
            return f'ALBATROSS — random + rich premium ({em_hm_ratio:.2f}× hist){em_tag}', 2
        return 'SKIP — no Hurst edge', 0

    # ── Reverter branch — short-vol / iron-condor family ──────────────────
    if label in REVERTER_LABELS:
        if iv_value is None and em_hm_ratio is None:
            return 'WATCH — iron condor candidate (no IV signal)', h_w
        rich   = (iv_value is not None and iv_value > IV_RICH) or em_overpriced
        v_rich = (iv_value is not None and iv_value > IV_VERY_RICH) or (em_hm_ratio is not None and em_hm_ratio > 1.5)
        cheap  = (iv_value is not None and iv_value < IV_CHEAP) or em_underpriced
        if v_rich:
            ratio = f' ({em_hm_ratio:.2f}× hist)' if em_hm_ratio is not None else ''
            return f'IRON CONDOR — reverter + very rich premium{ratio}{em_tag}', h_w * 3
        if rich:
            ratio = f' ({em_hm_ratio:.2f}× hist)' if em_hm_ratio is not None else ''
            return f'IRON CONDOR — reverter + rich premium{ratio}{em_tag}', h_w * 2
        if cheap:
            return f'LONG STRANGLE — reverter + cheap premium{em_tag}', h_w
        return f'WATCH — reverter, IV mid-range{em_tag}', h_w

    # ── Trender branch ────────────────────────────────────────────────────
    if vs_flow_block:
        return 'SKIP — VS flow disagrees', 0

    if label == 'INTRADAY_TRENDER':
        if vs_signal in ('STRONG', 'MODERATE'):
            return f'DAY-TRADE only — no swing BPS{em_tag}', conv
        return 'WATCH — intraday trender, no signal yet', conv

    # Jade Lizard — mild bullish + very rich premium.
    if (label in ('MILD_TREND_LEAN', 'SWING_TRENDER')
            and ((iv_value is not None and iv_value > IV_VERY_RICH) or em_overpriced)
            and vs_signal in ('STRONG', 'MODERATE')):
        return f'JADE LIZARD — mild trender + very rich premium{em_tag}', conv + 2

    # Cheap-vol path — default to defined-risk debit plays. Backspread is NOT
    # used here: without a catalyst, a steady trender lands in the backspread's
    # dead zone (max loss at the long strike). Backspread only fires on the
    # pre-earnings branch above, where a binary event can drive the explosive
    # move the structure needs.
    cheap_vol = (iv_value is not None and iv_value < IV_CHEAP) or em_underpriced
    if cheap_vol and vs_signal in ('STRONG', 'MODERATE'):
        if h_w >= 2:
            return f'LONG CALL — trender + cheap vol{em_tag}', conv + 1
        return f'BULL CALL SPREAD — mild trender + cheap vol{em_tag}', conv

    # Default trender path: BPS family.
    if vs_signal == 'STRONG' and h_w >= 3:
        return f'BPS — full size ⭐{em_tag}', conv
    if vs_signal == 'STRONG' and h_w >= 2:
        return f'BPS — full size{em_tag}', conv
    if vs_signal == 'STRONG':
        return f'BPS — reduced size{em_tag}', conv
    if vs_signal == 'MODERATE' and h_w >= 2:
        return f'BPS — moderate size{em_tag}', conv
    if vs_signal == 'MODERATE':
        return f'BPS — small size{em_tag}', conv
    if vs_signal == 'WEAK':
        return f'WAIT — VS weak, regime OK{em_tag}', conv
    return 'WAIT — no VS signal yet', conv


# ─── Watchlist & exclusions ────────────────────────────────────────────────

def load_watchlist(path: Path) -> list[str]:
    out = []
    for ln in path.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln.startswith('#'):
            continue
        out.append(ln.upper().split(':')[-1])
    return list(dict.fromkeys(out))


# ─── DB schema + upsert ────────────────────────────────────────────────────

DDL = """
CREATE TABLE IF NOT EXISTS hurst_readings (
    id              BIGSERIAL PRIMARY KEY,
    ticker          TEXT        NOT NULL,
    run_ts          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    as_of_date      DATE        NOT NULL,
    h_2h            DOUBLE PRECISION,
    h_4h            DOUBLE PRECISION,
    h_daily         DOUBLE PRECISION,
    regime_2h       TEXT,
    regime_4h       TEXT,
    regime_daily    TEXT,
    label           TEXT        NOT NULL,
    bars_2h         INTEGER,
    bars_4h         INTEGER,
    bars_daily      INTEGER,
    notes           TEXT,
    UNIQUE (ticker, as_of_date)
);
ALTER TABLE hurst_readings
    ADD COLUMN IF NOT EXISTS last_close          DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS rvol                DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS mfi                 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS obv_trend           TEXT,
    ADD COLUMN IF NOT EXISTS obv_bear_div        BOOLEAN,
    ADD COLUMN IF NOT EXISTS cmf                 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS vroc                DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS vroc_climax         TEXT,
    ADD COLUMN IF NOT EXISTS poc                 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS vah                 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS val                 DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS vs_score            INTEGER,
    ADD COLUMN IF NOT EXISTS vs_signal           TEXT,
    ADD COLUMN IF NOT EXISTS vs_flow_block       BOOLEAN,
    ADD COLUMN IF NOT EXISTS earnings_date       DATE,
    ADD COLUMN IF NOT EXISTS pre_earnings        BOOLEAN,
    ADD COLUMN IF NOT EXISTS ma_event_flag       BOOLEAN,
    ADD COLUMN IF NOT EXISTS cascade_conviction  INTEGER,
    ADD COLUMN IF NOT EXISTS cascade_verdict     TEXT,
    ADD COLUMN IF NOT EXISTS strategy_hint       TEXT,
    ADD COLUMN IF NOT EXISTS iv_today            DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS iv_rank             DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS iv_percentile       DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS realized_vol_rank   DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS iv_source           TEXT,
    ADD COLUMN IF NOT EXISTS iv_snapshot_days    INTEGER;
CREATE TABLE IF NOT EXISTS iv_snapshots (
    id          BIGSERIAL PRIMARY KEY,
    ticker      TEXT NOT NULL,
    snap_date   DATE NOT NULL,
    atm_iv      DOUBLE PRECISION,
    atm_strike  DOUBLE PRECISION,
    dte         INTEGER,
    spot        DOUBLE PRECISION,
    expiration  DATE,
    UNIQUE (ticker, snap_date)
);
CREATE INDEX IF NOT EXISTS idx_hurst_ticker         ON hurst_readings (ticker);
CREATE INDEX IF NOT EXISTS idx_hurst_label          ON hurst_readings (label);
CREATE INDEX IF NOT EXISTS idx_hurst_as_of          ON hurst_readings (as_of_date DESC);
CREATE INDEX IF NOT EXISTS idx_cascade_conviction   ON hurst_readings (cascade_conviction DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_vs_signal            ON hurst_readings (vs_signal);
CREATE INDEX IF NOT EXISTS idx_iv_snap_ticker_date  ON iv_snapshots (ticker, snap_date DESC);
CREATE INDEX IF NOT EXISTS idx_iv_rank              ON hurst_readings (iv_rank DESC NULLS LAST);
"""


def ensure_schema(conn):
    with conn.cursor() as cur:
        cur.execute(DDL)
    conn.commit()


UPSERT_SQL = """
INSERT INTO hurst_readings
    (ticker, as_of_date,
     h_2h, h_4h, h_daily, regime_2h, regime_4h, regime_daily, label,
     bars_2h, bars_4h, bars_daily, notes,
     last_close, rvol, mfi, obv_trend, obv_bear_div, cmf, vroc, vroc_climax,
     poc, vah, val,
     vs_score, vs_signal, vs_flow_block,
     earnings_date, pre_earnings, ma_event_flag,
     cascade_conviction, cascade_verdict, strategy_hint,
     iv_today, iv_rank, iv_percentile, realized_vol_rank, iv_source, iv_snapshot_days,
     expected_move_pct, expected_move_dollars, expected_move_source,
     historical_move_pct, em_hm_ratio)
VALUES
    (%(ticker)s, %(as_of_date)s,
     %(h_2h)s, %(h_4h)s, %(h_daily)s, %(regime_2h)s, %(regime_4h)s, %(regime_daily)s, %(label)s,
     %(bars_2h)s, %(bars_4h)s, %(bars_daily)s, %(notes)s,
     %(last_close)s, %(rvol)s, %(mfi)s, %(obv_trend)s, %(obv_bear_div)s, %(cmf)s, %(vroc)s, %(vroc_climax)s,
     %(poc)s, %(vah)s, %(val)s,
     %(vs_score)s, %(vs_signal)s, %(vs_flow_block)s,
     %(earnings_date)s, %(pre_earnings)s, %(ma_event_flag)s,
     %(cascade_conviction)s, %(cascade_verdict)s, %(strategy_hint)s,
     %(iv_today)s, %(iv_rank)s, %(iv_percentile)s, %(realized_vol_rank)s, %(iv_source)s, %(iv_snapshot_days)s,
     %(expected_move_pct)s, %(expected_move_dollars)s, %(expected_move_source)s,
     %(historical_move_pct)s, %(em_hm_ratio)s)
ON CONFLICT (ticker, as_of_date) DO UPDATE SET
    run_ts             = NOW(),
    h_2h               = EXCLUDED.h_2h,
    h_4h               = EXCLUDED.h_4h,
    h_daily            = EXCLUDED.h_daily,
    regime_2h          = EXCLUDED.regime_2h,
    regime_4h          = EXCLUDED.regime_4h,
    regime_daily       = EXCLUDED.regime_daily,
    label              = EXCLUDED.label,
    bars_2h            = EXCLUDED.bars_2h,
    bars_4h            = EXCLUDED.bars_4h,
    bars_daily         = EXCLUDED.bars_daily,
    notes              = EXCLUDED.notes,
    last_close         = EXCLUDED.last_close,
    rvol               = EXCLUDED.rvol,
    mfi                = EXCLUDED.mfi,
    obv_trend          = EXCLUDED.obv_trend,
    obv_bear_div       = EXCLUDED.obv_bear_div,
    cmf                = EXCLUDED.cmf,
    vroc               = EXCLUDED.vroc,
    vroc_climax        = EXCLUDED.vroc_climax,
    poc                = EXCLUDED.poc,
    vah                = EXCLUDED.vah,
    val                = EXCLUDED.val,
    vs_score           = EXCLUDED.vs_score,
    vs_signal          = EXCLUDED.vs_signal,
    vs_flow_block      = EXCLUDED.vs_flow_block,
    earnings_date      = EXCLUDED.earnings_date,
    pre_earnings       = EXCLUDED.pre_earnings,
    ma_event_flag      = EXCLUDED.ma_event_flag,
    cascade_conviction = EXCLUDED.cascade_conviction,
    cascade_verdict    = EXCLUDED.cascade_verdict,
    strategy_hint      = EXCLUDED.strategy_hint,
    iv_today           = EXCLUDED.iv_today,
    iv_rank            = EXCLUDED.iv_rank,
    iv_percentile      = EXCLUDED.iv_percentile,
    realized_vol_rank  = EXCLUDED.realized_vol_rank,
    iv_source          = EXCLUDED.iv_source,
    iv_snapshot_days   = EXCLUDED.iv_snapshot_days,
    expected_move_pct      = EXCLUDED.expected_move_pct,
    expected_move_dollars  = EXCLUDED.expected_move_dollars,
    expected_move_source   = EXCLUDED.expected_move_source,
    historical_move_pct    = EXCLUDED.historical_move_pct,
    em_hm_ratio            = EXCLUDED.em_hm_ratio
"""


def upsert_row(conn, row):
    with conn.cursor() as cur:
        cur.execute(UPSERT_SQL, row)
    conn.commit()


# ─── Markdown renderer ─────────────────────────────────────────────────────

def emoji_regime(r):
    return {'TREND': '🟢', 'REVERT': '🔴', 'NEUTRAL': '⚪'}.get(r or '', '·')


def fmt_h(h):
    return f"{h:.3f}" if h is not None else 'n/a'


STRATEGY_HINTS = {
    'ALL_TF_TRENDER':     '🟢🟢 BPS family — high conviction',
    'SWING_TRENDER':      '🟢 BPS family',
    'INTRADAY_TRENDER':   '🟢 Day-trade only',
    'MILD_TREND_LEAN':    '🟢 Mild trend bias',
    'RANDOM_WALK':        '⚪ Skip — no Hurst edge',
    'MILD_REVERT_LEAN':   '🟠 Iron condor — mild',
    'SWING_REVERTER':     '🔴 Iron condor / strangle',
    'INTRADAY_REVERTER':  '🔴 Range trades — intraday',
    'ALL_TF_REVERTER':    '🔴🔴 Iron condor — high conviction',
    'REGIME_TRANSITION':  '⚠️ Wait — regime changing',
    'INSUFFICIENT_DATA':  '— not enough bars',
}


def render_report(rows, run_dt, hurst_length, intraday_months):
    counts = defaultdict(int)
    for r in rows:
        counts[r['label']] += 1
    verdicts = defaultdict(int)
    for r in rows:
        v = (r.get('cascade_verdict') or '').split(' —')[0].strip()
        verdicts[v] += 1

    lines = []
    lines.append('---')
    lines.append(f'date: {run_dt.strftime("%Y-%m-%d")}')
    lines.append(f'scan_time_pt: "{run_dt.strftime("%H:%M")}"')
    lines.append(f'tickers_scanned: {len(rows)}')
    for lbl in ('ALL_TF_TRENDER', 'SWING_TRENDER', 'INTRADAY_TRENDER',
                'ALL_TF_REVERTER', 'REGIME_TRANSITION', 'RANDOM_WALK',
                'INSUFFICIENT_DATA'):
        lines.append(f'{lbl.lower()}_count: {counts.get(lbl, 0)}')
    def _vc(needle): return sum(1 for r in rows if needle in (r.get('cascade_verdict') or '').lower())
    lines.append(f'bps_candidates: {_vc("bps")}')
    lines.append(f'ic_candidates: {_vc("iron condor")}')
    lines.append(f'long_call_candidates: {_vc("long call")}')
    lines.append(f'jade_lizard_candidates: {_vc("jade lizard")}')
    lines.append(f'long_straddle_candidates: {_vc("long straddle")}')
    lines.append(f'long_strangle_candidates: {_vc("long strangle")}')
    lines.append(f'backspread_candidates: {_vc("backspread")}')
    lines.append(f'albatross_candidates: {_vc("albatross")}')
    lines.append(f'hurst_length: {hurst_length}')
    lines.append(f'intraday_months: {intraday_months}')
    lines.append('tags: [cascade, hurst, vol-sig, daily-scan]')
    lines.append('---')
    lines.append('')
    lines.append(f'# Cascade Shortlist — {run_dt.strftime("%Y-%m-%d %H:%M")} PT')
    lines.append('')
    lines.append('Hurst (regime gate) ✕ Vol Sig (timing trigger). '
                 f'Hurst R/S length {hurst_length} bars/TF, {intraday_months} months '
                 'of 60min intraday for 2H/4H aggregation. '
                 f'Regimes: H>{TREND_TH} trend, H<{REVERT_TH} revert. '
                 'Conviction = hurst_weight × vs_weight.')
    lines.append('')

    # ─── TOP CONVICTION SHORTLIST ─────────────────────────────────────────
    actionable = [r for r in rows
                  if r.get('cascade_conviction') is not None
                  and r['cascade_conviction'] > 0
                  and 'SKIP' not in (r.get('cascade_verdict') or '')]
    actionable.sort(key=lambda r: -r['cascade_conviction'])

    lines.append('## 🎯 Top Conviction Shortlist')
    lines.append('')
    if not actionable:
        lines.append('_No actionable setups today._')
    else:
        lines.append('| Rank | Ticker | Conv | Verdict | Hurst | VS | IV | EM | HM | EM/HM |')
        lines.append('|---:|---|---:|---|---|---|---|---|---|---:|')
        for i, r in enumerate(actionable[:25], 1):
            iv_cell = '—'
            if r.get('iv_rank') is not None:
                iv_cell = f"{r['iv_rank']:.2f} IVR"
            elif r.get('realized_vol_rank') is not None:
                iv_cell = f"{r['realized_vol_rank']:.2f} RVR*"
            em_cell = f"{r['expected_move_pct']*100:.1f}%" if r.get('expected_move_pct') is not None else '—'
            hm_cell = f"{r['historical_move_pct']*100:.1f}%" if r.get('historical_move_pct') is not None else '—'
            ratio_cell = f"{r['em_hm_ratio']:.2f}×" if r.get('em_hm_ratio') is not None else '—'
            lines.append(
                f"| {i} | **{r['ticker']}** | {r['cascade_conviction']} | "
                f"{r['cascade_verdict']} | {r['label']} | "
                f"{r.get('vs_signal') or '—'} | {iv_cell} | {em_cell} | {hm_cell} | {ratio_cell} |"
            )
        lines.append('')
        lines.append('*RVR = realized-vol rank, used as IV proxy until iv_snapshots history accumulates (≥30 days). '
                     'EM = expected 1-σ move from ATM straddle. HM = typical realized move over the same window. '
                     'EM/HM > 1.3 = market overpaying for vol; EM/HM < 0.8 = market underpricing it.*')
    lines.append('')

    # ─── BPS candidates (full detail) ─────────────────────────────────────
    bps = [r for r in actionable if 'BPS' in (r.get('cascade_verdict') or '')]
    if bps:
        lines.append('## Bull Put Spread Candidates (detailed)')
        lines.append('')
        for r in bps:
            lines.append(f"### {r['ticker']} — conviction {r['cascade_conviction']} — {r['cascade_verdict']}")
            poc = f"{r['poc']:.2f}" if r.get('poc') is not None else 'n/a'
            vah = f"{r['vah']:.2f}" if r.get('vah') is not None else 'n/a'
            val = f"{r['val']:.2f}" if r.get('val') is not None else 'n/a'
            lc  = f"{r['last_close']:.2f}" if r.get('last_close') is not None else 'n/a'
            lines.append(f"- Last close: **{lc}** · Hurst label: **{r['label']}** "
                         f"(D {fmt_h(r['h_daily'])}, 4H {fmt_h(r['h_4h'])}, 2H {fmt_h(r['h_2h'])})")
            lines.append(f"- Vol Sig: **{r.get('vs_signal') or '—'}** "
                         f"(score {r.get('vs_score', 0):+d}) · "
                         f"RVOL {r.get('rvol') or 0:.2f}× · MFI {r.get('mfi') or 0:.1f} · "
                         f"OBV {r.get('obv_trend') or '—'} · "
                         f"CMF {r.get('cmf') or 0:+.2f}")
            lines.append(f"- VPVR levels: POC **{poc}** · VAH {vah} · VAL **{val}**")
            ed = r.get('earnings_date')
            if ed:
                lines.append(f"- Next earnings: {ed.isoformat() if hasattr(ed,'isoformat') else ed}")
            if r.get('expected_move_pct') is not None:
                em_d = r.get('expected_move_dollars') or 0
                em_pct = r['expected_move_pct'] * 100
                hm_pct = (r.get('historical_move_pct') or 0) * 100
                ratio = r.get('em_hm_ratio')
                ratio_str = f" ({ratio:.2f}× hist)" if ratio is not None else ''
                lines.append(f"- **Expected move:** ±${em_d:.2f} (±{em_pct:.1f}%) · "
                             f"Historical: ±{hm_pct:.1f}%{ratio_str}")
            if r.get('val') is not None and r.get('poc') is not None:
                lines.append(f"- **Trade idea:** bull put spread, short strike near VAL **{val}**, "
                             f"target POC **{poc}**; 50% GTC close per standing rules.")
            lines.append('')

    # ─── Iron-condor watch list ───────────────────────────────────────────
    ic = [r for r in actionable if 'iron condor' in (r.get('cascade_verdict') or '').lower()]
    if ic:
        lines.append('## Iron Condor Watch List')
        lines.append('')
        lines.append('Hurst flags these as reverters. Run an IV-rank check before entering — '
                     'iron condors only pay when IV is rich.')
        lines.append('')
        for r in ic:
            lc = f"{r['last_close']:.2f}" if r.get('last_close') is not None else 'n/a'
            lines.append(f"- **{r['ticker']}** — {r['label']} (D {fmt_h(r['h_daily'])}, "
                         f"4H {fmt_h(r['h_4h'])}, 2H {fmt_h(r['h_2h'])}) — last {lc}")
        lines.append('')

    # ─── Buckets (by label) ───────────────────────────────────────────────
    lines.append('## Buckets (by Hurst label)')
    lines.append('')
    order = ['ALL_TF_TRENDER', 'SWING_TRENDER', 'INTRADAY_TRENDER',
             'MILD_TREND_LEAN', 'RANDOM_WALK', 'MILD_REVERT_LEAN',
             'SWING_REVERTER', 'INTRADAY_REVERTER', 'ALL_TF_REVERTER',
             'REGIME_TRANSITION', 'INSUFFICIENT_DATA']
    by_label = defaultdict(list)
    for r in rows:
        by_label[r['label']].append(r)
    for lbl in order:
        if not by_label.get(lbl):
            continue
        lines.append(f'### {lbl} — {STRATEGY_HINTS[lbl]} ({len(by_label[lbl])})')
        lines.append('')
        for r in sorted(by_label[lbl], key=lambda x: x['ticker']):
            tags = []
            if r.get('h_daily') is not None: tags.append(f"D {r['h_daily']:.3f}")
            if r.get('h_4h')    is not None: tags.append(f"4H {r['h_4h']:.3f}")
            if r.get('h_2h')    is not None: tags.append(f"2H {r['h_2h']:.3f}")
            vs = f"VS {r.get('vs_signal') or '—'} ({r.get('vs_score', 0):+d})" if r.get('vs_score') is not None else 'VS —'
            extra = ''
            if r.get('pre_earnings'): extra += ' ⚠ pre-earn'
            if r.get('ma_event_flag'): extra += ' ⛔ M&A'
            lines.append(f"- **{r['ticker']}** — {' · '.join(tags)} — {vs}{extra}")
        lines.append('')

    # ─── Strategy-family summary ──────────────────────────────────────────
    family_counts = defaultdict(int)
    for r in rows:
        v = (r.get('cascade_verdict') or '').upper()
        if v.startswith('BPS'):                  family_counts['BPS (bull put spread)'] += 1
        elif 'IRON CONDOR' in v:                 family_counts['Iron Condor'] += 1
        elif v.startswith('LONG CALL'):          family_counts['Long Call (debit)'] += 1
        elif v.startswith('BULL CALL SPREAD'):   family_counts['Bull Call Spread (debit)'] += 1
        elif 'JADE LIZARD' in v:                 family_counts['Jade Lizard'] += 1
        elif 'LONG STRADDLE' in v:               family_counts['Long Straddle'] += 1
        elif 'LONG STRANGLE' in v:               family_counts['Long Strangle (counter-bet)'] += 1
        elif 'BACKSPREAD' in v:                  family_counts['Call/Put Backspread'] += 1
        elif 'ALBATROSS' in v:                   family_counts['Albatross'] += 1
        elif v.startswith('DAY-TRADE'):          family_counts['Day-trade only'] += 1
        elif v.startswith('SKIP'):               family_counts['Skip'] += 1
        elif v.startswith('WAIT') or v.startswith('WATCH'): family_counts['Wait / Watch'] += 1
        else:                                    family_counts['Other'] += 1
    lines.append('## Strategy-Family Counts')
    lines.append('')
    lines.append('| Family | Count |')
    lines.append('|---|---:|')
    for fam, n in sorted(family_counts.items(), key=lambda kv: -kv[1]):
        lines.append(f'| {fam} | {n} |')
    lines.append('')

    # ─── Master table ─────────────────────────────────────────────────────
    lines.append('## Master Table')
    lines.append('')
    lines.append('| Ticker | 2H | 4H | Daily | Label | VS | Score | IV | Conv | Verdict |')
    lines.append('|---|---|---|---|---|---|---:|---|---:|---|')
    for r in sorted(rows, key=lambda x: (-(x.get('cascade_conviction') or -1), x['label'], x['ticker'])):
        cell_2h = f"{emoji_regime(r.get('regime_2h'))} {fmt_h(r.get('h_2h'))}"
        cell_4h = f"{emoji_regime(r.get('regime_4h'))} {fmt_h(r.get('h_4h'))}"
        cell_d  = f"{emoji_regime(r.get('regime_daily'))} {fmt_h(r.get('h_daily'))}"
        vs_sig  = r.get('vs_signal') or '—'
        score   = f"{r['vs_score']:+d}" if r.get('vs_score') is not None else '—'
        iv_cell = '—'
        if r.get('iv_rank') is not None:
            iv_cell = f"{r['iv_rank']:.2f}"
        elif r.get('realized_vol_rank') is not None:
            iv_cell = f"{r['realized_vol_rank']:.2f}*"
        conv    = r.get('cascade_conviction') if r.get('cascade_conviction') is not None else '—'
        verdict = r.get('cascade_verdict') or '—'
        lines.append(
            f"| {r['ticker']} | {cell_2h} | {cell_4h} | {cell_d} | "
            f"{r['label']} | {vs_sig} | {score} | {iv_cell} | {conv} | {verdict} |"
        )

    # ─── Metadata ─────────────────────────────────────────────────────────
    lines.append('')
    lines.append('## Run Metadata')
    lines.append('')
    lines.append(f'- Run time: {run_dt.isoformat()}')
    lines.append(f'- Tickers scanned: {len(rows)}')
    lines.append(f'- Hurst length: {hurst_length} bars / TF')
    lines.append(f'- Intraday history: {intraday_months} months of 60min bars')
    n_ivr = sum(1 for r in rows if r.get('iv_source') == 'IVR')
    n_rvr = sum(1 for r in rows if r.get('iv_source') == 'RVR_PROXY')
    n_em  = sum(1 for r in rows if r.get('em_hm_ratio') is not None)
    n_stradd = sum(1 for r in rows if r.get('expected_move_source') == 'STRADDLE_MID')
    lines.append(f'- IV signals: {n_ivr} true IVR, {n_rvr} RVR proxy '
                 f'(IVR unlocks at ≥{IV_SNAPSHOTS_MIN} daily snapshots)')
    lines.append(f'- IV thresholds: cheap<{IV_CHEAP} rich>{IV_RICH} very-rich>{IV_VERY_RICH}')
    lines.append(f'- Expected move computed for {n_em} tickers '
                 f'({n_stradd} from straddle mid, rest IV-derived)')
    lines.append(f'- EM/HM thresholds: overpriced>{EM_HM_OVERPRICED} underpriced<{EM_HM_UNDERPRICED}')
    lines.append(f'- Persisted to PostgreSQL tables `hurst_readings` + `iv_snapshots`')
    return '\n'.join(lines) + '\n'


# ─── Main ──────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--watchlist-file', default=str(WATCHLIST_FILE))
    ap.add_argument('--out-dir', default=str(OBSIDIAN_DIR))
    ap.add_argument('--intraday-months', type=int, default=4)
    ap.add_argument('--hurst-length', type=int, default=256)
    ap.add_argument('--limit', type=int, default=0)
    args = ap.parse_args()

    db_url = load_database_url()
    watchlist = load_watchlist(Path(args.watchlist_file))
    exclusions = vs_load_exclusions(EXCLUSIONS_FILE)
    if args.limit > 0:
        watchlist = watchlist[: args.limit]

    skipped = [t for t in watchlist if t in HURST_SKIP]
    tickers = [t for t in watchlist if t not in HURST_SKIP]
    print(f'Scanning {len(tickers)} tickers ({len(skipped)} Hurst-incompatible skipped)',
          file=sys.stderr)

    # One-shot global pulls — both endpoints return data for the whole watchlist.
    print('Loading earnings calendar...', file=sys.stderr)
    earnings_map = get_earnings_calendar()
    print(f'  {len(earnings_map)} symbols in 3mo calendar', file=sys.stderr)

    print('Scanning M&A news (last 14d)...', file=sys.stderr)
    events_map = get_news_events(tickers, days_back=14)
    print(f'  {len(events_map)} tickers with M&A news', file=sys.stderr)

    conn = psycopg2.connect(db_url, sslmode='require')
    ensure_schema(conn)

    run_dt = datetime.now()
    today = run_dt.date()
    rows = []

    for i, t in enumerate(tickers, 1):
        print(f'[{i}/{len(tickers)}] {t}...', file=sys.stderr, end=' ', flush=True)
        row = {
            'ticker': t, 'as_of_date': today,
            'h_2h': None, 'h_4h': None, 'h_daily': None,
            'regime_2h': None, 'regime_4h': None, 'regime_daily': None,
            'label': 'INSUFFICIENT_DATA',
            'bars_2h': 0, 'bars_4h': 0, 'bars_daily': 0,
            'notes': exclusions.get(t),
            'last_close': None, 'rvol': None, 'mfi': None,
            'obv_trend': None, 'obv_bear_div': None,
            'cmf': None, 'vroc': None, 'vroc_climax': None,
            'poc': None, 'vah': None, 'val': None,
            'vs_score': None, 'vs_signal': None, 'vs_flow_block': None,
            'earnings_date': None, 'pre_earnings': False,
            'ma_event_flag': (t in events_map) or (t in exclusions),
            'cascade_conviction': 0, 'cascade_verdict': '—',
            'strategy_hint': STRATEGY_HINTS.get('INSUFFICIENT_DATA'),
            'iv_today': None, 'iv_rank': None, 'iv_percentile': None,
            'realized_vol_rank': None, 'iv_source': None,
            'iv_snapshot_days': 0,
            'expected_move_pct': None, 'expected_move_dollars': None,
            'expected_move_source': None,
            'historical_move_pct': None, 'em_hm_ratio': None,
        }
        try:
            # ─── Daily bars ──────────────────────────────────────────────
            bars, err = get_daily_full_bars(t)
            time.sleep(0.15)
            if not bars or len(bars) < 60:
                row['notes'] = err or 'no daily data'
                row['cascade_verdict'] = 'SKIP — no data'
                rows.append(row)
                print('NO DATA', file=sys.stderr)
                continue

            daily_closes = [b['close'] for b in bars]
            row['last_close'] = bars[-1]['close']
            row['bars_daily'] = len(daily_closes[-args.hurst_length:])

            # ─── Hurst on daily ─────────────────────────────────────────
            row['h_daily'] = hurst_rs(daily_closes[-args.hurst_length:])
            row['regime_daily'] = regime_of(row['h_daily'])

            # ─── Intraday (only fetch if we'll use it) ───────────────────
            intraday = get_intraday_60min_closes(t, months_back=args.intraday_months)
            closes_2h = aggregate_to_n_hour(intraday, 2)
            closes_4h = aggregate_to_n_hour(intraday, 4)
            tail_4h = closes_4h[-args.hurst_length:]
            tail_2h = closes_2h[-args.hurst_length:]
            row['bars_4h'] = len(tail_4h)
            row['bars_2h'] = len(tail_2h)
            row['h_4h'] = hurst_rs(tail_4h)
            row['h_2h'] = hurst_rs(tail_2h)
            row['regime_4h'] = regime_of(row['h_4h'])
            row['regime_2h'] = regime_of(row['h_2h'])

            # ─── Hurst label ────────────────────────────────────────────
            label, r2, r4, rd = hurst_label(row['h_2h'], row['h_4h'], row['h_daily'])
            row['label'] = label
            row['regime_2h'], row['regime_4h'], row['regime_daily'] = r2, r4, rd
            row['strategy_hint'] = STRATEGY_HINTS.get(label, '—')

            # ─── Vol Sig ────────────────────────────────────────────────
            ind = vs_compute(bars)
            sc = vs_score(ind)
            row['rvol']         = ind.get('rvol')
            row['mfi']          = ind.get('mfi')
            row['obv_trend']    = ind.get('obv_trend')
            row['obv_bear_div'] = bool(ind.get('obv_bear_div'))
            row['cmf']          = ind.get('cmf')
            row['vroc']         = ind.get('vroc')
            row['vroc_climax']  = ind.get('climax')
            row['poc']          = ind.get('poc')
            row['vah']          = ind.get('vah')
            row['val']          = ind.get('val')
            row['vs_score']     = sc['score']
            row['vs_signal']    = sc['signal']
            row['vs_flow_block'] = bool(sc.get('flow_block'))

            # ─── Earnings flag ──────────────────────────────────────────
            ed = earnings_map.get(t)
            if ed:
                row['earnings_date'] = ed
                days = (ed - today).days
                row['pre_earnings'] = (0 <= days <= 7)

            # ─── IV + Expected Move (Phase 1 + Phase 2) ─────────────────
            atm = fetch_atm_iv(t, spot=row['last_close'])
            time.sleep(0.15)
            iv_value = None
            dte_for_hm = None
            if atm and 'atm_iv' in atm:
                row['iv_today'] = atm['atm_iv']
                dte_for_hm = atm.get('dte')
                upsert_iv_snapshot(conn, t, today, atm)
                ivr, ivp, n_days = iv_rank_from_snapshots(conn, t)
                row['iv_snapshot_days'] = n_days
                if ivr is not None:
                    row['iv_rank'] = ivr
                    row['iv_percentile'] = ivp
                    row['iv_source'] = 'IVR'
                    iv_value = ivr
                # Expected move from straddle mid (preferred) or IV-derived.
                em_pct, em_d, em_src = expected_move(atm)
                if em_pct is not None:
                    row['expected_move_pct'] = em_pct
                    row['expected_move_dollars'] = em_d
                    row['expected_move_source'] = em_src
            # RVR proxy — always computable.
            rvr = realized_vol_rank(daily_closes)
            if rvr is not None:
                row['realized_vol_rank'] = rvr
                if iv_value is None:
                    iv_value = rvr
                    row['iv_source'] = 'RVR_PROXY'

            # Historical move at matching DTE (skip if we have no DTE — no IV
            # comparison possible).
            if dte_for_hm:
                hm = historical_move(daily_closes, dte_for_hm)
                if hm is not None and hm > 0:
                    row['historical_move_pct'] = hm
                    if row['expected_move_pct'] is not None:
                        row['em_hm_ratio'] = row['expected_move_pct'] / hm

            # ─── Cascade verdict ────────────────────────────────────────
            verdict, conv = cascade_verdict(
                label=label,
                vs_signal=row['vs_signal'],
                vs_flow_block=row['vs_flow_block'],
                pre_earn=row['pre_earnings'],
                ma_event=row['ma_event_flag'],
                iv_value=iv_value,
                iv_source=row['iv_source'],
                em_hm_ratio=row['em_hm_ratio'],
                em_pct=row['expected_move_pct'],
            )
            row['cascade_verdict'] = verdict
            row['cascade_conviction'] = conv

            rows.append(row)
            iv_str = f"IV {iv_value:.2f} [{row['iv_source']}]" if iv_value is not None else "IV n/a"
            em_str = (f"EM {row['expected_move_pct']*100:.1f}% "
                      f"vs HM {row['historical_move_pct']*100:.1f}% "
                      f"({row['em_hm_ratio']:.2f}×)"
                      if row['em_hm_ratio'] is not None else "EM n/a")
            print(f"{label} | VS {row['vs_signal']} ({row['vs_score']:+d}) | "
                  f"{iv_str} | {em_str} | conv {conv} | {verdict}", file=sys.stderr)
        except Exception as e:
            row['notes'] = f'error: {e}'
            row['cascade_verdict'] = 'SKIP — error'
            rows.append(row)
            print(f'ERROR: {e}', file=sys.stderr)

    # Persist
    for r in rows:
        upsert_row(conn, r)
    conn.close()
    print(f'\nWrote {len(rows)} rows to hurst_readings.', file=sys.stderr)

    # Markdown report
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'CascadeShortlist_{run_dt.strftime("%Y-%m-%d_%H%M")}-PT.md'
    suffix = 2
    while out_path.exists():
        out_path = out_dir / f'CascadeShortlist_{run_dt.strftime("%Y-%m-%d_%H%M")}-PT-{suffix}.md'
        suffix += 1
    out_path.write_text(render_report(rows, run_dt, args.hurst_length, args.intraday_months))
    print(f'Wrote report → {out_path}', file=sys.stderr)


if __name__ == '__main__':
    main()
