# PLAN — options-analyzer (rebuild of hathavale/options-tracker)

Stack: **keep Python 3.11 / Flask / psycopg3 / gunicorn** (same as legacy; needed for in-place switchover). Details of old code: `docs/inventory.md` (section refs §N below).

## Hosting baseline (from legacy/render.yaml; CURRENT_HOSTING was unfilled)
| Item | Value |
|---|---|
| Web service `options-tracker` | python, plan **free**, region **oregon** (confirmed via Render API 2026-11-22), `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`, PYTHON_VERSION 3.11.11 |
| Cron `options-scan` | python, plan **starter (paid)**, region oregon, `*/5 13-21 * * 1-5` UTC, `python scan.py` |
| Database | External Neon Postgres 17 (no Render-hosted DB exists; confirmed via Render API + pg_dump 2026-11-22); plan not confirmed; schema `optracker`. Backup `backups/optracker-20261122.dump` restore-tested (counts matched). Shared DB had 0 contracts/snapshots at backup time. |
| Env vars (names) | ANTHROPIC_API_KEY, ALPHAVANTAGE_API_KEY, DATABASE_URL, FLASK_SECRET_KEY, CREDENTIALS_JSON, BYPASS_AUTH, SKEW_API_KEYS (group `optracker-secrets`); optional SCAN_INTERVAL_MIN, RISK_FREE_RATE, SKEW_CACHE_MIN, SKEW_API_RATE_PER_MIN |
| Monthly cost | Exact figure not provided. User decision: new app mirrors current hosting (same plans/region/DB); temporary overlap may up to **double** cost until switchover, then back to baseline. Post-switchover ceiling = current cost. |

New app until switchover: one temp **free** web service, `JOBS_ENABLED=false`. Cron: at switchover re-point existing `options-scan` cron at new code (no new paid service). Interim scanning stays on old cron.

## Shared-database notes
- **No migration tool in legacy.** Schema = idempotent `init_db()` (db.py:94, §9). New app: own history table `optracker_new_migrations`, baseline "0001 = existing schema" marked applied without running DDL. New tables/nullable cols only.
- Do NOT call legacy-style `init_db()` DDL that drops/alters (the `DROP CONSTRAINT` at db.py:137-139 is already applied; omit it).
- Formats to match exactly (§10): expiration TEXT `YYYY-MM-DD` (expiry 16:00 ET); timestamps TIMESTAMPTZ written UTC; DECIMAL money; side `long/short`; option_type `call/put`; source `scan/backfill`; OCC id `SYMBOL YYMMDD C|P strike*1000 pad 8`; ticker regex `^[A-Z][A-Z0-9.\-]{0,9}$`; passwords = unsalted md5 hex in `CREDENTIALS_JSON` (must stay, creds shared); JSON quirks: Decimals as strings in `/api/contracts`, `/api/holidays` (app.py:96).
- Old-app jobs (§7): Render cron `options-scan` writes `optracker_snapshots` (+ `contracts.contract_id`, holiday seed). Local APScheduler only under `__main__`. New app: scan code identical but gated by `JOBS_ENABLED`; no in-process scheduler on Render.
- Tables: optracker_contracts, optracker_snapshots, optracker_holidays, optracker_skew_symbols, optracker_skew_snapshots (§3).

## Features
| ID | Name | Legacy ref | Stage | Done |
|---|---|---|---|---|
| F01 | Login/logout, session gate, 401 JSON vs redirect, BYPASS_AUTH | auth.py:24-98, app.py:38-51 | 2 | [x] |
| F02 | Market clock + holidays table/seed + `/api/holidays` | market_data.py:13-34, db.py:35-65,182-193, app.py:318 | 2 | [x] |
| F03 | Contracts list/add/delete/purge-all | app.py:100-117,179-184 | 2 | [x] |
| F04 | Bulk add + auto-grouping + cost basis | app.py:130-176, db.py:274-325 | 2 | [x] |
| F05 | Series chart data (ranges, net price, spread split, cost basis sign) + `/api/status` | app.py:284,306, db.py:455-903 | 3 | [x] |
| F06 | Pricing model (American/IV, Yang-Zhang vol) + Alpha Vantage client | market_data.py, db.py:481-760 | 3 | [x] |
| F07 | Scanner + `scan.py` + `/api/scan` + market gate | scanner.py, scan.py, app.py:273 | 3 | [x] |
| F08 | Tracker UI tab (form, table, charts, holidays, paste zone) | index.html:152-206 | 3 | [x] |
| F09 | Screenshot import (Claude Vision) + review modal | app.py:212-270, index.html:505 | 4 | [x] |
| F10 | Price surface tab + `/api/surface` | app.py:290, index.html:213 | 4 | [x] |
| F11 | Skew watchlist + `/api/skew*` + vol_skew analytics + history snapshots | app.py:332-410, vol_skew.py, db.py:200-230,928-1060 | 5 | [ ] |
| F12 | Vol skew tab UI | index.html:232-340 | 5 | [ ] |
| F13 | `/api/v1` read API (keys, rate limit, CSV, openapi) + Help tab | skew_api.py, index.html:345-500 | 5 | [ ] |
| F14 | Healthz, config fail-fast, CI, Makefile (new) | — | 1 | [x] |

### Acceptance criteria (Given/When/Then)
- **F01** G valid user/md5 in CREDENTIALS_JSON, W POST /auth/login, T 200 `Login successful` + session; bad creds 401 `Invalid username or password`; missing field 400 `Username and password are required`. G unauth, W GET `/api/x`, T 401 `Unauthorized` JSON; GET `/` redirects `/login`; static bypasses gate.
- **F02** G a date in 2026-2028 holidays, W market check at 10:00 ET that day, T closed; Mon-Fri 09:30-16:00 ET inclusive otherwise open. Seed uses ON CONFLICT DO NOTHING.
- **F03** G valid payload, W POST /api/contracts, T row saved; each validation message from §4 returned verbatim with 400; DELETE `/all` removes contracts and cascades snapshots; sort order per db.py:258.
- **F04** G bulk list incl. negative qty, W POST bulk, T side=short, qty abs (0→1), bad items skipped, count returned; blank strategy auto-groups ≤2 legs; cost-basis save persists.
- **F05** G snapshots, W GET /api/series?range=1d|5d|30d|all, T float 4dp, holidays dropped, 4 legs split into two spreads, default 5d; incomplete-leg scans excluded.
- **F06** G fixed inputs, W price a leg, T output equals legacy functions' output (golden values taken from running `legacy/`).
- **F07** G market closed, W scan, T `{skipped, reason:"market closed"}`; no contracts → `no contracts`; open → one batch snapshot rows with shared `scanned_at`; exit 1 on error; `--force` bypasses gate; no scan when `JOBS_ENABLED=false` for scheduled entrypoint (manual Scan now still works).
- **F08** G logged in, W open Tracker, T look/feel unchanged (same templates/CSS/JS), timers 30 s status / 60 s contracts.
- **F09** G image b64, W POST /api/import-screenshot, T errors as §4 (no key 500, no image 400, >14M chars 400, parse fail 422); valid → contracts JSON.
- **F10** G a strategy, W GET /api/surface with vol_shift clamp ±1, T grid matches legacy.
- **F11** G symbols, W GET/POST/DELETE watchlist, T ≤8 symbols, regex validation, cached SKEW_CACHE_MIN; history appends snapshot unless <5 min since last; days clamp 1-365; expiries default 8 clamp 2-12.
- **F12** G watchlist, W open Vol skew tab, T charts/table sorted rr25 desc as legacy.
- **F13** G SKEW_API_KEYS set, W call with X-API-Key / Bearer / ?api_key, T 200; bad key 401; none configured 503; over rate 429+Retry-After; `format=csv` works; `/api/v1/meta` open.
- **F14** G env missing, W app starts, T fails fast naming var; `/healthz` 200 with DB check.

## Stages
1. **Skeleton live on shared DB** (F14): config, pool ≤5, `/healthz`, Makefile, CI, `.env.example`, README, migrations baseline.
2. **Auth + contracts core** (F01-F04).
3. **Pricing, scanner, series, tracker UI** (F05-F08).
4. **Screenshot import + price surface** (F09-F10).
5. **Vol skew + public API + Help; parity pass + switchover** (F11-F13, then last-stage parity checklist). May split into 5/6 if too big.

## DECISIONS (user, Stage 0)
- Hosting: same as current; overlap doubling OK. Schema freeze in old app: agreed. Legacy flaws below: **preserve behavior for now; REMIND USER TO FIX in the last stage (before switchover) and again in MAINTENANCE.md**.
- Local DB: user said "proceed" without supplying a dump; Stage 1 builds the local schema from legacy `init_db()` (db.py:94-231) instead. No access to the shared DB until a backup is confirmed.

## Legacy flaws (fix later; reminder required)
1. `FLASK_SECRET_KEY` falls back to `dev-secret` (app.py:29) → propose **fail fast** when unset in production. Only risk: if Render has it unset today, sessions break at switch (users just log in again).
2. `BYPASS_AUTH` also removes API-key requirement (skew_api.py:177-178) → keep? (Default keep; flagged.)
3. `/api/skew/history` with all-invalid symbols returns all symbols (db.py:1049-1053) → propose return empty.
4. Cost-basis non-numeric → 500 (app.py:173) → propose 400 `cost_basis must be a number`.
5. Plotly comment/size, image-limit message "~10MB" mismatch → keep as-is.
6. Hardcoded Anthropic model `claude-sonnet-5` (app.py:233) → keep, make overridable by env `ANTHROPIC_MODEL` (additive).
7. Drop nothing otherwise; no features proposed for removal.

## Inventory coverage
Routes §1 → F01 (login/logout), F03/F04/F05/F07/F09/F10/F11, F13; UI tabs §2 → F08/F10/F12/F13/F09 modal; tables §3 → F02/F03/F05/F11; env §6 → F14; jobs §7 → F07; auth §8 → F01/F13; migrations §9 → Stage 1; formats §10 → shared-DB notes; hosting §11 → baseline; odd behavior §12 → F03-F13 criteria + approval list.

## Stage status
- Stage 1 (F14): done. Temp service `options-analyzer-temp` (Render, free, oregon) https://options-analyzer-temp.onrender.com, repo github.com/hathavale/options-analyzer (private). Uses Neon DIRECT host for DATABASE_URL (pooler rejects startup `options`). Env set: DATABASE_URL, JOBS_ENABLED=false, PYTHON_VERSION. Code pushed via `git subtree split -P options-analyzer` (hashes differ from parent repo; trees identical).
- Stage 2 (F01-F04): done. `make check` 33 tests, deployed to temp service (smoke OK, login + /api/holidays verified by user), checker PASS. `/` is a placeholder until F08. New env: CREDENTIALS_JSON, BYPASS_AUTH (must be set on temp service to log in). Holiday seed runs at startup (ON CONFLICT DO NOTHING; no-op on shared DB, no migration added).
- Stage 3 (F05-F08): done. `make check` 57 tests, pushed to temp service (smoke OK, static + auth gate verified), `checker` PASS. Needs env `ALPHAVANTAGE_API_KEY` (+ optional `SCAN_INTERVAL_MIN`, `RISK_FREE_RATE`) on Render; user to verify login + Scan now. Notes: `scan.py` is a no-op unless `JOBS_ENABLED=true` (even with `--force`); screenshot paste zone/modal are in the UI but `/api/import-screenshot` arrives in Stage 4 (F09); only the Tracker tab is shown until Stages 4-5 add the others.
- Stage 4 (F09-F10): `make check` 73 tests, pushed to temp service (smoke OK, `/healthz` 200, `surface.js` served). New env: `ANTHROPIC_API_KEY` (required for import), optional `ANTHROPIC_MODEL` (default `claude-sonnet-5`); new dep `anthropic==2.12.0`. Surface logic golden-tested against `legacy/`. Needs `ANTHROPIC_API_KEY` set on Render; user to verify a live import and the surface tab (scan first, market open). `checker` PASS, tagged `stage-4`.
