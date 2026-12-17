"""Dashboard v3 tests (docs/specs/dashboard-v3.md): jobs, backups and restore,
and source management through the HTTP API. A real server runs on an
ephemeral loopback port; systemd and subprocesses are fakes. Synthetic data."""

import os
import signal
import subprocess
import sys

import pytest

import test_dashboard
from knowledge_os import maintenance
from knowledge_os.dashboard import jobs as dashboard_jobs
from knowledge_os.store import jobs, sources

# The v1 server fixtures, reused under their names so pytest finds them here.
dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system


def test_overview_lists_sources_from_the_database(dashboard, runtime):
    sources.create(runtime["db"], {"name": "papers", "type": "files", "paths": ["/tmp/x"]})
    status, body = dashboard.get("/api/sources")
    assert status == 200
    assert body["papers"]["type"] == "files"


# --- jobs ------------------------------------------------------------------------

class FakePopen:
    """Records what the dashboard would start; never runs anything."""

    started = []

    def __init__(self, command, **kwargs):
        FakePopen.started.append((command, kwargs))
        self.pid = 999999
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def fake_popen(monkeypatch):
    FakePopen.started = []
    monkeypatch.setattr(dashboard_jobs.subprocess, "Popen", FakePopen)
    return FakePopen


def test_dashboard_starts_kos_commands_as_dashboard_jobs(dashboard, runtime, fake_popen):
    sources.create(runtime["db"], {"name": "notes", "type": "files", "paths": ["/tmp/x"]})
    assert dashboard.post("/api/jobs/dream")[0] == 200
    assert dashboard.post("/api/jobs/reindex")[0] == 200
    assert dashboard.post("/api/jobs/ingest", {"sources": ["notes"]})[0] == 200
    commands = [command[3:] for command, _ in fake_popen.started]
    assert commands == [["dream"], ["reindex"], ["ingest", "notes"]]
    assert all(kwargs["env"]["KOS_JOB_ORIGIN"] == "dashboard" for _, kwargs in fake_popen.started)
    assert all(kwargs["start_new_session"] for _, kwargs in fake_popen.started)
    assert dashboard.post("/api/jobs/ingest", {"sources": ["nope"]})[0] == 400
    assert dashboard.post("/api/jobs/ingest", {"sources": "notes"})[0] == 400
    assert dashboard.post("/api/jobs/format")[0] == 404


def test_a_kind_already_running_is_refused(dashboard, runtime, fake_popen):
    jobs.start(runtime["db"], "reindex", [], "cli", os.getpid())
    status, body = dashboard.post("/api/jobs/reindex")
    assert status == 409 and "running" in body["error"]
    name = maintenance.backup(runtime["db"], runtime["config"]).name
    status, body = dashboard.post("/api/jobs/restore", {"backup": name})
    assert status == 409
    assert fake_popen.started == []


def test_restore_job_needs_an_existing_backup(dashboard, runtime, fake_popen):
    name = maintenance.backup(runtime["db"], runtime["config"]).name
    assert dashboard.post("/api/jobs/restore", {"backup": "../kos.db"})[0] == 400
    assert dashboard.post("/api/jobs/restore", {"backup": name})[0] == 200
    assert fake_popen.started[0][0][3:] == ["restore", name, "--yes"]


def test_cancel_stops_a_running_dashboard_job_process(dashboard, runtime):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "knowledge_os-test"], start_new_session=True)
    job_id = jobs.start(runtime["db"], "reindex", [], "dashboard", process.pid)
    try:
        assert dashboard.post(f"/api/jobs/{job_id}/cancel")[0] == 200
        assert process.wait(timeout=10) == -signal.SIGTERM
    finally:
        if process.poll() is None:
            process.kill()


def test_cancel_stops_the_unit_of_a_systemd_job_and_refuses_finished_ones(dashboard, runtime, fake_system):
    db = runtime["db"]
    job_id = jobs.start(db, "ingest", [], "systemd", os.getpid())
    assert dashboard.post(f"/api/jobs/{job_id}/cancel")[0] == 200
    assert fake_system.stopped == ["kos-sync.service"]
    jobs.finish(db, job_id, "ok")
    assert dashboard.post(f"/api/jobs/{job_id}/cancel")[0] == 409
    assert dashboard.post("/api/jobs/9999/cancel")[0] == 404


def test_retry_starts_the_same_command_again(dashboard, runtime, fake_popen):
    db = runtime["db"]
    sources.create(db, {"name": "notes", "type": "files", "paths": ["/tmp/x"]})
    failed = jobs.start(db, "ingest", ["notes", "--force"], "cli", os.getpid())
    jobs.finish(db, failed, "failed", error="synthetic")
    ok = jobs.start(db, "dream", [], "cli", os.getpid())
    jobs.finish(db, ok, "ok")
    assert dashboard.post(f"/api/jobs/{failed}/retry")[0] == 200
    assert fake_popen.started[0][0][3:] == ["ingest", "notes", "--force"]
    assert dashboard.post(f"/api/jobs/{ok}/retry")[0] == 409


def test_job_list_endpoint(dashboard, runtime):
    db = runtime["db"]
    jobs.finish(db, jobs.start(db, "backup", [], "systemd", os.getpid()), "ok", summary="wrote kos-1.db")
    status, body = dashboard.get("/api/jobs?kind=backup")
    assert status == 200 and body["jobs"][0]["summary"] == "wrote kos-1.db"
    assert dashboard.get("/api/jobs?status=sleeping")[0] == 400
    status, overview = dashboard.get("/api/overview")
    assert overview["jobs"]["recent"][0]["kind"] == "backup"
