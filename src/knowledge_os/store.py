"""SQLite store: documents, content-addressed chunks, provenance and facts.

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
- ``meta.generation`` increases on every committed change to chunks or facts,
  which lets derived caches (the vector snapshot) detect staleness cheaply.
"""

import json
import sqlite3
from pathlib import Path

from .text import now_iso

SCHEMA_VERSION = 1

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
    vector BLOB NOT NULL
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
"""


class StoreError(RuntimeError):
    """Raised when the database cannot be used safely as configured."""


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
    db.executescript(_SCHEMA)
    version = get_meta(db, "schema_version")
    if version is None:
        run_in_transaction(db, set_meta, "schema_version", str(SCHEMA_VERSION))
    elif int(version) > SCHEMA_VERSION:
        raise StoreError(f"database schema {version} is newer than this program ({SCHEMA_VERSION})")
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


# Map uri -> fingerprint for one source. The ingest compares these with the
# cheap fingerprints from a source scan to skip unchanged documents.
def document_fingerprints(db, source):
    result = {}
    for row in db.execute("SELECT uri, fingerprint FROM documents WHERE source = ?", (source,)):
        result[row["uri"]] = row["fingerprint"]
    return result


# Return the subset of chunk hashes that are already stored (and therefore
# already embedded). Queried in slices to stay under SQLite's variable limit.
def existing_chunk_hashes(db, hashes):
    found = set()
    unique = list(dict.fromkeys(hashes))
    for start in range(0, len(unique), 500):
        part = unique[start:start + 500]
        marks = ",".join("?" * len(part))
        for row in db.execute(f"SELECT hash FROM chunks WHERE hash IN ({marks})", part):
            found.add(row["hash"])
    return found


# Insert or replace one document with its ordered chunks.
#
# `chunks` is a list of {"hash", "text"} in reading order. `vectors` maps the
# hash of every chunk not yet stored to its float32 vector bytes; a missing
# vector for a new chunk is a programming error and aborts the transaction.
# Returns the document id.
def write_document(db, source, doc, fingerprint, content_hash, chunks, vectors):
    return run_in_transaction(db, _write_document, source, doc, fingerprint, content_hash, chunks, vectors)


# Insert or update a document.
def _write_document(db, source, doc, fingerprint, content_hash, chunks, vectors):
    row = db.execute(
        """
        INSERT INTO documents (source, uri, title, kind, created_at, updated_at, fingerprint,
                               content_hash, meta, ingested_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, uri) DO UPDATE SET
            title = excluded.title, kind = excluded.kind, created_at = excluded.created_at,
            updated_at = excluded.updated_at, fingerprint = excluded.fingerprint,
            content_hash = excluded.content_hash, meta = excluded.meta,
            ingested_at = excluded.ingested_at
        RETURNING id
        """,
        (
            source,
            doc["uri"],
            doc.get("title") or "",
            doc.get("kind") or "document",
            doc.get("created_at"),
            doc.get("updated_at"),
            fingerprint,
            content_hash,
            json.dumps(doc.get("meta") or {}, ensure_ascii=False, sort_keys=True),
            now_iso(),
        ),
    ).fetchone()
    document_id = row["id"]
    db.execute("DELETE FROM document_chunks WHERE document_id = ?", (document_id,))
    for position, chunk in enumerate(chunks):
        found = db.execute("SELECT id FROM chunks WHERE hash = ?", (chunk["hash"],)).fetchone()
        if found is None:
            vector = vectors.get(chunk["hash"])
            if vector is None:
                raise StoreError(f"no vector supplied for new chunk {chunk['hash'][:12]}")
            found = db.execute(
                "INSERT INTO chunks (hash, text, vector) VALUES (?, ?, ?) RETURNING id",
                (chunk["hash"], chunk["text"], vector),
            ).fetchone()
        db.execute(
            "INSERT INTO document_chunks (document_id, position, chunk_id) VALUES (?, ?, ?)",
            (document_id, position, found["id"]),
        )
    bump_generation(db)
    return document_id


# Delete documents of a source by uri. Their chunks become orphans when no
# other document references them; collect_garbage removes those.
def delete_documents(db, source, uris):
    if not uris:
        return 0
    return run_in_transaction(db, _delete_documents, source, list(uris))


# Delete documents by uri.
def _delete_documents(db, source, uris):
    removed = 0
    for uri in uris:
        cursor = db.execute("DELETE FROM documents WHERE source = ? AND uri = ?", (source, uri))
        removed += cursor.rowcount
    bump_generation(db)
    return removed


# Remove chunks no document points to. Kept separate from deletion so a
# document that is rewritten keeps reusing its unchanged chunks.
def collect_garbage(db):
    return run_in_transaction(db, _collect_garbage)


# Delete unreferenced chunks.
def _collect_garbage(db):
    cursor = db.execute(
        "DELETE FROM chunks WHERE NOT EXISTS (SELECT 1 FROM document_chunks dc WHERE dc.chunk_id = chunks.id)"
    )
    if cursor.rowcount:
        bump_generation(db)
    return cursor.rowcount


# Convert a documents row into a plain dict for callers outside the store.
def _document_dict(row):
    return {
        "id": row["id"],
        "source": row["source"],
        "uri": row["uri"],
        "title": row["title"],
        "kind": row["kind"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "meta": json.loads(row["meta"] or "{}"),
    }


# Return one document with its full text rebuilt from its chunks, or None.
# Chunks never overlap, so joining them in order restores the indexed text.
def get_document(db, document_id):
    row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        return None
    document = _document_dict(row)
    parts = []
    query = """
        SELECT c.text FROM document_chunks dc JOIN chunks c ON c.id = dc.chunk_id
        WHERE dc.document_id = ? ORDER BY dc.position
    """
    for chunk in db.execute(query, (document_id,)):
        parts.append(chunk["text"])
    document["text"] = "\n\n".join(parts)
    document["chunks"] = len(parts)
    return document


# Find a document by source and uri; returns its id or None.
def find_document_id(db, source, uri):
    row = db.execute("SELECT id FROM documents WHERE source = ? AND uri = ?", (source, uri)).fetchone()
    if row is None:
        return None
    return row["id"]


# Provenance of a set of chunks: chunk id -> list of {document fields, position}.
# Every document that contains the chunk is returned, in a stable order.
def provenance(db, chunk_ids):
    result = {}
    ids = list(dict.fromkeys(chunk_ids))
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        query = f"""
            SELECT dc.chunk_id, dc.position, d.* FROM document_chunks dc
            JOIN documents d ON d.id = dc.document_id
            WHERE dc.chunk_id IN ({marks})
            ORDER BY d.updated_at DESC, d.id
        """
        for row in db.execute(query, part):
            entry = _document_dict(row)
            entry["position"] = row["position"]
            result.setdefault(row["chunk_id"], []).append(entry)
    return result


# Texts of chunks by id.
def chunk_texts(db, chunk_ids):
    result = {}
    ids = list(dict.fromkeys(chunk_ids))
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        for row in db.execute(f"SELECT id, text FROM chunks WHERE id IN ({marks})", part):
            result[row["id"]] = row["text"]
    return result


# Chunks around `position` in one document, excluding the position itself.
# This is the small-to-big expansion: context comes only from the hit's own
# document, so it never pulls in text from unrelated sources.
def neighbours(db, document_id, position, radius):
    query = """
        SELECT dc.position, c.text FROM document_chunks dc JOIN chunks c ON c.id = dc.chunk_id
        WHERE dc.document_id = ? AND dc.position BETWEEN ? AND ? AND dc.position != ?
        ORDER BY dc.position
    """
    rows = db.execute(query, (document_id, position - radius, position + radius, position))
    result = []
    for row in rows:
        result.append({"position": row["position"], "text": row["text"]})
    return result


# Chunk ids allowed by document filters. Returns None when no filter is set,
# meaning "everything". Filters combine with AND.
def filtered_chunk_ids(db, sources=None, kinds=None, since=None):
    clauses = []
    params = []
    if sources:
        clauses.append("d.source IN (" + ",".join("?" * len(sources)) + ")")
        params.extend(sources)
    if kinds:
        clauses.append("d.kind IN (" + ",".join("?" * len(kinds)) + ")")
        params.extend(kinds)
    if since:
        clauses.append("COALESCE(d.updated_at, d.created_at, d.ingested_at) >= ?")
        params.append(since)
    if not clauses:
        return None
    query = (
        "SELECT DISTINCT dc.chunk_id FROM document_chunks dc JOIN documents d ON d.id = dc.document_id WHERE "
        + " AND ".join(clauses)
    )
    allowed = set()
    for row in db.execute(query, params):
        allowed.add(row["chunk_id"])
    return allowed


# Full-text search with FTS5 BM25 ranking. The query is turned into a set of
# quoted terms so user input can never be interpreted as FTS syntax.
def keyword_search(db, query, limit, allowed=None):
    terms = []
    for word in query.replace('"', " ").split():
        if word:
            terms.append('"' + word + '"')
    if not terms:
        return []
    match = " OR ".join(terms)
    rows = db.execute(
        "SELECT rowid, bm25(chunks_fts) AS rank FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
        (match, limit * 5 if allowed is not None else limit),
    )
    result = []
    for row in rows:
        if allowed is not None and row["rowid"] not in allowed:
            continue
        result.append({"chunk_id": row["rowid"], "rank": row["rank"]})
        if len(result) >= limit:
            break
    return result


# Chunk ids containing an exact phrase (used for the identifier boost).
def phrase_matches(db, phrase, limit=200):
    cleaned = phrase.replace('"', " ").strip()
    if not cleaned:
        return set()
    rows = db.execute(
        "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT ?", ('"' + cleaned + '"', limit)
    )
    found = set()
    for row in rows:
        found.add(row["rowid"])
    return found


# Record the start or the end of one source's ingest run for `kos status`.
def record_source_run(db, source, status, stats=None, error=""):
    # Record a source run row.
    def work(db):
        if status == "running":
            db.execute(
                """
                INSERT INTO source_runs (source, started_at, finished_at, status, stats, error)
                VALUES (?, ?, NULL, 'running', '{}', '')
                ON CONFLICT (source) DO UPDATE SET started_at = excluded.started_at,
                    finished_at = NULL, status = 'running', error = ''
                """,
                (source, now_iso()),
            )
        else:
            db.execute(
                "UPDATE source_runs SET finished_at = ?, status = ?, stats = ?, error = ? WHERE source = ?",
                (now_iso(), status, json.dumps(stats or {}, sort_keys=True), error, source),
            )

    run_in_transaction(db, work)


# Aggregate numbers per source plus totals, for `kos status` and the MCP
# `list_sources` tool.
def source_summary(db):
    summary = {}
    query = """
        SELECT d.source, COUNT(*) AS documents, MAX(d.ingested_at) AS last_ingested
        FROM documents d GROUP BY d.source
    """
    for row in db.execute(query):
        summary[row["source"]] = {
            "documents": row["documents"],
            "chunks": 0,
            "last_ingested": row["last_ingested"],
            "last_run": None,
        }
    chunk_query = """
        SELECT d.source, COUNT(DISTINCT dc.chunk_id) AS chunks FROM document_chunks dc
        JOIN documents d ON d.id = dc.document_id GROUP BY d.source
    """
    for row in db.execute(chunk_query):
        summary[row["source"]]["chunks"] = row["chunks"]
    for row in db.execute("SELECT * FROM source_runs"):
        entry = summary.setdefault(
            row["source"], {"documents": 0, "chunks": 0, "last_ingested": None, "last_run": None}
        )
        entry["last_run"] = {
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "status": row["status"],
            "stats": json.loads(row["stats"] or "{}"),
            "error": row["error"],
        }
    return summary


# Totals across the whole store.
def totals(db):
    row = db.execute(
        """
        SELECT (SELECT COUNT(*) FROM documents) AS documents,
               (SELECT COUNT(*) FROM chunks) AS chunks,
               (SELECT COUNT(*) FROM document_chunks) AS links,
               (SELECT COUNT(*) FROM facts WHERE status IN ('active', 'candidate')) AS facts
        """
    ).fetchone()
    return {
        "documents": row["documents"],
        "chunks": row["chunks"],
        "chunk_links": row["links"],
        "live_facts": row["facts"],
    }
