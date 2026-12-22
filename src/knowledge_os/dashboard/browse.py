"""Read model of dashboard v2: search and document browsing.

Every function takes a read-only connection (store.db.open_store_readonly)
and returns plain dicts. Search goes through search.search, the same function
as the CLI and MCP, so the dashboard holds no ranking logic of its own. Text
is returned here (docs/specs/dashboard-v2.md, decision 1); it was scrubbed at
ingest. Queries are never stored or logged, and neither are the search
diagnostics of v4: they describe only the request that asked for them.
"""

import threading
import time

from .. import memory, query_history
from ..embedding import EmbeddingError
from ..scrub import scrub
from ..search import check_since, search
from ..store import documents
from .views import BusyError, NotFound

MAX_QUERY_CHARS = 500
MAX_K = 50
SEARCH_MODES = ("semantic", "keyword")
MAX_PARALLEL_SEARCHES = 2
MAX_FACT_MATCHES = 10
MAX_DOCUMENTS = 200
MAX_TITLE_CHARS = 200
MAX_SHARED = 50

# Sort orders of the document list. Values are fixed SQL fragments chosen by
# key, so no request text is ever placed into the ORDER BY clause.
DOCUMENT_DATE = "COALESCE(d.updated_at, d.created_at, d.ingested_at)"
DOCUMENT_SORTS = {
    "updated": DOCUMENT_DATE + " DESC, d.id DESC",
    "ingested": "d.ingested_at DESC, d.id DESC",
    "title": "lower(d.title), d.id",
}

# Semantic searches hold an Ollama request and a mapped snapshot; two at a
# time is plenty for one owner and keeps the threaded server responsive.
_search_slots = threading.BoundedSemaphore(MAX_PARALLEL_SEARCHES)


# Validate the search parameters and return them cleaned. Raises ValueError
# with a message the page can show.
def _search_arguments(query, mode, k, default_k):
    query = (query or "").strip()
    if not query:
        raise ValueError("type something to search for")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"the query is longer than {MAX_QUERY_CHARS} characters")
    mode = mode or "semantic"
    if mode not in SEARCH_MODES:
        raise ValueError("mode must be 'semantic' or 'keyword'")
    k = _whole_number(k, "k", int(default_k), 1, MAX_K)
    return query, mode, k


# Active and candidate facts whose text contains every word of the query,
# ignoring case. Live facts are few (hundreds), so they are all read and
# matched in Python, where lower() folds every alphabet and not only ASCII.
def _matching_facts(db, query):
    words = query.lower().split()
    found = []
    for status in ("active", "candidate"):
        for fact in memory.list_facts(db, status=status, limit=-1):
            text = fact["text"].lower()
            if all(word in text for word in words):
                found.append(fact)
                if len(found) >= MAX_FACT_MATCHES:
                    return found
    return found


# Search the knowledge base. `get_embedder` is a callable returning the embedder,
# so keyword searches never build one. A failing embedder turns a semantic
# search into a keyword search with a notice instead of an error, and sets
# `fallback` so the page can show plainly that embeddings were not used.
# The answer carries `diagnostics` for this search only (spec v4 section 4).
def search_view(config, db, get_embedder, query, mode=None, k=None, sources=None, kinds=None, since=None):
    query, mode, k = _search_arguments(query, mode, k, config["search"]["default_k"])
    filters = {"sources": sources or None, "kinds": kinds or None, "since": since or None}
    if not _search_slots.acquire(blocking=False):
        raise BusyError("two searches are already running; try again in a moment")
    try:
        started = time.perf_counter()
        notice = ""
        fallback = False
        hits = None
        trace = {}
        failed_stages = []
        if mode == "semantic":
            try:
                hits = search(db, get_embedder(), config, query, k=k, mode="semantic", context=1,
                              trace=trace, **filters)
            except EmbeddingError as error:
                mode = "keyword"
                fallback = True
                notice = (f"Embeddings unavailable ({scrub(str(error))}): these are keyword matches, "
                          "not semantic results.")
                failed_stages = [{"name": "embed query (failed)",
                                  "ms": round((time.perf_counter() - started) * 1000, 2)}]
                trace = {}
        if hits is None:
            hits = search(db, None, config, query, k=k, mode="keyword", context=1, trace=trace, **filters)
        diagnostics = _diagnostics(trace, hits, mode, fallback, failed_stages, started)
        query_history.record(config, "dashboard", query, mode, hits, trace, diagnostics["total_ms"], fallback=fallback)
        return {"query": query, "mode": mode, "fallback": fallback, "notice": notice, "hits": hits,
                "facts": _matching_facts(db, query), "diagnostics": diagnostics}
    finally:
        _search_slots.release()


# Shape the trace of search.search for the page: stages with their times,
# the size of the search, and one row per hit with its rank, dense score,
# whether the identifier boost raised it and how many documents hold it.
def _diagnostics(trace, hits, mode, fallback, failed_stages, started):
    dense_scores = trace.get("dense_scores") or {}
    boosted = set(trace.get("boosted") or [])
    rows = []
    for rank, hit in enumerate(hits, start=1):
        dense = dense_scores.get(hit["chunk_id"])
        rows.append({
            "rank": rank,
            "chunk_id": hit["chunk_id"],
            "score": hit["score"],
            "dense_score": round(dense, 4) if dense is not None else None,
            "boosted": hit["chunk_id"] in boosted,
            "documents": len(hit["sources"]),
        })
    return {
        "mode": mode,
        "fallback": fallback,
        "stages": failed_stages + list(trace.get("stages") or []),
        "total_ms": round((time.perf_counter() - started) * 1000, 2),
        "candidates": trace.get("candidates", 0),
        "searched_chunks": trace.get("searched_chunks"),
        "identifiers": list(trace.get("identifiers") or []),
        "hits": rows,
    }


# Turn a query parameter into a bounded whole number, or raise ValueError.
def _whole_number(value, name, default, lowest, highest):
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a whole number") from None
    if number < lowest or (highest is not None and number > highest):
        limit = f"between {lowest} and {highest}" if highest is not None else f"at least {lowest}"
        raise ValueError(f"{name} must be {limit}")
    return number


# One page of documents with filters and a sort order, plus the total count.
def document_list(db, sources=None, kinds=None, title=None, since=None, sort=None, offset=None, limit=None):
    sort = sort or "updated"
    if sort not in DOCUMENT_SORTS:
        raise ValueError("sort must be one of: " + ", ".join(DOCUMENT_SORTS))
    offset = _whole_number(offset, "offset", 0, 0, None)
    limit = _whole_number(limit, "limit", 50, 1, MAX_DOCUMENTS)
    if title and len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"the title filter is longer than {MAX_TITLE_CHARS} characters")
    check_since(since)
    clauses = []
    params = []
    if sources:
        clauses.append("d.source IN (" + ",".join("?" * len(sources)) + ")")
        params.extend(sources)
    if kinds:
        clauses.append("d.kind IN (" + ",".join("?" * len(kinds)) + ")")
        params.extend(kinds)
    if title:
        clauses.append("instr(lower(d.title), lower(?)) > 0")
        params.append(title)
    if since:
        clauses.append(DOCUMENT_DATE + " >= ?")
        params.append(since)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = db.execute("SELECT COUNT(*) FROM documents d" + where, params).fetchone()[0]
    rows = db.execute(
        "SELECT d.id, d.source, d.uri, d.title, d.kind, d.created_at, d.updated_at, d.ingested_at,"
        " (SELECT COUNT(*) FROM document_chunks dc WHERE dc.document_id = d.id) AS chunks"
        " FROM documents d" + where + " ORDER BY " + DOCUMENT_SORTS[sort] + " LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    found = []
    for row in rows:
        found.append(dict(row))
    return {"total": total, "offset": offset, "limit": limit, "documents": found}


# Sources and kinds present in the store, with their document counts, for the
# filter menus of the page.
def document_facets(db):
    result = {}
    for column, key in (("source", "sources"), ("kind", "kinds")):
        entries = []
        query = f"SELECT {column} AS name, COUNT(*) AS documents FROM documents GROUP BY {column} ORDER BY {column}"
        for row in db.execute(query):
            entries.append({"name": row["name"], "documents": row["documents"]})
        result[key] = entries
    return result


# Other documents that contain at least one chunk of this one: the provenance
# that deduplication keeps (AGENTS.md), shown so the owner can follow it.
def _shared_with(db, document_id):
    rows = db.execute(
        """
        SELECT d.id, d.source, d.title, d.uri, COUNT(DISTINCT other.chunk_id) AS shared_chunks
        FROM document_chunks mine
        JOIN document_chunks other ON other.chunk_id = mine.chunk_id AND other.document_id != mine.document_id
        JOIN documents d ON d.id = other.document_id
        WHERE mine.document_id = ?
        GROUP BY d.id ORDER BY shared_chunks DESC, d.id LIMIT ?
        """,
        (document_id, MAX_SHARED),
    )
    found = []
    for row in rows:
        found.append(dict(row))
    return found


# One document with one page of its text, paged like the MCP get_document
# tool, and the documents it shares chunks with. Unknown ids raise NotFound.
def document_view(db, document_id, offset=None, max_chars=None):
    offset = _whole_number(offset, "offset", 0, 0, None)
    max_chars = _whole_number(max_chars, "max_chars", 20000, 1000, 100000)
    document = documents.get_document(db, document_id)
    if document is None:
        raise NotFound(f"document {document_id} does not exist")
    text = document["text"]
    document["total_chars"] = len(text)
    document["text"] = text[offset:offset + max_chars]
    document["offset"] = offset
    document["next_offset"] = offset + max_chars if offset + max_chars < len(text) else None
    document["shared"] = _shared_with(db, document_id)
    return document
