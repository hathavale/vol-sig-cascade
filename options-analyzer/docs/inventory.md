# Legacy Flask app inventory

Source: `legacy/` (read-only). Paths relative to `legacy/`.

## 1. Routes / pages

| Method | Path | Handler | File:line | Auth | Notes |
|---|---|---|---|---|---|
| GET | `/` | `index` | app.py:87 | session | renders `index.html`, passes `interval` |
| GET | `/api/contracts` | `api_list_contracts` | app.py:100 | session | |
| POST | `/api/contracts` | `api_add_contract` | app.py:105 | session | |
| POST | `/api/contracts/bulk` | `api_bulk_contracts` | app.py:130 | session | |
| POST | `/api/strategy/cost-basis` | `api_save_cost_basis` | app.py:162 | session | |
| DELETE | `/api/contracts/<int:pk>` | `api_delete_contract` | app.py:179 | session | |
| DELETE | `/api/contracts/all` | `api_purge_contracts` | app.py:184 | session | |
| POST | `/api/import-screenshot` | `api_import_screenshot` | app.py:212 | session | Claude Vision |
| POST | `/api/scan` | `api_scan` | app.py:273 | session | non-forced scan |
| GET | `/api/series` | `api_series` | app.py:284 | session | `?range=` |
| GET | `/api/surface` | `api_surface` | app.py:290 | session | `?strategy=`, `?vol_shift=` |
| GET | `/api/status` | `api_status` | app.py:306 | session | |
| GET | `/api/holidays` | `api_holidays` | app.py:318 | session | |
| GET | `/api/skew/symbols` | `api_skew_symbols` | app.py:332 | session | |
| POST | `/api/skew/symbols` | `api_add_skew_symbols` | app.py:337 | session | |
| DELETE | `/api/skew/symbols/<symbol>` | `api_delete_skew_symbol` | app.py:354 | session | |
| DELETE | `/api/skew/symbols/all` | `api_purge_skew_symbols` | app.py:359 | session | |
| GET | `/api/skew` | `api_skew` | app.py:364 | session | `symbols`, `expiries`, `refresh` |
| GET | `/api/skew/history` | `api_skew_history` | app.py:399 | session | `symbols`, `days` |
| GET | `/login` | `login` | auth.py:71 | public | redirects to `/` if authed |
| POST | `/auth/login` | `auth_login` | auth.py:78 | public | JSON in/out |
| GET | `/logout` | `logout` | auth.py:95 | public | |
| GET | `/api/v1/meta` | `api_meta` | skew_api.py:321 | none | config only |
| GET | `/api/v1/skew/symbols` | `api_symbols` | skew_api.py:344 | key or session | |
| GET | `/api/v1/skew/summary` | `api_summary` | skew_api.py:353 | key or session | `format=csv` |
| GET | `/api/v1/skew/history` | `api_history` | skew_api.py:366 | key or session | `days`, `format=csv`; no AV call |
| GET | `/api/v1/skew` | `api_skew` | skew_api.py:383 | key or session | full analytics |
| GET | `/api/v1/skew/<symbol>` | `api_symbol` | skew_api.py:393 | key or session | |
| GET | `/api/v1/skew/<symbol>/curve` | `api_curve` | skew_api.py:400 | key or session | `expiration`, `format=csv` |
| GET | `/api/v1/skew/<symbol>/term` | `api_term` | skew_api.py:427 | key or session | |
| GET | `/api/v1/skew/<symbol>/surface` | `api_surface` | skew_api.py:439 | key or session | 404 if no overlap |
| GET | `/api/v1/openapi.json` | `api_openapi` | skew_api.py:497 | key or session | |

Static files bypass the gate (app.py:41). Gate: app.py:38-51. `/api/*` unauth returns 401 JSON; other paths redirect to `/login`.

## 2. UI (`templates/index.html`)

Top nav `#view-tabs` (index.html:135-140); panes are `#view-<name>`.

| Tab | Pane | Line | Contents (line) |
|---|---|---|---|
| Tracker | `#view-tracker` | 152 | Add-contract form (154-166), Tracked contracts table (177-188), Charts with range seg 1D/5D/30D/All (194-199), Upcoming holidays (206), paste zone (169) |
| Price surface | `#view-surface` | 213 | One surface per position (216), vol slider |
| Vol skew | `#view-skew` | 232 | Skew watchlist input (235-244), front-expiry table (256-265), 25Δ RR chart (281), ATM term structure (292), skew curve by expiry (302), IV surface (319), measured history (330, note 338) |
| Help | `#view-help` | 345 | Vol skew API reference (347), auth (375), endpoints (393), response fields (401), examples (448-462), errors/limits (464) |
| (modal) | `#import-modal` | 505 | Screenshot import review; "Add" posts `/api/contracts/bulk` |

Libraries: Chart.js 4.4.0 from CDN (index.html:7); Plotly 2.35.2 lazy-loaded (index.html:857-861). Comment at index.html:848 still says "Plotly (~3.5 MB)" for the surface.

Timers: status every 30 s (index.html:1726); contracts every 60 s, chart reload only when market open (index.html:1729).

## 3. Data models (`db.py`, schema `optracker`, SCHEMA at db.py:24)

**optracker_contracts** (DDL db.py:102-142)

| Column | Type | Null/default | Line |
|---|---|---|---|
| id | BIGSERIAL PK | | 103 |
| strategy | TEXT | NOT NULL DEFAULT '' | 104, ADD COL 119-121 |
| symbol | TEXT | NOT NULL | 105 |
| option_type | TEXT | NOT NULL ('call'/'put') | 106 |
| strike | DECIMAL | NOT NULL | 107 |
| expiration | TEXT | NOT NULL ('YYYY-MM-DD') | 108 |
| contract_id | TEXT | DEFAULT '' (OCC) | 109 |
| label | TEXT | NOT NULL DEFAULT '' | 110 |
| active | BOOLEAN | NOT NULL DEFAULT TRUE | 111 |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT now() | 112 |
| side | TEXT | NOT NULL DEFAULT 'long' ('long'/'short') | 125 |
| quantity | DECIMAL | NOT NULL DEFAULT 1 | 129 |
| cost_basis | DECIMAL | nullable | 134 |

Unique index `uq_contract_leg (strategy, symbol, option_type, strike, expiration)` db.py:141-142. Old constraint `optracker_contracts_symbol_option_type_strike_expiration_key` dropped db.py:137-139.

**optracker_snapshots** (db.py:146-178)

| Column | Type | Line |
|---|---|---|
| id | BIGSERIAL PK | 147 |
| contract_pk | BIGINT NOT NULL FK optracker_contracts(id) ON DELETE CASCADE | 148-149 |
| scanned_at | TIMESTAMPTZ NOT NULL | 150 |
| mid, bid, ask | DECIMAL | 151-153 |
| volume | BIGINT | 154 |
| open_interest | BIGINT | 155 |
| source | TEXT NOT NULL DEFAULT 'scan' ('scan' / 'backfill') | 167-168 |
| underlying, sigma, sigma_iv, div_yield, rate | DECIMAL | 175-178 |

Index `idx_snap_contract_time (contract_pk, scanned_at)` db.py:160-161.

**optracker_holidays** (db.py:182-193): `holiday_date DATE PK`, `name TEXT NOT NULL`. Seeded from `MARKET_HOLIDAYS` (db.py:35-65, 2026-2028) with ON CONFLICT DO NOTHING.

**optracker_skew_symbols** (db.py:200-205): `symbol TEXT PK`, `added_at TIMESTAMPTZ NOT NULL DEFAULT now()`.

**optracker_skew_snapshots** (db.py:210-230): `id BIGSERIAL PK`, `symbol TEXT NOT NULL`, `captured_at TIMESTAMPTZ NOT NULL`, `spot, dte, atm_iv, iv25p, iv25c, rr25, fly25, slope, term_slope DECIMAL`, `expiration TEXT`. Index `idx_skew_symbol_time (symbol, captured_at)` db.py:228-229.

## 4. Validation rules and exact messages

| Where | Rule | Status | Message |
|---|---|---|---|
| app.py:112-113 | symbol empty | 400 | `symbol is required` |
| app.py:114-115 | option_type not call/put | 400 | `option_type must be 'call' or 'put'` |
| app.py:116-117 | expiration empty (format NOT checked) | 400 | `expiration (YYYY-MM-DD) is required` |
| app.py:118-121 | strike not float (no >0 check) | 400 | `strike must be a number` |
| app.py:215 | no API key | 500 | `ANTHROPIC_API_KEY not set` |
| app.py:218-219 | no image | 400 | `No image data provided` |
| app.py:226-227 | base64 >14,000,000 chars | 400 | `Image too large (max ~10MB)` |
| app.py:259 | no `[` found | 200 | `{"contracts": []}` |
| app.py:265 | JSON parse fail | 422 | `Could not parse contracts from screenshot` + `raw` |
| app.py:267 | other exception | 500 | `str(e)` |
| app.py:346 | symbols not list/str | 400 | `symbols must be a list or a delimited string` |
| app.py:349 | none valid | 400 | `no valid tickers in: ` + first 5 rejected |
| app.py:380 | >8 symbols | 400 | `at most 8 symbols at a time` |
| app.py:50 | unauth /api | 401 | `Unauthorized` |
| auth.py:84 | missing user/pass | 400 | `Username and password are required` |
| auth.py:91 | success | 200 | `Login successful` |
| auth.py:92 | bad creds | 401 | `Invalid username or password` |
| skew_api.py:92 | format not json/csv | 400 | `format must be 'json' or 'csv'` |
| skew_api.py:206 | non-int param | 400 | `<name> must be an integer` |
| skew_api.py:215 | bad ticker | 400 | `<symbol!r> does not look like a ticker` |
| skew_api.py:228 | >8 symbols | 400 | `at most 8 symbols at a time` (code `too_many_symbols`) |
| skew_api.py:172 | bad key | 401 | `invalid API key` |
| skew_api.py:181-182 | key required | 401 | `an API key is required: send X-API-Key, Authorization: Bearer <key>, or ?api_key=` |
| skew_api.py:185-186 | no keys configured | 503 | `no API keys are configured on this deployment — set SKEW_API_KEYS to enable programmatic access` |
| skew_api.py:190-191 | rate limit | 429 | `rate limit of N requests/min exceeded` + `Retry-After` |
| skew_api.py:247, 262 | upstream/AV error | 502 | `upstream_error` |
| skew_api.py:305 | no fitted expiries | 404 | `no fitted expirations for <sym>` |
| skew_api.py:313-314 | expiration not fitted | 404 | `expiration X is not among the fitted dates: ...` |
| skew_api.py:448-449 | no surface | 404 | `the fitted expirations do not overlap enough in moneyness to build a surface` |

Ticker regex `^[A-Z][A-Z0-9.\-]{0,9}$` after upper/strip (db.py:928, 935-938). Strikes stored as DECIMAL, no sign check. Quantity not validated (`p.get("quantity") or 1`, app.py:124).

## 5. External APIs

| Service | Endpoint / call | File:line | Params / notes |
|---|---|---|---|
| Alpha Vantage | `https://www.alphavantage.co/query` | market_data.py:9 | timeout 20 s everywhere |
| AV | `REALTIME_OPTIONS` | market_data.py:42-50 | `require_greeks=true`, optional `expiration`; success check `message == "success"` |
| AV | `GLOBAL_QUOTE` | market_data.py:111 | spot fallback |
| AV | `TREASURY_YIELD` | market_data.py:163-166 | `interval=daily`, `maturity=3month`; value /100 |
| AV | `OVERVIEW` | market_data.py:197 | `DividendYield`; missing -> 0.0 |
| AV | `TIME_SERIES_DAILY` | market_data.py:246-251 | `outputsize=compact`; 20-day Yang-Zhang vol |
| Anthropic | `client.messages.create` | app.py:231-243 | model `claude-sonnet-5`, max_tokens 2000, image block |
| CDN | chart.js 4.4.0 | index.html:7 | |
| CDN | plotly.js-dist-min 2.35.2 | index.html:860 | lazy |

## 6. Env var names (values never recorded)

| Name | Read at | Default |
|---|---|---|
| ANTHROPIC_API_KEY | app.py:25 | "" |
| SCAN_INTERVAL_MIN | app.py:26 | 5 |
| FLASK_SECRET_KEY | app.py:29 | `dev-secret` |
| PORT | app.py:420 | 5001 (local only) |
| CREDENTIALS_JSON | auth.py:24 | `{}` |
| BYPASS_AUTH | auth.py:40 | False |
| DATABASE_URL | db.py:73 | required (RuntimeError) |
| RISK_FREE_RATE | db.py:30, market_data.py:188, vol_skew.py:398 | 0.04 |
| ALPHAVANTAGE_API_KEY | market_data.py:18 | required (RuntimeError) |
| SKEW_CACHE_MIN | vol_skew.py:290, skew_api.py:326 | 10 |
| SKEW_API_KEYS | skew_api.py:105 | "" (API off) |
| SKEW_API_RATE_PER_MIN | skew_api.py:137 | 60 (0 disables) |

`.env` loaded via dotenv: app.py:16, scan.py:12. `.env.example` lists these names; `render.yaml` syncs ANTHROPIC_API_KEY, ALPHAVANTAGE_API_KEY, DATABASE_URL, FLASK_SECRET_KEY, CREDENTIALS_JSON, BYPASS_AUTH (value "False"), SKEW_API_KEYS (render.yaml:5-20). Not in render.yaml: SCAN_INTERVAL_MIN, PORT, RISK_FREE_RATE, SKEW_CACHE_MIN, SKEW_API_RATE_PER_MIN.

## 7. Scheduled jobs and writes

| Job | Trigger | File:line | Writes |
|---|---|---|---|
| Render cron `options-scan` | `*/5 13-21 * * 1-5` (UTC), `python scan.py` | render.yaml:37-47, scan.py:16-21 | `optracker_snapshots` (one batch, shared `scanned_at`); `optracker_contracts.contract_id` (scanner.py:88); `init_db` DDL/holiday seed (scanner.py:41). Exit 1 if any error. `--force` bypasses market-hours gate |
| APScheduler `scan` (local only) | interval `SCAN_INTERVAL_MIN`, UTC, max_instances=1, coalesce | app.py:410-416, started only under `__main__` (app.py:419-423) | same as above |

Market gate: scanner.py:42-44 (skips with `reason: "market closed"`), `no contracts` at scanner.py:48. No scheduler under gunicorn, so the web dyno never scans on Render.

## 8. Auth and password hashing

- Login: `username` + `password` JSON, md5 hex of password compared to `CREDENTIALS_JSON[username]` with `==` (auth.py:86-88). Not salted, not constant-time, no lockout or rate limit.
- Session: Flask signed cookie, keys `user_id`, `username` (auth.py:89-90). Logout clears session (auth.py:97).
- `is_authenticated()` = `BYPASS_AUTH` or `"user_id" in session` (auth.py:43-44). Bypass user name `bypass_user` (auth.py:49).
- `CREDENTIALS_JSON` parsed as JSON, falls back to `ast.literal_eval`; invalid -> warning print, empty creds (auth.py:26-36).
- API keys: `hmac.compare_digest` against `SKEW_API_KEYS` (skew_api.py:119-124). Rate-limit identity = sha256(key)[:16] (skew_api.py:175-176). Keys presented via `X-API-Key`, `Authorization: Bearer`, or `?api_key=` (skew_api.py:108-116).

## 9. Migration tool and schema creation

- No migration tool (no Alembic, no version table, no history table). Searched: none found.
- Schema is created by `db.init_db()` (db.py:94-231), idempotent: `CREATE SCHEMA/TABLE IF NOT EXISTS`, `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, `DROP CONSTRAINT IF EXISTS`, `CREATE INDEX/UNIQUE INDEX IF NOT EXISTS`, holiday `ON CONFLICT DO NOTHING`.
- Called from: first request per process (app.py:55-58) and every scan (scanner.py:41).
- Migration history: none recorded. Inline comments only (db.py:116-117, 163-165, 170-174).

## 10. Data formats

| Item | Format | Where |
|---|---|---|
| expiration | TEXT `YYYY-MM-DD`; expiry instant = 16:00 America/New_York | db.py:108, 481, 523 |
| holiday_date | DATE | db.py:183 |
| scanned_at / captured_at / created_at / added_at | TIMESTAMPTZ; set in UTC (`datetime.now(timezone.utc)`) | scanner.py:55, db.py:1002 |
| Market-hours clock | America/New_York, 09:30-16:00 inclusive, Mon-Fri, holidays excluded | market_data.py:13-34 |
| Market date for series filter | ET calendar date | db.py:808-809 |
| Timestamps in JSON | `datetime.isoformat()` (`/api/series`, skew history); `default=str` elsewhere gives `str(datetime)` with space separator (app.py:96, skew_api.py:68) | |
| Money | Postgres DECIMAL -> Decimal; `/api/contracts` and `/api/holidays` JSON get Decimal as strings via `default=str` (app.py:96) | |
| Price fields in series | float, rounded to 4 dp | db.py:893-895 |
| Net sign | + = debit, - = credit | db.py:762-766 |
| Rates / IV / spot | decimals (0.04 = 4%) | market_data.py:163-166, vol_skew.py:144 |
| IV / moneyness / delta / spread rounding | iv 6 dp, moneyness 6 dp, delta 4 dp, spread_pct 4 dp, dte 2 dp, t 6 dp | vol_skew.py:141-210 |
| Volume / OI | int, `int(x or 0)` | scanner.py:95-96 |
| OCC id | `SYMBOL YYMMDD C|P strike*1000 zero-pad 8` | db.py:237-245 |
| Range keys | `1d`, `5d`, `30d`, `all`; unknown -> all history | db.py:455-461 |
| Series `t` | ISO string from `scanned_at` | db.py:846 |
| Shape values | `put skew`, `call skew`, `smile`, `flat`, `n/a` (threshold 0.02 = 2 vol pts) | vol_skew.py:266-281 |
| Side values | `long`, `short` | db.py:324 |
| option_type | `call`, `put` | app.py:114 |
| Skew source | `scan` default; `backfill` reserved | db.py:166-168 |
| Scan skip reasons | `market closed`, `no contracts` | scanner.py:44, 48 |
| CSV | `None` -> empty string; `Content-Disposition` attachment | skew_api.py:76-86 |

## 11. Hosting and deploy (render.yaml)

| Item | Value | Line |
|---|---|---|
| Web service | `options-tracker`, python, plan `free` | render.yaml:24-27 |
| Web build | `pip install -r requirements.txt` | render.yaml:28 |
| Web start | `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120` | render.yaml:29 |
| Cron | `options-scan`, python, plan `starter`, schedule `*/5 13-21 * * 1-5` | render.yaml:37-41 |
| Cron build | `pip install -r requirements.txt` | render.yaml:42 |
| Cron start | `python scan.py` | render.yaml:43 |
| Python | `PYTHON_VERSION` = "3.11.11" (both) | render.yaml:33, 47 |
| Env group | `optracker-secrets` | render.yaml:4-20 |
| requirements | Flask==3.0.3, python-dotenv==1.0.1, psycopg[binary]==3.2.1, anthropic>=0.69.0, requests==2.32.3, APScheduler==3.10.4, gunicorn==23.0.0 | requirements.txt:1-7 |
| Local run | 127.0.0.1, `PORT` default 5001, `debug=True`, `use_reloader=False` | app.py:419-423 |

## 12. Odd behavior

- **Secret default**: `FLASK_SECRET_KEY` falls back to `dev-secret` (app.py:29). Unset on Render means forgeable sessions.
- **Bypass reaches the API**: with `BYPASS_AUTH` true, `is_authenticated()` is true, so `/api/v1/*` needs no key (skew_api.py:177-178).
- **Skew history filter**: if every symbol token is invalid, `get_skew_history` drops them and returns all symbols (db.py:1049-1053). `/api/skew/history?symbols=!!!` therefore returns everything.
- **Bulk import swallows errors**: `api_bulk_contracts` skips bad items silently and returns only a count (app.py:157-158).
- **Cost basis unguarded**: `float(cb)` in app.py:173 raises a 500 on non-numeric input.
- **Quantity**: `abs(qn) or 1` makes 0 into 1 (app.py:154, db.py:325). Negative quantity in bulk infers side as short (app.py:147).
- **Net price ignores quantity**: all series and surface values are per-unit, one of each leg (db.py:759-764, 696-697).
- **Cost basis sign**: magnitude as typed, sign follows last net price; defaults +1 when no price (db.py:900-903).
- **Incomplete timestamps dropped**: any leg missing mid excludes that scan from the net (db.py:867-868, 890).
- **Four-leg split**: 4 legs always charted as two spreads, named "Put spread"/"Call spread" or "Lower spread"/"Upper spread" (db.py:730-752). Surface does not split (db.py:689-690).
- **Auto-group cap**: blank-strategy groups hold at most 2 legs, then `SYM 2` etc. (db.py:274, 277-317).
- **Holiday/weekend filter**: series drop snapshots on ET holidays (db.py:806-809); projection skips weekends (db.py:539).
- **Mid fallback**: mark is returned unrounded, (bid+ask)/2 rounded to 4 dp (market_data.py:79-89).
- **Parity spot sanity**: used only if within 10% of GLOBAL_QUOTE (scanner.py:79-81).
- **Image limit mismatch**: check is 14,000,000 base64 chars, message says "~10MB" (app.py:226-227).
- **Hardcoded model**: `claude-sonnet-5` (app.py:233).
- **Expiration not validated**: only non-empty (app.py:116-117). Bad date fails later in pricing and returns None.
- **Scheduler cadence**: Render cadence comes from the cron string, not `SCAN_INTERVAL_MIN`. `SCAN_INTERVAL_MIN` only drives the UI label and the local scheduler (app.py:89, 413).
- **Cron window**: 13-21 UTC covers 09:30-16:00 ET in both EST and EDT. The in-code market check does the real gating.
- **Symbol dedupe**: skew analyze dedupes preserving first occurrence and uppercases (vol_skew.py:392-405).
- **Sorting**: contracts `ORDER BY strategy, symbol, expiration, strike, option_type` (db.py:258); watchlist `ORDER BY added_at, symbol` (db.py:946); holidays by date (db.py:415, 419); history `ORDER BY symbol, captured_at` (db.py:1060); UI skew table sorted by rr25 desc with null as -9 (index.html:1171-1172); RR chart sorted desc (index.html:1200); server summary rows unsorted (skew_api.py:281-297).
- **Defaults**: `/api/series` range default `5d` (app.py:286); `/api/skew` expiries default 8, clamped 2-12, invalid -> 8 (app.py:382-384); `/api/skew/history` days default 30, clamp 1-365 (app.py:404-406); `vol_shift` clamp ±1.0 (app.py:302).
- **Dup suppression**: skew history skips a symbol row within 5 min of the last (db.py:930-932, 1016-1025).
- **Scan result on Render**: web `/api/status` `last_result` is None because cron runs in a separate process; `last_run` falls back to DB max(scanned_at) (app.py:311-312).
