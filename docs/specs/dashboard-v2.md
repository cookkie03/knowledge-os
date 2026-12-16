# Dashboard v2: specification

Status: Implemented on branch claude/dashboard-next-f4598f; awaiting the owner check of section 9. Issue #36. Builds on
[dashboard v1](dashboard-v1.md); decisions in ADR 4 (versions), ADR 5 (network
boundary) and ADR 6 (actions). Terms: [GLOSSARY](../GLOSSARY.md).

## 1. Goal

From the dashboard, the owner can search the knowledge base, open any hit or
document and see where its text comes from, and find facts by their text.
v2 is read-only: it adds no action and no schema change.

Done when the owner's check in section 9 passes.

## 2. Decisions taken with the owner (2026-12-16)

1. **Text is shown.** Search hits show the chunk text with one neighbouring
   chunk of context; a document page shows its full text in pages. The text
   was scrubbed at ingest and the page is reachable only by the owner (ADR 5).
   This replaces the v1 rule "chunk text is not shown" (ADR 4, point 6).
2. **Search uses `search.search`**, the same function as the CLI and MCP.
   Semantic mode is the default; keyword (BM25) mode can be chosen, and is
   used automatically, with a notice, when the embedder does not answer.
3. **Documents: a list and a detail page.** The list filters by source, kind,
   title and date and sorts by date or title; the detail page shows metadata,
   the text, and the other documents that share its chunks (provenance).
4. **Facts: a text filter** on the Facts section, and facts that contain
   every word of the query appear next to the search hits. No semantic recall of facts in v2.
5. **No query log.** Queries are not stored, and access log lines drop the
   query string. Search quality diagnostics stay in "later" (ADR 4).

## 3. Code

| File | Change |
|---|---|
| `dashboard/browse.py` (new) | Read model of v2: `search_view`, `document_list`, `document_facets`, `document_view`. Plain dicts, read-only connection |
| `dashboard/server.py` | New GET routes (section 4); the embedder is built once, lazily, and kept on the server; access log lines without query strings |
| `dashboard/views.py` | `facts` accepts `text` |
| `memory.py` | `list_facts(..., text=None)`: optional case-insensitive "contains" filter. The MCP `list_facts` tool is unchanged |
| `static/browse.js` (new), `app.js`, `index.html`, `app.css` | Search and Documents sections, document page, fact text filter |

`browse.py` imports `search`, `memory` and `store.documents`, never `agents`
or `cli`. Each file stays under about 400 lines.

The semantic search maps the vector snapshot like the MCP server does
(`vectors.load`). When the snapshot is older than the database, `vectors.load`
publishes a new one under its lock: the only file the dashboard may write in
v2, and the same one every reader writes.

## 4. HTTP API (all GET, request checks of v1 section 6)

| Endpoint | Content |
|---|---|
| `GET /api/search?q=&mode=&k=&source=&kind=&since=` | `{"query", "mode", "notice", "hits", "facts"}`. `q`: 1 to 500 characters after trimming. `mode`: `semantic` (default) or `keyword`. `k`: 1 to 50, default `search.default_k`. `source` and `kind` may repeat. `since`: ISO date. Each hit is a `search.search` hit with `context=1` (text, score, `context_before`, `context_after`, `sources`). `facts`: up to 10 active or candidate facts whose text contains every word of `q`, ignoring case. When the embedder fails, `mode` is `keyword` and `notice` says why |
| `GET /api/documents?source=&kind=&title=&since=&sort=&offset=&limit=` | `{"total", "offset", "limit", "documents"}`. Each document: id, source, uri, title, kind, created_at, updated_at, ingested_at, chunk count. `sort`: `updated` (default, newest first, falling back to created and ingested), `ingested` or `title`. `limit`: 1 to 200, default 50. `title`: "contains", case-insensitive, at most 200 characters |
| `GET /api/documents/facets` | `{"sources": [{"name", "documents"}], "kinds": [{"name", "documents"}]}` for the filter menus |
| `GET /api/documents/<id>?offset=&max_chars=` | The document as `store.documents.get_document` returns it, with the text paged like the MCP `get_document` tool (`offset`, `max_chars` 1000 to 100000, default 20000, `total_chars`, `next_offset`), plus `shared`: up to 50 other documents that contain at least one of its chunks, each with id, source, title, uri and the number of shared chunks. Unknown id: 404 |
| `GET /api/facts?...&text=` | v1 endpoint, plus the optional `text` filter (at most 200 characters) |

Invalid parameters answer 400 with a message. At most two searches run at a
time; a third answers 409 "busy". The embedder error text is shown as the
notice; it never contains a token (the embedder URL has none).

## 5. Page

- Sidebar: new sections **Search** (after Overview) and **Documents** (after
  Sources). A document opens at `#/documents/<id>`.
- **Search**: a query box, the mode switch (semantic / keyword), filters for
  source and kind. Results show title, source, kind, date and score, the hit
  text with at most 300 characters of context on each side in a lighter
  colour, and a link to the document. Facts
  that match appear above the hits, with their status. The query stays in the
  page state, not in the URL.
- **Documents**: filters (source, kind, title contains, since), sort, and a
  paged table with "previous" and "next".
- **Document page**: metadata, the text (with "load more" while `next_offset`
  is set), and the "shared with" list linking to the other documents.
- **Facts**: a "text contains" box next to the status filter.
- The overview's recent documents link to their document pages.
- Live updates: a store change refreshes the Documents list, never the Search
  results or a document page the owner is reading.
- As in v1, all text enters the DOM through `textContent` or `createElement`.

## 6. Tests (offline, synthetic data, hash embedder)

New file `tests/test_dashboard_browse.py`, reusing the v1 fixtures.

- Search: semantic and keyword hits on seeded notes carry text, context and
  sources; source and kind filters apply; matching facts are listed; empty or
  oversized `q`, bad `mode`, `k` or `since` → 400.
- Embedder failure: semantic falls back to keyword with a notice.
- Busy: a third concurrent search → 409.
- Documents: total, paging, every filter and sort; facets count documents.
- Document page: text paging and `next_offset`; `shared` lists another
  document that holds the same chunk; unknown id → 404.
- Facts: the `text` filter is case-insensitive and combines with `status`.
- Privacy: the access log line of a search does not contain the query.
- Read-only: no database write happens during these requests.

`ruff check src tests` and `pytest` pass.

## 7. Not in v2

The `jobs` table, cancel, retry, reindex, restore and source configuration
(v3); query logs and search quality; the knowledge graph and the review queue
(later).

## 8. Documentation

ADR 4 point 6 is amended (text shown from v2); USER_GUIDE gains a short
"Search and documents" paragraph; ARCHITECTURE lists `browse.py`.

## 9. Owner check at the end of v2

1. Search a topic you know is in the base: the hits make sense and their text
   is readable; switching to keyword mode works.
2. Stop Ollama (or point the dashboard at a wrong URL): a semantic search
   still answers, in keyword mode, with a notice.
3. Open a hit's document; read past the first page; follow a "shared with"
   link.
4. In Documents, filter by one source and sort by title.
5. In Facts, type a word: only facts containing it remain.
6. `journalctl --user -u kos-dashboard` shows the search requests without the
   query text.
