"""Dashboard actions (ADR 6): fact transitions. Jobs are in jobs.py.

Each handler validates its input, then calls the same code the CLI and MCP use.
Fact changes go through memory.confirm / retire / supersede with
origin="dashboard", so they are recorded in fact_events. The server has
already checked the request (Host, Origin, CSRF) before any handler runs.
"""

from .. import memory
from ..runtime import open_runtime
from . import jobs

FACT_ACTIONS = ("confirm", "retire", "supersede")
MAX_REASON_CHARS = 500
MAX_TEXT_CHARS = 2000
ORIGIN = "dashboard"


class ActionError(Exception):
    """An action refused with an HTTP status and a message for the user."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# Read an optional string field of a JSON body and check its length (also
# used by review_api.py).
def text_field(body, name, minimum, maximum):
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
        reason = text_field(body, "reason", 0, MAX_REASON_CHARS)
    if action == "supersede":
        text = text_field(body, "text", 1, MAX_TEXT_CHARS)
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
