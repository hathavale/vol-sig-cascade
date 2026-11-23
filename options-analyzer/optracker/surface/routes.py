"""F10 GET /api/surface (legacy app.py:290)."""
from flask import Blueprint, current_app, request

from optracker.common import json_response
from optracker.surface.logic import get_surface

bp = Blueprint("surface", __name__)


@bp.get("/api/surface")
def api_surface():
    """Optional ``strategy`` (one position) and ``vol_shift`` (decimal vol points, clamped ±1)."""
    strategy = request.args.get("strategy") or None
    try:
        vol_shift = float(request.args.get("vol_shift") or 0.0)
    except ValueError:
        vol_shift = 0.0
    vol_shift = max(-1.0, min(1.0, vol_shift))
    return json_response(get_surface(current_app.config["POOL"], strategy=strategy, vol_shift=vol_shift))
