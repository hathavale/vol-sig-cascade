# Vol Sig + Hurst Cascade

Daily options-screening pipeline that fuses Hurst-exponent regime detection with the 6-indicator Vol Sig score and routes each watchlist ticker to the most-appropriate option strategy.

## What's here

- **`tools/hurst_classifier.py`** — daily cascade job. Pulls Alpha Vantage daily + intraday + options chain, computes Hurst on 2H/4H/D, computes Vol Sig score, pulls IV / expected move, classifies regime, emits a verdict, persists to PostgreSQL, writes a Markdown report.
- **`tools/vol_sig_scanner.py`** — standalone Vol Sig scanner (imported by the cascade; can also run alone for VS-only reports).
- **`tools/watchlist.txt`** — symbols scanned each run.
- **`tools/exclusions.txt`** — manual override for M&A targets / event-risk names.
- **`vol_sig_scorecard.pine`** — single-symbol Pine v6 indicator that mirrors the cascade's per-ticker view on the TradingView chart.
- **`*.html`** — slide decks explaining the system at multiple zoom levels (volume indicators, alert mechanics, Hurst, the cascade itself, strategy routing, infrastructure).
- **`CLAUDE.md`** — project + trading conventions (used by Claude Code).

## Run

```bash
# One daily run — everything in one pass
python3 tools/hurst_classifier.py
```

Outputs:
- 1 row per ticker into PostgreSQL table `hurst_readings`
- 1 row per ticker into `iv_snapshots` (history accumulates daily; after ~30 days the script switches from realized-vol-rank proxy to true IV rank)
- 1 Markdown file `CascadeShortlist_YYYY-MM-DD_HHMM-PT.md` into the Obsidian vault

## Setup

1. Copy `.env.example` → `.env` and fill in real values:
   - `ALPHA_VANTAGE_API_KEY` (premium tier — ~600 calls/min)
   - `DATABASE_URL` (PostgreSQL with SSL)
2. `pip install numpy psycopg2-binary requests`
3. Run once to bootstrap the schema (DDL is in `hurst_classifier.py`, idempotent).
4. Schedule the script (cron / GitHub Actions / launchd).

## Strategy routing (cascade verdicts)

The cascade routes each row to one of:

- **BPS — full/moderate/small size** — Hurst trender + Vol Sig STRONG/MODERATE + IV mid-range (default trender path)
- **LONG CALL / BULL CALL SPREAD** — trender + cheap vol, no catalyst (debit, no dead zone)
- **CALL BACKSPREAD** — trender + pre-earnings + EM/HM < 0.50 (specialist, close before announcement)
- **IRON CONDOR** — reverter + rich premium (sell vol)
- **LONG STRANGLE** — reverter + cheap premium (counter-bet)
- **LONG STRADDLE** — regime transition or pre-earnings + cheap vol
- **JADE LIZARD** — mild trender + very rich premium
- **ALBATROSS** — random walk + rich premium (vol-mispricing play)
- **DAY-TRADE only** — intraday trender, not a swing setup
- **SKIP** — pre-earnings without long-vol setup, M&A event, random walk without mispricing, flow disagreement, etc.

See `strategy_routing_explained.html` for the full mapping and the three-axis decision frame.

## Schema

Two tables:
- `hurst_readings` — 40+ columns per ticker per day: Hurst values per TF, regime label, Vol Sig components + score, VPVR levels, IV, expected/historical move, earnings date, cascade verdict, conviction.
- `iv_snapshots` — daily ATM IV + straddle mid history. Source for true IV rank once 30+ days accumulate.

## Caveat on credentials

Any credentials ever committed to git or shared in a chat transcript should be rotated. The `.gitignore` excludes `.env` from the start; nothing in the repo contains live secrets.
