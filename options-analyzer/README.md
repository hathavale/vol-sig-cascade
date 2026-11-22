# options-analyzer
Rebuild of options-tracker (Flask). Plan: docs/PLAN.md. Commands: `make setup | localdb | dev | check | smoke URL= | diagnose`.
Env vars: see `.env.example`. Required: `DATABASE_URL`. Start (Render): `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120` (migrations run at import).
