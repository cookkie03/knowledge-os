"""The authorization server's decisions, behind the MCP library's OAuth (ADR 19).

The library handles the protocol: endpoints, metadata, PKCE, bearer checks. It
asks this provider to store clients, codes and tokens and to say whether they
are still good. There is one user, the owner, and one scope.

Kept in memory only: registrations nobody approved yet, logins in progress and
authorization codes. A stranger can therefore never make the server write its
file, and a restart only interrupts logins in progress.
"""

import re
import secrets
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from .settings import origin
from .store import find_grant, new_token, token_hash

SCOPE = "knowledge"
OWNER = "owner"
LOGIN_SECONDS = 600
CODE_SECONDS = 60
# A used code is remembered this long, to notice that somebody uses it again.
CODE_MEMORY_SECONDS = 600
# Registrations and logins kept in memory; the oldest goes first.
MAX_WAITING = 200
MAX_NAME_CHARS = 80
# base64url of a SHA-256: the only PKCE challenge that can ever be answered.
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


# Drop expired entries, then the oldest ones until there is room for one more.
def _make_room(entries, now):
    for key in [key for key, entry in entries.items() if entry["forget_at"] <= now]:
        del entries[key]
    while len(entries) >= MAX_WAITING:
        del entries[next(iter(entries))]


class Provider(OAuthAuthorizationServerProvider):
    """Implements the library's provider protocol for one owner."""

    def __init__(self, settings, store, audit, clock=time.time):
        self.settings = settings
        self.store = store
        self.audit = audit
        self.clock = clock
        self.resource = settings["url"]
        # Parsed like the addresses of clients, so equal means the same address.
        self.redirect_uris = [AnyUrl(uri) for uri in settings["redirect_uris"]]
        self.registrations = {}
        self.logins = {}
        self.codes = {}

    # --- clients ---------------------------------------------------------

    # Anyone may register, as the protocol needs, but only with callback
    # addresses the owner listed: an attacker's own address never gets a code.
    # Every client is made public (PKCE, no secret), so there is no client
    # secret to store. The library answers with this same object, so the
    # client sees the change, which RFC 7591 allows.
    async def register_client(self, client_info):
        for uri in client_info.redirect_uris or []:
            if uri not in self.redirect_uris:
                raise RegistrationError("invalid_redirect_uri", "this callback address is not in public.redirect_uris")
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        client_info.token_endpoint_auth_method = "none"
        client_info.scope = SCOPE
        now = self.clock()
        _make_room(self.registrations, now)
        self.registrations[client_info.client_id] = {
            "forget_at": now + 24 * 3600,
            "client": {
                "client_id": client_info.client_id,
                "client_name": (client_info.client_name or "")[:MAX_NAME_CHARS],
                "redirect_uris": [str(uri) for uri in client_info.redirect_uris],
                "grant_types": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_method": "none",
                "scope": SCOPE,
            },
        }

    # A client the owner approved, or one still waiting. One whose callback
    # address the owner has since removed from the list no longer exists.
    async def get_client(self, client_id):
        return self._client(self.store.read(), client_id)

    def _client(self, state, client_id):
        record = state["clients"].get(client_id)
        if record is None and client_id in self.registrations:
            record = self.registrations[client_id]["client"]
        if record is None:
            return None
        client = OAuthClientInformationFull.model_validate(record)
        for uri in client.redirect_uris:
            if uri not in self.redirect_uris:
                return None
        return client

    # --- login -----------------------------------------------------------

    # Called by /authorize after the library checked client and callback
    # address. Sends the browser to the login page.
    async def authorize(self, client, params):
        if params.resource is not None and params.resource.rstrip("/") != self.resource.rstrip("/"):
            raise AuthorizeError("invalid_target", "this server only issues tokens for itself")
        if not CHALLENGE.fullmatch(params.code_challenge):
            raise AuthorizeError("invalid_request", "code_challenge must be an S256 challenge")
        now = self.clock()
        _make_room(self.logins, now)
        login_id = secrets.token_urlsafe(32)
        self.logins[login_id] = {"forget_at": now + LOGIN_SECONDS, "client": client, "params": params}
        return f"{origin(self.resource)}/login?request={login_id}"

    # The login in progress with this id, or None.
    def waiting_login(self, login_id):
        login = self.logins.get(login_id)
        if login is None or login["forget_at"] <= self.clock():
            return None
        return login

    # The owner gave the right password: remember the client and return the
    # callback address with a new code. None when the login is gone, for
    # example because the form was sent twice.
    def approve(self, login_id):
        login = self.waiting_login(login_id)
        if login is None:
            return None
        del self.logins[login_id]
        client = login["client"]
        params = login["params"]
        record = client.model_dump(mode="json", exclude_none=True)

        def add_client(state):
            state["clients"][client.client_id] = record

        self.audit.record("client_approved", client_id=client.client_id, client_name=client.client_name)
        self.store.change(add_client)
        self.registrations.pop(client.client_id, None)

        now = self.clock()
        _make_room(self.codes, now)
        code = secrets.token_urlsafe(32)
        self.codes[token_hash(code)] = {
            "forget_at": now + CODE_MEMORY_SECONDS,
            "expires_at": now + CODE_SECONDS,
            "client_id": client.client_id,
            "params": params,
            "used": False,
            "grant_id": None,
        }
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # --- tokens ----------------------------------------------------------

    # A code works for one attempt: it is spent here, before the library checks
    # PKCE, so a thief cannot try verifiers. A second use means the code
    # leaked, and ends the grant the first use created (RFC 6749, 4.1.2).
    async def load_authorization_code(self, client, authorization_code):
        entry = self.codes.get(token_hash(authorization_code))
        if entry is None or entry["client_id"] != client.client_id:
            return None
        if entry["used"]:
            if entry["grant_id"]:
                self._revoke(entry["grant_id"], "code_reused")
            return None
        entry["used"] = True
        params = entry["params"]
        return AuthorizationCode(
            code=authorization_code, scopes=[SCOPE], expires_at=entry["expires_at"], client_id=client.client_id,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource, subject=OWNER,
        )

    async def exchange_authorization_code(self, client, authorization_code):
        grant_id = secrets.token_urlsafe(16)
        grant = {"client_id": client.client_id, "resource": self.resource}
        tokens = self._issue(grant_id, grant)

        def add_grant(state):
            # Missing when the owner deleted the file after the login.
            if client.client_id not in state["clients"]:
                raise TokenError("invalid_grant", "the approval was withdrawn")
            state["grants"][grant_id] = grant

        self.store.change(add_grant)
        self.codes[token_hash(authorization_code.code)]["grant_id"] = grant_id
        return tokens

    # Give `grant` a new pair of tokens, which ends the previous pair.
    def _issue(self, grant_id, grant):
        now = int(self.clock())
        access = new_token(grant_id)
        refresh = new_token(grant_id)
        lifetime = self.settings["access_token_minutes"] * 60
        grant["access_hash"] = token_hash(access)
        grant["access_expires_at"] = now + lifetime
        grant["refresh_hash"] = token_hash(refresh)
        grant["refresh_expires_at"] = now + self.settings["refresh_token_days"] * 86400
        return OAuthToken(access_token=access, expires_in=lifetime, scope=SCOPE, refresh_token=refresh)

    # A refresh token of a live grant that is not its current one was used
    # before, by the client or by a thief. Which of the two is unknown, so the
    # whole grant ends and the owner logs in again.
    async def load_refresh_token(self, client, refresh_token):
        grant_id, grant, current = find_grant(self.store.read(), refresh_token, "refresh")
        if grant is None or grant["client_id"] != client.client_id:
            return None
        if not current:
            self._revoke(grant_id, "refresh_token_reused")
            return None
        if grant["refresh_expires_at"] <= self.clock() or grant["resource"] != self.resource:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE],
                            expires_at=grant["refresh_expires_at"], resource=grant["resource"], subject=OWNER)

    # Checked again under the file lock: of two requests with the same token
    # only one can win, and the other counts as reuse.
    async def exchange_refresh_token(self, client, refresh_token, scopes):
        def rotate(state):
            grant_id, grant, current = find_grant(state, refresh_token.token, "refresh")
            if grant is None or not current:
                return None
            return self._issue(grant_id, grant)

        tokens = self.store.change(rotate)
        if tokens is None:
            self._revoke(refresh_token.token.partition(".")[0], "refresh_token_reused")
            raise TokenError("invalid_grant", "refresh token does not exist")
        return tokens

    # Called for every MCP request. The library also compares `resource` with
    # this server's address, so a token of another address is refused.
    async def load_access_token(self, token):
        state = self.store.read()
        _, grant, current = find_grant(state, token, "access")
        if grant is None or not current or grant["access_expires_at"] <= self.clock():
            return None
        if self._client(state, grant["client_id"]) is None:
            return None
        return AccessToken(token=token, client_id=grant["client_id"], scopes=[SCOPE],
                           expires_at=grant["access_expires_at"], resource=grant["resource"], subject=OWNER)

    # /revoke: both tokens of the grant end, whichever was sent.
    async def revoke_token(self, token):
        self._revoke(token.token.partition(".")[0], "client_request")

    def _revoke(self, grant_id, reason):
        def remove(state):
            return state["grants"].pop(grant_id, None)

        grant = self.store.change(remove)
        if grant is not None:
            self.audit.record("grant_revoked", client_id=grant["client_id"], reason=reason)
