# options-tracker-v2

Flask options tracker fed directly by a ThetaData Terminal v3 REST server
(no Alpha Vantage, no cron). A background scheduler scans every
SCAN_INTERVAL_MIN minutes (1 or 5, switchable in the UI or over MCP;
the saved choice overrides the env default of 5) inside the web process; scans only run
during US market hours.

Run: `pip install -r requirements.txt; gunicorn app:app --workers 1 --threads 4`

- Keep `--workers 1` so only one scheduler runs.
- The host must be able to reach THETA_TERMINAL_URL (default is a tailnet IP).
- Data lives in the `DB_SCHEMA` schema (default `optracker2`). See `.env.example`.
- Health: `/healthz`; Theta reachability: `theta_ok` in `/api/status`.

## Remote MCP (claude.ai and phone)

`mcp_remote.py` serves the same tools, minus `delete_contract`, over
streamable HTTP with OAuth. Add `https://<host>/mcp` as a custom connector in
claude.ai and enter `MCP_OAUTH_PASSWORD` when asked.

It runs as its own service (`deploy/options-tracker-mcp.service`) on port 8001.
Publish these paths with `tailscale funnel --bg --set-path=<p>
http://127.0.0.1:8001<p>` for each of: `/mcp`, `/authorize`, `/token`,
`/register`, `/revoke`, `/consent`,
`/.well-known/oauth-authorization-server`,
`/.well-known/oauth-protected-resource/mcp`.

To sign out every connector: stop the service, delete `.mcp_oauth.json`, start it.

## Public access

Served through Tailscale Funnel (`sudo tailscale funnel --bg 8000`) with
gunicorn bound to `127.0.0.1:8000`. Set `BYPASS_AUTH=False`,
`SESSION_COOKIE_SECURE=true` and `TRUST_PROXY=true`. Failed logins are limited
to 5 per address and 50 overall per 15 minutes; restarting clears the counts.

## MCP access

`mcp_server.py` exposes `list_contracts`, `add_contracts`, `delete_contract`, `force_scan`,
`backfill`, `set_scan_interval` and `status` by calling the web app's API with an `X-MCP-Key`
header instead of a login.

1. If the server requires login, set the same long random `MCP_API_KEY` on the
   server and on your machine. With it unset on the server, key access is off.
2. `.venv/bin/pip install -r requirements-mcp.txt`
3. `claude mcp add options-tracker -e OPTIONS_TRACKER_MCP_URL=http://<host>:8000 -- "$PWD/.venv/bin/python" "$PWD/mcp_server.py"`
   (default URL: `http://127.0.0.1:5001`).
