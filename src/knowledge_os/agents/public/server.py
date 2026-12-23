"""Puts public mode together and serves it (ADR 19).

`mcp_server.py` calls this module only when `[public] enabled` is true and the
transport is HTTP. Order of the checks for one request: Host and Origin, rate
limit, size, then the library's OAuth and bearer checks.
"""

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware, TransportSecurityMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .audit import Audit
from .limits import Limiter, address_key
from .login import LoginPage
from .provider import SCOPE, Provider
from .settings import check_public_settings, origin
from .store import Store

# Requests per minute.
CLIENT_LIMIT = 300
STRANGER_LIMIT = 60
# OAuth requests and the login form are tiny; the library would accept 4 MiB.
MAX_FORM_BYTES = 64 * 1024


class PublicAccess:
    """Everything public mode adds to the MCP server. Creating it refuses an
    incomplete configuration."""

    def __init__(self, config, path):
        self.settings = config["public"]
        self.path = path
        check_public_settings(self.settings, path)
        self.audit = Audit(config["data_dir"])
        self.store = Store(config["data_dir"], self.settings["password_hash"])
        self.store.read()  # an unsafe or damaged file stops the start, not the first request
        self.provider = Provider(self.settings, self.store, self.audit)
        self.login = LoginPage(self.settings, self.provider, self.audit)

    # Arguments that switch on OAuth in the MCP library.
    def server_arguments(self):
        scopes = [SCOPE]
        auth = AuthSettings(
            issuer_url=origin(self.settings["url"]),
            resource_server_url=self.settings["url"],
            validate_token_resource=True,
            required_scopes=scopes,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=scopes, default_scopes=scopes),
            revocation_options=RevocationOptions(enabled=True),
        )
        return {"auth": auth, "auth_server_provider": self.provider}

    # Add the login page, the one page outside the library.
    def add_login(self, server):
        server.custom_route("/login", methods=["GET", "POST"])(self.login.handle)

    # The complete web application.
    def app(self, server, security, host):
        app = server.streamable_http_app(streamable_http_path=self.path, transport_security=security, host=host)
        return Guard(app, self.provider, self.path, security)


class Guard:
    """Outermost check of every request, before any other code runs."""

    def __init__(self, app, provider, path, security):
        self.app = app
        self.small_app = RequestBodyLimitMiddleware(app, MAX_FORM_BYTES)
        self.provider = provider
        self.path = path
        self.headers = TransportSecurityMiddleware(security)
        self.clients = Limiter(CLIENT_LIMIT, 60)
        self.strangers = Limiter(STRANGER_LIMIT, 60)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # a WebSocket, which MCP over HTTP does not use
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope)
        refusal = await self.headers.validate_request(request)
        if refusal is None and not await self._within_limit(request):
            refusal = Response("Too many requests", status_code=429, headers={"Retry-After": "60"})
        if refusal is not None:
            await refusal(scope, receive, send)
        elif scope["path"] == self.path:
            await self.app(scope, receive, send)
        else:
            await self.small_app(scope, receive, send)

    # An approved client has its own allowance. Everyone else shares one per
    # address: hosted clients call from shared addresses, so a stranger using
    # the same service must not use up the owner's calls.
    async def _within_limit(self, request):
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        if request.scope["path"] == self.path and kind.lower() == "bearer":
            access = await self.provider.load_access_token(token)
            if access is not None:
                return self.clients.allow(access.client_id)
        return self.strangers.allow(address_key(request))


# Serve until stopped. Only a proxy on this machine may name the caller's
# address. The access log is off: addresses of login requests carry their ids.
def run(app, host, port):
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False, server_header=False,
                proxy_headers=True, forwarded_allow_ips=["127.0.0.1", "::1"])
