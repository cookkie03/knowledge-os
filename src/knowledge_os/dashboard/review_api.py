"""The review queue of the dashboard (docs/specs/dashboard-v4.md section 6).

It holds no rules of its own: the queue, the decisions and their effects are
`review.py` (the code behind `kos review`, ADR 11), called with
decided_by "dashboard". This module only checks the request, asks for the
confirmation the page promises, and writes the audit line.
"""

from .. import review
from ..runtime import open_runtime
from ..store import proposals
from . import jobs
from .actions import ActionError, text_field

MAX_REASON_CHARS = 500
MAX_LIST = 200
ORIGIN = "dashboard"
# Resolutions that withdraw a fact or replace it by another one. The page
# asks the owner to confirm them, and so does the server (a request cannot
# skip the dialog).
CONFIRM_FOR = ("duplicate", "retire-newer", "retire-older", "supersede")


# How many proposals each status has.
def counts(db):
    result = dict.fromkeys(proposals.STATUSES, 0)
    for row in db.execute("SELECT status, COUNT(*) AS n FROM proposals GROUP BY status"):
        result[row["status"]] = row["n"]
    return result


# The queue for the page: proposals of one status (default open; "all" for
# every status) with both facts, the counts per status and the resolutions a
# reviewer may choose. Raises ValueError for an unknown status.
def queue_view(db, status=None, limit=None):
    status = status or proposals.OPEN
    if status != "all" and status not in proposals.STATUSES:
        raise ValueError(f"unknown status {status!r}; use one of {', '.join(proposals.STATUSES)} or all")
    try:
        limit = max(1, min(int(limit or MAX_LIST), MAX_LIST))
    except ValueError:
        raise ValueError("limit must be a whole number") from None
    return {
        "proposals": review.queue(db, None if status == "all" else status, limit),
        "counts": counts(db),
        "resolutions": review.RESOLUTIONS,
        "confirm_for": list(CONFIRM_FOR),
    }


# One proposal with its facts; ActionError(404) when it does not exist.
def show_view(db, proposal_id):
    try:
        return review.show(db, proposal_id)
    except review.ReviewError as error:
        raise _refused(error) from error


# Turn a refusal of review.py into an ActionError with the right status:
# 404 for an unknown proposal, 409 for one already decided, else 400.
def _refused(error):
    message = str(error)
    if "does not exist" in message:
        return ActionError(404, message)
    if "is already" in message:
        return ActionError(409, message)
    return ActionError(400, message)


# Accept or reject one proposal. A write runtime is opened for this request
# only (as for fact actions) and closed afterwards. `runtime_factory` is
# injectable for tests. The audit line names the proposal and the outcome,
# never the reason the owner typed.
def review_action(config, proposal_id, action, body, runtime_factory=open_runtime):
    if action not in ("accept", "reject"):
        raise ActionError(404, f"unknown review action {action!r}")
    if not isinstance(body, dict):
        raise ActionError(400, "the request body must be a JSON object")
    reason = text_field(body, "reason", 0, MAX_REASON_CHARS) if action == "reject" else ""
    resolution = text_field(body, "resolution", 0, 40) if action == "accept" else ""
    date = text_field(body, "date", 0, 10) if action == "accept" else ""
    runtime = runtime_factory(config["config_path"])
    try:
        db = runtime["db"]
        try:
            if action == "reject":
                result = review.reject(db, proposal_id, reason=reason, by=ORIGIN)
                outcome = "rejected"
            else:
                chosen = resolution or review.show(db, proposal_id)["resolution"]
                if chosen in CONFIRM_FOR and body.get("confirmed") is not True:
                    raise ActionError(400, f"{chosen} withdraws or replaces a fact: confirm it first "
                                           "(send \"confirmed\": true)")
                result = review.accept(db, proposal_id, resolution=resolution or None, date=date or None, by=ORIGIN)
                outcome = f"accepted ({result['decision'].split(' on ')[0]})"
        except ValueError as error:  # ReviewError and bad dates
            raise _refused(error) from error
    finally:
        runtime["db"].close()
    jobs.record(config, f"proposal {proposal_id} {outcome} by dashboard")
    return result
