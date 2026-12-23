"""Deciding on proposals: the logic behind `kos review` (ADR 11).

Accepting applies one resolution, rejecting changes no fact. The CLI is the
first user; a dashboard queue can call the same functions. A decision, the
change it makes and the events that record it commit together.
"""

from . import memory, validity
from .store import fact_sources, facts, proposals
from .store.db import run_in_transaction
from .text import now_iso

# What accepting a proposal can do to its older and newer fact.
RESOLUTIONS = {
    "supersede": "the newer fact replaces the older one",
    "keep-both": "both stay active (with --date, the older ends and the newer starts that day)",
    "retire-older": "withdraw the older fact",
    "retire-newer": "withdraw the newer fact",
    "duplicate": "the older fact stays and takes over the evidence of the newer one",
    "remember": "store the proposed fact, valid everywhere",
    "remember-in-project": "store the proposed fact, only for the project of the session it comes from",
}
# The resolutions of a proposed new fact; the others are about two facts.
NEW_FACT_RESOLUTIONS = ("remember", "remember-in-project")
PAIR_RESOLUTIONS = [name for name in RESOLUTIONS if name not in NEW_FACT_RESOLUTIONS]
# The values of `kos review accept --resolution`, a frozen contract. "remember" is
# what accepting a new fact does without the option.
CLI_RESOLUTIONS = PAIR_RESOLUTIONS + ["remember-in-project"]


class ReviewError(ValueError):
    """Raised when a proposal cannot be decided as asked."""


# A proposal with its facts attached, for display.
def describe(db, proposal):
    result = dict(proposal)
    for key, name in (("fact_id", "older"), ("other_id", "newer")):
        result[name] = None if proposal[key] is None else facts.fact_dict(facts.get(db, proposal[key]))
    return result


# Proposals with their facts, oldest first.
def queue(db, status=proposals.OPEN, limit=-1):
    result = []
    for proposal in proposals.select(db, status, limit=limit):
        result.append(describe(db, proposal))
    return result


# One proposal with its facts.
def show(db, proposal_id):
    return describe(db, _get(db, proposal_id))


def _get(db, proposal_id):
    proposal = proposals.get(db, proposal_id)
    if proposal is None:
        raise ReviewError(f"proposal {proposal_id} does not exist")
    return proposal


# Fetch a proposal that can still be decided.
def _get_open(db, proposal_id):
    proposal = _get(db, proposal_id)
    if proposal["status"] != proposals.OPEN:
        raise ReviewError(f"proposal {proposal_id} is already {proposal['status']}")
    return proposal


# Accept a proposal. `resolution` defaults to the suggested one; `date` is the
# day the change happened in the world, when the facts do not say it. Storing a
# new fact needs the `embedder` and `config` of the runtime.
def accept(db, proposal_id, resolution=None, date=None, by="user", embedder=None, config=None):
    date = validity.parse_day(date)
    if _get_open(db, proposal_id)["kind"] == "new-fact":
        return _accept_new_fact(db, proposal_id, resolution, date, by, embedder, config)

    # Decide and apply in one transaction.
    def work(db):
        proposal = _get_open(db, proposal_id)
        chosen = resolution or proposal["resolution"]
        if not chosen:
            raise ReviewError(f"proposal {proposal_id} has no suggested resolution; choose one of " + ", ".join(PAIR_RESOLUTIONS))
        if chosen not in PAIR_RESOLUTIONS:
            raise ReviewError(f"{chosen!r} does not apply to proposal {proposal_id}; choose one of " + ", ".join(PAIR_RESOLUTIONS))
        if date and chosen not in ("supersede", "keep-both"):
            raise ReviewError(f"a date has no meaning for {chosen}")
        # Closed first, so the transitions below do not mark it obsolete.
        proposals.close(db, proposal_id, proposals.ACCEPTED, by, chosen + (f" on {date}" if date else ""))
        _apply(db, proposal, chosen, date, f"{by}, proposal {proposal_id}")

    run_in_transaction(db, work)
    return show(db, proposal_id)


# Store a proposed fact as if the reviewer had stated it: it is confirmed, and
# compared with the other facts like any new one. Its text is embedded before
# the transaction, because embedding is slow.
def _accept_new_fact(db, proposal_id, resolution, date, by, embedder, config):
    proposal = _get_open(db, proposal_id)
    chosen = resolution or proposal["resolution"]
    if chosen not in NEW_FACT_RESOLUTIONS:
        raise ReviewError(f"{chosen!r} does not apply to proposal {proposal_id}; choose one of "
                          + ", ".join(NEW_FACT_RESOLUTIONS))
    if embedder is None or config is None:
        raise ReviewError("storing a new fact needs the embedder")
    scope = "global"
    if chosen == "remember-in-project":
        scope = proposal["payload"].get("project")
        if not scope:
            raise ReviewError(f"proposal {proposal_id} comes from a session without a project folder")
    new = memory.prepare_fact(embedder, config, proposal["payload"]["text"],
                              proposal["payload"].get("category", "general"), scope, by, "active", valid_from=date)

    # Decide and store in one transaction. The event keeps the way back from
    # the fact to the proposal, and so to the documents it comes from.
    def work(db):
        _get_open(db, proposal_id)
        proposals.close(db, proposal_id, proposals.ACCEPTED, by, chosen + (f" on {date}" if date else ""))
        fact_id = memory.remember_and_compare(db, new)[0]
        proposals.set_fact(db, proposal_id, fact_id)
        # Read again inside the transaction: a night job may have added evidence.
        fact_sources.add(db, fact_id, _get(db, proposal_id)["evidence"], proposal_id)
        facts.event(db, fact_id, "sourced", f"from proposal {proposal_id}")

    run_in_transaction(db, work)
    return show(db, proposal_id)


# Apply a resolution to the two facts of a proposal.
def _apply(db, proposal, chosen, date, by):
    older, newer = proposal["fact_id"], proposal["other_id"]
    if date:
        _split_at(db, older, newer, date, by)
    if chosen == "supersede":
        _confirm(db, newer, by)
        # Accepting a contradiction corrects the older fact: whether it was ever
        # true is unknown, unless the reviewer gave the date of the change.
        facts.mark_superseded(db, older, newer, by, changed=proposal["kind"] != "contradiction")
    elif chosen == "retire-older":
        facts.mark_retired(db, older, by)
    elif chosen == "retire-newer":
        facts.mark_retired(db, newer, by)
    elif chosen == "duplicate":
        evidence = facts.get(db, newer)["evidence"]
        confirmed = facts.is_confirmed(db, newer)
        facts.mark_superseded(db, newer, older, by, changed=False)
        fact_sources.copy(db, newer, older)
        db.execute("UPDATE facts SET evidence = evidence + ?, updated_at = ? WHERE id = ?",
                   (evidence, now_iso(), older))
        facts.event(db, older, "reinforced", f"took over the evidence of fact {newer} ({by})")
        if confirmed:
            _confirm(db, older, by)


# The day of a change ends the older fact and starts the newer one.
def _split_at(db, older, newer, date, by):
    old = facts.get(db, older)
    new = facts.get(db, newer)
    validity.check_period(old["valid_from"], date)
    validity.check_period(date, new["valid_to"])
    facts.set_period(db, older, old["valid_from"], date, by)
    facts.set_period(db, newer, date, new["valid_to"], by)


# Make a candidate active because the reviewer chose it.
def _confirm(db, fact_id, by):
    if facts.get(db, fact_id)["status"] == "candidate":
        db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        facts.event(db, fact_id, "confirmed", f"by {by}")


# Reject a proposal: there is no conflict, and the pair is not proposed again.
def reject(db, proposal_id, reason="", by="user"):
    # Check and close in one transaction.
    def work(db):
        _get_open(db, proposal_id)
        proposals.close(db, proposal_id, proposals.REJECTED, by, reason)

    run_in_transaction(db, work)
    return show(db, proposal_id)
