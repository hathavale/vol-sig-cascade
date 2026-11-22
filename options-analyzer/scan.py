"""Scheduled scan entrypoint (legacy scan.py). Exits 1 on errors; --force bypasses the market gate.
No-op unless JOBS_ENABLED=true so it can't double-scan the shared DB before switchover."""
import sys

from dotenv import load_dotenv

load_dotenv()

from optracker.config import load_config  # noqa: E402
from optracker.db.pool import make_pool  # noqa: E402
from optracker.scanner.logic import run_scan  # noqa: E402

if __name__ == "__main__":
    cfg = load_config()
    if not cfg.jobs_enabled:
        print("scan skipped: JOBS_ENABLED is not true")
        sys.exit(0)
    result = run_scan(make_pool(cfg), force="--force" in sys.argv)
    print("scan result:", result)
    sys.exit(1 if result.get("errors") else 0)
