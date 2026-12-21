"""`kos restore` (ADR 8): checks, the copy into the live database, the safety
backup and the preserved jobs history. Synthetic data only."""

import os
import sqlite3

import pytest

from knowledge_os import cli, maintenance, memory, restore
from knowledge_os.ingest.pipeline import IngestLock
from knowledge_os.store import jobs
from knowledge_os.store.db import SCHEMA_VERSION, generation, get_meta, run_in_transaction, set_embedding_identity


def _fact_texts(db):
    return sorted(row["text"] for row in db.execute("SELECT text FROM facts"))


def _remember(runtime, text):
    memory.remember(runtime["db"], runtime["embedder"], runtime["config"], text, status="active")


def test_restore_brings_back_the_backup_and_keeps_a_safety_copy(runtime):
    db, config = runtime["db"], runtime["config"]
    _remember(runtime, "Prefers tea.")
    name = maintenance.backup(db, config).name
    _remember(runtime, "Prefers coffee.")
    job_id = jobs.start(db, "ingest", [], "cli", os.getpid())
    jobs.finish(db, job_id, "ok")
    before = generation(db)
    result = restore.restore(db, config, name)
    assert _fact_texts(db) == ["Prefers tea."]
    assert [row["id"] for row in jobs.list_jobs(db)] == [job_id]
    assert generation(db) > before
    assert get_meta(db, "schema_version") == str(SCHEMA_VERSION)
    safety = result["safety_backup"]
    assert safety.startswith("pre-restore-")
    copy = sqlite3.connect(os.path.join(config["data_dir"], "backups", safety))
    assert sorted(row[0] for row in copy.execute("SELECT text FROM facts")) == ["Prefers coffee.", "Prefers tea."]
    copy.close()
    assert safety in [entry["name"] for entry in restore.list_backups(config)]


def test_restore_refuses_unsafe_or_mismatched_backups(runtime, tmp_path):
    db, config = runtime["db"], runtime["config"]
    run_in_transaction(db, set_embedding_identity, "hash-test", 64)
    _remember(runtime, "Prefers tea.")
    folder = os.path.join(config["data_dir"], "backups")
    good = maintenance.backup(db, config).name
    for name in ("../kos.db", "/etc/passwd", "missing.db", "kos-x.txt", ""):
        with pytest.raises(restore.RestoreError):
            restore.restore(db, config, name)
    with open(os.path.join(folder, "kos-broken.db"), "wb") as handle:
        handle.write(b"SQLite format 3\x00" + b"\x00" * 200)
    with pytest.raises(restore.RestoreError):
        restore.restore(db, config, "kos-broken.db")
    other = sqlite3.connect(os.path.join(folder, good))
    other.execute("UPDATE meta SET value = 'another-model' WHERE key = 'embedding_model'")
    other.commit()
    other.close()
    with pytest.raises(restore.RestoreError, match="reindex"):
        restore.restore(db, config, good)
    os.symlink(os.path.join(config["data_dir"], "kos.db"), os.path.join(folder, "kos-link.db"))
    with pytest.raises(restore.RestoreError):
        restore.restore(db, config, "kos-link.db")
    assert _fact_texts(db) == ["Prefers tea."]


def test_restore_waits_for_no_one_while_an_ingest_holds_the_lock(runtime):
    db, config = runtime["db"], runtime["config"]
    name = maintenance.backup(db, config).name
    lock = IngestLock(config["data_dir"])
    lock.acquire()
    try:
        with pytest.raises(restore.RestoreError, match="running"):
            restore.restore(db, config, name)
    finally:
        lock.release()


def test_a_newer_schema_backup_is_refused(runtime):
    db, config = runtime["db"], runtime["config"]
    name = maintenance.backup(db, config).name
    copy = sqlite3.connect(os.path.join(config["data_dir"], "backups", name))
    copy.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    copy.commit()
    copy.close()
    with pytest.raises(restore.RestoreError, match="newer"):
        restore.restore(db, config, name)


def test_backup_details_show_its_totals(runtime):
    db, config = runtime["db"], runtime["config"]
    _remember(runtime, "Prefers tea.")
    name = maintenance.backup(db, config).name
    details = restore.backup_details(config, name)
    assert details["totals"]["live_facts"] == 1
    assert details["embedding_model"] == get_meta(db, "embedding_model")


def test_cli_restore_asks_for_yes_and_runs_as_a_job(runtime, capsys):
    db, config = runtime["db"], runtime["config"]
    _remember(runtime, "Prefers tea.")
    name = maintenance.backup(db, config).name
    _remember(runtime, "Prefers coffee.")
    assert cli.main(["restore", name]) == 0
    assert "--yes" in capsys.readouterr().out
    assert len(_fact_texts(db)) == 2
    assert cli.main(["restore", name, "--yes"]) == 0
    assert _fact_texts(db) == ["Prefers tea."]
    row = jobs.list_jobs(db, kind="restore")[0]
    assert (row["status"], row["args"]) == ("ok", [name, "--yes"])


def test_restore_keeps_jobs_that_ran_and_survives_an_interruption(runtime, monkeypatch):
    db, config = runtime["db"], runtime["config"]
    _remember(runtime, "Prefers tea.")
    for _ in range(3):
        jobs.finish(db, jobs.start(db, "dream", [], "cli", os.getpid()), "ok")
    name = maintenance.backup(db, config).name
    for _ in range(3):
        jobs.finish(db, jobs.start(db, "capture", [], "hook", os.getpid()), "ok")
    live = [row["id"] for row in jobs.list_jobs(db)]
    real_ensure = restore.ensure_schema

    def interrupted(connection):
        real_ensure(connection)
        raise KeyboardInterrupt

    monkeypatch.setattr(restore, "ensure_schema", interrupted)
    with pytest.raises(KeyboardInterrupt):
        restore.restore(db, config, name)
    assert [row["id"] for row in jobs.list_jobs(db)] == live
    assert _fact_texts(db) == ["Prefers tea."]


def test_a_backup_from_before_the_sources_table_keeps_the_live_sources(runtime):
    from knowledge_os.store import sources

    db, config = runtime["db"], runtime["config"]
    name = maintenance.backup(db, config).name
    copy = sqlite3.connect(os.path.join(config["data_dir"], "backups", name))
    copy.execute("DROP TABLE sources")
    copy.execute("DELETE FROM meta WHERE key = 'sources_imported'")
    copy.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    copy.commit()
    copy.close()
    sources.create(db, {"name": "notes", "type": "files", "paths": ["/tmp/x"]})
    restore.restore(db, config, name)
    assert [row["name"] for row in sources.load(db)] == ["notes"]
    assert get_meta(db, "schema_version") == str(SCHEMA_VERSION)


def test_reading_and_restoring_backups_leaves_no_side_files(runtime):
    db, config = runtime["db"], runtime["config"]
    name = maintenance.backup(db, config).name
    restore.backup_details(config, name)
    restore.restore(db, config, name)
    left = sorted(os.listdir(os.path.join(config["data_dir"], "backups")))
    assert [entry for entry in left if not entry.endswith(".db")] == []
