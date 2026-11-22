# Troubleshooting (code | symptom | cause | fix)
| Code | Symptom | Cause | Fix |
|---|---|---|---|
| F14-E1 | Start fails `Missing required environment variable(s): X` | env var unset | Set X in Render env / `.env` |
| F14-E2 | Start fails `Baseline expects existing legacy tables` | DATABASE_URL/DB_SCHEMA points at a DB without the legacy schema | Check DSN and `DB_SCHEMA`; local: `make localdb` |
| F14-E3 | `/healthz` 503 `{"db": "<ExcName>"}` | DB unreachable / pool exhausted | `make diagnose URL=...`; check DB status and pool (<=5) |
| F14-E4 | pytest exits `TEST_DATABASE_URL must be local` | test URL not localhost | Unset it or point at `make localdb` DB |
