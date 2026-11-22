"""F05 /api/series (legacy app.py:284)."""
from flask import Blueprint, current_app, request

from optracker.common import json_response
from optracker.series.logic import get_series

bp = Blueprint("series", __name__)


@bp.get("/api/series")
def api_series():
    return json_response(get_series(current_app.config["POOL"], request.args.get("range", "5d")))
