"""Read model of the dashboard: the JSON behind every GET endpoint.

Every function takes the loaded configuration and a read-only connection
(store.db.open_store_readonly) and returns plain dicts and lists. Nothing here
writes to the database, and chunk text is never returned (ADR 4). Log lines
pass through the secret scrubber before they leave the process.
"""

import os
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import backups, embedding_status, maintenance, memory
from ..config import database_path
from ..embedding import EmbeddingError, make_embedder
from ..logfiles import tail
from ..scrub import scrub
from ..store import runs, vectors
from ..store import sources as stored
from ..store.db import generation, get_meta
from . import jobs, review_api, system
from .sources import masked_settings

# Log names a client may ask for, and where each one is read from.
FILE_LOGS = {"hooks": "hooks.log", "capture": "capture.log", "dashboard-jobs": "dashboard-jobs.log"}
JOURNAL_LOGS = {"journal-sync": "sync", "journal-capture": "capture", "journal-mcp": "mcp",
                "journal-backup": "backup", "journal-dashboard": "dashboard"}
MAX_LOG_LINES = 1000
MAX_FACTS = 500
MAX_FACT_TEXT_FILTER = 200
FACT_STATUSES = ("candidate", "active", "superseded", "retired")

DISK_WARN_RATIO = 0.05
EMBEDDER_CACHE_SECONDS = 60

_embedder_lock = threading.Lock()
_embedding_test_lock = threading.Lock()
_embedder_cache = {"at": 0.0, "value": None}
_duplicates_lock = threading.Lock()
_duplicates_cache = {}


# Current UTC time; a function so tests can reason about it in one place.
def _now():
    return datetime.now(UTC)


# Size of a file in bytes, 0 when it does not exist.
def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


# Newest backup in <data_dir>/backups and how many are kept.
def _backup_info(config):
    folder = Path(config["data_dir"]) / "backups"
    newest = None
    count = 0
    if folder.is_dir():
        for entry in folder.glob("kos-*.db"):
            count += 1
            stamp = entry.stat().st_mtime
            if newest is None or stamp > newest:
                newest = stamp
    last = datetime.fromtimestamp(newest, tz=UTC).isoformat(timespec="seconds") if newest else None
    return {"last": last, "count": count, "keep": int(config["backup"]["keep"])}


# Whether the embedder answers and has the configured model. Asking Ollama can
# take seconds when it is down, so the answer is cached for a minute and shared
# by all requests. Embedders without a remote service report reachable=None.
def _embedder_info(config):
    with _embedder_lock:
        if time.monotonic() - _embedder_cache["at"] < EMBEDDER_CACHE_SECONDS and _embedder_cache["value"]:
            return _embedder_cache["value"]
        model = config["embedding"]["model"]
        info = {"model": model, "dimensions": int(config["embedding"]["dimensions"]), "reachable": None, "error": ""}
        embedder = make_embedder(config)
        if hasattr(embedder, "available_models"):
            try:
                models = embedder.available_models()
                info["reachable"] = model in models or model + ":latest" in models
                if not info["reachable"]:
                    info["error"] = f"model {model} is not installed"
            except EmbeddingError as error:
                info["reachable"] = False
                info["error"] = scrub(str(error))
        _embedder_cache["at"] = time.monotonic()
        _embedder_cache["value"] = info
        return info


# Whether query embeddings work right now, as recorded by every process
# that embedded a query (hooks, MCP server, dashboard searches). Ollama can
# answer /api/tags and still time out on every query while an ingest keeps
# it busy; this is the signal that shows it. The error text is scrubbed
# because it reaches the page.
def embedding_queries(config):
    summary = embedding_status.summarize(embedding_status.read(config["data_dir"]))
    summary["last_error"] = scrub(summary["last_error"] or "")
    return summary


# The embedding state for the always-visible indicator of the page:
# the service check, the latest real query outcome, and one level
# ("ok", "warn" or "bad") with a short sentence a person can act on.
def embedding_state(config):
    info = dict(_embedder_info(config))
    queries = embedding_queries(config)
    info["queries"] = queries
    if info["reachable"] is False:
        info["level"] = "bad"
        info["message"] = "Embeddings unavailable: searches use keywords only"
    elif queries["state"] == "failing":
        info["level"] = "warn"
        info["message"] = "Embeddings failing (Ollama busy or slow): searches use keywords only"
    elif queries["state"] == "ok":
        info["level"] = "ok"
        info["message"] = "Embeddings working"
    else:
        info["level"] = "ok" if info["reachable"] else "unknown"
        info["message"] = "Embedder reachable; no query embedded yet" if info["reachable"] else "Embedding state unknown"
    return info


# Embed one short query now, so the owner can check the state on demand.
# The text carries the time, so the embedder's one-query cache never answers
# instead of Ollama. The outcome is recorded like any other query; the
# function returns the new state. Only one test runs at a time.
def test_embedding(config, get_embedder):
    if not _embedding_test_lock.acquire(blocking=False):
        raise BusyError("an embedding test is already running")
    try:
        try:
            get_embedder().embed_query(f"knowledge os embedding check {time.time()}")
        except EmbeddingError:
            pass
        return embedding_state(config)
    finally:
        _embedding_test_lock.release()


# Hook failures from hooks.log. The hooks only write there when something
# goes wrong (a timeout, an unreadable payload), so this is an error count,
# not an activity signal. Entries start with an ISO timestamp; traceback
# lines in between do not, and are skipped.
def _hook_errors(config):
    lines = tail(Path(config["data_dir"]) / "hooks.log", 5000)
    since = _now() - timedelta(hours=24)
    last = None
    recent = 0
    for line in lines:
        stamp = line.split(" ", 1)[0]
        if len(stamp) < 19 or not stamp[:4].isdigit() or "failed" not in line:
            continue
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        last = stamp
        if moment >= since:
            recent += 1
    return {"last_error": last, "errors_24h": recent}


# The most recently ingested documents (title and source only, no content),
# so the overview shows what actually came in.
def recent_documents(db, limit=15):
    rows = db.execute(
        "SELECT id, source, title, kind, ingested_at FROM documents ORDER BY ingested_at DESC, id DESC LIMIT ?",
        (int(limit),),
    )
    result = []
    for row in rows:
        result.append({"id": row["id"], "source": row["source"], "title": row["title"], "kind": row["kind"],
                       "ingested_at": row["ingested_at"]})
    return result


# Store, snapshot, embedder, disk and backup state.
def health(config, db):
    path = database_path(config)
    usage = shutil.disk_usage(config["data_dir"])
    return {
        "database_bytes": _size(path),
        "wal_bytes": _size(Path(str(path) + "-wal")),
        "disk_free_bytes": usage.free,
        "disk_total_bytes": usage.total,
        "generation": generation(db),
        "published_generation": vectors.published_generation(config["data_dir"]),
        "index_model": get_meta(db, "embedding_model"),
        "embedder": dict(_embedder_info(config), queries=embedding_queries(config)),
        "backup": _backup_info(config),
        "hooks": dict(_hook_errors(config), installed=system.installed_hooks()),
        "mcp_processes": system.mcp_processes(),
    }


# Overall status from the rules of the v1 specification, with reasons.
def _status(sources, health_info, units):
    bad = []
    warn = []
    for name, entry in sources.items():
        last_run = entry.get("last_run") or {}
        if last_run.get("status") == "failed":
            bad.append(f"source {name} failed")
        if (last_run.get("stats") or {}).get("unreadable"):
            warn.append(f"source {name} has unreadable items")
    if health_info["embedder"]["reachable"] is False:
        bad.append("embedder unreachable: searches use keywords only")
    elif health_info["embedder"]["queries"]["state"] == "failing":
        warn.append("query embeddings are failing (Ollama busy or slow): searches use keywords only")
    mcp = (units.get("mcp") or {}).get("service")
    if mcp and mcp.get("enabled") and mcp["active_state"] not in ("active", "activating", "reloading"):
        bad.append("MCP server is enabled but not running")
    if health_info["hooks"]["errors_24h"]:
        warn.append(f"{health_info['hooks']['errors_24h']} hook errors in the last 24 h (see Logs > hooks)")
    if health_info["published_generation"] != health_info["generation"]:
        warn.append("vector snapshot is stale")
    last_backup = health_info["backup"]["last"]
    if last_backup is None:
        warn.append("no backup yet")
    elif _now() - datetime.fromisoformat(last_backup) > timedelta(hours=backups.WARN_HOURS):
        warn.append(f"last backup is older than {backups.WARN_HOURS} h")
    if health_info["disk_total_bytes"] and health_info["disk_free_bytes"] / health_info["disk_total_bytes"] < DISK_WARN_RATIO:
        warn.append("less than 5% free disk")
    if bad:
        return {"level": "bad", "reasons": bad + warn}
    if warn:
        return {"level": "warn", "reasons": warn}
    return {"level": "ok", "reasons": []}


# Per-source summary plus each source's type and enabled flag. Sources are
# read from the database on every request (ADR 9), so a change made anywhere
# shows without restarting the dashboard.
def sources(config, db):
    summary = runs.source_summary(db)
    for source in stored.current(db, config["sources"]):
        entry = summary.setdefault(
            source["name"], {"documents": 0, "chunks": 0, "last_ingested": None, "last_run": None, "state": "never run"}
        )
        entry["type"] = source["type"]
        entry["enabled"] = source.get("enabled", True)
        entry["settings"] = masked_settings(source)
    for entry in summary.values():
        entry.setdefault("type", "removed")
    return summary


# Everything the overview page shows, in one response.
def overview(config, db):
    source_info = sources(config, db)
    health_info = health(config, db)
    units = system.unit_overview()
    candidates = db.execute("SELECT COUNT(*) FROM facts WHERE status = 'candidate'").fetchone()[0]
    return {
        "status": _status(source_info, health_info, units),
        "totals": runs.totals(db),
        "candidates": candidates,
        "review_open": review_api.counts(db)["open"],
        "recent_documents": recent_documents(db),
        "sources": source_info,
        "health": health_info,
        "units": units,
        "systemd": system.available(),
        "jobs": jobs.snapshot(db),
        "generated_at": _now().isoformat(timespec="seconds"),
    }


# Facts filtered by status, category and a piece of their text, newest
# change first.
def facts(db, status=None, category=None, limit=100, text=None):
    if status and status not in FACT_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    if text and len(text) > MAX_FACT_TEXT_FILTER:
        raise ValueError(f"the text filter is longer than {MAX_FACT_TEXT_FILTER} characters")
    limit = max(1, min(int(limit), MAX_FACTS))
    rows = memory.list_facts(db, status=status or None, category=category or None, limit=limit,
                             text=text or None)
    counts = {}
    for row in db.execute("SELECT status, COUNT(*) AS n FROM facts GROUP BY status"):
        counts[row["status"]] = row["n"]
    return {"facts": rows, "counts": counts}


# Event history of one fact. memory.history raises FactError for an unknown id.
def fact_history(db, fact_id):
    return {"fact_id": fact_id, "events": memory.history(db, fact_id)}


# Duplicate report without chunk text. Exact groups are cached per database
# generation; near pairs are expensive (all-pairs similarity), so they are
# computed only on request, at most once per generation, one at a time.
def duplicates(config, db, near=False):
    key = (bool(near), generation(db))
    cached = _duplicates_cache.get(key)
    if cached is not None:
        return cached
    if not _duplicates_lock.acquire(blocking=False):
        raise BusyError("a duplicate report is already being computed; try again shortly")
    try:
        report = maintenance.duplicates(db, config, int(config["embedding"]["dimensions"]), near=near)
    finally:
        _duplicates_lock.release()
    for entry in report["shared_chunks"]:
        entry.pop("text", None)
    _duplicates_cache.clear()
    _duplicates_cache[key] = report
    return report


# The last lines of one allowed log, scrubbed. Unknown names raise NotFound.
def logs(config, name, lines=200):
    lines = max(1, min(int(lines), MAX_LOG_LINES))
    if name in FILE_LOGS:
        raw = tail(Path(config["data_dir"]) / FILE_LOGS[name], lines)
    elif name in JOURNAL_LOGS:
        raw = system.journal(JOURNAL_LOGS[name], lines)
    else:
        raise NotFound(f"unknown log {name!r}")
    cleaned = []
    for line in raw:
        cleaned.append(scrub(line))
    return {"name": name, "lines": cleaned}


# Small, cheap fingerprint of everything the page shows, used by the change
# watcher (events.py). Each key maps to the page parts it refreshes.
def fingerprint(config, db):
    run_rows = []
    for row in db.execute("SELECT source, started_at, finished_at, status FROM source_runs ORDER BY source"):
        run_rows.append(tuple(row))
    last_event = db.execute("SELECT COALESCE(MAX(id), 0) FROM fact_events").fetchone()[0]
    fact_count = db.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    log_state = []
    for file_name in FILE_LOGS.values():
        path = Path(config["data_dir"]) / file_name
        try:
            stat = os.stat(path)
            log_state.append((file_name, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            log_state.append((file_name, 0, 0))
    units = []
    for key in ("sync", "capture", "backup"):
        state = system.service_state(system.UNITS[key] + ".service")
        units.append(state["active_state"] if state else None)
    return {
        "store": generation(db),
        "sources": tuple(run_rows),
        "facts": (last_event, fact_count),
        "proposals": tuple(sorted(review_api.counts(db).items())) + (
            db.execute("SELECT COALESCE(MAX(id), 0) FROM proposals").fetchone()[0],),
        "logs": tuple(log_state),
        "jobs": jobs.fingerprint(db),
        "units": tuple(units),
        "embedding": _embedding_fingerprint(config),
    }


# The part of the embedding status that should refresh the page: a change
# of state or a new failure. Successful queries alone do not, so an idle
# page is not redrawn on every prompt.
def _embedding_fingerprint(config):
    summary = embedding_status.summarize(embedding_status.read(config["data_dir"]))
    return (summary["state"], summary["last_error_at"])


class BusyError(RuntimeError):
    """Raised when an expensive report is already being computed."""


class NotFound(LookupError):
    """Raised for a name the dashboard does not know (a log, for example)."""
