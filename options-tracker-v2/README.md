# options-tracker-v2

Flask options tracker fed directly by a ThetaData Terminal v3 REST server
(no Alpha Vantage, no cron). A background scheduler scans every
SCAN_INTERVAL_MIN minutes (default 5) inside the web process; scans only run
during US market hours.

Run: `pip install -r requirements.txt; gunicorn app:app --workers 1 --threads 4`

- Keep `--workers 1` so only one scheduler runs.
- The host must be able to reach THETA_TERMINAL_URL (default is a tailnet IP).
- Data lives in the `DB_SCHEMA` schema (default `optracker2`). See `.env.example`.
- Health: `/healthz`; Theta reachability: `theta_ok` in `/api/status`.
