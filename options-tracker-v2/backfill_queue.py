"""Backfill newly added contracts in the background, one position at a time.

The queue lives in memory (gunicorn runs one worker): a restart drops it, and
"Force scan + backfill" picks up whatever was left."""
import threading
import time
import traceback

import backfill
import db

# Held by every history backfill (queued or forced) so they never pile up on Theta.
lock = threading.Lock()
SETTLE_SEC = 2.0  # a position's legs arrive as separate requests

_guard = threading.Lock()  # protects the state below
_pending = {}  # contract id -> position name, in arrival order
_worker = None
_current = None
_errors = []  # from the latest run of the queue


def enqueue(contracts):
    """Queue contract rows (id, symbol, strategy) and return immediately."""
    global _worker
    with _guard:
        for c in contracts:
            _pending[c["id"]] = c.get("strategy") or c["symbol"]
        if _pending and _worker is None:
            _errors.clear()
            _worker = threading.Thread(target=_run, daemon=True)
            _worker.start()


def status():
    with _guard:
        return {"working": _worker is not None or lock.locked(), "current": _current,
                "pending": len(set(_pending.values())), "errors": list(_errors)}


def _run():
    global _worker, _current
    while True:
        time.sleep(SETTLE_SEC)
        with _guard:
            if not _pending:
                _worker = _current = None
                return
            _current = next(iter(_pending.values()))
            ids = [i for i, name in _pending.items() if name == _current]
            for i in ids:
                del _pending[i]
        try:
            errors = _backfill_position(ids)
        except Exception as e:
            traceback.print_exc()
            errors = [str(e)]
        with _guard:
            _errors.extend(f"{_current}: {e}" for e in errors)


def _backfill_position(ids):
    with lock:
        contracts = [c for c in db.get_active_contracts() if c["id"] in ids]
        if not contracts:  # deleted while waiting
            return []
        errors = backfill.run_backfill(contracts)["errors"]
    with lock:
        symbols = sorted({c["symbol"] for c in contracts})
        errors += backfill.run_gamma_backfill(symbols)["errors"]
    return errors
