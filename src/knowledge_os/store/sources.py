"""Sources stored in the database (ADR 9).

The `sources` table is the one place sources live. A row holds the source's
name, type and enabled flag, and every other setting as JSON. `load` returns
the rows in the shape the old `[[sources]]` tables had, so ingest, capture and
the hooks read them exactly as before.

This module only stores rows and checks names. What settings a type accepts is
checked one layer up (ingest/source_types.py), before a write reaches here.
Every write is one `BEGIN IMMEDIATE` transaction.
"""

import json

from ..config import SOURCE_NAME_CHARS
from ..text import now_iso
from .db import get_meta, run_in_transaction, set_meta

MAX_NAME_CHARS = 40
# Keys kept in their own columns rather than in the settings JSON.
COLUMN_KEYS = ("name", "type", "enabled")


class SourceStoreError(ValueError):
    """A source write refused. `status` is the HTTP status the dashboard
    answers with: 400 for a bad name or type, 404 for an unknown source,
    409 for a name already taken."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# Refuse names that could not appear in a URL path or a file name safely.
def check_name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME_CHARS:
        raise SourceStoreError(f"a source name needs 1 to {MAX_NAME_CHARS} characters")
    for char in name:
        if char not in SOURCE_NAME_CHARS:
            raise SourceStoreError(f"source name {name!r} may only use a-z, 0-9, '-' and '_'")


# Turn one row into a configuration table: name, type, enabled, then settings.
def _as_table(row):
    table = {"name": row["name"], "type": row["type"], "enabled": bool(row["enabled"])}
    table.update(json.loads(row["settings"] or "{}"))
    return table


# The settings of a configuration table: everything but the column keys.
def settings_of(table):
    settings = {}
    for key, value in table.items():
        if key not in COLUMN_KEYS:
            settings[key] = value
    return settings


# The settings of a configuration table as stored JSON.
def _settings_json(table):
    return json.dumps(settings_of(table), ensure_ascii=False, sort_keys=True)


# Every source, ordered by name.
def load(db):
    result = []
    for row in db.execute("SELECT * FROM sources ORDER BY name"):
        result.append(_as_table(row))
    return result


# One source, or None.
def get(db, name):
    row = db.execute("SELECT * FROM sources WHERE name = ?", (name,)).fetchone()
    return _as_table(row) if row else None


# Insert rows inside an open transaction (shared by create and the import).
def _insert(db, table):
    check_name(table.get("name"))
    if not isinstance(table.get("type"), str) or not table["type"]:
        raise SourceStoreError("a source needs a type")
    exists = db.execute("SELECT 1 FROM sources WHERE name = ?", (table["name"],)).fetchone()
    if exists:
        raise SourceStoreError(f"a source named {table['name']!r} already exists", status=409)
    stamp = now_iso()
    db.execute(
        "INSERT INTO sources (name, type, enabled, settings, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (table["name"], table["type"], 1 if table.get("enabled", True) else 0, _settings_json(table), stamp, stamp),
    )


# Add a source from a configuration table ({"name", "type", ...settings}).
def create(db, table):
    run_in_transaction(db, _insert, table)
    return get(db, table["name"])


# Replace a source's settings (when `settings` is not None) and/or its enabled
# flag. The type never changes: a different type is a different source.
def update(db, name, settings, enabled=None):
    return modify(db, name, lambda table: (settings, enabled))


# Change a source in one transaction: `edit(table)` gets the current table
# and returns (settings, enabled), either of them None to keep it. Reading and
# writing in the same BEGIN IMMEDIATE transaction means two concurrent
# changes can never overwrite each other's settings.
def modify(db, name, edit):
    # Read, edit and write in one transaction.
    def work(db):
        row = db.execute("SELECT * FROM sources WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise SourceStoreError(f"no source named {name!r}", status=404)
        settings, enabled = edit(_as_table(row))
        new_settings = row["settings"] if settings is None else _settings_json(settings)
        new_enabled = row["enabled"] if enabled is None else (1 if enabled else 0)
        db.execute("UPDATE sources SET settings = ?, enabled = ?, updated_at = ? WHERE name = ?",
                   (new_settings, new_enabled, now_iso(), name))

    run_in_transaction(db, work)
    return get(db, name)


# Remove a source row. Its documents are untouched (a purge is separate).
def delete(db, name):
    # Delete in one transaction.
    def work(db):
        cursor = db.execute("DELETE FROM sources WHERE name = ?", (name,))
        if cursor.rowcount == 0:
            raise SourceStoreError(f"no source named {name!r}", status=404)

    run_in_transaction(db, work)


# The sources in effect: the stored rows once the import has happened, else
# the config.toml tables (a database nobody has opened for writing yet). Used
# by readers that only hold a read-only connection.
def current(db, config_tables):
    if get_meta(db, "sources_imported"):
        return load(db)
    return list(config_tables)


# One-time import of the `[[sources]]` tables of config.toml (ADR 9.2). Runs
# only while meta.sources_imported is unset; names already in the table are
# skipped. Returns the names imported. All in one transaction, so a crash
# imports everything or nothing.
def import_once(db, tables):
    # Import inside one transaction.
    def work(db):
        if get_meta(db, "sources_imported"):
            return []
        imported = []
        for table in tables:
            exists = db.execute("SELECT 1 FROM sources WHERE name = ?", (table["name"],)).fetchone()
            if not exists:
                _insert(db, table)
                imported.append(table["name"])
        set_meta(db, "sources_imported", now_iso())
        return imported

    if get_meta(db, "sources_imported"):
        return []
    return run_in_transaction(db, work)
