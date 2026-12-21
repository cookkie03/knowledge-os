"""Ingest run status per source and store-wide counts, for `kos status` and `list_sources`."""

import json

from ..text import now_iso
from .db import run_in_transaction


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


# Display state of one summary entry: its last full run's status, else
# "captured" when it holds documents. Captures are targeted runs and leave
# source_runs alone (a full run of the same source may be in progress), so a
# source filled only by `kos capture` has documents but no run.
def run_state(entry):
    run = entry.get("last_run") or {}
    if run.get("status"):
        return run["status"]
    return "captured" if entry.get("documents") else "never run"


# Aggregate numbers per source plus totals, for `kos status`, the dashboard
# and the MCP `list_sources` tool. Each entry carries its display `state`.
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
    for entry in summary.values():
        entry["state"] = run_state(entry)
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
