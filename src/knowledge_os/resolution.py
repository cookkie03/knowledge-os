"""Finding conflicts of a fact and applying the automatic rule (ADR 11).

Shared by `remember` (at once, for the new fact) and dreaming (for facts that
changed since the last cycle). Everything here runs inside the caller's
transaction and uses no model.
"""

from . import conflicts
from .store import facts, proposals
from .text import now_iso

# Version of the comparison rules, recorded on every proposal they open.
RULES = "rules-2"
AUTOMATIC = "rule: later start from a confirmed source"


# The view of a fact that conflicts.compare needs.
def _comparable(db, row):
    fact = facts.fact_dict(row)
    fact["confirmed"] = facts.is_confirmed(db, row["id"])
    return fact


# Two facts as conflicts.py expects them, in the order they were recorded.
def load_pair(db, first_id, second_id):
    pair = []
    for fact_id in sorted([first_id, second_id]):
        pair.append(_comparable(db, facts.get(db, fact_id)))
    return pair


# Who said what and when, for the two facts of a proposal.
def evidence(*pair):
    entries = []
    for fact in pair:
        entries.append({"fact_id": fact["id"], "origin": fact["origin"], "recorded_at": fact["created_at"],
                        "confirmed": fact["confirmed"], "valid_from": fact["valid_from"], "valid_to": fact["valid_to"]})
    return entries


# Compare a live fact with every live fact of the same scope and open a
# proposal for each conflict. A pair compared before is left as it was decided.
# Returns {"proposed": [proposal ids], "replaced": [fact ids]}.
def detect(db, fact_id, threshold, dimensions):
    outcome = {"proposed": [], "replaced": []}
    row = facts.get(db, fact_id)
    if row["status"] not in facts.LIVE_STATUSES:
        return outcome
    others = []
    for other in facts.live_rows(db, row["scope"]):
        if other["id"] != fact_id and other["scope"] == row["scope"]:
            others.append(other)
    mine = _comparable(db, row)
    vector = facts.vector_of(row, dimensions)
    for other, score in facts.similar(others, vector, dimensions):
        pair = sorted([mine, _comparable(db, other)], key=_recording_order)
        finding = conflicts.compare(pair[0], pair[1], score >= threshold, now_iso()[:10])
        if finding is None:
            continue
        older, newer = finding["older"], finding["newer"]
        proposal_id = proposals.add(
            db, proposals.pair_key(older["id"], newer["id"]), finding["kind"], RULES, fact_id=older["id"],
            other_id=newer["id"], resolution=finding["resolution"], reason=finding["reason"],
            score=round(score, 4), evidence=evidence(older, newer),
        )
        if proposal_id is None:
            continue
        if finding["automatic"]:
            _apply(db, proposal_id, older["id"], newer["id"])
            outcome["replaced"].append(older["id"])
            if older["id"] == fact_id:
                break
        else:
            outcome["proposed"].append(proposal_id)
    return outcome


# Facts in the order they were recorded.
def _recording_order(fact):
    return fact["id"]


# Supersede the older fact and record the proposal as decided by the rule.
def _apply(db, proposal_id, older_id, newer_id):
    proposals.close(db, proposal_id, proposals.ACCEPTED, "rule", f"supersede: {AUTOMATIC}")
    facts.mark_superseded(db, older_id, newer_id, AUTOMATIC)


# Look again at one open conflict: a start date in the future may have arrived,
# or a candidate may have been confirmed since. Applies the automatic rule when
# it now holds, and returns the id of the replaced fact, else None.
def reconsider(db, proposal_id):
    proposal = proposals.get(db, proposal_id)
    if proposal["status"] != proposals.OPEN or proposal["kind"] not in proposals.CONTESTING_KINDS:
        return None
    if not proposal["process"].startswith("rules-"):
        return None  # only the rules may lead to an automatic change, never a pair a model found
    pair = load_pair(db, proposal["fact_id"], proposal["other_id"])
    # The pair was already judged worth comparing when the proposal was opened.
    finding = conflicts.compare(pair[0], pair[1], True, now_iso()[:10])
    if finding is None or not finding["automatic"]:
        return None
    _apply(db, proposal_id, finding["older"]["id"], finding["newer"]["id"])
    return finding["older"]["id"]


# Reconsider every open conflict of one fact, after it was confirmed.
def reconsider_fact(db, fact_id):
    for proposal in proposals.select(db, proposals.OPEN, fact_id):
        reconsider(db, proposal["id"])
