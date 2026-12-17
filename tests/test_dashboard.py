"""Dashboard tests (ADR 4-6): request checks, read endpoints, actions, jobs and
live updates. A real server runs on an ephemeral loopback port against a
temporary data directory; systemd and subprocesses are replaced by fakes, so
no real unit is ever queried or started. All data is synthetic."""

import http.client
import json
import socket
import sqlite3
import threading

import pytest

from knowledge_os import memory
from knowledge_os.cli import setup_commands
from knowledge_os.config import ConfigError, load_config
from knowledge_os.dashboard import actions, events, jobs, server, system, views
from knowledge_os.store import runs
from knowledge_os.store.db import open_store_readonly

FAKE_GITHUB = "ghp_" + "A" * 36
TAILNET_NAME = "kos.example.ts.net"


class FakeSystem:
    """Stands in for systemctl and journalctl; records what was started."""

    def __init__(self):
        self.states = {"kos-sync.service": "inactive", "kos-capture.service": "inactive", "kos-mcp.service": "active"}
        self.started = []

    def service_state(self, service):
        return {"active_state": self.states.get(service, "inactive"), "result": "success",
                "installed": True, "enabled": True, "exit_status": "0"}

    def timer_times(self, timers):
        return {name: {"last": None, "next": None} for name in timers}

    def start(self, service):
        self.started.append(service)
        return True, f"started {service}"

    def journal(self, unit_key, lines):
        return [f"2026-01-01T00:00:00 synthetic {unit_key} line"]


@pytest.fixture
def fake_system(monkeypatch):
    fake = FakeSystem()
    monkeypatch.setattr(system, "service_state", fake.service_state)
    monkeypatch.setattr(system, "timer_times", fake.timer_times)
    monkeypatch.setattr(system, "start", fake.start)
    monkeypatch.setattr(system, "journal", fake.journal)
    monkeypatch.setattr(system, "available", lambda: True)
    return fake


@pytest.fixture
def dashboard(runtime, fake_system):
    """A running dashboard over the test runtime; yields a client helper."""
    config = runtime["config"]
    config["dashboard"]["allowed_hosts"] = [TAILNET_NAME]
    httpd = server.make_server(config, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client = Client(httpd)
    yield client
    httpd.stopping.set()
    httpd.shutdown()
    httpd.server_close()


class Client:
    """Minimal HTTP client that lets tests set any header, including Host."""

    def __init__(self, httpd):
        self.httpd = httpd
        self.port = httpd.server_address[1]
        self.token = httpd.token
        self.origin = f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = {"Host": f"127.0.0.1:{self.port}"}
        sent.update(headers or {})
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = data
        return response.status, parsed, response

    def get(self, path, headers=None):
        status, body, _ = self.request("GET", path, headers=headers)
        return status, body

    def post(self, path, payload=None, headers=None):
        sent = {"Origin": self.origin, "Content-Type": "application/json", "X-KOS-CSRF": self.token}
        sent.update(headers or {})
        status, body, _ = self.request("POST", path, json.dumps(payload or {}), sent)
        return status, body


def _fact_id(db, text):
    return db.execute("SELECT id FROM facts WHERE text = ?", (text,)).fetchone()["id"]


# --- request checks (ADR 5) ---------------------------------------------------

def test_request_checks_refuse_funnel_and_foreign_hosts(dashboard):
    assert dashboard.get("/healthz") == (200, {"ok": True})
    assert dashboard.get("/api/overview", {"Tailscale-Funnel-Request": "?1"})[0] == 403
    assert dashboard.get("/api/overview", {"Host": "evil.example"})[0] == 403
    assert dashboard.get("/api/overview", {"Host": "evil.example:8744"})[0] == 403
    assert dashboard.get("/api/overview", {"Host": TAILNET_NAME})[0] == 200
    assert dashboard.get("/api/overview", {"Host": "localhost:8744"})[0] == 200


def test_login_allowlist_is_optional(dashboard):
    dashboard.httpd.config["dashboard"]["allowed_logins"] = ["owner@example.com"]
    assert dashboard.get("/api/overview")[0] == 403
    assert dashboard.get("/api/overview", {"Tailscale-User-Login": "owner@example.com"})[0] == 200
    assert dashboard.get("/healthz")[0] == 200
    dashboard.httpd.config["dashboard"]["allowed_logins"] = []
    assert dashboard.get("/api/overview")[0] == 200


def test_post_needs_origin_json_and_csrf(dashboard, runtime):
    memory.remember(runtime["db"], runtime["embedder"], runtime["config"], "Likes green tea.", status="candidate")
    fact_id = _fact_id(runtime["db"], "Likes green tea.")
    path = f"/api/facts/{fact_id}/confirm"
    assert dashboard.post(path, headers={"Origin": ""})[0] == 403
    assert dashboard.post(path, headers={"Origin": "http://evil.example"})[0] == 403
    assert dashboard.post(path, headers={"X-KOS-CSRF": "wrong"})[0] == 403
    assert dashboard.post(path, headers={"X-KOS-CSRF": ""})[0] == 403
    assert dashboard.post(path, headers={"Content-Type": "text/plain"})[0] == 403
    assert dashboard.post(path, {"padding": "x" * 20000})[0] == 413
    assert memory.list_facts(runtime["db"], status="candidate")[0]["id"] == fact_id
    assert dashboard.post(path)[0] == 200


def test_static_files_cannot_escape_the_static_folder(dashboard):
    status, body, response = dashboard.request("GET", "/")
    assert status == 200 and dashboard.token.encode() in body
    assert response.getheader("Content-Security-Policy").startswith("default-src 'self'")
    assert response.getheader("Cache-Control") == "no-store"
    assert dashboard.get("/static/app.js")[0] == 200
    for path in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/..%2fserver.py", "/static/"):
        assert dashboard.get(path)[0] == 404


def test_only_loopback_addresses_are_accepted(runtime, tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        server.make_server(runtime["config"], "0.0.0.0", 0)
    config_file = tmp_path / "bad.toml"
    config_file.write_text('[dashboard]\nhost = "0.0.0.0"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_file)
    config_file.write_text('[dashboard]\nport = "8744"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_file)


# --- reads ---------------------------------------------------------------------

def test_read_endpoints_on_a_seeded_store(dashboard, runtime):
    db = runtime["db"]
    memory.remember(db, runtime["embedder"], runtime["config"], "Prefers metric units.", status="candidate")
    runs.record_source_run(db, "notes", "running")
    runs.record_source_run(db, "notes", "failed", {"scanned": 2, "unreadable": 1}, "synthetic failure")
    status, overview = dashboard.get("/api/overview")
    assert status == 200
    assert overview["status"]["level"] == "bad"
    assert overview["candidates"] == 1
    assert overview["sources"]["notes"]["last_run"]["error"] == "synthetic failure"
    status, facts = dashboard.get("/api/facts?status=candidate")
    assert status == 200 and facts["facts"][0]["text"] == "Prefers metric units."
    assert dashboard.get("/api/facts?status=nonsense")[0] == 400
    fact_id = facts["facts"][0]["id"]
    status, history = dashboard.get(f"/api/facts/{fact_id}/history")
    assert status == 200 and history["events"][0]["event"] == "created"
    assert dashboard.get("/api/facts/999999/history")[0] == 404
    status, report = dashboard.get("/api/duplicates")
    assert status == 200 and "identical_documents" in report
    assert dashboard.get("/api/nothing")[0] == 404


def test_logs_are_scrubbed_and_limited_to_known_names(dashboard, runtime, tmp_path):
    log = tmp_path / "data" / "hooks.log"
    log.write_text(f"2026-01-01T00:00:00 prompt: token {FAKE_GITHUB} seen\n", encoding="utf-8")
    status, body = dashboard.get("/api/logs/hooks")
    assert status == 200 and FAKE_GITHUB not in json.dumps(body) and "[REDACTED]" in body["lines"][0]
    status, body = dashboard.get("/api/logs/journal-sync?lines=5")
    assert status == 200 and body["lines"] == ["2026-01-01T00:00:00 synthetic sync line"]
    assert dashboard.get("/api/logs/passwd")[0] == 404
    assert dashboard.get("/api/logs/..")[0] == 404


def test_missing_database_is_reported_and_never_created(tmp_path, monkeypatch, fake_system):
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'data_dir = "{tmp_path / "empty"}"\n[embedding]\nprovider = "hash"\nmodel = "h"\ndimensions = 8\n',
                           encoding="utf-8")
    (tmp_path / "empty").mkdir()
    config = load_config(config_file)
    httpd = server.make_server(config, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, body = Client(httpd).get("/api/overview")
        assert status == 503 and "does not exist" in body["error"]
        assert not (tmp_path / "empty" / "kos.db").exists()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_readonly_connection_refuses_writes(runtime, tmp_path):
    db = open_store_readonly(tmp_path / "data" / "kos.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")
    finally:
        db.close()


# --- actions (ADR 6) -------------------------------------------------------------

def test_fact_actions_are_recorded_as_dashboard(dashboard, runtime):
    db = runtime["db"]
    config = runtime["config"]
    for text in ("Walks to work.", "Reads before sleeping.", "Drinks coffee black."):
        memory.remember(db, runtime["embedder"], config, text, status="candidate")
    walk, read, coffee = (_fact_id(db, t) for t in ("Walks to work.", "Reads before sleeping.", "Drinks coffee black."))
    assert dashboard.post(f"/api/facts/{walk}/confirm")[0] == 200
    assert dashboard.post(f"/api/facts/{read}/retire", {"reason": "not true"})[0] == 200
    status, result = dashboard.post(f"/api/facts/{coffee}/supersede", {"text": "Drinks coffee with milk."})
    assert status == 200 and result["fact"]["status"] == "active"
    assert memory.history(db, walk)[-1]["detail"] == "by dashboard"
    assert "dashboard" in memory.history(db, read)[-1]["detail"]
    assert "dashboard" in memory.history(db, coffee)[-1]["detail"]
    assert dashboard.post(f"/api/facts/{read}/confirm")[0] == 409
    assert dashboard.post(f"/api/facts/{walk}/supersede", {"text": ""})[0] == 400
    assert dashboard.post(f"/api/facts/{walk}/retire", {"reason": "x" * 600})[0] == 400
    assert dashboard.post(f"/api/facts/{walk}/delete")[0] == 404
    assert dashboard.post("/api/facts/999999/confirm")[0] == 409
    status, log = dashboard.get("/api/logs/dashboard-jobs")
    assert any("confirm by dashboard" in line for line in log["lines"])


def test_ingest_and_capture_start_their_units_once(dashboard, fake_system):
    assert dashboard.post("/api/jobs/ingest")[0] == 200
    assert dashboard.post("/api/jobs/capture")[0] == 200
    assert fake_system.started == ["kos-sync.service", "kos-capture.service"]
    fake_system.states["kos-sync.service"] = "activating"
    status, body = dashboard.post("/api/jobs/ingest")
    assert status == 409 and "already running" in body["error"]
    assert dashboard.post("/api/jobs/reindex")[0] == 404
    assert fake_system.started == ["kos-sync.service", "kos-capture.service"]


def test_system_start_refuses_unknown_services():
    ok, message = system.start("ssh.service")
    assert not ok and "may start" in message


class FakeProcess:
    """A `kos dream` stand-in whose end is controlled by the test."""

    release = None

    def __init__(self, command, **kwargs):
        self.command = command
        self.returncode = None

    def communicate(self):
        FakeProcess.release.wait(5)
        self.returncode = 0
        return b'{"promoted": []}', None


def test_dream_runs_once_and_is_logged(dashboard, monkeypatch, runtime, tmp_path):
    FakeProcess.release = threading.Event()
    monkeypatch.setattr(jobs.subprocess, "Popen", FakeProcess)
    assert dashboard.post("/api/jobs/dream")[0] == 200
    assert jobs.is_running("dream")
    assert dashboard.post("/api/jobs/dream")[0] == 409
    FakeProcess.release.set()
    for _ in range(100):
        if not jobs.is_running("dream"):
            break
        threading.Event().wait(0.05)
    assert not jobs.is_running("dream")
    line = (tmp_path / "data" / "dashboard-jobs.log").read_text(encoding="utf-8").splitlines()[-1]
    assert "kos dream -> exit 0" in line


def test_action_errors_carry_status():
    with pytest.raises(actions.ActionError) as error:
        actions.job_action({"data_dir": "/nonexistent"}, "format-disk")
    assert error.value.status == 404


# --- live updates ------------------------------------------------------------------

def test_watcher_publishes_changed_parts():
    readings = iter([{"store": 1, "facts": (1, 1)}, {"store": 1, "facts": (1, 1)}, {"store": 2, "facts": (2, 2)}])
    stop = threading.Event()
    broadcaster = events.Broadcaster()
    client = broadcaster.add()

    def read(config):
        try:
            return next(readings)
        except StopIteration:
            stop.set()
            return None

    events.watch({"dashboard": {"watch_seconds": 1}}, broadcaster, stop, read=lambda c: read(c))
    assert client.get_nowait() == ["store", "facts"]
    assert client.empty()


def test_broadcaster_limits_clients():
    broadcaster = events.Broadcaster(max_clients=2)
    first = broadcaster.add()
    assert broadcaster.add() is not None
    assert broadcaster.add() is None
    broadcaster.remove(first)
    assert broadcaster.add() is not None


def test_fingerprint_changes_with_facts(runtime, fake_system, tmp_path):
    config = runtime["config"]
    reader = open_store_readonly(tmp_path / "data" / "kos.db")
    try:
        before = views.fingerprint(config, reader)
    finally:
        reader.close()
    memory.remember(runtime["db"], runtime["embedder"], config, "Keeps a paper notebook.")
    reader = open_store_readonly(tmp_path / "data" / "kos.db")
    try:
        after = views.fingerprint(config, reader)
    finally:
        reader.close()
    assert "facts" in events.changed_parts(before, after)


# --- doctor -------------------------------------------------------------------------

def test_doctor_reports_dashboard_state(dashboard, runtime):
    config = runtime["config"]
    config["dashboard"]["port"] = dashboard.port
    assert setup_commands._check_dashboard(config)[0] == "ok"
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    config["dashboard"]["port"] = probe.getsockname()[1]
    probe.close()
    assert setup_commands._check_dashboard(config)[0] == "info"


def test_hook_errors_and_disabled_mcp_in_status(dashboard, runtime, tmp_path, fake_system, monkeypatch):
    recent = views._now().isoformat(timespec="seconds")
    (tmp_path / "data" / "hooks.log").write_text(
        f"2020-01-01T00:00:00+00:00 hook prompt failed after 8.0s:\nTraceback (most recent call last):\n"
        f"{recent} hook prompt failed after 0.0s:\n  some traceback line\n\n", encoding="utf-8")
    original = fake_system.service_state

    def mcp_disabled(service):
        state = original(service)
        if service == "kos-mcp.service":
            state.update(active_state="inactive", enabled=False)
        return state

    monkeypatch.setattr(system, "service_state", mcp_disabled)
    status, overview = dashboard.get("/api/overview")
    assert status == 200
    assert overview["health"]["hooks"] == {"last_error": recent, "errors_24h": 1}
    assert overview["status"]["level"] == "warn"
    assert not any("MCP" in reason for reason in overview["status"]["reasons"])
    assert overview["recent_documents"] == []
