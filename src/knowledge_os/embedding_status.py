"""The outcome of recent query embeddings, shared between processes.

Ollama can be running and still unable to embed a query in time, usually
because an ingest keeps it busy. Asking whether Ollama answers (``/api/tags``)
does not show that, so every query embedding records its own outcome here:
the hooks, the MCP server and the dashboard all write to the same small JSON
file in the data directory, and the dashboard reads it to show whether search
is running on embeddings or on the keyword fallback.

The file is a hint for people, never an input to ranking: a missing,
unreadable or corrupt file reads as "unknown", and a failure to write it is
ignored, so a status problem can never break a search.
"""

import fcntl
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .shared_files import share

STATUS_FILE = "embedding_status.json"

# A recorded outcome older than this is reported as stale, so the reader
# knows the status may no longer hold and can probe again.
STALE_SECONDS = 15 * 60

# Error texts are shortened before they are stored: they reach a web page.
MAX_ERROR_CHARS = 300


# Current UTC time; a function so tests can replace it.
def _now():
    return datetime.now(UTC)


# The status file and its lock file inside a data directory.
def _paths(data_dir):
    folder = Path(data_dir)
    return folder / STATUS_FILE, folder / (STATUS_FILE + ".lock")


# Read the recorded status. Returns {} when nothing was recorded yet or the
# file cannot be read or parsed.
def read(data_dir):
    path, _ = _paths(data_dir)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


# Record the outcome of one query embedding. `ok` says whether a vector came
# back; `seconds` is how long the request took; `error` is the failure text.
# The read-modify-write is guarded by an exclusive lock, because hooks, the
# MCP server and the dashboard may record at the same moment, and the new
# file replaces the old one atomically. Any OSError is swallowed: the data
# directory may be read-only for this process, and the status is only a hint.
def record(data_dir, ok, seconds=None, error=""):
    if not data_dir:
        return
    path, lock_path = _paths(data_dir)
    try:
        with open(lock_path, "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            status = read(data_dir)
            stamp = _now().isoformat(timespec="seconds")
            if ok:
                status["last_ok_at"] = stamp
                status["failures_in_row"] = 0
                if seconds is not None:
                    status["last_ok_seconds"] = round(float(seconds), 3)
            else:
                status["last_error_at"] = stamp
                status["last_error"] = str(error)[:MAX_ERROR_CHARS]
                status["failures_in_row"] = int(status.get("failures_in_row") or 0) + 1
            _write(path, status)
    except OSError:
        return


# Write the status next to its final name, then rename it into place, so a
# reader never sees a half-written file.
def _write(path, status):
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".embedding_status.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            json.dump(status, output)
        share(temporary)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# Turn a recorded status into what a person needs to know:
# - "ok": the latest query embedding worked;
# - "failing": the latest one failed, so searches use the keyword fallback;
# - "unknown": nothing recorded yet.
# `stale` is true when the latest outcome is older than STALE_SECONDS, or
# when there is none.
def summarize(status, now=None):
    now = now or _now()
    last_ok = _parse(status.get("last_ok_at"))
    last_error = _parse(status.get("last_error_at"))
    summary = {
        "state": "unknown",
        "last_ok_at": status.get("last_ok_at"),
        "last_ok_seconds": status.get("last_ok_seconds"),
        "last_error_at": status.get("last_error_at"),
        "last_error": status.get("last_error", ""),
        "failures_in_row": int(status.get("failures_in_row") or 0),
        "stale": True,
    }
    latest = None
    if last_error and (not last_ok or last_error > last_ok):
        summary["state"] = "failing"
        latest = last_error
    elif last_ok:
        summary["state"] = "ok"
        latest = last_ok
    if latest is not None:
        summary["stale"] = (now - latest).total_seconds() > STALE_SECONDS
    return summary


# Parse a stored ISO time, or return None for a missing or malformed one.
def _parse(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed
