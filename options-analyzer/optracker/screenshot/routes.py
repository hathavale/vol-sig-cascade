"""F09 POST /api/import-screenshot (legacy app.py:212)."""
from flask import Blueprint, current_app, request

from optracker.common import json_response
from optracker.screenshot.logic import ImportError_, extract_contracts

bp = Blueprint("screenshot", __name__)


@bp.post("/api/import-screenshot")
def api_import_screenshot():
    data = request.get_json(silent=True) or {}
    try:
        contracts = extract_contracts(current_app.config["CFG"], data.get("image"))
    except ImportError_ as e:
        return json_response(e.payload, e.status)
    return json_response({"contracts": contracts})
