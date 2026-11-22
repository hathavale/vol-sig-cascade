"""F03/F04 routes (legacy app.py:100-184). Error messages and quirks match the old app verbatim."""
from flask import Blueprint, current_app, request

from optracker.common import json_response
from optracker.contracts import logic

bp = Blueprint("contracts", __name__)


def _pool():
    return current_app.config["POOL"]


@bp.get("/api/contracts")
def list_contracts():
    return json_response({"contracts": logic.list_contracts(_pool())})


@bp.post("/api/contracts")
def add_contract():
    p = request.get_json(silent=True) or {}
    symbol = (p.get("symbol") or "").strip().upper()
    option_type = (p.get("option_type") or "").strip().lower()
    expiration = (p.get("expiration") or "").strip()
    if not symbol:
        return json_response({"error": "symbol is required"}, 400)
    if option_type not in ("call", "put"):
        return json_response({"error": "option_type must be 'call' or 'put'"}, 400)
    if not expiration:
        return json_response({"error": "expiration (YYYY-MM-DD) is required"}, 400)
    try:
        strike = float(p.get("strike"))
    except (TypeError, ValueError):
        return json_response({"error": "strike must be a number"}, 400)
    row = logic.create_contract(
        _pool(), symbol, option_type, strike, expiration,
        strategy=(p.get("strategy") or "").strip(),
        side=(p.get("side") or "long").strip().lower(),
        quantity=p.get("quantity") or 1,
    )
    return json_response({"contract": row})


@bp.post("/api/contracts/bulk")
def bulk_contracts():
    p = request.get_json(silent=True) or {}
    group_strategy = (p.get("strategy") or "").strip()
    added = 0
    for it in p.get("contracts") or []:
        try:
            if (it.get("option_type") or "").lower() not in ("call", "put"):
                continue
            # A brokerage screenshot's signed quantity encodes direction.
            try:
                qn = float(it.get("quantity"))
            except (TypeError, ValueError):
                qn = 1.0
            side = (it.get("side") or ("short" if qn < 0 else "long")).strip().lower()
            logic.create_contract(
                _pool(),
                (it.get("symbol") or "").strip().upper(),
                (it.get("option_type") or "").strip().lower(),
                float(it.get("strike")),
                (it.get("expiration") or "").strip(),
                strategy=(it.get("strategy") or group_strategy or "").strip(),
                side=side, quantity=abs(qn) or 1,
            )
            added += 1
        except Exception:  # legacy: bad items skipped silently (PLAN legacy flaw; fix before switchover)
            continue
    return json_response({"added": added})


@bp.post("/api/strategy/cost-basis")
def save_cost_basis():
    p = request.get_json(silent=True) or {}
    updated = 0
    for it in p.get("items") or []:
        name = (it.get("strategy") or "").strip()
        if not name:
            continue
        cb = it.get("cost_basis")
        cb = None if cb in (None, "") else float(cb)  # non-numeric -> 500, as legacy
        if logic.set_strategy_cost_basis(_pool(), name, cb):
            updated += 1
    return json_response({"updated": updated})


@bp.delete("/api/contracts/<int:pk>")
def delete_contract(pk):
    return json_response({"deleted": logic.delete_contract(_pool(), pk)})


@bp.delete("/api/contracts/all")
def purge_contracts():
    return json_response({"deleted": logic.delete_all_contracts(_pool())})
