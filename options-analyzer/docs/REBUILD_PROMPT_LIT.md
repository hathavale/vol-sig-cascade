# App Rebuild Prompt (Lite): small app, small budget, shared database

> **For you (the human):**
> 1. Create a new empty GitHub repo, clone it, and run `mkdir -p .claude/agents` inside it.
> 2. Put this file in the repo root and fill in the Inputs block.
> 3. Run `claude`, then `/model sonnet`, and say: **`Read REBUILD_PROMPT_LITE.md and run Stage 0.`**
> 4. For each later stage: `/clear`, then **`Run the next stage.`**
> 5. When something breaks: `/clear`, then **`Troubleshoot: <one-line symptom>.`**

## Inputs
```
TARGET_REPO:     https://github.com/hathavale/options-tracker
APP_NAME:        options-analyzer
MUST_NOT_CHANGE: Keep same look and feel, keep same access as current app, note same database to be used.
CURRENT_HOSTING: <Render service type + plan, database type + plan, monthly cost, or "see legacy/render.yaml">
SWITCH_DATE:     mid-December approximately.
```

## Mission
Rebuild TARGET_REPO in this repo:
- with **every feature working**
- using **the same database as the current app**
- at **no more than today's hosting cost**
- with **as few tokens as possible**

The code should be easy for one person to read and change.

**How the switch works:**
1. **From Stage 1**, the new app runs live on a temporary Render service and shares the database with the old app. Each stage adds features, and I can start using them as they land.
2. **Around SWITCH_DATE**, the new app takes over the old app's Render service, and the old app is shut down.

After Stage 0, move this file to `docs/` and don't re-read it. `CLAUDE.md` and `docs/PLAN.md` carry everything later stages need.

## Budget rules (tokens)
- **Keep the existing stack** unless it can't run on Render as it does today. A stack change needs my OK.
- **You (Sonnet) plan and build.** Only two subagents run, both on Haiku: `mapper` reads the old code, and `checker` verifies each stage. Opus is used only if a bug survives 2 Sonnet attempts, for one attempt, after asking me.
- Grep before Read, and read big files in ranges. Run one test file while iterating and the full suite once at the end. Pipe long output through `tail -n 30`.
- One stage per session. Subagents return 10 lines or less and never paste files or logs.

## Shared database rules
- **Both apps use the same database until SWITCH_DATE.** The new app connects with the same database URL as the old app. Don't create a new database or copy the data anywhere.
- **The old app must keep working.** Every change the new app makes has to be one the old app can live with:
  - **Schema changes are additive only:** new tables and nullable columns. No drops, renames or type changes until the old app is shut down, and then only with my approval.
  - **Match the old app's data formats exactly:** dates and time zones, money, status values, IDs, password hashes.
  - **Use a separate migration-history table** from the old app's. Mark the current schema as the starting point, already applied, so the first run doesn't try to create or change existing tables.
- **Remind me in Stage 0 to freeze schema changes in the old app** until SWITCH_DATE.
- **Background jobs run in only one app at a time.** The new app has a `JOBS_ENABLED` setting that stays off until switchover, so nothing runs twice: no duplicate emails, repeated imports or double actions.
- **Keep connections low.** Both apps share the database's connection limit, so the new app uses a pool of 5 or fewer.
- **Tests and local development never touch the shared database.** Tests create and delete data, which would destroy real records. Ask me for a schema-only dump, and load it into a local database, adding a small scrubbed data sample if needed.
- **Live checks are read-only.** `make smoke` against a live URL only reads (health check and GET requests). It never creates, edits or deletes anything.
- **Back up before every change to the shared database:** before the new app first connects, and before every migration. Confirm each backup restores locally.
- **Free Render Postgres:** if the database is one, flag it to me in Stage 0. Free databases expire 30 days after creation and have no automatic backups.

## Hosting and cost rules
- **Today's cost is the ceiling.** In Stage 0, write a "Hosting baseline" in `docs/PLAN.md`: every Render service with its type, plan, region and runtime; the database type and plan; env var names; and the monthly cost. Take it from CURRENT_HOSTING or `legacy/render.yaml`. If anything is unclear, ask me.
- **Never add cost.** No new paid services, plan upgrades, disks or extra databases. Don't create a Render Blueprint, because it can create billed services. If something can't fit, stop and ask me.
- **Until switchover, the new app runs on one temporary free Render web service** ($0). I create it by hand in the dashboard and enter the shared database URL as a secret. Free services sleep after 15 minutes idle and take about a minute to wake.
- **Watch free hours.** All free services in a workspace share 750 instance hours a month. Sleeping services don't use any. If the old app is also free, the two share the 750 hours.
- **Free-plan limits:**
  - There's no pre-deploy step, so the new app runs migrations at the start of its start command.
  - The disk is wiped on every deploy, so never store data in local files.
- **Scheduled jobs:** the old app keeps running its jobs until switchover. If the new app's jobs would need a paid service, use a GitHub Actions schedule that calls a protected endpoint ($0) instead.
- **At switchover, the new app moves onto the existing Render service**, keeping its plan, region, URL and custom domain. Change the service's connected repo or branch to the new code, then delete the temporary service. This works because the stack stays the same; if it changed, ask me.
- **Cheaper alternative:** if the new app runs fine on the free service and cold starts are acceptable, I could instead keep it there, move the custom domain to it, and delete the old service. Offer me this choice before switchover.

## Subagents (write in Stage 0, step 1)

`.claude/agents/mapper.md`
```markdown
---
name: mapper
description: Read-only inventory of the old app in legacy/.
tools: Read, Grep, Glob, Write
model: haiku
effort: low
maxTurns: 25
---
Write docs/inventory.md as terse tables with file:line refs, covering:
routes/pages, data models, validation rules and exact messages, external APIs,
env var NAMES (never values), scheduled jobs and what they write, auth and password hashing,
the migration tool and its history table, data formats (dates, time zones, money, status values),
hosting/deploy config (render.yaml, Procfile, Dockerfile, build and start commands),
and odd behavior (sorting, defaults, rounding). No prose. Reply with 10 lines or less.
```

`.claude/agents/checker.md`
```markdown
---
name: checker
description: Independently verifies a stage against its DoD. Never edits files.
tools: Read, Grep, Glob, Bash
model: haiku
effort: low
maxTurns: 20
---
Don't trust claims; run the checks. Given a stage number (and optionally LIVE_URL and OLD_URL):
1) `make check` prints CHECK OK. 2) Every feature in that stage of docs/PLAN.md has a passing
test_<ID>_* test. 3) Every env var the code reads is in .env.example.
4) If LIVE_URL is given: wait for /healthz to return 200, then run `make smoke URL=LIVE_URL` (read-only).
5) If OLD_URL is given: its main page still loads (read-only GET).
Never send anything but GET requests to a live URL.
Reply in 10 lines or less: PASS or FAIL, then one line per failed item.
```

## Conventions
- **Commands** (Makefile or package.json scripts): `setup`, `dev`, `check`, `smoke URL=`, `diagnose`.
  - `check` = lint + tests against the local test database. It prints `CHECK OK (n tests)`, or only the failures (40 lines max).
  - `smoke` = read-only GET checks, safe to run against the live app.
  - `diagnose` prints 30 lines or less: missing env var names, DB reachable, migration status, /healthz output, last 15 error log lines.
- **Layout:** one folder per feature (routes, logic, templates, tests together). Files of 300 lines or less. Plain code, no clever abstractions. Pinned dependencies.
- **Errors:** every handled error gets a code like `F03-E1` and a row in `docs/TROUBLESHOOTING.md` (code | symptom | cause | fix).

## Definition of Done (every stage)
1. `make check` passes, including earlier stages' tests.
2. Each feature in the stage has at least one passing `test_<ID>_*` test per acceptance criterion.
3. The code is merged to `main` and deployed to the temporary service. `/healthz` returns 200, and the read-only `make smoke` passes against its live URL.
4. The stage's features work end to end in the new app, and the old app still works.
5. `docs/PLAN.md` is ticked, and any new env vars and error codes are documented.
6. `checker` reports PASS. Then tag `stage-N`. Rolling back means redeploying the previous tag, which is safe because schema changes are additive.

## Stages

**Stage 0: Plan (no app code)**
1. Write the two agent files and a short `CLAUDE.md` (50 lines or less): commands, layout, the rules above (including the shared-database rules), the DoD.
2. Clone TARGET_REPO into `legacy/` and add it to `.gitignore`.
3. Run `mapper`.
4. Write `docs/PLAN.md`:
   - a feature table (ID, name, legacy file:line, stage, [ ]), with 1 to 3 Given/When/Then criteria per feature
   - 3 to 5 stages total
   - the hosting baseline
   - shared-database notes: the migration tool, the data formats to match, and the jobs the old app runs
   - any features you think should be dropped, marked as **needing my approval**
5. Check that every row in `docs/inventory.md` maps to a feature ID.
6. Send me 10 lines or less (stack, stages, cost, questions). Ask me for a schema-only dump and for confirmation that the old app's schema is frozen. Then wait for my approval.

**Stage 1: Skeleton, live on the shared database**
- Build the app skeleton:
  - config read from env vars (fails fast on a missing one), including `JOBS_ENABLED=false`
  - a small database connection pool
  - `/healthz`, including a database check
  - the commands above
  - a GitHub Actions CI workflow that runs `make check` against a local test database
  - `.env.example`
  - a README covering how to run locally and how to deploy
- Load the schema dump into the local database. Set the migration tool's starting point to the existing schema, using its own history table.
- Give me a checklist of 6 steps or fewer:
  1. Take a backup of the shared database.
  2. Create the temporary free web service from the new repo.
  3. Set the build and start commands, the health check path `/healthz`, and auto-deploy after CI passes.
  4. Enter the env vars, including the shared database URL.
  5. Deploy.
- The DoD applies. Also confirm the old app still works after the new app connects.

**Stages 2 to N: Feature groups**
- Order the groups by dependency, core features first.
- For each group: write the tests from the acceptance criteria first, then the code.
- Run `checker` locally, then merge. After the deploy, run `checker` again with LIVE_URL (the temporary service) and OLD_URL. Then tag.
- If a stage includes a migration, ask me for a backup before it deploys.

**Last stage: Parity pass and switchover (around SWITCH_DATE)**
1. Walk `docs/inventory.md` against the new live app. Fix any gaps, or list them for my approval.
2. Offer me the cheaper alternative from the hosting rules. Then give me a switchover checklist of 10 steps or fewer:
   1. Pick a quiet time. Take a final backup and test the restore.
   2. Turn off the old app's scheduled jobs.
   3. Point the existing Render service at the new code, copy over any env vars it needs, and set `JOBS_ENABLED=true`.
   4. Run the read-only `make smoke` against the main URL. Watch the error logs for 15 minutes.
   5. Delete the temporary free service.
   6. Rollback, if needed: point the service back to the old code and turn the old jobs back on. This works because every schema change was additive.
3. After a week with no problems:
   - confirm the bill matches the baseline (or is lower)
   - archive the old repo
   - ask me before cleaning up any tables or columns only the old app used
4. Add a one-page `docs/MAINTENANCE.md`: how to add a feature, update dependencies, and roll back.

## Troubleshooting (cheapest path first)
1. Run `make diagnose`.
2. Grep `docs/TROUBLESHOOTING.md` for the code or symptom.
3. Reproduce the problem with a failing test against the local database, never the shared one.
4. Read only the files in the stack trace. Fix the root cause.
5. Add a TROUBLESHOOTING row.

Never paste full logs; paste only the error lines. Never run fix-up scripts against the shared database without a backup and my OK. If 2 attempts fail, stop and give me a 5-line summary.

**Start Stage 0 now.** First, tell me in 3 lines what you'll do.