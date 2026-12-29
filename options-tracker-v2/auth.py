"""Session-based login, modeled on the stock-evaluator app.

Credentials live in the ``CREDENTIALS_JSON`` env var as a JSON object mapping
username -> md5(password), e.g. {"admin": "5f4dcc3b5aa765d61d8327deb882cf99"}.
Set ``BYPASS_AUTH=True`` to disable auth (useful for local tinkering).
"""
import ast
import hashlib
import hmac
import ipaddress
import json
import os
import re
import threading
import time
from functools import wraps

from flask import (
    Blueprint, jsonify, redirect, render_template, request, session, url_for,
)

auth_bp = Blueprint("auth", __name__)

# Paths reachable without being logged in.
PUBLIC_PATHS = {"/login", "/auth/login", "/logout", "/healthz"}


# The only routes the MCP key opens. Purge-all stays behind the login.
MCP_ROUTES = {
    ("GET", "/api/contracts"), ("POST", "/api/contracts"),
    ("POST", "/api/scan/force"), ("POST", "/api/backfill"),
    ("GET", "/api/status"), ("POST", "/api/interval"),
}


def is_mcp_request():
    """True if this request carries the MCP key. Off when MCP_API_KEY is unset."""
    key = os.getenv("MCP_API_KEY", "")
    sent = request.headers.get("X-MCP-Key", "")
    allowed = ((request.method, request.path) in MCP_ROUTES
               or (request.method == "DELETE"
                   and re.fullmatch(r"/api/contracts/[0-9]+", request.path) is not None))
    return (bool(key) and allowed
            and hmac.compare_digest(sent.encode(), key.encode()))


# Failed logins, in memory: enough for the single gunicorn worker.
LOGIN_WINDOW_S = 15 * 60
LOGIN_MAX_PER_IP = 5
# Caps guessing spread over many addresses. High, because hitting it also
# locks out the real user until the window passes.
LOGIN_MAX_TOTAL = 50
_failures = []  # (time, client)
_failures_lock = threading.Lock()


def _client_id():
    """Caller's address; IPv6 is grouped by /64, which one host fully controls."""
    addr = request.remote_addr or ""
    try:
        if ipaddress.ip_address(addr).version == 6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    except ValueError:
        pass
    return addr


def _reserve_attempt(client):
    """Count an attempt up front, so parallel requests cannot slip past the
    limit. Returns seconds to wait if over it, else None."""
    now = time.monotonic()
    with _failures_lock:
        _failures[:] = [f for f in _failures if now - f[0] < LOGIN_WINDOW_S]
        mine = [t for t, c in _failures if c == client]
        if len(mine) >= LOGIN_MAX_PER_IP:
            oldest = mine[0]
        elif len(_failures) >= LOGIN_MAX_TOTAL:
            oldest = _failures[0][0]
        else:
            _failures.append((now, client))
            return None
        return int(LOGIN_WINDOW_S - (now - oldest)) + 1


def _release_attempts(client):
    """A successful login clears that caller's failures."""
    with _failures_lock:
        _failures[:] = [f for f in _failures if f[1] != client]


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

    client = _client_id()
    wait = _reserve_attempt(client)
    if wait:
        message = f"Too many failed logins. Try again in {wait // 60 + 1} minutes."
        return (jsonify({"success": False, "message": message}), 429,
                {"Retry-After": str(wait)})

    creds = _get_credentials()
    md5_hash = hashlib.md5(password.encode()).hexdigest()
    if username in creds and creds[username] == md5_hash:
        _release_attempts(client)
        session["user_id"] = username
        session["username"] = username
        return jsonify({"success": True, "message": "Login successful"})
    return jsonify({"success": False, "message": "Invalid username or password"}), 401


@auth_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
