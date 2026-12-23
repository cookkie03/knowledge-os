"""Public mode of the MCP server (ADR 19), with synthetic clients and passwords.

The whole web application runs in memory behind Starlette's test client: no
network, no Tailscale. Attack cases are at the end.
"""

import base64
import hashlib
import json
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp.shared.auth import OAuthClientInformationFull
from starlette.testclient import TestClient

from knowledge_os import memory
from knowledge_os.agents import mcp_server
from knowledge_os.agents.public.limits import MAX_KEYS, Limiter
from knowledge_os.agents.public.server import PublicAccess
from knowledge_os.agents.public.settings import SCRYPT, password_matches
from knowledge_os.agents.public.store import Store, StoreError, new_token, token_hash
from knowledge_os.config import DEFAULTS, ConfigError, load_config

HOST = "kos.example.ts.net"
URL = f"https://{HOST}/mcp"
CALLBACK = "https://client.example.com/callback"
PASSWORD = "synthetic test password"
SALT = b"0123456789abcdef"
PASSWORD_HASH = f"scrypt:{SALT.hex()}:{hashlib.scrypt(PASSWORD.encode(), salt=SALT, **SCRYPT).hex()}"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


class Site:
    """The public server and the steps of an OAuth client."""

    def __init__(self, runtime):
        config = runtime["config"]
        self.data_dir = Path(config["data_dir"])
        self.access = PublicAccess(config, "/mcp")
        server = mcp_server.build_server(runtime, self.access)
        self.app = self.access.app(server, mcp_server.transport_security(config, HOST), "127.0.0.1")
        self.http = TestClient(self.app, base_url=f"https://{HOST}", follow_redirects=False)

    def register(self, callback=CALLBACK, **fields):
        return self.http.post("/register", json={"redirect_uris": [callback], "client_name": "Synthetic app", **fields})

    def authorize(self, client_id, **changes):
        params = {"client_id": client_id, "response_type": "code", "redirect_uri": CALLBACK, "state": "s1",
                  "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": URL, **changes}
        return self.http.get("/authorize", params=params)

    # Register and open the login; returns (client id, login id).
    def start(self):
        client_id = self.register().json()["client_id"]
        reply = self.authorize(client_id)
        assert reply.status_code == 302
        return client_id, parse_qs(urlsplit(reply.headers["location"]).query)["request"][0]

    def log_in(self, login_id, password=PASSWORD):
        return self.http.post("/login", data={"request": login_id, "password": password})

    # Everything up to the authorization code.
    def code(self):
        client_id, login_id = self.start()
        reply = self.log_in(login_id)
        assert reply.status_code == 303
        return client_id, parse_qs(urlsplit(reply.headers["location"]).query)["code"][0]

    def exchange(self, client_id, code, **changes):
        return self.http.post("/token", data={"grant_type": "authorization_code", "client_id": client_id, "code": code,
                                              "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **changes})

    def refresh(self, client_id, token):
        return self.http.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                              "refresh_token": token})

    # A connected client: (client id, tokens).
    def connect(self):
        client_id, code = self.code()
        reply = self.exchange(client_id, code)
        assert reply.status_code == 200, reply.text
        return client_id, reply.json()

    # Status of an MCP request with this access token.
    def status(self, token):
        return self.rpc(token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "t", "version": "0"}}).status_code

    def rpc(self, token, method, params, session=None):
        headers = dict(MCP_HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if session:
            headers["Mcp-Session-Id"] = session
        return self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                             "params": params})

    def lines(self, name="public-audit.log"):
        path = self.data_dir / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def public_runtime(runtime):
    runtime["config"]["public"].update(enabled=True, url=URL, password_hash=PASSWORD_HASH, redirect_uris=[CALLBACK])
    return runtime


@pytest.fixture
def site(public_runtime):
    built = Site(public_runtime)
    with built.http:
        yield built


# Move the clock of the provider and its store forward.
def advance(site, seconds):
    clock = site.access.provider.clock

    def later():
        return clock() + seconds

    site.access.provider.clock = later
    site.access.store.clock = later


# --- off by default ------------------------------------------------------


# Start `kos mcp` over HTTP without listening; returns (application, options).
def _served(runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(mcp_server, "open_runtime", lambda path: runtime)
    monkeypatch.setattr("uvicorn.run", lambda app, **options: calls.append((app, options)))
    mcp_server.serve("streamable-http")
    return calls[0]


def test_public_mode_is_off_by_default(runtime, monkeypatch):
    assert DEFAULTS["public"]["enabled"] is False
    monkeypatch.setattr(mcp_server, "serve_public", lambda *args: pytest.fail("public mode started"))
    app, options = _served(runtime, monkeypatch)
    assert options["host"] == "127.0.0.1" and options["port"] == 8743
    assert [route.path for route in app.app.routes] == ["/mcp"]


# The headers are those `tailscale serve` and `tailscale funnel` add.
def test_without_login_only_funnel_requests_are_refused(runtime, monkeypatch):
    runtime["config"]["mcp"]["allowed_hosts"] = [HOST]
    app, _ = _served(runtime, monkeypatch)
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    tailnet = {"Host": HOST, "X-Forwarded-For": "100.64.0.1", "X-Forwarded-Proto": "https",
               "Tailscale-User-Login": "owner@example.com"}
    with TestClient(app, base_url="http://127.0.0.1:8743") as http:
        def status(headers):
            return http.post("/mcp", json=body, headers={**MCP_HEADERS, **headers}).status_code

        assert status({}) == 200
        assert status({"Host": "localhost:8743"}) == 200
        assert status(tailnet) == 200
        for name in ("Tailscale-Funnel-Request", "tailscale-funnel-request"):
            for value in ("?1", ""):
                assert status({"Host": HOST, name: value}) == 403
        # Every path and method, not only MCP calls.
        assert http.get("/other", headers={"Tailscale-Funnel-Request": "?1"}).status_code == 403


def test_public_mode_accepts_funnel_requests_with_a_token(site):
    _, tokens = site.connect()
    site.http.headers["Tailscale-Funnel-Request"] = "?1"
    assert site.status(tokens["access_token"]) == 200
    assert site.status(None) == 401


def test_stdio_needs_no_login_in_public_mode(public_runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(mcp_server, "open_runtime", lambda path: public_runtime)
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda self, transport, **options: calls.append(transport))
    mcp_server.serve("stdio")
    assert calls == ["stdio"]


@pytest.mark.parametrize("change", [
    {"password_hash": ""},
    {"password_hash": "plain text"},
    {"password_hash": "scrypt:00:00"},
    {"url": ""},
    {"url": f"http://{HOST}/mcp"},
    {"url": f"https://{HOST}/other"},
    {"url": f"https://{HOST}:bad/mcp"},
    {"url": f"https://user@{HOST}/mcp"},
    {"redirect_uris": []},
    {"redirect_uris": ["https://*.example.com/callback"]},
    {"redirect_uris": ["http://client.example.com/callback"]},
    {"redirect_uris": ["javascript:alert(1)"]},
])
def test_public_mode_refuses_to_start_when_incomplete(public_runtime, monkeypatch, change):
    from knowledge_os.agents.public import server as public_server

    public_runtime["config"]["public"].update(change)
    monkeypatch.setattr(mcp_server, "open_runtime", lambda path: public_runtime)
    monkeypatch.setattr(public_server, "run", lambda *args: pytest.fail("the server started"))
    with pytest.raises(ConfigError):
        mcp_server.serve("streamable-http")


def test_public_mode_still_refuses_to_listen_on_the_network(public_runtime, monkeypatch):
    monkeypatch.setattr(mcp_server, "open_runtime", lambda path: public_runtime)
    with pytest.raises(ValueError, match="refusing to serve"):
        mcp_server.serve("streamable-http", host="0.0.0.0")


@pytest.mark.parametrize("line", ['enabled = "yes"', "url = 3", 'redirect_uris = "x"', "access_token_minutes = 61",
                                  "refresh_token_days = 0", "access_token_minutes = true"])
def test_config_rejects_wrong_types(tmp_path, line):
    path = tmp_path / "config.toml"
    path.write_text(f"[public]\n{line}\n")
    with pytest.raises(ConfigError, match="public"):
        load_config(path)


def test_the_password_command_of_the_user_guide_works():
    guide = (Path(__file__).parent.parent / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")
    code = re.search(r"python3 -c '(import hashlib.*?)'\n", guide, re.DOTALL).group(1)
    output = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    password = re.search(r"^password: (\S+)$", output, re.MULTILINE).group(1)
    value = re.search(r'^password_hash = "(\S+)"$', output, re.MULTILINE).group(1)
    assert password_matches(password, value)
    assert not password_matches(password + "x", value)


# --- the normal flow -----------------------------------------------------


def test_metadata_names_this_server(site):
    resource = site.http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == URL
    server = site.http.get("/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint"] == f"https://{HOST}/token"
    refused = site.rpc(None, "initialize", {})
    assert refused.status_code == 401
    assert "oauth-protected-resource/mcp" in refused.headers["www-authenticate"]


def test_connect_call_a_tool_refresh_and_revoke(site):
    client_id, tokens = site.connect()
    assert tokens["expires_in"] == 15 * 60
    assert site.status(tokens["access_token"]) == 200

    renewed = site.refresh(client_id, tokens["refresh_token"]).json()
    assert site.status(renewed["access_token"]) == 200
    assert site.status(tokens["access_token"]) == 401

    reply = site.http.post("/revoke", data={"client_id": client_id, "client_secret": "",
                                            "token": renewed["refresh_token"]})
    assert reply.status_code == 200
    assert site.status(renewed["access_token"]) == 401
    assert site.refresh(client_id, renewed["refresh_token"]).status_code == 400


def test_clients_get_no_secret(site):
    reply = site.register(token_endpoint_auth_method="client_secret_post")
    assert reply.status_code == 201
    assert reply.json().get("client_secret") is None
    assert reply.json()["token_endpoint_auth_method"] == "none"


def test_registrations_are_not_written_before_approval(site):
    site.start()
    assert not site.access.store.path.exists()
    assert site.lines() == []


def test_files_are_private_and_hold_no_secret(site, caplog):
    client_id, login_id = site.start()
    site.log_in(login_id, "wrong password value")
    code = parse_qs(urlsplit(site.log_in(login_id).headers["location"]).query)["code"][0]
    tokens = site.exchange(client_id, code).json()
    site.status(tokens["access_token"])
    written = caplog.text
    for path in site.data_dir.glob("*public*"):
        written += path.read_text()
        if path.name != ".public-access.lock":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    for secret in (tokens["access_token"], tokens["refresh_token"], code, PASSWORD, "wrong password value", VERIFIER):
        assert secret not in written
    assert token_hash(tokens["access_token"]) in written


def test_login_page_escapes_the_client_name_and_forbids_framing(site):
    client_id = site.register(client_name="<script>alert(1)</script>").json()["client_id"]
    location = site.authorize(client_id).headers["location"]
    page = site.http.get(location)
    assert "<script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert "client.example.com" in page.text
    policy = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "form-action 'self' https://client.example.com" in policy
    assert page.headers["cache-control"] == "no-store"


# --- audit log -----------------------------------------------------------


# Open a session and call one tool.
def _call(site, token, tool, arguments):
    opened = site.rpc(token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "t", "version": "0"}})
    session = opened.headers.get("mcp-session-id")
    reply = site.rpc(token, "tools/call", {"name": tool, "arguments": arguments}, session)
    assert reply.status_code == 200, reply.text
    return reply.text


def test_writes_are_audited_without_their_content(site):
    client_id, tokens = site.connect()
    _call(site, tokens["access_token"], "remember", {"text": "The synthetic owner prefers teal", "confirmed": True})
    _call(site, tokens["access_token"], "search", {"query": "teal", "mode": "keyword"})
    _call(site, tokens["access_token"], "update_fact", {"fact_id": 999, "action": "confirm"})
    entries = [entry for entry in site.lines() if entry["event"].startswith("write")]
    assert [(entry["event"], entry["tool"], entry["client_id"]) for entry in entries] == [
        ("write_started", "remember", client_id), ("write_done", "remember", client_id),
        ("write_started", "update_fact", client_id), ("write_failed", "update_fact", client_id)]
    assert isinstance(entries[1]["fact_id"], int)
    assert "teal" not in (site.data_dir / "public-audit.log").read_text()


def test_no_write_happens_when_it_cannot_be_audited(site, public_runtime):
    _, tokens = site.connect()
    log = site.data_dir / "public-audit.log"
    log.unlink()
    log.mkdir()
    reply = _call(site, tokens["access_token"], "remember", {"text": "An unaudited synthetic fact"})
    assert '"isError":true' in reply
    assert memory.list_facts(public_runtime["db"]) == []


# --- attacks -------------------------------------------------------------


def test_requests_without_a_good_token_are_refused(site):
    _, tokens = site.connect()
    for token in (None, "", "guess", new_token("guess"), tokens["access_token"] + "x", tokens["refresh_token"],
                  tokens["access_token"].partition(".")[0] + "."):
        assert site.status(token) == 401


def test_expired_access_token_is_refused_and_refresh_still_works(site):
    client_id, tokens = site.connect()
    advance(site, 15 * 60 + 1)
    assert site.status(tokens["access_token"]) == 401
    assert site.refresh(client_id, tokens["refresh_token"]).status_code == 200


def test_expired_refresh_token_is_refused(site):
    client_id, tokens = site.connect()
    advance(site, 30 * 86400 + 1)
    assert site.refresh(client_id, tokens["refresh_token"]).json()["error"] == "invalid_grant"


def test_reused_refresh_token_ends_the_whole_grant(site):
    client_id, stolen = site.connect()
    renewed = site.refresh(client_id, stolen["refresh_token"]).json()
    assert site.refresh(client_id, stolen["refresh_token"]).status_code == 400
    assert site.status(renewed["access_token"]) == 401
    assert site.refresh(client_id, renewed["refresh_token"]).status_code == 400
    assert site.lines()[-1]["reason"] == "refresh_token_reused"


def test_refresh_token_of_another_client_is_refused_and_not_revoked(site):
    client_id, tokens = site.connect()
    other_id, _ = site.connect()
    assert site.refresh(other_id, tokens["refresh_token"]).status_code == 400
    assert site.refresh(client_id, tokens["refresh_token"]).status_code == 200


def test_reused_code_is_refused_and_ends_the_grant(site):
    client_id, code = site.code()
    tokens = site.exchange(client_id, code).json()
    assert site.exchange(client_id, code).json()["error"] == "invalid_grant"
    assert site.status(tokens["access_token"]) == 401


def test_wrong_pkce_verifier_spends_the_code(site):
    client_id, code = site.code()
    assert site.exchange(client_id, code, code_verifier="w" * 50).status_code == 400
    assert site.exchange(client_id, code).status_code == 400


def test_expired_code_is_refused(site, monkeypatch):
    client_id, code = site.code()
    site.access.provider.codes[token_hash(code)]["expires_at"] -= 61
    assert site.exchange(client_id, code).status_code == 400


def test_pkce_is_required_with_s256(site):
    client_id = site.register().json()["client_id"]
    for changes in ({"code_challenge": ""}, {"code_challenge": "short"}, {"code_challenge_method": "plain"}):
        location = site.authorize(client_id, **changes).headers["location"]
        assert location.startswith(CALLBACK) and "error=invalid_request" in location


def test_token_for_another_audience_is_refused(site):
    client_id = site.register().json()["client_id"]
    location = site.authorize(client_id, resource="https://other.example.com/mcp").headers["location"]
    assert "error=invalid_target" in location

    # A stored token bound to another address, as after a change of public.url.
    client_id, tokens = site.connect()

    def move(state):
        for grant in state["grants"].values():
            grant["resource"] = "https://other.example.com/mcp"

    site.access.store.change(move)
    assert site.status(tokens["access_token"]) == 401
    assert site.refresh(client_id, tokens["refresh_token"]).status_code == 400


@pytest.mark.parametrize("callback", ["https://evil.example.com/callback", CALLBACK + "/", CALLBACK + "?x=1",
                                      "http://client.example.com/callback", "https://client.example.com:444/callback"])
def test_only_the_exact_callback_address_is_accepted(site, callback):
    refused = site.register(callback)
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_redirect_uri"
    client_id = site.register().json()["client_id"]
    reply = site.authorize(client_id, redirect_uri=callback)
    assert reply.status_code == 400
    assert "location" not in reply.headers


def test_removing_a_callback_address_cuts_its_clients_off(site):
    client_id, tokens = site.connect()
    site.access.provider.redirect_uris = []
    assert site.status(tokens["access_token"]) == 401
    assert site.refresh(client_id, tokens["refresh_token"]).status_code == 401


def test_deleting_the_file_disconnects_everyone_at_once(site):
    client_id, tokens = site.connect()
    site.access.store.path.unlink()
    assert site.status(tokens["access_token"]) == 401
    assert site.refresh(client_id, tokens["refresh_token"]).status_code == 401


def test_changing_the_password_disconnects_everyone(site):
    site.connect()
    assert site.access.store.read()["grants"]
    changed = Store(site.data_dir, PASSWORD_HASH.replace("a", "b"))
    assert changed.read()["grants"] == {}


def test_unsafe_or_damaged_files_are_not_trusted(site):
    site.connect()
    path = site.access.store.path
    path.chmod(0o644)
    with pytest.raises(StoreError):
        site.access.store.read()
    path.chmod(0o600)
    path.write_text("{")
    with pytest.raises(StoreError):
        site.access.store.read()
    target = path.with_name("elsewhere")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(OSError):
        site.access.store.read()


def test_password_guessing_is_stopped(site):
    _, login_id = site.start()
    for _ in range(10):
        assert site.log_in(login_id, "guess").status_code == 401
    # Now even the right password is refused, from this address.
    blocked = site.log_in(login_id)
    assert blocked.status_code == 429
    assert "location" not in blocked.headers
    assert len(site.lines("public-login.log")) == 10
    # A new login does not reset the count.
    _, login_id = site.start()
    assert site.log_in(login_id).status_code == 429


def test_password_guessing_from_many_addresses_is_stopped(site):
    _, login_id = site.start()
    site.access.login.per_address.limit = 10**6
    codes = [site.log_in(login_id, "guess").status_code for _ in range(51)]
    assert codes == [401] * 50 + [429]


def test_login_works_once_and_expires(site):
    _, login_id = site.start()
    assert site.log_in(login_id).status_code == 303
    assert site.log_in(login_id).status_code == 400
    _, login_id = site.start()
    advance(site, 601)
    assert site.log_in(login_id).status_code == 400


def test_request_floods_are_limited_without_blocking_connected_clients(site):
    _, tokens = site.connect()
    codes = {site.http.get("/login").status_code for _ in range(61)}
    assert 429 in codes
    assert site.status("guess") == 429
    assert site.status(tokens["access_token"]) == 200


def test_foreign_hosts_origins_and_large_bodies_are_refused(site):
    assert site.http.get("/login", headers={"Host": "evil.example.com"}).status_code == 421
    assert site.http.post("/login", headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert site.http.post("/token", content=b"x" * 70000).status_code == 413


def test_memory_for_strangers_is_bounded(site):
    for _ in range(3):
        site.access.provider.registrations.update(
            {secrets.token_hex(8): {"forget_at": 1e12, "client": {}} for _ in range(100)})
    site.register()
    assert len(site.access.provider.registrations) <= 200
    limiter = Limiter(5, 60)
    limiter.allow("first")
    limiter.counts.update({number: 1 for number in range(MAX_KEYS)})
    assert not limiter.allow("new")


def test_a_race_for_one_refresh_token_has_one_winner(site):
    import asyncio

    client_id, tokens = site.connect()
    provider = site.access.provider

    async def race():
        client = await provider.get_client(client_id)
        assert isinstance(client, OAuthClientInformationFull)
        first = await provider.load_refresh_token(client, tokens["refresh_token"])
        second = await provider.load_refresh_token(client, tokens["refresh_token"])
        await provider.exchange_refresh_token(client, first, ["knowledge"])
        with pytest.raises(Exception, match="invalid_grant"):
            await provider.exchange_refresh_token(client, second, ["knowledge"])

    asyncio.run(race())
    assert site.access.store.read()["grants"] == {}
