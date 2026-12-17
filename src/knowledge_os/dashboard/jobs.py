"""Jobs started from the dashboard (ADR 6) and their audit log.

`kos dream` and `kos backup` run as separate processes so the dashboard does no
heavy work itself. At most one job of each kind runs at a time. When a job
ends, one line is appended to ``<data_dir>/dashboard-jobs.log`` with the time,
command, exit status and the end of its output (scrubbed). Starting ingest or
capture through systemd is recorded in the same log.

The running-job table lives in memory: if the dashboard restarts while a job
runs, the job still finishes but its result line is not written. The v3
``jobs`` table will replace this (see the v1 specification).
"""

import subprocess
import sys
import threading
from pathlib import Path

from ..logfiles import rotate
from ..scrub import scrub
from ..text import now_iso

KINDS = ("dream", "backup")
LOG_NAME = "dashboard-jobs.log"
OUTPUT_CHARS = 2000
RECENT_LIMIT = 10

_lock = threading.Lock()
_running = {}
_recent = []


# Append one line to dashboard-jobs.log. Newlines inside the message are
# flattened so one event is always one line. Only the dashboard writes this
# file, and _lock serializes its writers.
def record(config, message):
    path = Path(config["data_dir"]) / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    line = scrub(" ".join(str(message).split()))
    with _lock:
        rotate(path)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{now_iso()} {line}\n")


# Start `kos <kind>` in its own session and return (True, message), or
# (False, reason) when the kind is unknown or already running. `popen` is
# injectable for tests.
def start(config, kind, popen=None):
    if kind not in KINDS:
        return False, f"unknown job {kind!r}"
    with _lock:
        if kind in _running:
            return False, f"kos {kind} is already running"
        command = [sys.executable, "-m", "knowledge_os", kind]
        process = (popen or subprocess.Popen)(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
        entry = {"kind": kind, "command": f"kos {kind}", "started_at": now_iso()}
        _running[kind] = entry
    waiter = threading.Thread(target=_wait, args=(config, kind, process, entry), daemon=True)
    waiter.start()
    return True, f"started kos {kind}"


# Wait for a job, then log its outcome and move it to the recent list.
def _wait(config, kind, process, entry):
    try:
        output, _ = process.communicate()
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        status = process.returncode
    except Exception as error:  # noqa: BLE001 - the job table must always be cleaned up
        output = f"waiting failed: {error}"
        status = -1
    summary = scrub((output or "").strip()[-OUTPUT_CHARS:])
    finished = dict(entry, finished_at=now_iso(), exit_status=status, summary=summary)
    with _lock:
        _running.pop(kind, None)
        _recent.insert(0, finished)
        del _recent[RECENT_LIMIT:]
    record(config, f"{entry['command']} -> exit {status}: {summary}")


# Running and recently finished jobs, for the overview.
def snapshot():
    with _lock:
        running = []
        for entry in _running.values():
            running.append(dict(entry))
        recent = []
        for entry in _recent:
            recent.append(dict(entry))
    return {"running": running, "recent": recent}


# Cheap value that changes whenever a job starts or ends (for live updates).
def fingerprint():
    with _lock:
        last = _recent[0]["finished_at"] if _recent else ""
        return (tuple(sorted(_running)), len(_recent), last)


# True while a job of this kind runs (used to disable its button).
def is_running(kind):
    with _lock:
        return kind in _running
