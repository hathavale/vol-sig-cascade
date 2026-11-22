"""F07 /api/scan (legacy app.py:273) and F05 /api/status (app.py:306). Non-forced: never hits AV when closed."""
import traceback

from flask import Blueprint, current_app

from optracker.common import json_response
from optracker.market.clock import is_market_open
from optracker.market.holidays import holiday_dates
from optracker.scanner import logic
from optracker.series.logic import last_scan_time

bp = Blueprint("scanner", __name__)


@bp.post("/api/scan")
def api_scan():
    try:
        return json_response(logic.run_and_record(current_app.config["POOL"], force=False))
    except Exception as e:
        traceback.print_exc()
        return json_response({"error": str(e)}, 500)


@bp.get("/api/status")
def api_status():
    pool = current_app.config["POOL"]
    last = last_scan_time(pool)
    return json_response({
        "market_open": is_market_open(holidays=holiday_dates(pool)),
        "interval_min": current_app.config["CFG"].scan_interval_min,
        "last_run": logic.STATE["last_run"] or (last.isoformat() if last else None),
        "last_result": logic.STATE["last_result"],
        "last_error": logic.STATE["last_error"],
    })
