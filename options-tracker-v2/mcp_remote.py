"""Remote MCP server (streamable HTTP + OAuth) for claude.ai and the phone app.

Offers the tools of mcp_server.py except delete_contract. Sign-in asks for
MCP_OAUTH_PASSWORD, separate from the web app's accounts. Only Claude's OAuth
callbacks may register, so a sign-in cannot be redirected anywhere else.

Env: MCP_PUBLIC_URL (https://host, no path), MCP_OAUTH_PASSWORD, plus what
mcp_server.py needs (OPTIONS_TRACKER_MCP_URL, MCP_API_KEY).
"""
import functools
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from urllib.parse import urlparse

import anyio
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, OAuthAuthorizationServerProvider,
    RefreshToken, RegistrationError, construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings, ClientRegistrationOptions, RevocationOptions,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse, RedirectResponse

import mcp_server as local  # also loads .env

ALLOWED_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
SCOPE = "tracker"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
PENDING_TTL = 600
MAX_CLIENTS = 50
MAX_PENDING = 100


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Provider(OAuthAuthorizationServerProvider):
    """Clients and token hashes persist in one owner-only JSON file; pending
    sign-ins and codes live in memory."""

    def __init__(self, path, public_url):
        self.path = path
        self.public_url = public_url
        self.pending = {}  # txn -> (expires, client_id, params)
        self.codes = {}
        self.data = {"clients": {}, "access": {}, "refresh": {}}
        if os.path.exists(path):
            with open(path) as f:
                self.data = json.load(f)

    def _save(self):
        now = time.time()
        for kind in ("access", "refresh"):
            self.data[kind] = {k: v for k, v in self.data[kind].items()
                               if v["expires_at"] > now}
        tmp = self.path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)

    async def get_client(self, client_id):
        raw = self.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info):
        uris = {str(u) for u in client_info.redirect_uris or []}
        if not uris or not uris <= ALLOWED_REDIRECTS:
            raise RegistrationError("invalid_redirect_uri",
                                    "only Claude's callback URLs are allowed")
        clients = self.data["clients"]
        if len(clients) >= MAX_CLIENTS:
            # Registration is open to anyone, so drop the oldest unused entry.
            used = {t["client_id"] for t in self.data["refresh"].values()}
            unused = next((c for c in clients if c not in used), None)
            if unused:
                del clients[unused]
        clients[client_info.client_id] = client_info.model_dump(mode="json")
        self._save()

    async def authorize(self, client, params):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        while len(self.pending) >= MAX_PENDING:
            del self.pending[next(iter(self.pending))]
        txn = secrets.token_urlsafe(32)
        self.pending[txn] = (now + PENDING_TTL, client.client_id, params)
        return f"{self.public_url}/consent?txn={txn}"

    def approve(self, txn):
        """Turn a pending sign-in into a code; returns the redirect back."""
        _, client_id, p = self.pending.pop(txn)
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, client_id=client_id, scopes=[SCOPE],
            expires_at=time.time() + 300, code_challenge=p.code_challenge,
            redirect_uri=p.redirect_uri, resource=p.resource,
            redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly)
        return construct_redirect_uri(str(p.redirect_uri), code=code, state=p.state)

    async def load_authorization_code(self, client, authorization_code):
        code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    def _issue(self, client_id, resource):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        for kind, token, ttl in (("access", access, ACCESS_TTL),
                                 ("refresh", refresh, REFRESH_TTL)):
            self.data[kind][_digest(token)] = {
                "client_id": client_id, "resource": resource,
                "expires_at": int(time.time()) + ttl}
        self._save()
        return OAuthToken(access_token=access, refresh_token=refresh,
                          token_type="Bearer", expires_in=ACCESS_TTL, scope=SCOPE)

    async def exchange_authorization_code(self, client, authorization_code):
        self.codes.pop(authorization_code.code, None)
        return self._issue(client.client_id, authorization_code.resource)

    def _load(self, kind, cls, token):
        row = self.data[kind].get(_digest(token))
        if not row or row["expires_at"] <= time.time():
            return None
        return cls(token=token, scopes=[SCOPE], **row)

    async def load_refresh_token(self, client, refresh_token):
        t = self._load("refresh", RefreshToken, refresh_token)
        return t if t and t.client_id == client.client_id else None

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        self.data["refresh"].pop(_digest(refresh_token.token), None)
        return self._issue(client.client_id, refresh_token.resource)

    async def load_access_token(self, token):
        return self._load("access", AccessToken, token)

    async def revoke_token(self, token):
        # Drop every token of that client, so a revoke signs it out fully.
        for kind in ("access", "refresh"):
            self.data[kind] = {k: v for k, v in self.data[kind].items()
                               if v["client_id"] != token.client_id}
        self._save()


PAGE = """<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Options Tracker</title>
<body style="font-family:system-ui;max-width:22rem;margin:3rem auto;padding:0 1rem">
<h2>Connect to Options Tracker</h2>
<p>This lets <b>{client}</b> ({host}) read, add and scan your tracked contracts.</p>
<p style="color:#b00">{error}</p>
<form method="post"><input type="hidden" name="txn" value="{txn}">
<input type="password" name="password" placeholder="Connector password"
 required autofocus style="width:100%;padding:.6rem">
<button style="margin-top:1rem;padding:.6rem 1.2rem">Allow</button></form>"""


def _threaded(fn):
    """The tools block on HTTP for up to minutes; keep the event loop free."""
    @functools.wraps(fn)
    async def run(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
    return run


def create_server(public_url, password, store_path, port=8001):
    public_url = public_url.rstrip("/")
    if len(password) < 20:
        raise SystemExit("MCP_OAUTH_PASSWORD must be at least 20 characters")
    host = urlparse(public_url).netloc
    provider = Provider(store_path, public_url)
    server = FastMCP(
        "options-tracker", host="127.0.0.1", port=port,
        stateless_http=True, json_response=True,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url, resource_server_url=f"{public_url}/mcp",
            required_scopes=[SCOPE],
            # Only tokens issued here are accepted, so there is no other audience.
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True)),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host, f"{host}:443", f"127.0.0.1:{port}"],
            allowed_origins=[public_url, "https://claude.ai", "https://claude.com"]),
    )
    # delete_contract is deliberately absent.
    for fn in (local.list_contracts, local.add_contracts, local.force_scan,
               local.backfill, local.status,
               local.set_scan_interval):
        server.tool()(_threaded(fn))

    @server.custom_route("/consent", methods=["GET", "POST"])
    async def consent(request):
        form = await request.form() if request.method == "POST" else {}
        txn = str(form.get("txn") or request.query_params.get("txn") or "")
        entry = provider.pending.get(txn)
        if not entry or entry[0] <= time.time():
            return HTMLResponse("This sign-in expired. Start again from Claude.", 400)
        error = ""
        if request.method == "POST":
            if hmac.compare_digest(str(form.get("password", "")).encode(),
                                   password.encode()):
                return RedirectResponse(provider.approve(txn), status_code=302)
            await anyio.sleep(1)
            error = "Wrong password."
        client = await provider.get_client(entry[1])
        page = PAGE.format(
            client=html.escape((client and client.client_name) or "an app"),
            host=html.escape(urlparse(str(entry[2].redirect_uri)).netloc),
            txn=html.escape(txn), error=error)
        return HTMLResponse(page, 401 if error else 200,
                            headers={"X-Frame-Options": "DENY",
                                     "Cache-Control": "no-store"})

    return server


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    create_server(
        os.environ["MCP_PUBLIC_URL"], os.getenv("MCP_OAUTH_PASSWORD", ""),
        os.path.join(here, ".mcp_oauth.json"),
    ).run(transport="streamable-http")
