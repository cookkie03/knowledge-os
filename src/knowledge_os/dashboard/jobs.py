"""Jobs from the dashboard (ADR 7): start, cancel and retry, plus the audit log.

The dashboard never does heavy work itself. It starts `kos <kind> ...` as a
separate process in its own session with KOS_JOB_ORIGIN=dashboard; that
process records itself in the jobs table (jobrun.tracked), so progress,
outcome and errors are read from the table like any other job, and a job
outlives a dashboard restart. Ingest and capture without arguments still go
through their systemd units when installed, so the nightly timer and a manual
run share one lock and one log.

Every start, cancel and retry is also appended to
``<data_dir>/dashboard-jobs.log``, the dashboard's audit log, together with
the output of the processes it started.
"""

import os
import signal
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

from .. import restore
from ..config import database_path
from ..logfiles import rotate
from ..scrub import scrub
from ..store import jobs as stored
from ..store import sources as source_rows
from ..store.db import open_store_readonly
from ..text import now_iso
from . import system

LOG_NAME = "dashboard-jobs.log"
STARTABLE_KINDS = ("ingest", "capture", "reindex", "dream", "backup", "restore")
# Kinds that take the ingest lock: only one of them can run at a time.
LOCK_KINDS = ("ingest", "reindex", "restore", "purge")
RECENT_LIMIT = 10
MAX_LIST_LIMIT = 200

# Serializes starts (check, then spawn) and audit log writes. Reentrant
# because a start writes the audit log while holding it.
_lock = threading.RLock()
# Processes this dashboard started, by kind. A child needs a moment before it
# writes its own job row, so these also count as running until they exit:
# a double click can never start two of the same kind.
_children = {}


class JobError(Exception):
    """A job request refused with an HTTP status and a message."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# Append one line to dashboard-jobs.log. Newlines inside the message are
# flattened so one event is always one line.
def record(config, message):
    path = Path(config["data_dir"]) / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    line = scrub(" ".join(str(message).split()))
    with _lock:
        rotate(path)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{now_iso()} {line}\n")


# Run `work(db)` on a read-only connection to the live database.
def _read(config, work):
    with closing(open_store_readonly(database_path(config))) as db:
        return work(db)


# Refuse a start while a job of the same kind, or another job that takes the
# ingest lock, is running (recorded in the table, or started by this
# dashboard and not yet recorded).
def _check_not_running(db, kind):
    blocking = [kind]
    if kind in LOCK_KINDS:
        blocking = list(LOCK_KINDS)
    for other in blocking:
        process = _children.get(other)
        if process is not None and process.poll() is None:
            raise JobError(409, f"kos {other} is already running (just started)")
        job = stored.running(db, other)
        if job is not None:
            raise JobError(409, f"kos {other} is already running (job {job['id']})")


# Start `kos <kind> <args>` as a dashboard job. Output goes to the audit log;
# a thread waits for the process so it never lingers as a zombie.
def _spawn(config, kind, args):
    if kind == "purge":
        # The purge is a module entry, not a `kos` command (see purge.py).
        command = [sys.executable, "-m", "knowledge_os.purge"] + list(args)
    else:
        command = [sys.executable, "-m", "knowledge_os", kind] + list(args)
    log_path = Path(config["data_dir"]) / LOG_NAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record(config, f"kos {kind} {' '.join(args)} started by dashboard")
    with open(log_path, "a", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            close_fds=True,
            env=dict(os.environ, KOS_JOB_ORIGIN="dashboard"),
        )
    _children[kind] = process
    threading.Thread(target=process.wait, daemon=True).start()
    return {"started": kind, "message": f"started kos {kind}"}


# Start ingest, capture or backup through its systemd unit (v1 behaviour).
def _start_unit(config, kind):
    _read(config, lambda db: _check_not_running(db, kind))
    service = system.STARTABLE[kind]
    state = system.service_state(service)
    if state is None:
        raise JobError(409, "systemd is not available on this machine")
    if not state["installed"]:
        raise JobError(409, f"{service} is not installed (run ./install.sh)")
    if state["active_state"] in ("active", "activating", "reloading"):
        raise JobError(409, f"{service} is already running")
    ok, message = system.start(service)
    if not ok:
        raise JobError(409, message)
    record(config, f"systemctl --user start {service} by dashboard")
    return {"started": kind, "message": message}


# The command-line arguments of a start request, checked against the
# configuration. Raises JobError(400) for anything unexpected.
def _arguments(config, kind, body):
    if kind == "ingest":
        names = body.get("sources", [])
        if not isinstance(names, list):
            raise JobError(400, "sources must be a list of source names")
        known = set()
        for source in _read(config, lambda db: source_rows.current(db, config["sources"])):
            known.add(source["name"])
        for name in names:
            if not isinstance(name, str) or name not in known:
                raise JobError(400, f"unknown source {name!r}")
        return list(names)
    if kind == "restore":
        name = body.get("backup")
        try:
            restore.resolve_backup(config, name)
        except restore.RestoreError as error:
            raise JobError(400, str(error)) from error
        return [name, "--yes"]
    return []


# Refuse with JobError(409) when a job of `kind` could not start now.
def check_can_start(config, kind):
    with _lock:
        _read(config, lambda db: _check_not_running(db, kind))


# Start a job of `kind` (POST /api/jobs/<kind>).
def start(config, kind, body):
    if kind not in STARTABLE_KINDS:
        raise JobError(404, f"unknown job {kind!r}")
    args = _arguments(config, kind, body or {})
    if kind in system.STARTABLE and not args:
        state = system.service_state(system.STARTABLE[kind])
        if state is not None and state["installed"]:
            return _start_unit(config, kind)
    with _lock:
        _read(config, lambda db: _check_not_running(db, kind))
        return _spawn(config, kind, args)


# Ingest one source whose files just arrived (ADR 17). `allow_mass_delete`
# only when the owner confirmed the deletion on the page.
def start_ingest_of(config, name, allow_mass_delete=False):
    args = [name]
    if allow_mass_delete:
        args.append("--allow-mass-delete")
    with _lock:
        _read(config, lambda db: _check_not_running(db, "ingest"))
        return _spawn(config, "ingest", args)


# Look up a job or answer 404.
def _job(config, job_id):
    job = _read(config, lambda db: stored.get(db, job_id))
    if job is None:
        raise JobError(404, f"no job {job_id}")
    return job


# True when `pid` runs Knowledge OS. Guards against signalling an unrelated
# process that reused the pid of a job. Where /proc does not exist (macOS)
# the check is skipped, because the job row was written by that same pid.
def _is_kos_process(pid):
    cmdline = Path("/proc") / str(pid) / "cmdline"
    if not Path("/proc/self").exists():
        return True
    try:
        arguments = cmdline.read_bytes().decode("utf-8", errors="replace").split("\0")
    except OSError:
        return False
    for argument in arguments:
        if "knowledge_os" in argument or Path(argument).name == "kos":
            return True
    return False


# Cancel a running job (POST /api/jobs/<id>/cancel). A job run by a unit is
# cancelled by stopping the unit; any other job gets SIGTERM, which tracked()
# turns into a clean interruption (rollback, row marked cancelled). A
# dashboard job is signalled as a process group, so its children stop too.
def cancel(config, job_id):
    job = _job(config, job_id)
    if job["status"] != "running":
        raise JobError(409, f"job {job_id} is {job['status']}, not running")
    if job["origin"] == "systemd":
        # The sync unit runs both ingest and dream.
        service = system.STARTABLE.get(job["kind"], system.STARTABLE["ingest"])
        ok, message = system.stop(service)
        if not ok:
            raise JobError(409, message)
        record(config, f"systemctl --user stop {service} by dashboard (job {job_id})")
        return {"cancelled": job_id, "message": message}
    pid = int(job["pid"])
    if pid == os.getpid():
        # Work of this very process (a folder sync): never signal it.
        raise JobError(409, f"job {job_id} runs inside the dashboard")
    if not _is_kos_process(pid):
        raise JobError(409, f"process {pid} of job {job_id} is no longer Knowledge OS")
    try:
        if job["origin"] == "dashboard":
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError as error:
        raise JobError(409, f"job {job_id} already ended") from error
    except PermissionError as error:
        raise JobError(409, f"not allowed to stop process {pid}") from error
    record(config, f"cancel job {job_id} (kos {job['kind']}) by dashboard")
    return {"cancelled": job_id, "message": f"asked kos {job['kind']} to stop"}


# Start a failed, cancelled or lost job again with the same arguments
# (POST /api/jobs/<id>/retry).
def retry(config, job_id):
    job = _job(config, job_id)
    if job["status"] not in ("failed", "cancelled", "lost"):
        raise JobError(409, f"job {job_id} is {job['status']}; only failed, cancelled or lost jobs can be retried")
    if job["kind"] not in STARTABLE_KINDS and job["kind"] != "purge":
        raise JobError(409, f"kos {job['kind']} cannot be started from the dashboard")
    args = []
    for item in job["args"]:
        args.append(str(item))
    if job["kind"] in system.STARTABLE and not args:
        # A full ingest, a capture or a backup goes through its unit again (spec v3 section 4).
        return start(config, job["kind"], {})
    with _lock:
        _read(config, lambda db: _check_not_running(db, job["kind"]))
        return _spawn(config, job["kind"], args)


# Start a purge of a removed source's documents (ADR 9.8).
def start_purge(config, name):
    with _lock:
        _read(config, lambda db: _check_not_running(db, "purge"))
        return _spawn(config, "purge", [name])


# Jobs for GET /api/jobs.
def list_jobs(db, status=None, kind=None, limit=None):
    count = 50
    if limit not in (None, ""):
        try:
            count = int(limit)
        except ValueError as error:
            raise ValueError("limit must be a whole number") from error
    count = max(1, min(count, MAX_LIST_LIMIT))
    return {"jobs": stored.list_jobs(db, status=status or None, kind=kind or None, limit=count)}


# Running and recent jobs, for the overview.
def snapshot(db):
    return {"running": stored.list_jobs(db, status="running"), "recent": stored.list_jobs(db, limit=RECENT_LIMIT)}


# Cheap value that changes when a job starts, makes progress, waits or ends (for
# live updates).
def fingerprint(db):
    row = db.execute(
        "SELECT COALESCE(MAX(id), 0), "
        "(SELECT COALESCE(SUM(done), 0) FROM jobs WHERE status = 'running'), "
        "(SELECT COUNT(*) FROM jobs WHERE status = 'running'), "
        "(SELECT COALESCE(GROUP_CONCAT(stage), '') FROM jobs WHERE status = 'running'), "
        "(SELECT COALESCE(MAX(finished_at), '') FROM jobs) FROM jobs"
    ).fetchone()
    return tuple(row)
