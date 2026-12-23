"""Run a long command as a recorded job (ADR 7).

`tracked` wraps the body of `kos ingest`, `capture`, `reindex`, `dream`,
`backup` and `restore`: it writes the job row, turns SIGTERM into the same
interruption as Ctrl-C so the open transaction rolls back, and closes the row
as ok, failed or cancelled. The body reports progress through
`job.progress(stage, done, total)`, which writes at most once per second and
never inside an open transaction (a nested BEGIN would fail).
"""

import os
import signal
import threading
import time
from contextlib import contextmanager

from .background import Postponed
from .store import jobs

PROGRESS_SECONDS = 1.0
# The first stage of each kind, shown until the command reports its own
# (ingest and reindex report theirs; the others keep this one).
FIRST_STAGE = {"ingest": "starting", "capture": "looking for new sessions", "reindex": "starting",
               "dream": "consolidating facts", "backup": "writing the backup", "restore": "restoring the backup",
               "purge": "deleting documents"}


class Job:
    """Handle given to the body of a tracked job."""

    def __init__(self, db, job_id):
        self.db = db
        self.id = job_id
        self.summary = ""
        self._last_write = None
        self._last_stage = None
        self._pending = None
        self._last = ("running", 0, 0)

    # Record progress. A new stage is always written; the same stage at most
    # once per PROGRESS_SECONDS. Skipped while the connection is inside a
    # transaction. A skipped value is kept and written by the next call or by
    # flush(), so the row always ends with the last value reported.
    def progress(self, stage, done=0, total=0):
        self._last = (stage, done, total)
        now = time.monotonic()
        recent = self._last_write is not None and now - self._last_write < PROGRESS_SECONDS
        if (stage == self._last_stage and recent) or self.db.in_transaction:
            self._pending = (stage, done, total)
            return
        self._write(stage, done, total, now)

    # Show that the job waits and why, keeping its counts; an empty reason
    # brings the real stage back. Not throttled: waits are checked seconds apart.
    def waiting(self, reason):
        if self.db.in_transaction:
            return
        stage, done, total = self._last
        if reason:
            stage = jobs.WAITING_PREFIX + reason
        self._write(stage, done, total, time.monotonic())

    # Write a pending progress value, if any (when the job ends).
    def flush(self):
        if self._pending is not None and not self.db.in_transaction:
            self._write(*self._pending, time.monotonic())

    # Write one progress value and remember when, for the throttle.
    def _write(self, stage, done, total, now):
        jobs.progress(self.db, self.id, stage, done, total)
        self._last_write = now
        self._last_stage = stage
        self._pending = None


# The origin of jobs started by this process, from KOS_JOB_ORIGIN. Anything
# unexpected counts as the CLI.
def origin():
    value = os.environ.get("KOS_JOB_ORIGIN", "cli")
    return value if value in jobs.ORIGINS else "cli"


# SIGTERM handler: behave like Ctrl-C, so every existing "interrupted" path
# (rollback, source_runs marked failed) runs.
def _interrupt(signum, frame):
    raise KeyboardInterrupt


# Record the block as a job of `kind` with `args` (the command arguments, for
# retry). Yields a Job. The SIGTERM handler is installed only in the main
# thread (Python allows signal handlers nowhere else) and restored afterwards.
@contextmanager
def tracked(db, kind, args):
    job = Job(db, jobs.start(db, kind, args, origin(), os.getpid()))
    job.progress(FIRST_STAGE.get(kind, "running"))
    previous = None
    in_main = threading.current_thread() is threading.main_thread()
    if in_main:
        previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        yield job
    except KeyboardInterrupt:
        _close(db, job, "cancelled", "interrupted")
        raise
    except Postponed as error:
        _close(db, job, "cancelled", f"postponed: {error}")
        raise
    except BaseException as error:
        _close(db, job, "failed", str(error) or type(error).__name__)
        raise
    else:
        _close(db, job, "ok", "")
    finally:
        if in_main:
            signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


# Close the row. A transaction left open by the interrupted body is rolled
# back first, otherwise the closing write could not start its own. A second
# SIGTERM (an impatient "Cancel" pressed twice) is ignored meanwhile, so it
# cannot interrupt the closing write and leave the job looking lost.
def _close(db, job, status, error):
    in_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN) if in_main else None
    try:
        if db.in_transaction:
            db.execute("ROLLBACK")
        job.flush()
        jobs.finish(db, job.id, status, summary=job.summary, error=error)
    finally:
        if in_main:
            signal.signal(signal.SIGTERM, previous)
