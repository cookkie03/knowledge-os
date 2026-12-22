"""Folders sent by a browser on another computer (ADR 17).

The page reads the folder and sends it with the steps of ingest/remote.py;
this module maps the requests to them and shows the sync as a job:

- ``GET  /api/sources/<name>/folder``: which files are worth listing;
- ``POST .../folder/plan``: what is missing here and what would change;
- ``POST .../folder/start``: open the job row;
- ``PUT  .../folder/files/<content>``: one content;
- ``POST .../folder/commit``: apply the listing, close the job, start the ingest;
- ``POST .../folder/stop``: close the job as failed or cancelled.

The work happens in the browser, so the job row carries the dashboard's own
pid and must never be signalled: `cancel` only closes the row, and the page
stops at its next request, because contents and commits are accepted only
while the source has an open sync. A page that disappears (closed, computer
asleep) is noticed by its silence.
"""

import os
import sys
import threading
import time
from contextlib import closing

from ..config import database_path
from ..ingest import remote
from ..store import jobs as job_rows
from ..store import sources as rows
from ..store.db import open_store, open_store_readonly
from . import jobs

JOB_KIND = "folder-sync"
# A page that sent nothing for this long is gone.
SILENCE_SECONDS = 120
CHECK_SECONDS = 15
PROGRESS_SECONDS = 1.0
# A connection that stalls this long in the middle of a file is closed.
SOCKET_SECONDS = 60
MAX_LISTING_BYTES = remote.MAX_LISTING_BYTES

# Open syncs by source name: {"job", "done", "total", "requests", "seen",
# "written"}. `requests` counts requests in progress.
_open = {}
_lock = threading.Lock()


# The stored remote-folder source `name`.
def _source(config, name):
    with closing(open_store_readonly(database_path(config))) as db:
        for source in rows.current(db, config["sources"]):
            if source["name"] == name and source["type"] == remote.SOURCE_TYPE:
                return source
    raise remote.RemoteError(404, f"no folder source named {name!r}")


# Close a job row.
def _finish(config, job_id, status, summary="", error=""):
    with closing(open_store(database_path(config))) as db:
        job_rows.finish(db, job_id, status, summary=summary, error=error)


# Forget an open sync and close its row. Does nothing when `job_id` is no
# longer the open one. Returns True when it was.
def _close(config, name, job_id, status, summary="", error=""):
    with _lock:
        sync = _open.get(name)
        if sync is None or (job_id is not None and sync["job"] != job_id):
            return False
        del _open[name]
    _finish(config, sync["job"], status, summary, error)
    return True


# Count a request of the open sync of `name`; refuse when there is none.
def _enter(name):
    with _lock:
        sync = _open.get(name)
        if sync is None:
            raise remote.RemoteError(409, "this sync was cancelled or timed out; sync again to continue")
        sync["requests"] += 1
        return sync


def _leave(sync):
    with _lock:
        sync["requests"] -= 1
        sync["seen"] = time.monotonic()


# Close the sync when its page goes silent. Runs in a thread per sync.
def _watch(config, name, job_id):
    while True:
        time.sleep(CHECK_SECONDS)
        with _lock:
            sync = _open.get(name)
            if sync is None or sync["job"] != job_id:
                return
            silent = sync["requests"] == 0 and time.monotonic() - sync["seen"] > SILENCE_SECONDS
        if silent:
            _close(config, name, job_id, "failed",
                   error="the page stopped sending (closed, or the computer went to sleep); "
                         "nothing was changed, the next sync continues from here")
            return


# Which files to list, for GET.
def rules(config, name):
    return remote.rules(_source(config, name))


# Open a sync. A sync already open for the source is replaced: its page was
# reloaded, or the owner started again elsewhere. What it sent is not lost.
def _start(config, name, body):
    total = body.get("total")
    if isinstance(total, bool) or not isinstance(total, int) or not 0 <= total <= remote.MAX_FILES:
        raise remote.RemoteError(400, "total must be the number of files to send")
    _close(config, name, None, "cancelled", error="replaced by a newer sync")
    with closing(open_store(database_path(config))) as db:
        job_id = job_rows.start(db, JOB_KIND, [name], "dashboard", os.getpid())
        job_rows.progress(db, job_id, f"{name}: receiving files", 0, total)
    with _lock:
        _open[name] = {"job": job_id, "done": 0, "total": total, "requests": 0, "seen": time.monotonic(),
                       "written": time.monotonic()}
    threading.Thread(target=_watch, args=(config, name, job_id), daemon=True).start()
    return {"job": job_id}


# Apply the listing, then index it. When another job holds the ingest lock
# the files wait here for the next ingest.
def _commit(config, source, body):
    name = source["name"]
    sync = _enter(name)
    try:
        counts = remote.commit(config, source, body)
        if not source.get("folder"):
            # The first sync decides which folder the source follows.
            _remember_folder(config, name, body["folder"].strip())
    finally:
        _leave(sync)
    summary = (f"{name}: {counts['added']} new, {counts['changed']} changed, {counts['removed']} removed, "
               f"{counts['problems']} unreadable")
    _close(config, name, sync["job"], "ok", summary=summary)
    jobs.record(config, f"source {name}: folder received: {summary}")
    try:
        jobs.start_ingest_of(config, name, allow_mass_delete=counts["mass_delete"])
        counts["indexing"] = True
    except jobs.JobError as error:
        sys.stderr.write(f"dashboard: ingest of {name} waits: {error.message}\n")
        counts["indexing"] = False
    return counts


# Store the folder name learned at the first sync.
def _remember_folder(config, name, folder):
    # Keep a folder set meanwhile.
    def edit(source):
        settings = rows.settings_of(source)
        settings["folder"] = settings.get("folder") or folder
        return settings, None

    with closing(open_store(database_path(config))) as db:
        rows.modify(db, name, edit)


# Answer a POST under /api/sources/<name>/folder/.
def post(config, name, step, body):
    source = _source(config, name)
    if step == "plan":
        return remote.plan(config, source, body)
    if step == "start":
        return _start(config, name, body)
    if step == "commit":
        return _commit(config, source, body)
    status = "cancelled" if body.get("cancelled") is True else "failed"
    return {"stopped": _close(config, name, None, status, error=str(body.get("error") or "stopped")[:500])}


# Store one content (PUT) and move the job's progress.
def receive(config, name, object_name, stream, length):
    source = _source(config, name)
    sync = _enter(name)
    try:
        remote.receive(config, source, object_name, stream, length)
        with _lock:
            sync["done"] += 1
            done = sync["done"]
            now = time.monotonic()
            due = now - sync["written"] >= PROGRESS_SECONDS
            if due:
                sync["written"] = now
        if due:
            with closing(open_store(database_path(config))) as db:
                job_rows.progress(db, sync["job"], f"{name}: receiving files", done, sync["total"])
    except TimeoutError as error:
        raise remote.RemoteError(408, "the computer stopped sending") from error
    finally:
        _leave(sync)
    return {"received": object_name}


# Cancel from the Jobs section. Returns None when job `job_id` is not a
# folder sync, so that jobs.cancel can handle it.
def cancel(config, job_id):
    with closing(open_store_readonly(database_path(config))) as db:
        job = job_rows.get(db, job_id)
    if job is None or job["kind"] != JOB_KIND:
        return None
    if not _close(config, job["args"][0], job["id"], "cancelled", error="cancelled"):
        raise jobs.JobError(409, f"job {job['id']} already ended")
    return {"cancelled": job["id"], "message": "asked the page to stop; nothing was changed"}


# The source is being removed: stop its sync and delete what it received.
def forget(config, name):
    _close(config, name, None, "cancelled", error="the source was removed")
    remote.forget(config, name)
