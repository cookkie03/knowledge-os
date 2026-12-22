"""Folders sent from another computer (ADR 17): the listing, receive and commit
steps, the ingest of what arrived, the OpenWhispr database and the dashboard
endpoints with their job. All data is synthetic."""

import hashlib
import io
import os
import sqlite3
import time

import pytest

import test_dashboard
import test_dashboard_v3
from knowledge_os.dashboard import remote_folders
from knowledge_os.ingest import openwhispr, pipeline, remote
from knowledge_os.ingest.sources import remote_folder
from knowledge_os.store import documents, jobs, sources

dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system
fake_popen = test_dashboard_v3.fake_popen

FAKE_KEY = "sk-" + "a1B2" * 8


# ------------------------------------------------------------------ helpers


def _listing(files, folder="notes", **extra):
    """The listing a browser would send for {path: bytes}."""
    listed = []
    for path, data in files.items():
        listed.append({"path": path, "size": len(data), "mtime": 1_760_000_000_123,
                       "sha256": hashlib.sha256(data).hexdigest()})
    return dict({"folder": folder, "files": listed}, **extra)


def _contents(files):
    """{content name: bytes}, the names the server asks for."""
    result = {}
    for path, data in files.items():
        suffix = os.path.splitext(path)[1].lower()
        result[hashlib.sha256(data).hexdigest() + suffix] = data
    return result


@pytest.fixture
def source(runtime):
    table = {"name": "mac-notes", "type": "remote-folder", "computer": "macbook"}
    sources.create(runtime["db"], table)
    runtime["config"]["sources"] = sources.load(runtime["db"])
    return runtime["config"]["sources"][0]


def _sync(config, source, files, **extra):
    """One complete sync; returns (names sent, counts)."""
    listing = _listing(files, **extra)
    needed = remote.plan(config, source, listing)["needed"]
    contents = _contents(files)
    for name in needed:
        remote.receive(config, source, name, io.BytesIO(contents[name]), len(contents[name]))
    return needed, remote.commit(config, source, listing)


def _ingest(runtime, **options):
    results = pipeline.run(runtime["db"], runtime["embedder"], runtime["config"], names=["mac-notes"],
                           log=lambda message: None, **options)
    return results["mac-notes"]


def _uris(runtime):
    return set(documents.document_fingerprints(runtime["db"], "mac-notes"))


NOTES = {"garden.md": b"# Garden\n\nTomatoes need sun.", "work/plan.txt": b"Ship the synthetic plan on Monday."}


# ---------------------------------------------------- sync, repeat, change


def test_sync_index_repeat_change_and_delete(runtime, source):
    config = runtime["config"]
    sent, counts = _sync(config, source, NOTES)
    assert len(sent) == 2 and counts["added"] == 2
    assert _ingest(runtime)["added"] == 2
    assert _uris(runtime) == {"macbook:notes/garden.md", "macbook:notes/work/plan.txt"}
    row = runtime["db"].execute("SELECT * FROM documents WHERE uri = 'macbook:notes/work/plan.txt'").fetchone()
    assert row["title"] == "plan" and "macbook" in row["meta"] and row["updated_at"].startswith("2025-")

    # A repeat sends nothing and embeds nothing.
    sent, counts = _sync(config, source, NOTES)
    assert sent == [] and counts["same"]
    assert _ingest(runtime)["embedded_chunks"] == 0

    # A change sends only the changed file; a rename sends and embeds nothing.
    changed = {"garden.md": b"# Garden\n\nTomatoes need sun and water.", "work/renamed.txt": NOTES["work/plan.txt"]}
    sent, counts = _sync(config, source, changed)
    assert len(sent) == 1 and (counts["changed"], counts["added"], counts["removed"]) == (1, 1, 1)
    stats = _ingest(runtime)
    assert (stats["updated"], stats["added"], stats["deleted"], stats["embedded_chunks"]) == (1, 1, 1, 1)

    # A deletion on the other computer reaches the index.
    _sync(config, source, {"garden.md": changed["garden.md"]})
    assert _ingest(runtime)["deleted"] == 1
    assert _uris(runtime) == {"macbook:notes/garden.md"}


def test_secrets_are_scrubbed(runtime, source):
    _sync(runtime["config"], source, {"keys.md": f"my key is {FAKE_KEY} ok".encode()})
    _ingest(runtime)
    text = runtime["db"].execute("SELECT group_concat(text) AS t FROM chunks").fetchone()["t"]
    assert FAKE_KEY not in text and "[REDACTED]" in text


# ------------------------------------------- interruption and deletion guards


def test_interrupted_sync_changes_nothing_and_continues(runtime, source):
    config = runtime["config"]
    _sync(config, source, NOTES)
    _ingest(runtime)
    new = {"a.md": b"alpha text", "b.md": b"beta text"}
    listing = _listing(new)
    needed = remote.plan(config, source, listing)["needed"]
    contents = _contents(new)
    remote.receive(config, source, needed[0], io.BytesIO(contents[needed[0]]), len(contents[needed[0]]))
    # The second file stops halfway.
    with pytest.raises(remote.RemoteError, match="ended early"):
        remote.receive(config, source, needed[1], io.BytesIO(contents[needed[1]][:3]), len(contents[needed[1]]))
    with pytest.raises(remote.RemoteError, match="not arrived"):
        remote.commit(config, source, listing)
    assert _ingest(runtime)["deleted"] == 0
    assert len(_uris(runtime)) == 2
    # The next sync asks only for what is missing.
    assert remote.plan(config, source, listing)["needed"] == [needed[1]]


def test_empty_or_unreadable_never_deletes(runtime, source):
    config = runtime["config"]
    # Before the first sync there is nothing to compare with.
    stats = _ingest(runtime)
    assert stats["unreadable"] == 1 and stats["deleted"] == 0
    _sync(config, source, NOTES)
    _ingest(runtime)
    with pytest.raises(remote.RemoteError, match="no supported file"):
        remote.plan(config, source, {"folder": "notes", "files": []})
    # A file the browser could not read, or now too large, keeps its document.
    listing = {"folder": "notes", "files": [
        {"path": "garden.md", "size": 0, "problem": "NotReadableError"},
        {"path": "work/plan.txt", "size": 10**9, "mtime": 0}]}
    assert remote.commit(config, source, listing)["problems"] == 2
    assert _ingest(runtime)["deleted"] == 0
    # A lost manifest (database restored elsewhere) deletes nothing either.
    (remote_folder.storage_path(config, "mac-notes") / "manifest.json").unlink()
    assert _ingest(runtime)["deleted"] == 0
    assert len(_uris(runtime)) == 2


def test_mass_deletion_needs_confirmation(runtime, source):
    config = runtime["config"]
    many = {f"n{i}.md": f"note number {i}".encode() for i in range(6)}
    _sync(config, source, many)
    _ingest(runtime)
    few = {"n0.md": many["n0.md"]}
    assert remote.plan(config, source, _listing(few))["mass_delete"]
    with pytest.raises(remote.RemoteError, match="confirm"):
        remote.commit(config, source, _listing(few))
    remote.commit(config, source, _listing(few, confirm_mass_delete=True))
    assert "would delete" in _ingest(runtime)["error"]
    assert _ingest(runtime, allow_mass_delete=True)["deleted"] == 5


def test_unused_contents_are_dropped_after_a_day(runtime, source):
    config = runtime["config"]
    _sync(config, source, NOTES)
    objects = remote_folder.storage_path(config, "mac-notes") / "objects"
    _sync(config, source, {"garden.md": NOTES["garden.md"]})
    assert len(list(objects.iterdir())) == 2
    old = time.time() - 2 * remote.UNUSED_SECONDS
    for path in objects.iterdir():
        os.utime(path, (old, old))
    _sync(config, source, {"garden.md": NOTES["garden.md"]})
    assert len(list(objects.iterdir())) == 1


# ------------------------------------------------------------ refused input


@pytest.mark.parametrize("path", ["../x.md", "a/../../x.md", "/etc/x.md", "a//x.md", "./x.md", "", "a\nb.md", "\ud800.md", 7])
def test_bad_paths_are_refused(runtime, source, path):
    listing = {"folder": "notes", "files": [{"path": path, "size": 1, "mtime": 0, "sha256": "0" * 64}]}
    with pytest.raises(remote.RemoteError) as caught:
        remote.plan(runtime["config"], source, listing)
    assert caught.value.status == 400


def test_other_refusals(runtime, source, monkeypatch):
    config = runtime["config"]
    good = {"path": "a.md", "size": 1, "mtime": 0, "sha256": "0" * 64}
    for bad in ({"sha256": "xyz"}, {"size": -1}, {"size": True}, {"mtime": "now"}):
        with pytest.raises(remote.RemoteError):
            remote.plan(config, source, {"folder": "notes", "files": [dict(good, **bad)]})
    with pytest.raises(remote.RemoteError, match="twice"):
        # The same name in decomposed and composed Unicode is one file.
        remote.plan(config, source, {"folder": "notes", "files": [
            dict(good, path="caffè.md"), dict(good, path="caffè.md")]})
    for folder in ("", "~", "/", ".ssh", None):
        with pytest.raises(remote.RemoteError):
            remote.plan(config, source, {"folder": folder, "files": [good]})
    with pytest.raises(remote.RemoteError, match="follows"):
        remote.plan(config, dict(source, folder="notes"), {"folder": "other", "files": [good]})
    monkeypatch.setattr(remote, "MAX_FILES", 1)
    with pytest.raises(remote.RemoteError, match="more than"):
        remote.plan(config, source, {"folder": "notes", "files": [good, dict(good, path="b.md")]})


def test_receive_checks_name_hash_size_and_disk(runtime, source, monkeypatch):
    config = runtime["config"]
    name = "0" * 64 + ".md"
    for bad in ("../../x.md", "0" * 64, "0" * 64 + ".exe", "0" * 64 + "./a"):
        with pytest.raises(remote.RemoteError):
            remote.receive(config, source, bad, io.BytesIO(b"x"), 1)
    with pytest.raises(remote.RemoteError, match="changed") as caught:
        remote.receive(config, source, name, io.BytesIO(b"x"), 1)
    assert caught.value.status == 412
    with pytest.raises(remote.RemoteError):
        remote.receive(config, dict(source, max_bytes=10), name, io.BytesIO(b"x" * 11), 11)
    monkeypatch.setattr(remote, "MIN_FREE_BYTES", 2**62)
    with pytest.raises(remote.RemoteError, match="disk"):
        remote.receive(config, source, name, io.BytesIO(b"x"), 1)
    objects = remote_folder.storage_path(config, "mac-notes") / "objects"
    assert list(objects.iterdir()) == []


def test_hidden_excluded_and_unsupported_files_are_ignored(runtime, source):
    files = {"a.md": b"alpha", ".env.md": b"x", ".ssh/id.txt": b"x", "node_modules/r.md": b"x", "old/b.md": b"x",
             "song.webm": b"x", "empty.md": b"", "Screenshot 3.45 PM.md": b"caption"}
    counts = remote.plan(runtime["config"], dict(source, exclude=["old"]), _listing(files))
    assert counts["added"] == 2 and counts["ignored"] == 6


# --------------------------------------------------------------- OpenWhispr


def _openwhispr_db(folder):
    """A database shaped like OpenWhispr's, still open so its log is not
    merged. Returns the connection."""
    db = sqlite3.connect(folder / "transcriptions.db")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript("""
        CREATE TABLE transcriptions (id INTEGER PRIMARY KEY, text TEXT NOT NULL, timestamp DATETIME,
            created_at DATETIME, raw_text TEXT, status TEXT NOT NULL DEFAULT 'completed', deleted_at TEXT);
        CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT, content TEXT, created_at DATETIME,
            updated_at DATETIME, enhanced_content TEXT, transcript TEXT, deleted_at TEXT);
        CREATE TABLE google_calendar_tokens (id INTEGER PRIMARY KEY, refresh_token TEXT);
        INSERT INTO google_calendar_tokens VALUES (1, 'synthetic-calendar-token');
        INSERT INTO transcriptions (id, text, timestamp) VALUES
            (1, 'Order more tomato seeds', '2026-01-02 09:05:00'), (2, 'Call the synthetic plumber', '2026-01-02 17:30:00'),
            (3, 'Water the basil', '2026-01-03 08:00:00');
        INSERT INTO transcriptions (id, text, timestamp, status, deleted_at) VALUES
            (4, 'failed one', '2026-01-03 09:00:00', 'failed', NULL), (5, 'deleted one', '2026-01-03 09:00:00', 'completed', 'x');
        INSERT INTO notes (id, title, content, created_at, updated_at, transcript) VALUES (7, 'Kickoff', 'Agreed on the plan.',
            '2026-01-04 10:00:00', '2026-01-04 11:00:00',
            '[{"text": "Hello all", "speakerName": "Ada"}, {"text": "Hi", "speaker": "you"}]');
    """)
    db.commit()
    return db


def _app_files(folder):
    files = {}
    for path in folder.iterdir():
        if not path.name.endswith("-shm"):
            files[path.name] = path.read_bytes()
    return files


def test_openwhispr_folder(runtime, source, tmp_path):
    folder = tmp_path / "open-whispr"
    folder.mkdir()
    db = _openwhispr_db(folder)
    (folder / "installed-models.json").write_text("{}")
    config = runtime["config"]
    files = _app_files(folder)
    assert len(files["transcriptions.db-wal"]) > 0
    sent, counts = _sync(config, source, files, folder="open-whispr")
    # Only the database and its log are asked for, and neither is kept.
    assert sorted(name.split(".", 1)[1] for name in sent) == ["db", "db-wal"]
    stored = b""
    for path in remote_folder.storage_path(config, "mac-notes").rglob("*"):
        if path.is_file():
            stored += path.read_bytes()
    assert b"synthetic-calendar-token" not in stored and b"tomato seeds" in stored

    assert _ingest(runtime)["added"] == 3
    prefix = "macbook:open-whispr/"
    assert _uris(runtime) == {prefix + "dictations/2026-01-02", prefix + "dictations/2026-01-03", prefix + "notes/7"}
    row = runtime["db"].execute("SELECT id FROM documents WHERE uri = ?", (prefix + "notes/7",)).fetchone()
    text = documents.get_document(runtime["db"], row["id"])["text"]
    assert "Agreed on the plan." in text and "Ada: Hello all" in text

    # Nothing changed: the database is not sent again.
    assert _sync(config, source, files, folder="open-whispr")[0] == []
    # A new dictation updates one day.
    db.execute("INSERT INTO transcriptions (text, timestamp) VALUES ('Feed the cat', '2026-01-03 20:00:00')")
    db.commit()
    _sync(config, source, _app_files(folder), folder="open-whispr")
    stats = _ingest(runtime)
    assert (stats["updated"], stats["added"], stats["deleted"], stats["unchanged"]) == (1, 0, 0, 2)
    # Closing OpenWhispr merges the log into the database: no document goes.
    db.close()
    counts = _sync(config, source, _app_files(folder), folder="open-whispr")[1]
    assert counts["removed"] == 0
    assert _ingest(runtime)["unchanged"] == 3


def test_openwhispr_refuses_other_or_broken_databases(runtime, source, tmp_path):
    other = tmp_path / "transcriptions.db"
    db = sqlite3.connect(other)
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.close()
    with pytest.raises(openwhispr.OpenWhisprError, match="not an OpenWhispr"):
        openwhispr.read_records(other)
    with pytest.raises(remote.RemoteError) as caught:
        _sync(runtime["config"], source, {"transcriptions.db": b"not a database at all" * 50})
    assert caught.value.status == 409
    assert remote_folder.read_manifest(runtime["config"], "mac-notes") is None


# ---------------------------------------------------------------- dashboard


def _put(dashboard, path, data, headers=None):
    sent = {"Origin": dashboard.origin, "Content-Type": "application/octet-stream", "X-KOS-CSRF": dashboard.token}
    sent.update(headers or {})
    status, body, _ = dashboard.request("PUT", path, data, sent)
    return status, body


BASE = "/api/sources/mac-notes/folder"


@pytest.fixture
def folder_api(dashboard, fake_popen, monkeypatch):
    monkeypatch.setattr(remote_folders, "_open", {})
    settings = {"name": "mac-notes", "type": "remote-folder", "settings": {"computer": "macbook"}}
    assert dashboard.post("/api/sources", settings)[0] == 200
    return dashboard


def test_dashboard_sync_is_a_job_and_starts_the_ingest(folder_api, runtime, fake_popen):
    status, rules = folder_api.get(BASE)
    assert status == 200 and ".md" in rules["extensions"]
    # A listing larger than the usual 16 KiB body is accepted here.
    files = {f"notes-with-a-long-name-{i:04}.md": f"text {i}".encode() for i in range(200)}
    listing = _listing(files)
    status, plan = folder_api.post(BASE + "/plan", listing)
    assert status == 200 and len(plan["needed"]) == 200
    job_id = folder_api.post(BASE + "/start", {"total": 200})[1]["job"]
    contents = _contents(files)
    for name in plan["needed"]:
        assert _put(folder_api, f"{BASE}/files/{name}", contents[name])[0] == 200
    assert jobs.get(runtime["db"], job_id)["status"] == "running"
    status, result = folder_api.post(BASE + "/commit", listing)
    assert status == 200 and result["added"] == 200 and result["indexing"]
    job = jobs.get(runtime["db"], job_id)
    assert job["status"] == "ok" and "200 new" in job["summary"]
    assert fake_popen.started[-1][0][-2:] == ["ingest", "mac-notes"]
    assert sources.get(runtime["db"], "mac-notes")["folder"] == "notes"


def test_dashboard_cancel_stop_and_silence(folder_api, runtime, monkeypatch):
    name = next(iter(_contents(NOTES)))
    data = _contents(NOTES)[name]
    # Contents are accepted only while a sync is open.
    assert _put(folder_api, f"{BASE}/files/{name}", data)[0] == 409
    job_id = folder_api.post(BASE + "/start", {"total": 2})[1]["job"]
    # Cancelling never signals the dashboard's own process.
    monkeypatch.setattr(os, "kill", lambda *args: pytest.fail("signalled") if args[1] else None)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("signalled"))
    assert folder_api.post(f"/api/jobs/{job_id}/cancel")[0] == 200
    assert jobs.get(runtime["db"], job_id)["status"] == "cancelled"
    assert _put(folder_api, f"{BASE}/files/{name}", data)[0] == 409
    assert folder_api.post(BASE + "/commit", _listing(NOTES))[0] == 409

    # A reloaded page replaces its old sync; a failing page says why.
    first = folder_api.post(BASE + "/start", {"total": 2})[1]["job"]
    second = folder_api.post(BASE + "/start", {"total": 2})[1]["job"]
    assert jobs.get(runtime["db"], first)["status"] == "cancelled"
    folder_api.post(BASE + "/stop", {"error": "page closed"})
    assert jobs.get(runtime["db"], second)["error"] == "page closed"

    # A page that disappears is noticed.
    monkeypatch.setattr(remote_folders, "CHECK_SECONDS", 0.02)
    monkeypatch.setattr(remote_folders, "SILENCE_SECONDS", 0.05)
    lost = folder_api.post(BASE + "/start", {"total": 2})[1]["job"]
    for _ in range(100):
        if jobs.get(runtime["db"], lost)["status"] == "failed":
            break
        time.sleep(0.05)
    assert "stopped sending" in jobs.get(runtime["db"], lost)["error"]


def test_dashboard_folder_requests_pass_the_usual_checks(folder_api, runtime):
    name = "0" * 64 + ".md"
    url = f"{BASE}/files/{name}"
    folder_api.post(BASE + "/start", {"total": 1})
    assert _put(folder_api, url, b"x", {"X-KOS-CSRF": "wrong"})[0] == 403
    assert _put(folder_api, url, b"x", {"Origin": "https://evil.example"})[0] == 403
    assert _put(folder_api, url, b"x", {"Tailscale-Funnel-Request": "?1"})[0] == 403
    assert _put(folder_api, f"{BASE}/files/..%2f..%2fx.md", b"x")[0] == 404
    assert _put(folder_api, url, b"x")[0] == 412
    assert folder_api.post(BASE + "/plan", _listing({"../x.md": b"x"}))[0] == 400
    assert folder_api.post("/api/sources/nope/folder/plan", _listing(NOTES))[0] == 404
    # The larger body limit is only for listings.
    assert folder_api.post(BASE + "/stop", {"error": "x" * 20000})[0] == 413


def test_removing_the_source_deletes_what_was_received(folder_api, runtime):
    config = runtime["config"]
    source = sources.get(runtime["db"], "mac-notes")
    _sync(config, source, NOTES)
    folder = remote_folder.storage_path(config, "mac-notes")
    assert folder.is_dir() and oct(folder.stat().st_mode)[-3:] == "700"
    assert folder_api.post("/api/sources/mac-notes/remove", {"confirm": "mac-notes"})[0] == 200
    assert not folder.exists()
