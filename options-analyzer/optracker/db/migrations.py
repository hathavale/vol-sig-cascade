"""Own migration history on the shared DB. Additive SQL only.

0001 is the baseline = the schema the old app already created. It is recorded
as applied WITHOUT running any DDL. Later NNNN_*.sql files in /migrations run once.
"""
from pathlib import Path

MIG_DIR = Path(__file__).resolve().parents[2] / "migrations"
BASELINE = "0001_baseline"


class MigrationError(RuntimeError):
    pass


def migrate(pool, schema: str) -> list[str]:
    applied_now = []
    with pool.connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS optracker_new_migrations ("
            "name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM optracker_new_migrations")}
        if BASELINE not in done:
            has_legacy = conn.execute(
                "SELECT to_regclass('optracker_contracts') IS NOT NULL"
            ).fetchone()[0]
            if not has_legacy:
                raise MigrationError(
                    f"Baseline expects existing legacy tables in schema '{schema}' "
                    "(optracker_contracts missing). Local DB: run `make localdb`."
                )
            conn.execute("INSERT INTO optracker_new_migrations (name) VALUES (%s)", (BASELINE,))
            applied_now.append(BASELINE)
        for path in sorted(MIG_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            if path.stem == BASELINE or path.stem in done:
                continue
            conn.execute(path.read_text())
            conn.execute("INSERT INTO optracker_new_migrations (name) VALUES (%s)", (path.stem,))
            applied_now.append(path.stem)
    return applied_now
