"""Environment config. Fails fast naming every missing required variable (F14)."""
import os
from dataclasses import dataclass

REQUIRED = ("DATABASE_URL",)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    database_url: str
    secret_key: str
    schema: str
    pool_max: int
    jobs_enabled: bool
    credentials_json: str = "{}"
    bypass_auth: bool = False
    scan_interval_min: int = 5
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"


def load_config(env=None) -> Config:
    env = os.environ if env is None else env
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))
    return Config(
        database_url=env["DATABASE_URL"],
        # Legacy fallback kept on purpose; fail-fast is a scheduled fix (PLAN legacy flaw 1).
        secret_key=env.get("FLASK_SECRET_KEY") or "dev-secret",
        schema=env.get("DB_SCHEMA", "optracker"),
        # Hard cap of 5: the DB is shared with the old app.
        pool_max=min(int(env.get("DB_POOL_MAX", "5")), 5),
        jobs_enabled=env.get("JOBS_ENABLED", "false").lower() == "true",
        credentials_json=env.get("CREDENTIALS_JSON", "{}"),
        bypass_auth=env.get("BYPASS_AUTH", "False").lower() in ("true", "1", "yes"),
        scan_interval_min=int(env.get("SCAN_INTERVAL_MIN", "5")),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", ""),
        # Additive override; default is the legacy hardcoded model (PLAN legacy flaw 6).
        anthropic_model=env.get("ANTHROPIC_MODEL") or "claude-sonnet-5",
    )
