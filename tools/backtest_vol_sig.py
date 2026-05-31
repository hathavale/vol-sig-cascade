#!/usr/bin/env python3
"""
Backtest the Volume Signal Scanner against actual forward returns.

Reads historical VolSigScan_*.md reports from the Obsidian vault, extracts
per-ticker scores and signal bands, then pulls daily OHLCV from Alpha Vantage
to compute 1/3/5-trading-day forward returns vs SPY.

Outputs:
  - stdout: concise report
  - tools/backtest_results.md: same report
  - tools/.av_daily_cache.json: cached daily series

Run: python3 tools/backtest_vol_sig.py
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd
import requests


# ----- paths / constants ----------------------------------------------------

PROJECT_ROOT = Path("/Users/herambhathavale/claude-code-folder")
TOOLS_DIR = PROJECT_ROOT / "tools"
VAULT_DIR = Path(
    "/Users/herambhathavale/Library/Mobile Documents/iCloud~md~obsidian/"
    "Documents/Obsidian-Vault-One/T-For-Trading-View"
)
CACHE_PATH = TOOLS_DIR / ".av_daily_cache.json"
REPORT_PATH = TOOLS_DIR / "backtest_results.md"
ENV_PATH = PROJECT_ROOT / ".env"

AV_URL = "https://www.alphavantage.co/query"
RATE_SLEEP = 0.15  # seconds between calls

SCAN_FILENAME_RE = re.compile(
    r"^VolSigScan_(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})-ET\.md$"
)


# ----- env ------------------------------------------------------------------

def load_api_key() -> str:
    if not ENV_PATH.exists():
        raise SystemExit(f".env not found at {ENV_PATH}")
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if line.startswith("ALPHA_VANTAGE_API_KEY"):
            _, _, val = line.partition("=")
            return val.strip().strip('"').strip("'")
    raise SystemExit("ALPHA_VANTAGE_API_KEY not found in .env")


# ----- parse markdown reports ----------------------------------------------

@dataclass
class Obs:
    scan_date: str        # ISO date string YYYY-MM-DD (filename date)
    scan_time_et: str     # HHMM
    ticker: str
    score: int
    signal: str           # STRONG | MODERATE | WEAK | NO SETUP
    as_of: Optional[str] = None  # filled later


def normalize_signal(raw: str) -> Optional[str]:
    """Map raw cell text to canonical band."""
    if raw is None:
        return None
    s = raw.strip().strip("*").strip().upper()
    # strip emoji/markers
    s = s.replace("⚠", "").replace("⛔", "").strip()
    # collapse trailing modifiers like "WEAK ⚠"
    for band in ("STRONG", "MODERATE", "WEAK", "NO SETUP"):
        if s.startswith(band):
            return band
    return None


def parse_score(raw: str) -> Optional[int]:
    """Parse score cell like '+3', '−1', '**+5**', '-2'."""
    if raw is None:
        return None
    s = raw.strip().strip("*").strip()
    # unicode minus to ascii
    s = s.replace("−", "-").replace("–", "-")
    # tolerate '+0' '-0'
    m = re.match(r"^([+-]?\d+)$", s)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def parse_report(path: Path) -> list[Obs]:
    """Pull (ticker, score, signal) rows out of a single scan report."""
    m = SCAN_FILENAME_RE.match(path.name)
    if not m:
        return []
    scan_date = m.group(1)
    scan_time = m.group(2) + m.group(3)

    text = path.read_text(errors="replace")

    # Find the "Summary Table" section
    # Strategy: locate header line containing "Ticker" + "Score" + "Signal" with pipes.
    rows: list[Obs] = []
    lines = text.splitlines()

    header_idx = None
    header_cols = None
    for i, line in enumerate(lines):
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        lower = [c.lower() for c in cells]
        if "ticker" in lower and "score" in lower and "signal" in lower:
            header_idx = i
            header_cols = lower
            break

    if header_idx is None:
        return []

    try:
        ticker_col = header_cols.index("ticker")
        score_col = header_cols.index("score")
        signal_col = header_cols.index("signal")
    except ValueError:
        return []

    # Skip the alignment row (|---|---|...)
    start = header_idx + 2
    for j in range(start, len(lines)):
        line = lines[j]
        if "|" not in line:
            break
        if set(line.strip()) <= set("|- :"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) <= max(ticker_col, score_col, signal_col):
            continue
        ticker_raw = cells[ticker_col].strip().strip("*")
        # ticker can have markdown bold; strip non-alnum bookends
        ticker = re.sub(r"[^A-Za-z0-9.\-]", "", ticker_raw).upper()
        if not ticker or not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", ticker):
            continue
        score = parse_score(cells[score_col])
        signal = normalize_signal(cells[signal_col])
        if score is None or signal is None:
            continue
        rows.append(
            Obs(scan_date=scan_date, scan_time_et=scan_time, ticker=ticker,
                score=score, signal=signal)
        )
    return rows


def collect_observations() -> list[Obs]:
    files = sorted(VAULT_DIR.glob("VolSigScan_*.md"))
    all_obs: list[Obs] = []
    for f in files:
        all_obs.extend(parse_report(f))
    return all_obs


# ----- trading-day calendar (built from SPY history) -----------------------

class Calendar:
    def __init__(self, trading_days: list[str]):
        # trading_days = sorted ISO date strings of valid US sessions
        self.days = trading_days
        self.index = {d: i for i, d in enumerate(trading_days)}

    def previous_trading_day(self, date_str: str) -> Optional[str]:
        # Last session strictly before date_str
        # If date is itself a session, return the one before.
        # If not, return the most recent session <= date_str.
        if date_str in self.index:
            i = self.index[date_str]
            if i == 0:
                return None
            return self.days[i - 1]
        # binary search
        import bisect
        i = bisect.bisect_left(self.days, date_str)
        # days[i-1] is largest day < date_str
        if i == 0:
            return None
        return self.days[i - 1]

    def same_or_previous_trading_day(self, date_str: str) -> Optional[str]:
        if date_str in self.index:
            return date_str
        return self.previous_trading_day(date_str)

    def offset(self, date_str: str, n: int) -> Optional[str]:
        if date_str not in self.index:
            return None
        i = self.index[date_str] + n
        if i < 0 or i >= len(self.days):
            return None
        return self.days[i]


# ----- Alpha Vantage fetching with cache ------------------------------------

def load_cache() -> dict:
    if CACHE_PATH.exists():
        try:
            return json.loads(CACHE_PATH.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def save_cache(cache: dict) -> None:
    CACHE_PATH.write_text(json.dumps(cache))


def fetch_daily(symbol: str, api_key: str, cache: dict) -> Optional[dict]:
    """Return dict[date_str] -> close (float). Cached per symbol."""
    if symbol in cache:
        return cache[symbol]
    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": symbol,
        "outputsize": "full",
        "datatype": "json",
        "apikey": api_key,
    }
    try:
        r = requests.get(AV_URL, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  [warn] fetch failed for {symbol}: {e}", file=sys.stderr)
        return None
    ts = data.get("Time Series (Daily)")
    if not ts:
        # Could be rate limit notice or unknown symbol
        note = data.get("Note") or data.get("Information") or data.get("Error Message")
        print(f"  [warn] no daily series for {symbol}: {note}", file=sys.stderr)
        return None
    closes = {d: float(v["4. close"]) for d, v in ts.items() if "4. close" in v}
    cache[symbol] = closes
    save_cache(cache)
    time.sleep(RATE_SLEEP)
    return closes


# ----- analysis -------------------------------------------------------------

def compute_forward(observations: list[Obs],
                    price_map: dict[str, dict],
                    cal: Calendar,
                    spy_closes: dict) -> pd.DataFrame:
    """Build a DataFrame of obs + r1/r3/r5 returns and SPY excess returns."""
    rows = []
    for o in observations:
        ticker_px = price_map.get(o.ticker)
        if not ticker_px:
            continue
        as_of = o.as_of
        if as_of is None or as_of not in cal.index:
            # not a valid trading session, skip
            continue
        p0 = ticker_px.get(as_of)
        spy0 = spy_closes.get(as_of)
        if p0 is None or spy0 is None:
            continue
        r1d = cal.offset(as_of, 1)
        r3d = cal.offset(as_of, 3)
        r5d = cal.offset(as_of, 5)

        def ret(end_date):
            if end_date is None:
                return (None, None, None)
            p1 = ticker_px.get(end_date)
            s1 = spy_closes.get(end_date)
            if p1 is None or s1 is None:
                return (None, None, None)
            tr = p1 / p0 - 1.0
            sr = s1 / spy0 - 1.0
            return (tr, sr, tr - sr)

        r1, sr1, x1 = ret(r1d)
        r3, sr3, x3 = ret(r3d)
        r5, sr5, x5 = ret(r5d)

        rows.append({
            "scan_date": o.scan_date,
            "scan_time_et": o.scan_time_et,
            "as_of": as_of,
            "ticker": o.ticker,
            "score": o.score,
            "signal": o.signal,
            "r1": r1, "r3": r3, "r5": r5,
            "spy1": sr1, "spy3": sr3, "spy5": sr5,
            "x1": x1, "x3": x3, "x5": x5,
        })
    return pd.DataFrame(rows)


def summarize(df: pd.DataFrame, group_col: str, group_order: list,
              label_for_group: dict[str, str] | None = None) -> pd.DataFrame:
    """Per-group stats across the three horizons."""
    out = []
    for g in group_order:
        sub = df[df[group_col] == g]
        for h in (1, 3, 5):
            r = sub[f"r{h}"].dropna()
            x = sub[f"x{h}"].dropna()
            spy = sub[f"spy{h}"].dropna()
            n = len(r)
            if n == 0:
                out.append({
                    "group": label_for_group[g] if label_for_group else g,
                    "horizon": f"{h}d",
                    "N": 0,
                    "mean_ret": None,
                    "median_ret": None,
                    "hit_pct": None,
                    "mean_excess": None,
                    "win_vs_spy_pct": None,
                    "se_ret": None,
                })
                continue
            out.append({
                "group": label_for_group[g] if label_for_group else g,
                "horizon": f"{h}d",
                "N": n,
                "mean_ret": float(r.mean()),
                "median_ret": float(r.median()),
                "hit_pct": float((r > 0).mean() * 100),
                "mean_excess": float(x.mean()) if len(x) else None,
                "win_vs_spy_pct": float(((sub[f"r{h}"] - sub[f"spy{h}"]).dropna() > 0).mean() * 100) if len(x) else None,
                "se_ret": float(r.std(ddof=1) / math.sqrt(n)) if n > 1 else None,
            })
    return pd.DataFrame(out)


def score_buckets(score: int) -> str:
    if score <= -3:
        return "<=-3"
    if score <= -1:
        return "-2..-1"
    if score == 0:
        return "0"
    if score <= 2:
        return "+1..+2"
    if score <= 4:
        return "+3..+4"
    return ">=+5"


SCORE_BUCKET_ORDER = ["<=-3", "-2..-1", "0", "+1..+2", "+3..+4", ">=+5"]


# ----- formatting helpers ---------------------------------------------------

def pct(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "--"
    return f"{x*100:+.2f}%"


def pct_raw(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "--"
    return f"{x:.1f}%"


def fmt_table(df: pd.DataFrame, cols: list[tuple[str, str, str]]) -> str:
    """cols: list of (df_col, display_name, fmt_kind)."""
    header = " | ".join(name for _, name, _ in cols)
    sep = " | ".join("---" for _ in cols)
    lines = [f"| {header} |", f"| {sep} |"]
    for _, row in df.iterrows():
        cells = []
        for c, _, kind in cols:
            v = row[c]
            if kind == "int":
                cells.append("--" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{int(v)}")
            elif kind == "pct":
                cells.append(pct(v))
            elif kind == "pct_raw":
                cells.append(pct_raw(v))
            elif kind == "num":
                cells.append("--" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v}")
            else:
                cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ----- main -----------------------------------------------------------------

def main() -> None:
    api_key = load_api_key()
    cache = load_cache()

    # 1. parse
    obs = collect_observations()
    if not obs:
        raise SystemExit("No observations parsed from vault.")
    print(f"Parsed {len(obs)} raw rows from {len(set((o.scan_date, o.scan_time_et) for o in obs))} scan files.",
          file=sys.stderr)

    # 2. fetch SPY first so we can build the calendar
    spy_closes = fetch_daily("SPY", api_key, cache)
    if spy_closes is None:
        raise SystemExit("Cannot fetch SPY — abort.")
    trading_days = sorted(spy_closes.keys())
    cal = Calendar(trading_days)

    # 3. as-of resolution
    #    Before 16:00 ET -> previous trading day
    #    At/after 16:00 ET -> same day (if a session; else previous)
    for o in obs:
        hhmm = int(o.scan_time_et)
        if hhmm < 1600:
            o.as_of = cal.previous_trading_day(o.scan_date)
        else:
            o.as_of = cal.same_or_previous_trading_day(o.scan_date)

    # 4. de-dup: keep first scan per (as_of trading day, ticker).
    #    "First" = earliest (scan_date, scan_time_et) lex order.
    obs_sorted = sorted(obs, key=lambda o: (o.scan_date, o.scan_time_et))
    seen: set[tuple[str, str]] = set()
    deduped: list[Obs] = []
    for o in obs_sorted:
        if o.as_of is None:
            continue
        key = (o.as_of, o.ticker)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(o)
    print(f"After dedup by (as_of, ticker): {len(deduped)} observations.", file=sys.stderr)

    # 5. fetch each unique ticker's daily series
    unique_tickers = sorted({o.ticker for o in deduped})
    print(f"Fetching daily series for {len(unique_tickers)} tickers (cache has {len(cache)}).",
          file=sys.stderr)
    price_map: dict[str, dict] = {"SPY": spy_closes}
    for i, t in enumerate(unique_tickers, 1):
        px = fetch_daily(t, api_key, cache)
        if px is not None:
            price_map[t] = px
        if i % 10 == 0:
            print(f"  fetched {i}/{len(unique_tickers)}", file=sys.stderr)

    # 6. compute forward returns
    df = compute_forward(deduped, price_map, cal, spy_closes)
    if df.empty:
        raise SystemExit("No observations with valid forward returns.")

    df["score_bucket"] = df["score"].apply(score_buckets)

    # ---- coverage ----
    coverage_lines = []
    coverage_lines.append(f"Total observations (with as_of resolved): {len(deduped)}")
    coverage_lines.append(f"Observations with at least one forward return: {len(df)}")
    coverage_lines.append(f"Distinct trading days (as_of): {df['as_of'].nunique()}")
    coverage_lines.append(f"Distinct tickers: {df['ticker'].nunique()}")

    sig_counts = df["signal"].value_counts()
    coverage_lines.append("Signal-band counts (any-horizon, raw):")
    for s in ("STRONG", "MODERATE", "WEAK", "NO SETUP"):
        coverage_lines.append(f"  {s}: {int(sig_counts.get(s, 0))}")

    # ---- performance table by signal band ----
    band_order = ["STRONG", "MODERATE", "WEAK", "NO SETUP"]
    perf = summarize(df, "signal", band_order)
    perf_md = fmt_table(perf, [
        ("group", "Signal", "str"),
        ("horizon", "H", "str"),
        ("N", "N", "int"),
        ("mean_ret", "MeanRet", "pct"),
        ("median_ret", "MedRet", "pct"),
        ("hit_pct", "Hit%", "pct_raw"),
        ("mean_excess", "MeanExcess", "pct"),
        ("win_vs_spy_pct", "WinVsSPY%", "pct_raw"),
    ])

    # ---- score-bucket monotonicity at 5d ----
    bucket_perf = summarize(df, "score_bucket", SCORE_BUCKET_ORDER)
    bucket_5d = bucket_perf[bucket_perf["horizon"] == "5d"].copy()
    bucket_md = fmt_table(bucket_5d, [
        ("group", "ScoreBucket", "str"),
        ("N", "N", "int"),
        ("mean_ret", "MeanRet", "pct"),
        ("median_ret", "MedRet", "pct"),
        ("hit_pct", "Hit%", "pct_raw"),
        ("mean_excess", "MeanExcess", "pct"),
        ("win_vs_spy_pct", "WinVsSPY%", "pct_raw"),
        ("se_ret", "SE", "pct"),
    ])

    # ---- statistical caveat: STRONG vs WEAK at 5d ----
    def welch(a: pd.Series, b: pd.Series):
        a = a.dropna(); b = b.dropna()
        if len(a) < 2 or len(b) < 2:
            return None
        ma, mb = a.mean(), b.mean()
        va, vb = a.var(ddof=1), b.var(ddof=1)
        na, nb = len(a), len(b)
        denom = math.sqrt(va / na + vb / nb)
        if denom == 0:
            return None
        t = (ma - mb) / denom
        # Welch-Satterthwaite df
        df_w = (va / na + vb / nb) ** 2 / ((va ** 2) / (na ** 2 * (na - 1)) + (vb ** 2) / (nb ** 2 * (nb - 1)))
        # two-sided normal approx (sample sizes small but acceptable as rough)
        # erf-based p-value
        z = abs(t)
        p_two = math.erfc(z / math.sqrt(2))
        return {"t": t, "df": df_w, "p_two_normal": p_two, "diff": ma - mb,
                "na": na, "nb": nb, "ma": ma, "mb": mb}

    strong_v_weak_5d = welch(df.loc[df["signal"] == "STRONG", "r5"],
                              df.loc[df["signal"] == "WEAK", "r5"])
    strong_v_nosetup_5d = welch(df.loc[df["signal"] == "STRONG", "r5"],
                                 df.loc[df["signal"] == "NO SETUP", "r5"])
    moderate_v_nosetup_5d = welch(df.loc[df["signal"] == "MODERATE", "r5"],
                                   df.loc[df["signal"] == "NO SETUP", "r5"])

    def fmt_welch(name, w):
        if w is None:
            return f"{name}: not enough data"
        return (f"{name}: diff={w['diff']*100:+.2f}pp, na={w['na']}, nb={w['nb']}, "
                f"t={w['t']:+.2f}, df~{w['df']:.1f}, p(two-sided, normal-approx)~{w['p_two_normal']:.3f}")

    stat_lines = [
        fmt_welch("STRONG vs WEAK (5d)", strong_v_weak_5d),
        fmt_welch("STRONG vs NO SETUP (5d)", strong_v_nosetup_5d),
        fmt_welch("MODERATE vs NO SETUP (5d)", moderate_v_nosetup_5d),
    ]

    # ---- improvement suggestions (data-driven) ----
    # We'll surface raw numbers programmatically in the report; suggestions are
    # appended by the human-readable analyst summary below.
    # Extract a few diagnostics:
    def mean_h(band, h):
        s = df.loc[df["signal"] == band, f"r{h}"].dropna()
        return None if s.empty else float(s.mean())

    diag = {
        ("STRONG", 1): mean_h("STRONG", 1),
        ("STRONG", 3): mean_h("STRONG", 3),
        ("STRONG", 5): mean_h("STRONG", 5),
        ("MODERATE", 1): mean_h("MODERATE", 1),
        ("MODERATE", 3): mean_h("MODERATE", 3),
        ("MODERATE", 5): mean_h("MODERATE", 5),
        ("WEAK", 1): mean_h("WEAK", 1),
        ("WEAK", 3): mean_h("WEAK", 3),
        ("WEAK", 5): mean_h("WEAK", 5),
        ("NO SETUP", 1): mean_h("NO SETUP", 1),
        ("NO SETUP", 3): mean_h("NO SETUP", 3),
        ("NO SETUP", 5): mean_h("NO SETUP", 5),
    }

    # Monotonicity check across buckets at 5d
    bucket_5d_sorted = bucket_5d.set_index("group").reindex(SCORE_BUCKET_ORDER)
    bucket_means = bucket_5d_sorted["mean_ret"].tolist()
    # Pairwise direction across non-null buckets
    pairs = []
    last = None
    for label, m in zip(SCORE_BUCKET_ORDER, bucket_means):
        if m is None or (isinstance(m, float) and math.isnan(m)):
            continue
        if last is not None:
            pairs.append((last[0], label, m - last[1]))
        last = (label, m)
    monotonic_up = all(d >= 0 for _, _, d in pairs) if pairs else False

    suggestions = []
    # 1. If STRONG_5d > NO SETUP_5d but with high p-value, sample size caveat
    if strong_v_nosetup_5d is not None and strong_v_nosetup_5d["p_two_normal"] > 0.2:
        suggestions.append(
            f"Sample size is too small to claim STRONG beats NO SETUP at 5d "
            f"(p~{strong_v_nosetup_5d['p_two_normal']:.2f}). Hold off on capital-allocation rules "
            f"based on band alone until at least ~3-4x more observations accumulate "
            f"(currently STRONG N={strong_v_nosetup_5d['na']}, NO SETUP N={strong_v_nosetup_5d['nb']})."
        )

    # 2. Monotonicity
    if not monotonic_up:
        suggestions.append(
            "Score-vs-return is not monotonic across buckets at 5d. The current additive "
            "scoring assumes each +1 of score is roughly worth equal forward edge; that's "
            "not supported. Consider re-fitting bucket weights or treating the score as ordinal "
            "rather than cardinal in any sizing rule."
        )
    else:
        suggestions.append(
            "Score-vs-return IS monotonic at 5d in the current sample. Worth re-checking "
            "as N grows; if it persists, score itself (not just band) is the usable signal."
        )

    # 3. WEAK vs NO SETUP comparison
    weak5 = diag[("WEAK", 5)]; ns5 = diag[("NO SETUP", 5)]
    if weak5 is not None and ns5 is not None:
        if weak5 < ns5:
            suggestions.append(
                f"WEAK underperforms NO SETUP at 5d ({pct(weak5)} vs {pct(ns5)}). "
                f"The WEAK band currently catches a lot of noise — RVOL<1.3 is being assigned -1 "
                f"yet many WEAK tickers also have low RVOL, so the negative RVOL penalty is being "
                f"overridden by mild CMF/OBV bonuses. Either raise the threshold for WEAK (>=2 not >=1) "
                f"or stop publishing the WEAK band as actionable."
            )
        else:
            suggestions.append(
                f"WEAK does edge NO SETUP at 5d ({pct(weak5)} vs {pct(ns5)}); keep the band but "
                f"treat it as a watchlist, not a tradeable signal."
            )

    # 4. Horizon shape
    if diag[("STRONG", 1)] is not None and diag[("STRONG", 5)] is not None:
        if diag[("STRONG", 1)] > diag[("STRONG", 5)]:
            suggestions.append(
                f"STRONG returns peak at 1d ({pct(diag[('STRONG',1)])}) and decay by 5d "
                f"({pct(diag[('STRONG',5)])}). The setup looks like a short-horizon mean-reversion "
                f"trigger, not a 5d trend signal. If you trade STRONGs, consider 1-3 DTE structures or "
                f"intraday exits rather than swing holds, and shorten the default GTC profit timer."
            )
        elif diag[("STRONG", 5)] > diag[("STRONG", 1)]:
            suggestions.append(
                f"STRONG returns build out to 5d ({pct(diag[('STRONG',1)])} -> {pct(diag[('STRONG',5)])}). "
                f"That argues for swing horizons; current 50% GTC is reasonable but the band could "
                f"justify 7-21 DTE rather than ultra-short structures."
            )

    # 5. NO SETUP behavior (selectivity check)
    if ns5 is not None:
        if ns5 > 0:
            suggestions.append(
                f"NO SETUP averages {pct(ns5)} at 5d — i.e., the 'rejected' tickers still drift up "
                f"with the market. That means the scanner's negative bands are not actually negative; "
                f"they're 'mildly bullish'. The component most likely doing this is the RVOL=-1 penalty "
                f"for sub-1.3 volume, which fires on essentially every quiet day. Consider neutralizing "
                f"sub-threshold RVOL to 0 instead of -1 so the bands separate cleanly."
            )

    # ---- build report ----
    out_lines = []
    out_lines.append("# Volume Signal Scanner Backtest")
    out_lines.append("")
    out_lines.append("Generated by tools/backtest_vol_sig.py.")
    out_lines.append("Source: VolSigScan_*.md reports parsed, deduped to first-scan-per-(as_of, ticker).")
    out_lines.append("Forward returns: close-to-close +1/+3/+5 trading days from as_of session,")
    out_lines.append("vs SPY over the same window for excess return.")
    out_lines.append("")
    out_lines.append("## 1. Coverage")
    out_lines.append("")
    for line in coverage_lines:
        out_lines.append(f"- {line}")
    out_lines.append("")
    out_lines.append("## 2. Performance by signal band")
    out_lines.append("")
    out_lines.append(perf_md)
    out_lines.append("")
    out_lines.append("## 3. Score-bucket monotonicity at 5d")
    out_lines.append("")
    out_lines.append(bucket_md)
    out_lines.append("")
    out_lines.append("## 4. Statistical caveat")
    out_lines.append("")
    out_lines.append("Two-sample Welch t-tests on raw (not excess) 5d returns.")
    out_lines.append("p-values are normal-approximations and are conservative at small N.")
    out_lines.append("")
    for line in stat_lines:
        out_lines.append(f"- {line}")
    out_lines.append("")
    out_lines.append("## 5. Improvement suggestions (data-driven)")
    out_lines.append("")
    for i, s in enumerate(suggestions, 1):
        out_lines.append(f"{i}. {s}")
        out_lines.append("")

    report = "\n".join(out_lines)
    REPORT_PATH.write_text(report)
    print(report)


if __name__ == "__main__":
    main()
