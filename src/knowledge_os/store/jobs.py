"""The jobs table (ADR 7): one row per long-running command, from any origin.

A row is written when a job starts, updated as it makes progress and closed
with its outcome. Each call is its own short `BEGIN IMMEDIATE` transaction,
so the job's own work and its bookkeeping never share a transaction.

A `running` row whose process no longer exists is *lost*: the process died
without closing its row (killed, power cut). Readers report it as lost at
once; the next `start` rewrites it for good.
"""

import json
import os

from ..scrub import scrub
from ..text import now_iso
from .db import run_in_transaction

KINDS = ("ingest", "capture", "reindex", "dream", "backup", "restore", "purge", "folder-sync")
ORIGINS = ("cli", "systemd", "dashboard", "hook")
STATUSES = ("running", "ok", "failed", "cancelled", "lost")
END_STATUSES = ("ok", "failed", "cancelled", "lost")
KEEP_JOBS = 1000
MAX_TEXT_CHARS = 2000
# A running job that waits for memory or for its turn says so in its stage
# (ADR 13); readers get the reason in the `waiting` field of the job.
WAITING_PREFIX = "waiting: "


# True while a process with this id exists on this machine. A process owned
# by another user still counts as alive (the kernel answers EPERM).
def is_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# Convert a row into a plain dict, decoding the arguments and reporting a
# dead running job as lost.
def _job_dict(row):
    job = dict(row)
    job["args"] = json.loads(job["args"] or "[]")
    if job["status"] == "running" and not is_alive(job["pid"]):
        job["status"] = "lost"
    job["waiting"] = ""
    if job["status"] == "running" and job["stage"].startswith(WAITING_PREFIX):
        job["waiting"] = job["stage"][len(WAITING_PREFIX):]
    return job


# Rewrite dead running rows as lost and keep only the newest rows.
# Runs inside the transaction of `start`.
def _tidy(db):
    for row in db.execute("SELECT id, pid FROM jobs WHERE status = 'running'").fetchall():
        if not is_alive(row["pid"]):
            db.execute("UPDATE jobs SET status = 'lost', finished_at = ? WHERE id = ?", (now_iso(), row["id"]))
    # Keep one place free for the row about to be inserted.
    db.execute("DELETE FROM jobs WHERE id NOT IN (SELECT id FROM jobs ORDER BY id DESC LIMIT ?)",
               (max(KEEP_JOBS - 1, 0),))


# Record a job that starts now. Returns its id.
def start(db, kind, args, origin, pid):
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    if origin not in ORIGINS:
        raise ValueError(f"unknown job origin {origin!r}")

    # Tidy old rows and insert the new one together.
    def work(db):
        _tidy(db)
        row = db.execute(
            "INSERT INTO jobs (kind, args, origin, status, pid, started_at) VALUES (?, ?, ?, 'running', ?, ?) "
            "RETURNING id",
            (kind, json.dumps(list(args or [])), origin, pid, now_iso()),
        ).fetchone()
        return row["id"]

    return run_in_transaction(db, work)


# Record the current stage and how far the job is (done of total).
def progress(db, job_id, stage, done=0, total=0):
    # Update one row.
    def work(db):
        db.execute("UPDATE jobs SET stage = ?, done = ?, total = ? WHERE id = ? AND status = 'running'",
                   (str(stage)[:200], int(done), int(total), job_id))

    run_in_transaction(db, work)


# Close a job with its outcome. Summary and error are scrubbed of secrets and
# shortened, because they often quote command output.
def finish(db, job_id, status, summary="", error=""):
    if status not in END_STATUSES:
        raise ValueError(f"a job cannot end as {status!r}")

    # Update one row.
    def work(db):
        db.execute(
            "UPDATE jobs SET status = ?, finished_at = ?, summary = ?, error = ? WHERE id = ?",
            (status, now_iso(), scrub(str(summary))[-MAX_TEXT_CHARS:], scrub(str(error))[-MAX_TEXT_CHARS:],
             job_id),
        )

    run_in_transaction(db, work)


# One job, or None.
def get(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_dict(row) if row else None


# Jobs, newest first, optionally of one status and one kind. A dead running
# job is reported (and filtered) as lost.
def list_jobs(db, status=None, kind=None, limit=50):
    if status is not None and status not in STATUSES:
        raise ValueError(f"unknown job status {status!r}")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    query = "SELECT * FROM jobs"
    params = []
    if kind:
        query += " WHERE kind = ?"
        params.append(kind)
    query += " ORDER BY id DESC"
    result = []
    for row in db.execute(query, params):
        job = _job_dict(row)
        if status is None or job["status"] == status:
            result.append(job)
            if len(result) >= limit:
                break
    return result


# The running job of a kind whose process is alive, or None.
def running(db, kind):
    for row in db.execute("SELECT * FROM jobs WHERE kind = ? AND status = 'running' ORDER BY id DESC", (kind,)):
        job = _job_dict(row)
        if job["status"] == "running":
            return job
    return None
