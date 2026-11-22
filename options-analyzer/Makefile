SHELL := /bin/zsh
PY := .venv/bin/python

setup:
	python3 -m venv .venv && $(PY) -m pip install -q -r requirements-dev.txt

localdb:
	@./scripts/localdb.sh

dev: localdb
	DATABASE_URL=postgresql://postgres@localhost:5433/optracker_test $(PY) app.py

check: localdb
	@$(PY) -m ruff check . --exclude legacy | tail -n 30
	@$(PY) -m pytest -q 2>&1 | tail -n 40 > .check.out; \
	  if grep -qE "failed|error" .check.out; then head -n 40 .check.out; exit 1; \
	  else echo "CHECK OK ($$(grep -oE '[0-9]+ passed' .check.out | cut -d' ' -f1) tests)"; fi

smoke:
	@test -n "$(URL)" || { echo "usage: make smoke URL=https://..."; exit 2; }
	@curl -fsS -m 20 "$(URL)/healthz" | grep -q '"status":"ok"' && echo "SMOKE OK: /healthz" || { echo "SMOKE FAIL: /healthz"; exit 1; }

diagnose:
	@echo "env missing:"; for v in DATABASE_URL; do [ -n "$${(P)v}" ] || echo "  $$v"; done
	@$(PY) -c "import psycopg,os;u=os.environ.get('DATABASE_URL');print('db:',psycopg.connect(u,connect_timeout=5).execute('select 1').fetchone()[0]==1 if u else 'no DATABASE_URL')" 2>&1 | tail -n 3
	@$(PY) -c "from optracker.db.migrations import MIG_DIR;print('migrations dir:',MIG_DIR)"
	@[ -z "$(URL)" ] || curl -sS -m 10 "$(URL)/healthz" | head -c 200
	@[ ! -f .localdb/pg.log ] || { echo "last log:"; grep -iE "error|fatal" .localdb/pg.log | tail -n 15; }

.PHONY: setup localdb dev check smoke diagnose
