# CLAUDE.md — options-analyzer (rebuild of hathavale/options-tracker)

Plan: `docs/PLAN.md`. Old-app map: `docs/inventory.md`. Old code: `legacy/` (gitignored, read-only).
Errors: `docs/TROUBLESHOOTING.md` (code | symptom | cause | fix, codes like `F03-E1`).

## Commands (Makefile)
`setup`, `dev`, `check` (lint+tests on LOCAL test DB; prints `CHECK OK (n tests)` or <=40 lines of failures),
`smoke URL=` (read-only GETs, safe on live), `diagnose` (<=30 lines: missing env names, DB, migrations, /healthz, last 15 error lines).

## Layout
One folder per feature (routes, logic, templates, tests together). Files <=300 lines. Plain code, pinned deps. Keep existing stack (Python/Flask) unless Render can't run it; stack change needs user OK.

## Rules
- Tokens: Sonnet builds. Subagents only `mapper` + `checker` (Haiku, reply <=10 lines). Opus only after 2 failed Sonnet attempts, and ask first. Grep before Read; pipe long output via `tail -n 30`. One stage per session.
- SHARED DB with old app until SWITCH_DATE (~mid-Dec 2026): additive schema only (new tables / nullable cols), match old data formats exactly, own migration-history table (baseline = existing schema), pool <=5, `JOBS_ENABLED=false` until switchover.
- Tests/dev NEVER touch the shared DB (local DB from schema dump). Live checks = GET only. Backup + restore-test before first connect and before every migration.
- Cost: never exceed today's baseline (docs/PLAN.md). No new paid services/disks/DBs, no Render Blueprint. Temp free web service until switchover; migrations run at start of start command; no local-file data.
- No destructive commands or fix-up scripts on shared DB without backup + user OK. Never paste full logs.
- Preserve look & feel and access (auth) of the old app.

## Definition of Done (each stage)
1 `make check` passes (all earlier stages). 2 Each feature has passing `test_<ID>_*` per acceptance criterion. 3 Merged to main, deployed to temp service, `/healthz` 200, `make smoke` passes. 4 Features work end to end, old app still works. 5 PLAN.md ticked, env vars + error codes documented. 6 `checker` PASS, then tag `stage-N`.
