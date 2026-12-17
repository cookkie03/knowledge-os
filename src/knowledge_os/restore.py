"""Backups on disk and `kos restore` (ADR 8).

A restore copies a verified backup into the live database with SQLite's backup
API. The API takes the write lock and replaces pages in place, so the MCP
server, hooks and dashboard, which keep connections open, simply see the
restored state at their next transaction; nobody has to be stopped.

Safety rules, in order:
- only a file directly inside `<data_dir>/backups/`, given by name, and not a
  symbolic link;
- the ingest lock must be free (no ingest, reindex or other restore);
- the backup must pass `PRAGMA integrity_check`, must not come from a newer
  program, and must share the live embedding identity;
- a safety copy of the live database is written first, so a restore can
  itself be undone.
"""

import datetime
import re
import sqlite3
import urllib.parse
from pathlib import Path

from .ingest.pipeline import IngestError, IngestLock
from .store import runs
from .store.db import SCHEMA_VERSION, ensure_schema, generation, get_meta, run_in_transaction, set_meta

BACKUP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.db$")
SOURCE_COLUMNS = ("name", "type", "enabled", "settings", "created_at", "updated_at")
JOB_COLUMNS = ("id", "kind", "args", "origin", "status", "stage", "done", "total", "pid", "started_at",
               "finished_at", "summary", "error")


class RestoreError(RuntimeError):
    """A restore refused before anything changed, with the reason. `status`
    is the HTTP status the dashboard answers with: 404 for a backup that does
    not exist, 400 for a bad name, 409 for one that cannot be restored now."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


# The backups folder of this configuration.
def backups_folder(config):
    return Path(config["data_dir"]) / "backups"


# Backup files, newest first, with their size and modification time. Safety
# copies taken before a restore are listed too.
def list_backups(config):
    folder = backups_folder(config)
    if not folder.is_dir():
        return []
    entries = []
    for path in folder.iterdir():
        if path.is_symlink() or not path.is_file() or not BACKUP_NAME.match(path.name):
            continue
        stat = path.stat()
        modified = datetime.datetime.fromtimestamp(stat.st_mtime, datetime.UTC).isoformat(timespec="seconds")
        entries.append({"name": path.name, "bytes": stat.st_size, "modified": modified})
    entries.sort(key=_by_modified_desc)
    return entries


# Sort key for list_backups: newest first, then by name.
def _by_modified_desc(entry):
    return (entry["modified"], entry["name"])


# Resolve a backup name to its path, refusing anything that is not a plain
# file directly inside the backups folder.
def resolve_backup(config, name):
    if not isinstance(name, str) or not BACKUP_NAME.match(name):
        raise RestoreError(f"{name!r} is not the name of a backup file", status=400)
    folder = backups_folder(config).resolve()
    path = folder / name
    if path.is_symlink() or not path.is_file():
        raise RestoreError(f"no backup named {name} in {folder}", status=404)
    if path.resolve().parent != folder:
        raise RestoreError(f"{name} is not inside {folder}", status=400)
    return path


# Open a backup read-only. Nothing is ever written to a backup, so it is
# opened as immutable: SQLite then creates no -shm or -wal file next to it.
def _open_backup(path):
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return db


# Schema version, embedding identity and totals of one backup, for the
# confirmation the owner sees before a restore.
def backup_details(config, name):
    path = resolve_backup(config, name)
    db = _open_backup(path)
    try:
        return {
            "name": name,
            "schema_version": int(get_meta(db, "schema_version", "0")),
            "embedding_model": get_meta(db, "embedding_model"),
            "embedding_dimensions": get_meta(db, "embedding_dimensions"),
            "totals": runs.totals(db),
        }
    except sqlite3.DatabaseError as error:
        raise RestoreError(f"{name} cannot be read: {error}") from error
    finally:
        db.close()


# Refuse a backup that is damaged, newer than this program, or built with
# another embedding model. Runs before anything changes.
def _check_backup(db, path):
    source = _open_backup(path)
    try:
        try:
            verdict = source.execute("PRAGMA integrity_check").fetchone()[0]
            version = int(get_meta(source, "schema_version", "0"))
            model = get_meta(source, "embedding_model")
            dimensions = get_meta(source, "embedding_dimensions")
        except sqlite3.DatabaseError as error:
            raise RestoreError(f"{path.name} is not a readable database: {error}") from error
        if verdict != "ok":
            raise RestoreError(f"{path.name} failed the integrity check: {verdict}")
        if version > SCHEMA_VERSION:
            raise RestoreError(f"{path.name} comes from a newer program (schema {version})")
        live_model = get_meta(db, "embedding_model")
        live_dimensions = get_meta(db, "embedding_dimensions")
        if live_model and model and (model != live_model or dimensions != live_dimensions):
            raise RestoreError(f"{path.name} was built with {model} ({dimensions} dims) but the index uses "
                               f"{live_model} ({live_dimensions} dims); it would need a `kos reindex` with "
                               "that model, so it is refused")
    finally:
        source.close()


# Copy the live database into a safety backup named pre-restore-<time>.db.
def _safety_copy(db, config):
    folder = backups_folder(config)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"pre-restore-{stamp}.db"
    counter = 1
    while path.exists():
        path = folder / f"pre-restore-{stamp}-{counter}.db"
        counter += 1
    partial = folder / f".{path.name}.partial"
    target = sqlite3.connect(str(partial))
    try:
        db.backup(target)
        # A standalone copy needs no write-ahead log (see maintenance.backup).
        target.execute("PRAGMA journal_mode = DELETE")
    finally:
        target.close()
    partial.replace(path)
    return path


# Replace the live database with backup `name` (ADR 8). `db` is a write
# connection to the live database, outside any transaction. Returns a summary.
#
# Everything that can fail or be interrupted happens on a staged copy of the
# backup: its schema is brought up to date, the live job history is copied in
# (it describes what really ran, this restore included), the live sources are
# kept when the backup predates them (ADR 9), and the generation is moved
# past both. Only then is the staged copy written over the live database in
# one step, so an interruption before that leaves the live database as it was.
def restore(db, config, name, log=print):
    path = resolve_backup(config, name)
    lock = IngestLock(config["data_dir"])
    try:
        lock.acquire()
    except IngestError as error:
        raise RestoreError(f"an ingest, reindex or restore is running; try again when it ends ({error})") from error
    staged_path = backups_folder(config) / f".restore-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.db.partial"
    try:
        _check_backup(db, path)
        safety = _safety_copy(db, config)
        log(f"restore: safety copy of the live database in {safety.name}")
        staged = sqlite3.connect(str(staged_path), isolation_level=None)
        try:
            staged.row_factory = sqlite3.Row
            source = _open_backup(path)
            try:
                source.backup(staged)
            finally:
                source.close()
            ensure_schema(staged)
            run_in_transaction(staged, _prepare, db)
            staged.backup(db)
        finally:
            staged.close()
        log(f"restore: {name} restored")
        return {"restored": name, "safety_backup": safety.name, "totals": runs.totals(db)}
    finally:
        # The staged copy and any journal files SQLite kept for it.
        for suffix in ("", "-journal", "-wal", "-shm"):
            leftover = Path(str(staged_path) + suffix)
            if leftover.exists():
                leftover.unlink()
        lock.release()


# Prepare the staged copy (inside its transaction): live jobs, live sources
# when the backup has none of its own, and a generation newer than both, so
# the vector snapshot of either state is never taken for current.
def _prepare(staged, live):
    staged.execute("DELETE FROM jobs")
    _copy_rows(live, staged, "jobs", JOB_COLUMNS)
    if not get_meta(staged, "sources_imported") and get_meta(live, "sources_imported"):
        staged.execute("DELETE FROM sources")
        _copy_rows(live, staged, "sources", SOURCE_COLUMNS)
        set_meta(staged, "sources_imported", get_meta(live, "sources_imported"))
    set_meta(staged, "generation", str(max(generation(live), generation(staged)) + 1))


# Copy every row of `table` from one connection to the other.
def _copy_rows(source, target, table, columns):
    marks = ", ".join("?" * len(columns))
    names = ", ".join(columns)
    for row in source.execute(f"SELECT {names} FROM {table}"):
        target.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(row))
