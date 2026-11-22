import pytest

LEG = {"symbol": "ibm", "option_type": "Call", "strike": 130, "expiration": "2026-07-02"}


def test_F03_add_saves_row(authed, clean):
    r = authed.post("/api/contracts", json=LEG)
    c = r.json["contract"]
    assert r.status_code == 200 and c["symbol"] == "IBM" and c["option_type"] == "call"
    assert c["contract_id"] == "IBM260702C00130000" and c["label"] == "IBM 2026-07-02 130C"
    assert c["strike"] == "130" and c["strategy"] == "IBM"
    assert len(authed.get("/api/contracts").json["contracts"]) == 1


@pytest.mark.parametrize("patch,msg", [
    ({"symbol": ""}, "symbol is required"),
    ({"option_type": "x"}, "option_type must be 'call' or 'put'"),
    ({"expiration": ""}, "expiration (YYYY-MM-DD) is required"),
    ({"strike": "abc"}, "strike must be a number"),
    ({"strike": None}, "strike must be a number"),
])
def test_F03_validation_messages_verbatim(authed, clean, patch, msg):
    r = authed.post("/api/contracts", json={**LEG, **patch})
    assert r.status_code == 400 and r.json == {"error": msg}


def test_F03_delete_one_and_missing(authed, clean):
    pk = authed.post("/api/contracts", json=LEG).json["contract"]["id"]
    assert authed.delete(f"/api/contracts/{pk}").json == {"deleted": True}
    assert authed.delete(f"/api/contracts/{pk}").json == {"deleted": False}


def test_F03_purge_all_cascades_snapshots(authed, clean, pool):
    pk = authed.post("/api/contracts", json=LEG).json["contract"]["id"]
    with pool.connection() as c:
        c.execute("INSERT INTO optracker_snapshots (contract_pk, scanned_at) VALUES (%s, now())", (pk,))
    assert authed.delete("/api/contracts/all").json == {"deleted": 1}
    with pool.connection() as c:
        assert c.execute("SELECT count(*) FROM optracker_snapshots").fetchone()[0] == 0


def test_F03_sort_order(authed, clean):
    for s, t, k in [("ZZ", "call", 5), ("AA", "put", 9), ("AA", "call", 9), ("AA", "call", 2)]:
        authed.post("/api/contracts", json={**LEG, "symbol": s, "option_type": t, "strike": k, "strategy": "s"})
    got = [(c["symbol"], c["strike"], c["option_type"]) for c in authed.get("/api/contracts").json["contracts"]]
    assert got == [("AA", "2", "call"), ("AA", "9", "call"), ("AA", "9", "put"), ("ZZ", "5", "call")]


def test_F03_short_side_label_and_readd_updates_in_place(authed, clean):
    authed.post("/api/contracts", json={**LEG, "side": "sell", "quantity": -3})
    c = authed.post("/api/contracts", json={**LEG, "side": "short", "quantity": 2}).json["contract"]
    assert c["side"] == "short" and c["quantity"] == "2" and c["label"].startswith("-2 IBM")
    assert len(authed.get("/api/contracts").json["contracts"]) == 1
