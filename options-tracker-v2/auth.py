"""Session-based login, modeled on the stock-evaluator app.

Credentials live in the ``CREDENTIALS_JSON`` env var as a JSON object mapping
username -> md5(password), e.g. {"admin": "5f4dcc3b5aa765d61d8327deb882cf99"}.
Set ``BYPASS_AUTH=True`` to disable auth (useful for local tinkering).
"""
import ast
import hashlib
import json
import os
from functools import wraps

from flask import (
    Blueprint, jsonify, redirect, render_template, request, session, url_for,
)

auth_bp = Blueprint("auth", __name__)

# Paths reachable without being logged in.
PUBLIC_PATHS = {"/login", "/auth/login", "/logout", "/healthz"}


def _get_credentials():
    raw = os.getenv("CREDENTIALS_JSON", "{}")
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


def _bypass_auth():
    return os.getenv("BYPASS_AUTH", "False").lower() in ("true", "1", "yes")


def is_authenticated():
    return _bypass_auth() or "user_id" in session


def get_current_user():
    if _bypass_auth():
        return "bypass_user"
    return session.get("username")


def require_login(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_authenticated():
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated


def require_login_json(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_authenticated():
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated


@auth_bp.route("/login")
def login():
    if is_authenticated():
        return redirect("/")
    return render_template("login.html")


@auth_bp.route("/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"success": False, "message": "Username and password are required"}), 400

    creds = _get_credentials()
    md5_hash = hashlib.md5(password.encode()).hexdigest()
    if username in creds and creds[username] == md5_hash:
        session["user_id"] = username
        session["username"] = username
        return jsonify({"success": True, "message": "Login successful"})
    return jsonify({"success": False, "message": "Invalid username or password"}), 401


@auth_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
