"""Optional query history (ADR 14).

Off by default. When `[history] enabled = true`, each search run from the
dashboard, the CLI or the MCP server appends one line to
`<data_dir>/query-history.jsonl`: when, which caller, the query (scrubbed and
cut), its mode, its result count, its best scores, its total time and its
slowest stage. The prompt hook is never recorded (ADR 14.3).

The file is created readable only by the owner (0600), lives outside the
database (backups, restore and the frozen schema are untouched), and loses
entries older than `days` and the oldest entries beyond `max_mb`. Queries are
never written to any other log. Writing the history can never make a search
fail: any error is swallowed.
"""

import datetime
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

from .config import DEFAULTS as CONFIG_DEFAULTS
from .scrub import scrub
from .search import search

DEFAULTS = CONFIG_DEFAULTS["history"]
CALLERS = ("dashboard", "cli", "mcp")
MAX_QUERY_CHARS = 500
FILE_NAME = "query-history.jsonl"
LOCK_NAME = ".query-history.lock"
MAX_READ = 1000


# Where the history lives.
def history_path(config):
    return Path(config["data_dir"]) / FILE_NAME


# The size limit in bytes (a function, so tests can make it small).
def max_bytes(settings):
    return int(settings["max_mb"] * 1024 * 1024)


# Run search.search for `caller` and record it when the history is on. Used
# by the CLI and the MCP server; the dashboard records itself because it
# also handles the keyword fallback.
def search_and_record(caller, db, embedder, config, query, **arguments):
    if not config["history"]["enabled"]:
        return search(db, embedder, config, query, **arguments)
    trace = {}
    started = time.perf_counter()
    hits = search(db, embedder, config, query, trace=trace, **arguments)
    total = (time.perf_counter() - started) * 1000
    record(config, caller, query, arguments.get("mode", "semantic"), hits, trace, total)
    return hits


# Append one search to the history, if it is on. `trace` is the dict filled
# by search.search (may be empty); `total_ms` the time of the whole search.
def record(config, caller, query, mode, hits, trace, total_ms, fallback=False):
    settings = config["history"]
    if not settings["enabled"] or caller not in CALLERS:
        return
    try:
        _append(config, _entry(caller, query, mode, hits, trace or {}, total_ms, fallback))
    except (OSError, ValueError):
        return  # the history is an aid; it must never break a search


# Build one history line. Only the query text can be private; it is
# scrubbed of secrets and cut before anything is written.
def _entry(caller, query, mode, hits, trace, total_ms, fallback):
    dense_scores = trace.get("dense_scores") or {}
    top_dense = None
    for hit in hits:
        dense = dense_scores.get(hit["chunk_id"])
        if dense is not None and (top_dense is None or dense > top_dense):
            top_dense = dense
    slowest = None
    for stage in trace.get("stages") or []:
        if slowest is None or stage["ms"] > slowest["ms"]:
            slowest = {"name": stage["name"], "ms": stage["ms"]}
    return {
        "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "caller": caller,
        "query": scrub(" ".join(str(query).split()))[:MAX_QUERY_CHARS],
        "mode": mode,
        "fallback": bool(fallback),
        "hits": len(hits),
        "top_score": round(hits[0]["score"], 4) if hits else None,
        "top_dense": round(top_dense, 4) if top_dense is not None else None,
        "total_ms": round(total_ms, 1),
        "slowest": slowest,
    }


# Take the history lock: appends and the rewrite of a prune must not
# interleave across processes (dashboard, CLI, MCP servers).
def _locked(config):
    folder = Path(config["data_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    handle = open(folder / LOCK_NAME, "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


# Append a line, creating the file as 0600, then prune when it has grown too
# large or its first entry has expired.
def _append(config, entry):
    path = history_path(config)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    lock = _locked(config)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, line.encode("utf-8"))
        finally:
            os.close(descriptor)
        _prune_if_needed(config, path)
    finally:
        lock.close()


# The oldest moment an entry may have.
def _cutoff(settings):
    limit = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=settings["days"])
    return limit.isoformat(timespec="seconds")


# Read every entry of the file (oldest first), skipping unreadable lines.
def _load(path):
    entries = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        return []
    return entries


# Cheap check (first line and size) before the rewrite of _prune.
def _prune_if_needed(config, path):
    settings = config["history"]
    with open(path, encoding="utf-8") as handle:
        first = handle.readline()
    try:
        oldest = json.loads(first).get("at", "")
    except ValueError:
        oldest = ""
    if oldest >= _cutoff(settings) and path.stat().st_size <= max_bytes(settings):
        return
    _prune(config, path)


# Keep the newest unexpired entries that fit the size limit; rewrite the
# file atomically (mkstemp, 0600, os.replace). Called under the lock.
def _prune(config, path):
    settings = config["history"]
    cutoff = _cutoff(settings)
    budget = max_bytes(settings)
    kept = []
    used = 0
    for entry in reversed(_load(path)):
        if entry.get("at", "") < cutoff:
            break
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        if used + len(line.encode("utf-8")) > budget:
            break
        kept.append(line)
        used += len(line.encode("utf-8"))
    kept.reverse()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".query-history.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.writelines(kept)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


# Why an entry may point at a bad search, from the thresholds of [history].
def _problems(entry, settings):
    found = []
    if entry.get("hits") == 0:
        found.append("no results")
    if entry.get("fallback"):
        found.append("keyword fallback")
    top = entry.get("top_dense")
    if entry.get("mode") == "semantic" and top is not None and top < settings["low_score"]:
        found.append("low score")
    if (entry.get("total_ms") or 0) >= settings["slow_ms"]:
        found.append("slow")
    return found


# The history for the dashboard, newest first, with the problems of each
# entry and a summary. Expired entries are pruned first, also while the
# history is switched off, so old queries never outlive their expiry.
def read(config, problems_only=False):
    settings = config["history"]
    path = history_path(config)
    if path.exists():
        lock = _locked(config)
        try:
            _prune_if_needed(config, path)
        finally:
            lock.close()
    entries = _load(path)
    summary = {"total": len(entries), "problems": 0, "no results": 0, "keyword fallback": 0,
               "low score": 0, "slow": 0}
    shown = []
    for entry in reversed(entries):
        entry["problems"] = _problems(entry, settings)
        if entry["problems"]:
            summary["problems"] += 1
            for name in entry["problems"]:
                summary[name] += 1
        if (entry["problems"] or not problems_only) and len(shown) < MAX_READ:
            shown.append(entry)
    return {
        "enabled": settings["enabled"],
        "days": settings["days"],
        "max_mb": settings["max_mb"],
        "low_score": settings["low_score"],
        "slow_ms": settings["slow_ms"],
        "bytes": path.stat().st_size if path.exists() else 0,
        "summary": summary,
        "entries": shown,
    }


# Delete the whole history (dashboard action, after confirmation). Returns
# how many entries were removed.
def delete(config):
    path = history_path(config)
    lock = _locked(config)
    try:
        count = len(_load(path))
        if path.exists():
            path.unlink()
        return count
    finally:
        lock.close()
