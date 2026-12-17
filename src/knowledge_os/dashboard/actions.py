"""Dashboard actions (ADR 6): fact transitions and starting jobs.

Each handler validates its input, then calls the same code the CLI and MCP use.
Fact changes go through memory.confirm / retire / supersede with
origin="dashboard", so they are recorded in fact_events. The server has
already checked the request (Host, Origin, CSRF) before any handler runs.
"""

from .. import memory
from ..runtime import open_runtime
from . import jobs, system

FACT_ACTIONS = ("confirm", "retire", "supersede")
JOB_KINDS = ("ingest", "capture", "dream", "backup")
MAX_REASON_CHARS = 500
MAX_TEXT_CHARS = 2000
ORIGIN = "dashboard"


class ActionError(Exception):
    """An action refused with an HTTP status and a message for the user."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# Read an optional string field of a JSON body and check its length.
def _text_field(body, name, minimum, maximum):
    value = body.get(name, "")
    if not isinstance(value, str):
        raise ActionError(400, f"{name} must be a string")
    value = value.strip()
    if len(value) < minimum or len(value) > maximum:
        raise ActionError(400, f"{name} must be {minimum} to {maximum} characters")
    return value


# Apply one fact transition. A write runtime is opened for this request only
# (the dashboard otherwise reads through a read-only connection) and closed
# afterwards. `runtime_factory` is injectable for tests.
def fact_action(config, fact_id, action, body, runtime_factory=open_runtime):
    if action not in FACT_ACTIONS:
        raise ActionError(404, f"unknown fact action {action!r}")
    if not isinstance(body, dict):
        raise ActionError(400, "the request body must be a JSON object")
    reason = ""
    text = ""
    if action == "retire":
        reason = _text_field(body, "reason", 0, MAX_REASON_CHARS)
    if action == "supersede":
        text = _text_field(body, "text", 1, MAX_TEXT_CHARS)
    runtime = runtime_factory(config["config_path"])
    try:
        db = runtime["db"]
        try:
            if action == "confirm":
                fact = memory.confirm(db, fact_id, origin=ORIGIN)
                result = {"fact": fact}
            elif action == "retire":
                fact = memory.retire(db, fact_id, reason=reason, origin=ORIGIN)
                result = {"fact": fact}
            else:
                result = memory.supersede(db, runtime["embedder"], runtime["config"], fact_id, text, origin=ORIGIN)
        except memory.FactError as error:
            raise ActionError(409, str(error)) from error
    finally:
        runtime["db"].close()
    jobs.record(config, f"fact {fact_id} {action} by dashboard")
    return result


# Start a job: ingest and capture through their systemd services (they keep
# the usual lock and log to journald); dream and backup as dashboard jobs.
def job_action(config, kind):
    if kind not in JOB_KINDS:
        raise ActionError(404, f"unknown job {kind!r}")
    if kind in system.STARTABLE:
        service = system.STARTABLE[kind]
        state = system.service_state(service)
        if state is None:
            raise ActionError(409, "systemd is not available on this machine")
        if not state["installed"]:
            raise ActionError(409, f"{service} is not installed (run ./install.sh)")
        if state["active_state"] in ("active", "activating", "reloading"):
            raise ActionError(409, f"{service} is already running")
        ok, message = system.start(service)
        if not ok:
            raise ActionError(409, message)
        jobs.record(config, f"systemctl --user start {service} by dashboard")
        return {"started": kind, "message": message}
    ok, message = jobs.start(config, kind)
    if not ok:
        raise ActionError(409, message)
    return {"started": kind, "message": message}
