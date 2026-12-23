"""Documents, content-addressed chunks and their provenance links: writes, reads and lexical search."""

import json

from ..text import now_iso
from .db import MissingVectorError, bump_generation, run_in_transaction
from .links import replace_links


# Map uri -> fingerprint for one source. The ingest compares these with the
# cheap fingerprints from a source scan to skip unchanged documents.
def document_fingerprints(db, source):
    result = {}
    for row in db.execute("SELECT uri, fingerprint FROM documents WHERE source = ?", (source,)):
        result[row["uri"]] = row["fingerprint"]
    return result


# Split values (deduplicated, order kept) into slices small enough for SQLite's
# bound-variable limit, each paired with its "?,?,..." placeholder list. Only
# placeholders are formatted into SQL; the values are always bound.
def _slices(values):
    unique = list(dict.fromkeys(values))
    result = []
    for start in range(0, len(unique), 500):
        part = unique[start:start + 500]
        result.append((part, ",".join("?" * len(part))))
    return result


# True when the stored document `(source, uri)` has indexed text (it exists
# and is not an empty placeholder).
def has_text(db, source, uri):
    row = db.execute("SELECT 1 FROM document_chunks dc JOIN documents d ON d.id = dc.document_id "
                     "WHERE d.source = ? AND d.uri = ? LIMIT 1", (source, uri)).fetchone()
    return row is not None


# Return the subset of chunk hashes that are already stored (and therefore
# already embedded).
def existing_chunk_hashes(db, hashes):
    found = set()
    for part, marks in _slices(hashes):
        for row in db.execute(f"SELECT hash FROM chunks WHERE hash IN ({marks})", part):
            found.add(row["hash"])
    return found


# Checkpoint of a long document: store some of its chunks before the document
# itself, so that an interrupted run does not embed them again (ADR 13). Until
# the document is written they belong to no document: searches skip them and
# collect_garbage removes them.
def store_chunks(db, chunks, vectors):
    return run_in_transaction(db, _store_chunks, chunks, vectors)


# Insert chunks that are not stored yet. A concurrent capture may have added one.
def _store_chunks(db, chunks, vectors):
    for chunk in chunks:
        db.execute("INSERT OR IGNORE INTO chunks (hash, text, vector) VALUES (?, ?, ?)",
                   (chunk["hash"], chunk["text"], vectors[chunk["hash"]]))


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
                raise MissingVectorError(f"no vector supplied for new chunk {chunk['hash'][:12]}")
            found = db.execute(
                "INSERT INTO chunks (hash, text, vector) VALUES (?, ?, ?) RETURNING id",
                (chunk["hash"], chunk["text"], vector),
            ).fetchone()
        db.execute(
            "INSERT INTO document_chunks (document_id, position, chunk_id) VALUES (?, ?, ?)",
            (document_id, position, found["id"]),
        )
    # The document's explicit links (issue #39), replaced with it.
    replace_links(db, document_id, doc.get("links"))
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


# Provenance of a set of chunks: chunk id -> list of {document fields, position}.
# Every document that contains the chunk is returned, in a stable order.
def provenance(db, chunk_ids):
    result = {}
    for part, marks in _slices(chunk_ids):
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
    for part, marks in _slices(chunk_ids):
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


# Number of chunks in the store (search diagnostics: how much an unfiltered
# search looked through).
def chunk_count(db):
    return db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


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
