"""Dashboard v3 tests (docs/specs/dashboard-v3.md): jobs, backups and restore,
and source management through the HTTP API. A real server runs on an
ephemeral loopback port; systemd and subprocesses are fakes. Synthetic data."""

import json
import os
import signal
import subprocess
import sys
import threading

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

    def poll(self):
        return 0


@pytest.fixture
def fake_popen(monkeypatch):
    FakePopen.started = []
    monkeypatch.setattr(dashboard_jobs, "_children", {})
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
    backup_id = jobs.start(db, "backup", [], "systemd", os.getpid())
    assert dashboard.post(f"/api/jobs/{backup_id}/cancel")[0] == 200
    dream_id = jobs.start(db, "dream", [], "systemd", os.getpid())
    assert dashboard.post(f"/api/jobs/{dream_id}/cancel")[0] == 200
    assert fake_system.stopped[1:] == ["kos-backup.service", "kos-sync.service"]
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


# --- sources ---------------------------------------------------------------------

def test_source_types_endpoint_describes_the_forms(dashboard):
    status, body = dashboard.get("/api/source-types")
    names = [entry["type"] for entry in body["types"]]
    assert status == 200 and "files" in names and "notion" in names
    assert body["upload_folder"].endswith("imports")


def test_create_edit_disable_a_source(dashboard, runtime, tmp_path):
    runtime["config"]["dashboard"]["browse_roots"] = [str(tmp_path)]
    folder = tmp_path / "papers"
    folder.mkdir()
    status, body = dashboard.post("/api/sources", {"name": "papers", "type": "files",
                                                    "settings": {"paths": [str(folder)], "max_bytes": 1000}})
    assert status == 200, body
    assert sources.get(runtime["db"], "papers")["max_bytes"] == 1000
    status, body = dashboard.post("/api/sources", {"name": "papers", "type": "files",
                                                    "settings": {"paths": [str(folder)]}})
    assert status == 409
    status, body = dashboard.post("/api/sources", {"name": "x", "type": "files", "settings": {"colour": 1}})
    assert status == 400 and set(body["fields"]) == {"colour", "paths"}
    assert dashboard.post("/api/sources", {"name": "Bad Name", "type": "files",
                                           "settings": {"paths": ["/tmp"]}})[0] == 400
    assert dashboard.post("/api/sources/papers", {"settings": {"paths": [str(folder)], "extensions": ["md"]}})[0] == 200
    assert dashboard.post("/api/sources/papers", {"enabled": False})[0] == 200
    row = sources.get(runtime["db"], "papers")
    assert row["extensions"] == ["md"] and row["enabled"] is False and "max_bytes" not in row
    status, listed = dashboard.get("/api/sources")
    assert listed["papers"]["enabled"] is False and listed["papers"]["settings"]["extensions"] == ["md"]
    assert dashboard.post("/api/sources/nope", {"enabled": True})[0] == 404


def test_secret_is_written_privately_and_never_returned(dashboard, runtime):
    status, _ = dashboard.post("/api/sources", {"name": "wiki", "type": "notion", "settings": {}})
    assert status == 200
    token = "secret_" + "Q" * 43
    status, body = dashboard.post("/api/sources/wiki/secret", {"field": "token_file", "value": token})
    assert status == 200 and token not in str(body)
    path = sources.get(runtime["db"], "wiki")["token_file"]
    assert open(path, encoding="utf-8").read() == token
    assert os.stat(path).st_mode & 0o777 == 0o600
    status, listed = dashboard.get("/api/sources")
    assert listed["wiki"]["settings"]["token_file"] == {"present": True}
    assert token not in json.dumps(listed)
    assert dashboard.post("/api/sources/wiki/secret", {"field": "token_env", "value": "x"})[0] == 400
    status, body = dashboard.post("/api/sources/wiki", {"settings": {"token_file": "/etc/passwd"}})
    assert status == 400


def test_remove_needs_the_name_and_can_purge(dashboard, runtime, fake_popen):
    db = runtime["db"]
    sources.create(db, {"name": "old", "type": "files", "paths": ["/tmp/x"]})
    sources.create(db, {"name": "older", "type": "files", "paths": ["/tmp/x"]})
    assert dashboard.post("/api/sources/old/remove", {"confirm": "nope"})[0] == 400
    assert dashboard.post("/api/sources/old/remove", {"confirm": "old"})[0] == 200
    assert sources.get(db, "old") is None and fake_popen.started == []
    assert dashboard.post("/api/sources/older/remove", {"confirm": "older", "purge": True})[0] == 200
    command = fake_popen.started[0][0]
    assert command[1:] == ["-m", "knowledge_os.purge", "older"]


def test_upload_replaces_the_export_file(dashboard, runtime, tmp_path):
    imports = os.path.join(runtime["config"]["data_dir"], "imports")
    dashboard.post("/api/sources", {"name": "chats", "type": "chatgpt-export",
                                    "settings": {"path": os.path.join(imports, "chats")}})
    headers = {"Origin": dashboard.origin, "X-KOS-CSRF": dashboard.token,
               "Content-Type": "application/octet-stream"}
    status, body, _ = dashboard.request("PUT", "/api/uploads/chats?filename=export.zip", b"PK synthetic", headers)
    assert status == 200, body
    path = sources.get(runtime["db"], "chats")["path"]
    assert path.endswith("chats.zip") and open(path, "rb").read() == b"PK synthetic"
    assert dashboard.request("PUT", "/api/uploads/chats?filename=export.zip", b"x",
                             dict(headers, **{"X-KOS-CSRF": "wrong"}))[0] == 403
    assert dashboard.request("PUT", "/api/uploads/chats?filename=run.sh", b"x", headers)[0] == 400
    runtime["config"]["dashboard"]["max_upload_mb"] = 0
    assert dashboard.request("PUT", "/api/uploads/chats?filename=export.zip", b"x", headers)[0] == 413
    assert open(path, "rb").read() == b"PK synthetic"


def test_folder_browser_stays_inside_its_roots(dashboard, runtime, tmp_path):
    root = tmp_path / "root"
    (root / "notes" / "deep").mkdir(parents=True)
    (root / "file.txt").write_text("x", encoding="utf-8")
    os.symlink(tmp_path, root / "escape")
    runtime["config"]["dashboard"]["browse_roots"] = [str(root)]
    status, body = dashboard.get("/api/folders")
    assert status == 200 and [entry["path"] for entry in body["folders"]] == [str(root)]
    status, body = dashboard.get(f"/api/folders?path={root}")
    assert [entry["name"] for entry in body["folders"]] == ["notes"]
    assert dashboard.get(f"/api/folders?path={root}/escape")[0] == 400
    assert dashboard.get(f"/api/folders?path={tmp_path}")[0] == 400


def test_a_json_export_becomes_an_export_folder_the_adapter_reads(dashboard, runtime, tmp_path):
    from knowledge_os.ingest.sources import exports

    imports = os.path.join(runtime["config"]["data_dir"], "imports")
    dashboard.post("/api/sources", {"name": "chats", "type": "chatgpt-export", "settings": {"path": imports + "/chats"}})
    headers = {"Origin": dashboard.origin, "X-KOS-CSRF": dashboard.token, "Content-Type": "application/octet-stream"}
    status, body, _ = dashboard.request("PUT", "/api/uploads/chats?filename=conversations.json", b"[]", headers)
    assert status == 200, body
    path = sources.get(runtime["db"], "chats")["path"]
    assert os.path.isdir(path) and os.listdir(path) == ["conversations.json"]
    assert exports._json_members(path, exports._CHATGPT_FILE) == [[]]
    dashboard.post("/api/sources", {"name": "rows", "type": "jsonl", "settings": {"path": imports + "/rows.jsonl"}})
    assert dashboard.request("PUT", "/api/uploads/rows?filename=data.zip", b"x", headers)[0] == 400
    assert dashboard.request("PUT", "/api/uploads/rows?filename=data.jsonl", b"{}\n", headers)[0] == 200


# --- review fixes: what a dashboard write may point at ------------------------------

def _roots(runtime, tmp_path):
    root = tmp_path / "home"
    (root / "notes").mkdir(parents=True)
    (root / ".ssh").mkdir()
    runtime["config"]["dashboard"]["browse_roots"] = [str(root)]
    return root


def test_source_paths_must_stay_inside_the_browse_roots(dashboard, runtime, tmp_path):
    root = _roots(runtime, tmp_path)
    ok = dashboard.post("/api/sources", {"name": "a", "type": "files", "settings": {"paths": [str(root / "notes")]}})
    assert ok[0] == 200, ok
    for paths in ([str(tmp_path)], [str(root / ".ssh")], [str(root / "notes" / ".." / ".ssh")], ["/etc"]):
        status, body = dashboard.post("/api/sources", {"name": "b", "type": "files", "settings": {"paths": paths}})
        assert status == 400 and "paths" in body["fields"], paths
    assert dashboard.get(f"/api/folders?path={root}/.ssh")[0] == 400


def test_session_defaults_and_unchanged_paths_are_still_accepted(dashboard, runtime, tmp_path):
    root = _roots(runtime, tmp_path)
    runtime["config"]["dashboard"]["browse_roots"] = [str(root), "~"]
    assert dashboard.post("/api/sources", {"name": "cc", "type": "claude-code", "settings": {}})[0] == 200
    assert dashboard.post("/api/sources", {"name": "cx", "type": "codex",
                                           "settings": {"paths": ["~/.codex/sessions/**/rollout-*.jsonl"]}})[0] == 200
    sources.create(runtime["db"], {"name": "old", "type": "files", "paths": ["/srv/legacy"]})
    assert dashboard.post("/api/sources/old", {"settings": {"paths": ["/srv/legacy"], "max_bytes": 5}})[0] == 200
    assert dashboard.post("/api/sources/old", {"settings": {"paths": ["/srv/other"]}})[0] == 400


def test_drive_settings_cannot_smuggle_rclone_options(dashboard, runtime, tmp_path):
    _roots(runtime, tmp_path)
    base = {"name": "drive", "type": "gdrive"}
    assert dashboard.post("/api/sources", dict(base, settings={"remote": "--config=/x"}))[0] == 400
    assert dashboard.post("/api/sources", dict(base, settings={"remote": "gdrive:", "rclone_args": ["--fast-list"]}))[0] == 400
    assert dashboard.post("/api/sources", dict(base, settings={"remote": "gdrive:", "mirror": str(tmp_path)}))[0] == 400
    assert dashboard.post("/api/sources", dict(base, settings={"remote": "gdrive:Work"}))[0] == 200
    sources.update(runtime["db"], "drive", {"remote": "gdrive:Work", "rclone_args": ["--fast-list"]})
    assert dashboard.post("/api/sources/drive", {"settings": {"remote": "gdrive:Work", "max_bytes": 9}})[0] == 200
    assert sources.get(runtime["db"], "drive")["rclone_args"] == ["--fast-list"]


def test_an_empty_upload_is_refused(dashboard, runtime):
    imports = os.path.join(runtime["config"]["data_dir"], "imports")
    assert dashboard.post("/api/sources", {"name": "chats", "type": "chatgpt-export",
                                           "settings": {"path": imports + "/chats"}})[0] == 200
    headers = {"Origin": dashboard.origin, "X-KOS-CSRF": dashboard.token, "Content-Type": "application/octet-stream"}
    assert dashboard.request("PUT", "/api/uploads/chats?filename=export.zip", b"", headers)[0] == 400


def test_a_name_with_a_running_purge_cannot_be_reused(dashboard, runtime, fake_popen, tmp_path):
    root = _roots(runtime, tmp_path)
    jobs.start(runtime["db"], "purge", ["old"], "dashboard", os.getpid())
    status, body = dashboard.post("/api/sources", {"name": "old", "type": "files",
                                                    "settings": {"paths": [str(root / "notes")]}})
    assert status == 409 and "purge" in body["error"]


def test_two_quick_starts_of_the_same_kind_start_one_process(dashboard, runtime, monkeypatch):
    started = []

    class Slow:
        def __init__(self, command, **kwargs):
            started.append(command)
            self.pid = 999999

        def wait(self, timeout=None):
            threading.Event().wait(5)

        def poll(self):
            return None

    monkeypatch.setattr(dashboard_jobs.subprocess, "Popen", Slow)
    monkeypatch.setattr(dashboard_jobs, "_children", {})
    assert dashboard.post("/api/jobs/dream")[0] == 200
    assert dashboard.post("/api/jobs/dream")[0] == 409
    assert len(started) == 1


SYNTHETIC_EXPORT = json.dumps([{
    "id": "c1", "title": "Synthetic chat about bikes", "create_time": 1700000000, "update_time": 1700000100,
    "current_node": "b",
    "mapping": {
        "r": {"id": "r", "message": None, "parent": None, "children": ["a"]},
        "a": {"id": "a", "parent": "r", "children": ["b"], "message": {
            "author": {"role": "user"}, "create_time": 1700000000,
            "content": {"content_type": "text", "parts": ["How often should a bicycle chain be oiled?"]}}},
        "b": {"id": "b", "parent": "a", "children": [], "message": {
            "author": {"role": "assistant"}, "create_time": 1700000050,
            "content": {"content_type": "text", "parts": ["Roughly every 300 kilometres."]}}},
    }}]).encode("utf-8")


def test_uploading_the_same_export_twice_adds_nothing(dashboard, runtime):
    from knowledge_os import cli

    imports = os.path.join(runtime["config"]["data_dir"], "imports")
    dashboard.post("/api/sources", {"name": "chats", "type": "chatgpt-export", "settings": {"path": imports + "/chats"}})
    headers = {"Origin": dashboard.origin, "X-KOS-CSRF": dashboard.token, "Content-Type": "application/octet-stream"}
    counts = []
    for _ in range(2):
        assert dashboard.request("PUT", "/api/uploads/chats?filename=conversations.json", SYNTHETIC_EXPORT, headers)[0] == 200
        assert cli.main(["ingest", "chats"]) == 0
        counts.append(runtime["db"].execute("SELECT COUNT(*) FROM documents WHERE source = 'chats'").fetchone()[0])
    assert counts == [1, 1]
