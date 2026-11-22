"""F01: session login, gate, 401 JSON vs redirect (legacy auth.py:24-98, app.py:38-51)."""
import ast
import hashlib
import json

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for

bp = Blueprint("auth", __name__, template_folder="templates")

# Reachable without login. /healthz is new (F14); the rest match legacy PUBLIC_PATHS.
PUBLIC_PATHS = {"/login", "/auth/login", "/logout", "/healthz"}


def get_credentials(raw: str) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # Render env values are sometimes pasted as Python dict literals.
        try:
            parsed = ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            print('Warning: CREDENTIALS_JSON is invalid. Expected {"user":"md5hash"}.')
            return {}
    return parsed if isinstance(parsed, dict) else {}


def is_authenticated() -> bool:
    return current_app.config["CFG"].bypass_auth or "user_id" in session


def require_auth():
    """before_request gate: static + public paths pass; /api/* gets 401 JSON, others redirect."""
    if request.endpoint == "static" or request.path in PUBLIC_PATHS:
        return None
    if is_authenticated():
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("auth.login"))


@bp.route("/login")
def login():
    if is_authenticated():
        return redirect("/")
    return render_template("login.html")


@bp.route("/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"success": False, "message": "Username and password are required"}), 400
    creds = get_credentials(current_app.config["CFG"].credentials_json)
    # md5 + == kept for parity with the old app's stored hashes (PLAN legacy flaw; fix before switchover).
    md5_hash = hashlib.md5(password.encode()).hexdigest()
    if username in creds and creds[username] == md5_hash:
        session["user_id"] = username
        session["username"] = username
        return jsonify({"success": True, "message": "Login successful"})
    return jsonify({"success": False, "message": "Invalid username or password"}), 401


@bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
