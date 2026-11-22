from flask import Blueprint, current_app, jsonify

bp = Blueprint("health", __name__)


@bp.get("/healthz")
def healthz():
    try:
        with current_app.config["POOL"].connection(timeout=5) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # report class only; never leak DSN/log text
        return jsonify(status="error", db=type(exc).__name__), 503
    return jsonify(status="ok", db="ok"), 200
