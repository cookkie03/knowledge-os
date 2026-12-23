"""Database file: schema, connection, transactions, change generation and embedding identity.

One database file holds everything. The model:

- a *document* is one item of one source (a conversation, a file, a Notion
  page), identified by ``(source, uri)``;
- a *chunk* is a piece of text identified by the SHA-256 of its normalized
  content. Identical text from any number of documents is stored and embedded
  once (issue #23);
- *provenance* (``document_chunks``) links every document to its ordered
  chunks, so no source of a piece of content is ever lost.

Invariants:
- every chunk row has a vector; a document is written in one transaction
  together with the vectors of its new chunks, so an interrupted ingest never
  leaves a half-indexed document behind;
- all vectors share one embedding identity (model and dimensions) recorded in
  ``meta``; mixing models would make similarity scores meaningless;
- ``meta.generation`` increases on every committed change to chunks, which
  lets the derived vector snapshot detect staleness cheaply.
"""

import sqlite3
import urllib.parse
from pathlib import Path

from . import fact_sources

# Version 2 added the jobs table (ADR 7) and the sources table (ADR 9);
# version 3 the proposals table and the dates of validity of facts (ADR 11);
# version 4 the document_links table (issue #39); version 5 the fact_sources table
# (ADR 21). Every change so far only adds tables or nullable columns, so an older
# file is upgraded in place by the schema script and _upgrade.
SCHEMA_VERSION = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    uri TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    created_at TEXT,
    updated_at TEXT,
    fingerprint TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL,
    UNIQUE (source, uri)
);
CREATE INDEX IF NOT EXISTS documents_content ON documents (content_hash);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    hash TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    vector BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS document_chunks (
    document_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    chunk_id INTEGER NOT NULL REFERENCES chunks (id),
    PRIMARY KEY (document_id, position)
);
CREATE INDEX IF NOT EXISTS document_chunks_chunk ON document_chunks (chunk_id);
-- Outgoing explicit links of a document (store/links.py). The target is kept
-- as the link names it, so dangling links resolve once their target exists.
CREATE TABLE IF NOT EXISTS document_links (
    document_id INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    PRIMARY KEY (document_id, position)
);
CREATE INDEX IF NOT EXISTS document_links_target ON document_links (kind, target);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5 (
    text, content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts (rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts (chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    hash TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    scope TEXT NOT NULL DEFAULT 'global',
    status TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'superseded', 'retired')),
    origin TEXT NOT NULL,
    evidence INTEGER NOT NULL DEFAULT 1,
    superseded_by INTEGER REFERENCES facts (id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    vector BLOB NOT NULL,
    valid_from TEXT,
    valid_to TEXT
);
CREATE INDEX IF NOT EXISTS facts_status ON facts (status);
CREATE INDEX IF NOT EXISTS facts_hash ON facts (hash);
CREATE TABLE IF NOT EXISTS fact_events (
    id INTEGER PRIMARY KEY,
    fact_id INTEGER NOT NULL REFERENCES facts (id),
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_runs (
    source TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    stats TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status);
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    settings TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    fact_id INTEGER REFERENCES facts (id),
    other_id INTEGER REFERENCES facts (id),
    payload TEXT NOT NULL DEFAULT '{}',
    resolution TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    score REAL,
    confidence REAL,
    evidence TEXT NOT NULL DEFAULT '[]',
    process TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS proposals_status ON proposals (status);
"""

# Columns added to tables that older files already have. CREATE TABLE IF NOT
# EXISTS leaves such a table alone, so they are added one by one when missing.
_ADDED_COLUMNS = [
    ("facts", "valid_from", "TEXT"),
    ("facts", "valid_to", "TEXT"),
]


class StoreError(RuntimeError):
    """Raised when the database cannot be used safely as configured."""


class MissingVectorError(StoreError):
    """Raised when a document write meets a chunk that is neither stored nor supplied with a vector."""


# Open (and create or migrate) the database. WAL mode lets the MCP server and
# hooks read while an ingest writes; busy_timeout makes concurrent writers wait
# instead of failing immediately. Autocommit mode is used so every write goes
# through an explicit BEGIN IMMEDIATE ... COMMIT block (see run_in_transaction).
def open_store(path):
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 30000")
    ensure_schema(db)
    return db


# Create missing tables, columns and indexes and record the schema version, so
# an older file is upgraded in place (used after a restore, too). Refuses a file
# from a newer program.
def ensure_schema(db):
    db.executescript(_SCHEMA)
    version = get_meta(db, "schema_version")
    if version is not None and int(version) > SCHEMA_VERSION:
        raise StoreError(f"database schema {version} is newer than this program ({SCHEMA_VERSION})")
    if version is None or int(version) < SCHEMA_VERSION:
        run_in_transaction(db, _upgrade)


# Add the missing columns, create and fill fact_sources, and record the version,
# all in one transaction: an interruption leaves the older version, and the next
# opening starts again. The write lock is held while looking, so of two programs
# opening the same old file at once only the first upgrades it.
def _upgrade(db):
    if int(get_meta(db, "schema_version", "0")) >= SCHEMA_VERSION:
        return
    for table, column, declaration in _ADDED_COLUMNS:
        present = []
        for row in db.execute(f"PRAGMA table_info({table})"):
            present.append(row["name"])
        if column not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    db.execute(fact_sources.CREATE_TABLE)
    fact_sources.fill_from_proposals(db)
    set_meta(db, "schema_version", str(SCHEMA_VERSION))


# Open an existing database for reading only (the dashboard, ADR 4). Unlike
# open_store it never creates the file, never runs the schema script and
# refuses every write (mode=ro plus query_only), so a reader can never change
# the store by accident. WAL readers still see the latest committed data.
def open_store_readonly(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise StoreError(f"database {path} does not exist yet: run `kos init` or `kos ingest` first")
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


# Run work(db, *args) inside one write transaction. BEGIN IMMEDIATE takes the
# write lock up front, so two writers serialize instead of deadlocking on lock
# upgrade. Any exception rolls back everything the work did.
def run_in_transaction(db, work, *args):
    db.execute("BEGIN IMMEDIATE")
    try:
        result = work(db, *args)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return result


# Read a meta value.
def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return row["value"]


# Write a meta value.
def set_meta(db, key, value):
    db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


# Increase the change counter. Must be called inside the transaction that made
# the change, so readers never see new data with an old generation.
def bump_generation(db):
    current = int(get_meta(db, "generation", "0"))
    set_meta(db, "generation", str(current + 1))


# Return the change generation.
def generation(db):
    return int(get_meta(db, "generation", "0"))


# Record the embedding identity on first use and refuse a different one later.
# Changing the model requires `kos reindex`, which re-embeds every chunk and
# fact and then calls set_embedding_identity explicitly.
def check_embedding_identity(db, model, dimensions):
    stored_model = get_meta(db, "embedding_model")
    stored_dims = get_meta(db, "embedding_dimensions")
    if stored_model is None:
        set_embedding_identity(db, model, dimensions)
        return
    if stored_model != model or int(stored_dims) != int(dimensions):
        raise StoreError(
            f"index was built with {stored_model} ({stored_dims} dims) but the configuration says "
            f"{model} ({dimensions} dims); run `kos reindex` to re-embed everything"
        )


# Store the embedding model identity.
def set_embedding_identity(db, model, dimensions):
    set_meta(db, "embedding_model", model)
    set_meta(db, "embedding_dimensions", str(int(dimensions)))
