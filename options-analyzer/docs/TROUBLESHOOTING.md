# Troubleshooting (code | symptom | cause | fix)
| Code | Symptom | Cause | Fix |
|---|---|---|---|
| F14-E1 | Start fails `Missing required environment variable(s): X` | env var unset | Set X in Render env / `.env` |
| F14-E2 | Start fails `Baseline expects existing legacy tables` | DATABASE_URL/DB_SCHEMA points at a DB without the legacy schema | Check DSN and `DB_SCHEMA`; local: `make localdb` |
| F14-E3 | `/healthz` 503 `{"db": "<ExcName>"}` | DB unreachable / pool exhausted | `make diagnose URL=...`; check DB status and pool (<=5) |
| F14-E4 | pytest exits `TEST_DATABASE_URL must be local` | test URL not localhost | Unset it or point at `make localdb` DB |
| F01-E1 | Login always 401 `Invalid username or password` | `CREDENTIALS_JSON` unset/invalid (server logs `Warning: CREDENTIALS_JSON is invalid`) or hash not md5 hex | Set `{"user":"<md5 of password>"}` in Render env |
| F01-E2 | Every page redirects to `/login` after login | `FLASK_SECRET_KEY` differs between workers/restarts | Set a fixed `FLASK_SECRET_KEY` |
| F03-E1 | `POST /api/strategy/cost-basis` 500 | non-numeric `cost_basis` (legacy behavior, preserved) | Send a number or empty string |
| F07-E1 | Scan result `errors: ["XYZ 2026-..: Alpha Vantage error: ..."]` | AV rate limit / entitlement, or `ALPHAVANTAGE_API_KEY` unset (`RuntimeError`) | Set key on Render; check AV plan; retry next cycle |
| F07-E2 | `scan.py` prints `scan skipped: JOBS_ENABLED is not true` | Intentional until switchover | Set `JOBS_ENABLED=true` only after SWITCH_DATE |
| F05-E1 | Series chart empty for a strategy | Some leg lacks a quote at every timestamp, or scans fell on a holiday | Run Scan now when market is open; check legs match chain strikes |
| F09-E1 | Screenshot import 500 `ANTHROPIC_API_KEY not set` | env var missing on Render | Set `ANTHROPIC_API_KEY` |
| F09-E2 | Screenshot import 422 `Could not parse contracts` (body has `raw`) | model reply not valid JSON | Retry with a clearer/cropped screenshot |
| F09-E3 | Screenshot import 500 with API error text | Anthropic auth/model/quota error; `ANTHROPIC_MODEL` invalid | Check key, quota, model name |
| F10-E1 | Surface shows `no pricing inputs captured yet — run a scan first` | no snapshot with underlying/vol for a leg (scan not run; `JOBS_ENABLED=false` here) | Click Scan now while market open |
| F10-E2 | Surface tab "Failed to load surfaces: could not load Plotly" | jsdelivr CDN blocked | Allow cdn.jsdelivr.net |
