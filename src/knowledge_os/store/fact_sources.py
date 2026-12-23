"""Where a fact comes from: the table ``fact_sources`` (schema 5, ADR 21).

One row says that a passage of a document supports a fact. Every function that
writes must be called inside a transaction.

A row is a citation, not a link. It names the document by its source and uri and
the chunk by the hash of its text, and keeps a copy of the quotation, the title and
the date. So nothing here changes when a document is deleted, purged or indexed
again: the citation stays, and it leads to the document again if that comes back.
Row ids are not stored, because SQLite may give the id of a deleted row to a new one.

No function deletes a row.
"""

import json

from ..text import normalize, now_iso, preview

# Sources returned with one fact, and characters of each quotation.
MAX_LISTED = 5
QUOTE_CHARS = 300

# Run by the upgrade to version 5, not by the schema script, so that the table
# and the rows of older facts appear in the same transaction.
CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS fact_sources (
    id INTEGER PRIMARY KEY,
    fact_id INTEGER NOT NULL REFERENCES facts (id),
    source TEXT NOT NULL,
    uri TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    date TEXT,
    quote TEXT NOT NULL,
    chunk_hash TEXT NOT NULL DEFAULT '',
    position INTEGER,
    proposal_id INTEGER REFERENCES proposals (id),
    recorded_at TEXT NOT NULL,
    UNIQUE (fact_id, source, uri, quote)
)
"""


# The hash of the chunk an evidence entry was read from and the place of the
# quotation in it: ("", None) when that is not certain. Evidence recorded before
# version 5 has only the id of the chunk, which may belong to another one by now,
# so it is believed only if that chunk contains the quotation.
def _locate(db, entry):
    if entry.get("chunk_hash"):
        return entry["chunk_hash"], entry.get("start")
    row = db.execute("SELECT hash, text FROM chunks WHERE id = ?", (entry.get("chunk_id"),)).fetchone()
    if row is None or entry["quote"] not in row["text"]:
        return "", None
    start = entry.get("start")
    if start is None or not row["text"].startswith(entry["quote"], start):
        start = row["text"].find(entry["quote"])
    return row["hash"], start


# Record evidence entries (as in a `new-fact` proposal) as sources of a fact.
# Entries without a document or a quotation are ignored, and one already
# recorded changes nothing. Returns how many were new.
def add(db, fact_id, entries, proposal_id=None):
    added = 0
    for entry in entries:
        if not entry.get("source") or not entry.get("uri") or not entry.get("quote"):
            continue
        chunk_hash, position = _locate(db, entry)
        cursor = db.execute(
            """
            INSERT INTO fact_sources (fact_id, source, uri, title, date, quote, chunk_hash, position,
                                      proposal_id, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (fact_id, source, uri, quote) DO NOTHING
            """,
            (fact_id, entry["source"], entry["uri"], entry.get("title") or "", entry.get("date"), entry["quote"],
             chunk_hash, position, proposal_id, now_iso()),
        )
        added += cursor.rowcount
    return added


# Give the sources of a duplicate to the fact that stays. The duplicate keeps
# its own rows, as it keeps its history.
def copy(db, from_id, to_id):
    db.execute(
        """
        INSERT INTO fact_sources (fact_id, source, uri, title, date, quote, chunk_hash, position,
                                  proposal_id, recorded_at)
        SELECT ?, source, uri, title, date, quote, chunk_hash, position, proposal_id, recorded_at
        FROM fact_sources WHERE fact_id = ? ORDER BY id
        ON CONFLICT (fact_id, source, uri, quote) DO NOTHING
        """,
        (to_id, from_id),
    )


# True when a fact already cites one of these documents or this chunk.
def cites(db, fact_id, entries):
    for entry in entries:
        row = db.execute(
            "SELECT 1 FROM fact_sources WHERE fact_id = ? AND ((source = ? AND uri = ?) OR chunk_hash = ?) LIMIT 1",
            (fact_id, entry["source"], entry["uri"], entry["chunk_hash"]),
        ).fetchone()
        if row is not None:
            return True
    return False


# A text without spaces and capitals. A very long sentence can be cut into two
# chunks inside a word, so spaces cannot be compared.
def _letters(text):
    return normalize(text).replace(" ", "").casefold()


# Whether a document still says what was quoted: "current", "changed", or "gone"
# when it is not indexed. The whole text is searched, not the chunk of the
# citation, because a session that goes on has its last chunk cut again. `texts`
# keeps the documents already read.
def _state(db, row, texts):
    if row["document_id"] is None:
        return "gone"
    if row["document_id"] not in texts:
        chunks = db.execute("SELECT c.text FROM document_chunks dc JOIN chunks c ON c.id = dc.chunk_id "
                            "WHERE dc.document_id = ? ORDER BY dc.position", (row["document_id"],))
        texts[row["document_id"]] = _letters("".join(chunk["text"] for chunk in chunks))
    return "current" if _letters(row["quote"]) in texts[row["document_id"]] else "changed"


# Add `sources` to fact dicts: the `limit` recorded last, newest first, leaving
# out those recorded after the moment `until`. `document_id` is None when the
# document is not in the index now. `check` is for the pages (ADR 22): True adds
# the `state` of each source, False adds it as None (a past day), None leaves it out.
def attach(db, facts, limit=MAX_LISTED, until=None, check=None):
    texts = {}
    for fact in facts:
        fact["sources"] = []
        for row in db.execute(
            """
            SELECT s.*, d.id AS document_id FROM fact_sources s
            LEFT JOIN documents d ON d.source = s.source AND d.uri = s.uri
            WHERE s.fact_id = ? AND (? IS NULL OR s.recorded_at <= ?) ORDER BY s.id DESC LIMIT ?
            """,
            (fact["id"], until, until, limit),
        ):
            source = {
                "document_id": row["document_id"], "source": row["source"], "uri": row["uri"],
                "title": row["title"], "date": row["date"], "quote": preview(row["quote"], QUOTE_CHARS),
            }
            if check is not None:
                source["state"] = _state(db, row, texts) if check else None
            fact["sources"].append(source)
    return facts


# Fill the table for the facts of an older database, by applying again, in
# order, the accepted proposals: a new fact brings its evidence, a duplicate
# gives its sources to the fact that stayed. Facts stored in any other way have
# no recorded source, and get none.
def fill_from_proposals(db):
    rows = db.execute(
        "SELECT * FROM proposals WHERE status = 'accepted' AND fact_id IS NOT NULL ORDER BY decided_at, id"
    ).fetchall()
    for row in rows:
        if row["kind"] == "new-fact":
            add(db, row["fact_id"], json.loads(row["evidence"]), row["id"])
        elif row["decision"] == "duplicate" and row["other_id"] is not None:
            copy(db, row["other_id"], row["fact_id"])
