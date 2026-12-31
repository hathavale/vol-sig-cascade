import threading
import time

import backfill_queue as q

LEGS = [{"id": 1, "symbol": "BE", "strategy": "BE-Put"},
        {"id": 2, "symbol": "BE", "strategy": "BE-Put"},
        {"id": 3, "symbol": "CSCO", "strategy": "CSCO-Put"}]


def wait_until_idle():
    for _ in range(500):
        if not q.status()["working"]:
            return
        time.sleep(0.01)
    raise AssertionError("queue never finished")


def test_positions_run_one_at_a_time(monkeypatch):
    calls, active, overlap = [], [], []

    def fake_backfill(contracts):
        active.append(1)
        overlap.append(len(active))
        time.sleep(0.02)
        calls.append([c["id"] for c in contracts])
        active.pop()
        return {"errors": []}

    monkeypatch.setattr(q, "SETTLE_SEC", 0.05)
    monkeypatch.setattr(q.db, "get_active_contracts", lambda: LEGS)
    monkeypatch.setattr(q.backfill, "run_backfill", fake_backfill)
    monkeypatch.setattr(q.backfill, "run_gamma_backfill", lambda symbols: {"errors": []})

    for leg in LEGS:  # one request per leg, as the API does
        q.enqueue([leg])
    assert q.status()["working"]
    wait_until_idle()
    assert calls == [[1, 2], [3]]
    assert max(overlap) == 1


def test_failure_is_reported_and_queue_continues(monkeypatch):
    done = []

    def fake_backfill(contracts):
        if contracts[0]["symbol"] == "BE":
            raise RuntimeError("theta down")
        done.append(contracts[0]["id"])
        return {"errors": []}

    monkeypatch.setattr(q, "SETTLE_SEC", 0.01)
    monkeypatch.setattr(q.db, "get_active_contracts", lambda: LEGS)
    monkeypatch.setattr(q.backfill, "run_backfill", fake_backfill)
    monkeypatch.setattr(q.backfill, "run_gamma_backfill", lambda symbols: {"errors": []})

    q.enqueue(LEGS)
    wait_until_idle()
    assert done == [3]
    assert q.status()["errors"] == ["BE-Put: theta down"]


def test_forced_backfill_lock_shows_as_working():
    with q.lock:
        assert q.status()["working"]
    assert not q.status()["working"]
