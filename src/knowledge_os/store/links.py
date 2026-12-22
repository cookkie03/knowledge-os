"""Explicit links between documents: storage and resolution (issue #39).

``document_links`` holds the outgoing links of each document, as extracted at
ingest (ingest.links). A row names its target the way the link does (a uri,
a wikilink name or a Notion page id), never a document id, so:

- a link whose target is not indexed yet stays *dangling* and resolves by
  itself once the target is indexed;
- renaming or deleting the target leaves the link dangling instead of
  pointing at the wrong document;
- the links of a document are replaced when it is rewritten and removed with
  it (ON DELETE CASCADE), so a changed or removed source never leaves stale
  links behind.

Resolution happens when links are read (resolved_links). Links only resolve
within the linking document's own source.
"""

import json

from ..text import notion_id, wikilink_key


# Replace the stored links of a document. Runs inside the caller's
# transaction (documents._write_document).
def replace_links(db, document_id, links):
    db.execute("DELETE FROM document_links WHERE document_id = ?", (document_id,))
    for position, link in enumerate(links or []):
        db.execute(
            "INSERT INTO document_links (document_id, position, kind, target) VALUES (?, ?, ?, ?)",
            (document_id, position, link["kind"], link["target"]),
        )


# Stored links of one document, in order, as {"kind", "target"} dicts.
def document_links(db, document_id):
    rows = db.execute(
        "SELECT kind, target FROM document_links WHERE document_id = ? ORDER BY position", (document_id,)
    )
    result = []
    for row in rows:
        result.append({"kind": row["kind"], "target": row["target"]})
    return result


# Every stored link with its resolution, as dicts
# {"document_id", "kind", "target", "target_id"}; target_id is None for a
# dangling link. `sources` limits the result to links of those sources.
def resolved_links(db, sources=None):
    query = ("SELECT l.document_id, l.kind, l.target, d.source FROM document_links l "
             "JOIN documents d ON d.id = l.document_id")
    params = []
    if sources:
        query += " WHERE d.source IN (" + ",".join("?" for _ in sources) + ")"
        params = list(sources)
    query += " ORDER BY l.document_id, l.position"
    rows = db.execute(query, params).fetchall()
    indexes = {}
    result = []
    for row in rows:
        source = row["source"]
        if source not in indexes:
            indexes[source] = _source_index(db, source)
        target_id = _resolve(indexes[source], row["kind"], row["target"])
        result.append({"document_id": row["document_id"], "kind": row["kind"], "target": row["target"],
                       "target_id": target_id})
    return result


# Lookup tables for one source: documents by uri, by Notion page id, and by
# wikilink key (the relative path without ".md", lowercased).
def _source_index(db, source):
    index = {"uri": {}, "notion": {}, "paths": []}
    rows = db.execute("SELECT id, uri, meta FROM documents WHERE source = ? ORDER BY id", (source,))
    for row in rows:
        index["uri"][row["uri"]] = row["id"]
        page = notion_id(row["uri"])
        if page and page not in index["notion"]:
            index["notion"][page] = row["id"]
        try:
            meta = json.loads(row["meta"] or "{}")
        except ValueError:
            meta = {}
        path = meta.get("path") if isinstance(meta, dict) else None
        if path:
            # "notes/Plan.md" is linked as [[Plan]]; other files keep their
            # extension, as in [[diagram.pdf]].
            key = wikilink_key(path)
            if key:
                index["paths"].append((key, row["id"]))
    return index


# The document a link points to, or None.
# A wikilink names a note by file name ("note") or by a path suffix
# ("folder/note"). When several files match, the shortest path wins, then
# the lowest document id, so the choice is stable between runs.
def _resolve(index, kind, target):
    if kind == "markdown":
        return index["uri"].get(target)
    if kind == "notion":
        return index["notion"].get(target)
    if kind == "wikilink":
        best = None
        for key, document_id in index["paths"]:
            if key == target or key.endswith("/" + target):
                candidate = (key.count("/"), len(key), document_id)
                if best is None or candidate < best:
                    best = candidate
        return None if best is None else best[2]
    return None
