"""F08: Tracker page (legacy app.py:87). Same HTML/CSS/JS as the old app, split into static files."""
from flask import Blueprint, current_app, render_template

bp = Blueprint("tracker", __name__)


@bp.get("/")
def index():
    return render_template("index.html", interval=current_app.config["CFG"].scan_interval_min)
