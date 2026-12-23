"""Sources in the database (ADR 9) and the schema 1 -> 2 upgrade. Synthetic data only."""

import sqlite3

import pytest

from knowledge_os.runtime import open_runtime
from knowledge_os.store import sources
from knowledge_os.store.db import SCHEMA_VERSION, get_meta, open_store

NOTES_TOML = """
[[sources]]
name = "notes"
type = "files"
paths = ["/tmp/synthetic-notes"]
extensions = [".md"]

[[sources]]
name = "chats"
type = "claude-code"
enabled = false
"""


def test_a_version_1_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    db = open_store(path)
    db.execute("DROP TABLE jobs")
    db.execute("DROP TABLE sources")
    db.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    db.execute("INSERT INTO meta (key, value) VALUES ('keep', 'me')")
    db.close()
    db = open_store(path)
    assert get_meta(db, "schema_version") == str(SCHEMA_VERSION) == "5"
    assert get_meta(db, "keep") == "me"
    db.execute("SELECT * FROM jobs")
    db.execute("SELECT * FROM sources")
    db.close()


def test_sources_round_trip_as_configuration_tables(runtime):
    db = runtime["db"]
    sources.create(db, {"name": "notes", "type": "files", "paths": ["/tmp/a"], "max_bytes": 10})
    sources.create(db, {"name": "chats", "type": "codex", "enabled": False})
    assert sources.load(db) == [
        {"name": "chats", "type": "codex", "enabled": False},
        {"name": "notes", "type": "files", "enabled": True, "paths": ["/tmp/a"], "max_bytes": 10},
    ]
    sources.update(db, "notes", {"paths": ["/tmp/b"]}, enabled=False)
    assert sources.get(db, "notes") == {"name": "notes", "type": "files", "enabled": False, "paths": ["/tmp/b"]}
    sources.update(db, "notes", None, enabled=True)
    assert sources.get(db, "notes")["enabled"] is True
    sources.delete(db, "chats")
    assert [source["name"] for source in sources.load(db)] == ["notes"]


def test_source_writes_refuse_bad_names_duplicates_and_unknown_sources(runtime):
    db = runtime["db"]
    sources.create(db, {"name": "notes", "type": "files"})
    with pytest.raises(sources.SourceStoreError):
        sources.create(db, {"name": "notes", "type": "files"})
    for name in ("", "Notes", "a b", "x" * 41, "../etc"):
        with pytest.raises(sources.SourceStoreError):
            sources.create(db, {"name": name, "type": "files"})
    with pytest.raises(sources.SourceStoreError):
        sources.update(db, "missing", {})
    with pytest.raises(sources.SourceStoreError):
        sources.delete(db, "missing")


def test_open_runtime_imports_config_sources_once(make_runtime):
    first = make_runtime(NOTES_TOML)
    db = first["db"]
    assert [source["name"] for source in sources.load(db)] == ["chats", "notes"]
    assert get_meta(db, "sources_imported")
    runtime = open_runtime(first["config"]["config_path"])
    try:
        names = [source["name"] for source in runtime["config"]["sources"]]
        assert names == ["chats", "notes"]
        assert runtime["config"]["sources"][1]["extensions"] == [".md"]
        assert runtime["config"]["sources"][0]["enabled"] is False
        sources.delete(runtime["db"], "chats")
    finally:
        runtime["db"].close()
    again = open_runtime(first["config"]["config_path"])
    try:
        assert [source["name"] for source in again["config"]["sources"]] == ["notes"]
    finally:
        again["db"].close()


def test_settings_are_stored_as_json_not_executable_text(runtime):
    db = runtime["db"]
    sources.create(db, {"name": "notes", "type": "files", "exclude": ["'); DROP TABLE sources; --"]})
    raw = sqlite3.connect(runtime["config"]["data_dir"] + "/kos.db")
    assert raw.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
    raw.close()


def test_session_end_hook_finds_a_session_source_stored_in_the_database(make_runtime, monkeypatch):
    import io

    from knowledge_os.agents import hooks

    rt = make_runtime()
    sources.create(rt["db"], {"name": "sessions", "type": "claude-code"})
    spawned = []
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda command, **kwargs: spawned.append(command))
    hooks.run_hook("session-end", io.StringIO('{"transcript_path": "/tmp/session.jsonl"}'))
    assert spawned and spawned[0][-2:] == ["capture", "/tmp/session.jsonl"]


def test_doctor_asks_to_remove_imported_sources_from_the_file(make_runtime, monkeypatch, capsys):
    from knowledge_os import cli
    from knowledge_os.cli import setup_commands
    from knowledge_os.embedding import HashEmbedder

    rt = make_runtime(NOTES_TOML)
    monkeypatch.setattr(setup_commands, "make_embedder", lambda config: HashEmbedder(dimensions=64))
    sources.delete(rt["db"], "notes")
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "config.toml still lists 2 sources" in out
    assert "source chats (claude-code)" in out
    assert "source notes" not in out
