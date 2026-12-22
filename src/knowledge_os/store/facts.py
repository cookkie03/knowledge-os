"""Facts and their events: rows, similarity, and the low-level transitions.

Every function that writes must be called inside a transaction, and records
what it did in ``fact_events``: replaying the events gives the state of memory
at any past moment (`known_at`). The rules about *when* a transition is allowed
live in memory.py, resolution.py and review.py.
"""

import json

import numpy as np

from ..text import now_iso
from ..validity import holds_on
from . import proposals

LIVE_STATUSES = ("active", "candidate")
# How an event detail starts when a statement was confirmed by its restatement.
CONFIRMED_RESTATEMENT = "confirmed and restated"


class FactError(ValueError):
    """Raised for invalid memory operations (unknown fact, bad transition)."""


# Convert a facts row into a plain dict.
def fact_dict(row, score=None):
    fact = {
        "id": row["id"],
        "text": row["text"],
        "category": row["category"],
        "scope": row["scope"],
        "status": row["status"],
        "origin": row["origin"],
        "evidence": row["evidence"],
        "superseded_by": row["superseded_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "valid_from": row["valid_from"],
        "valid_to": row["valid_to"],
        "applies_now": holds_on(row["valid_from"], row["valid_to"], now_iso()[:10]),
    }
    if score is not None:
        fact["score"] = round(float(score), 4)
    return fact


# Add `contested` and `conflicts` to fact dicts: a fact with an open conflict
# is always returned together with the fact that contradicts it, and the
# origin and dates of both, so nobody reads it as certain.
def add_conflicts(db, facts):
    known = proposals.open_conflicts(db)
    for fact in facts:
        conflicts = []
        if fact["status"] in LIVE_STATUSES:
            for entry in known.get(fact["id"], []):
                conflicts.append(dict(entry, fact=fact_dict(entry["fact"])))
        fact["contested"] = bool(conflicts)
        fact["conflicts"] = conflicts
    return facts


# Record a fact event row.
def event(db, fact_id, name, detail=""):
    db.execute(
        "INSERT INTO fact_events (fact_id, event, detail, at) VALUES (?, ?, ?, ?)",
        (fact_id, name, detail, now_iso()),
    )


# Fetch a fact row by id.
def get(db, fact_id):
    row = db.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()
    if row is None:
        raise FactError(f"fact {fact_id} does not exist")
    return row


# True when a fact with `scope` applies to work in `where`: global facts apply
# everywhere, a directory scope applies to that directory and below it.
def scope_applies(scope, where):
    if scope == "global" or not where or where == "global":
        return True
    return where == scope or where.startswith(scope.rstrip("/") + "/")


# Live facts visible from a scope: global ones plus those whose scope
# contains it.
def live_rows(db, scope=None, include_candidates=True):
    statuses = ["active"]
    if include_candidates:
        statuses.append("candidate")
    query = "SELECT * FROM facts WHERE status IN (" + ",".join("?" * len(statuses)) + ")"
    rows = []
    for row in db.execute(query, statuses):
        if scope_applies(row["scope"], scope):
            rows.append(row)
    return rows


# The stored embedding of a fact.
def vector_of(row, dimensions):
    return np.frombuffer(row["vector"], dtype=np.float32, count=dimensions)


# Score live facts against a normalized vector; returns [(row, score)] best first.
def similar(rows, vector, dimensions):
    if not rows:
        return []
    matrix = np.zeros((len(rows), dimensions), dtype=np.float32)
    for index, row in enumerate(rows):
        matrix[index] = vector_of(row, dimensions)
    scores = matrix @ vector
    pairs = []
    for index, row in enumerate(rows):
        pairs.append((row, float(scores[index])))
    pairs.sort(key=_by_score_desc)
    return pairs


# Sort key for descending score.
def _by_score_desc(pair):
    return (-pair[1], pair[0]["id"])


# True when the owner stated or confirmed the fact, or an agent did so on the
# owner's behalf (`remember` with confirmed=true). A candidate promoted only
# by repeated evidence is active but not confirmed.
def is_confirmed(db, fact_id):
    row = db.execute(
        "SELECT 1 FROM fact_events WHERE fact_id = ? AND (event = 'confirmed' "
        "OR (event = 'created' AND detail LIKE 'active by %') OR detail LIKE ?) LIMIT 1",
        (fact_id, CONFIRMED_RESTATEMENT + " by %"),
    ).fetchone()
    return row is not None


# Change the dates of validity. The event keeps the old and new values as
# JSON, so a past state can be rebuilt.
def set_period(db, fact_id, valid_from, valid_to, by):
    row = get(db, fact_id)
    if (row["valid_from"], row["valid_to"]) == (valid_from, valid_to):
        return
    db.execute("UPDATE facts SET valid_from = ?, valid_to = ?, updated_at = ? WHERE id = ?",
               (valid_from, valid_to, now_iso(), fact_id))
    event(db, fact_id, "dated", json.dumps({
        "valid_from": [row["valid_from"], valid_from], "valid_to": [row["valid_to"], valid_to], "by": by,
    }))


# Mark a live fact as replaced by another. When the replacement says since when
# it holds, the replaced fact stops being valid that day, unless that would
# leave it with no valid day at all (then it was simply wrong). `changed` is
# False when the world did not change: a duplicate, or a correction.
def mark_superseded(db, fact_id, new_id, by, changed=True):
    row = get(db, fact_id)
    if row["status"] not in LIVE_STATUSES:
        raise FactError(f"fact {fact_id} is {row['status']} and cannot be superseded")
    start = get(db, new_id)["valid_from"]
    if changed and start and (not row["valid_from"] or row["valid_from"] < start) and (not row["valid_to"] or row["valid_to"] > start):
        set_period(db, fact_id, row["valid_from"], start, by)
    db.execute("UPDATE facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ?",
               (new_id, now_iso(), fact_id))
    event(db, fact_id, "superseded", f"by fact {new_id} ({by})")
    proposals.close_for_fact(db, fact_id)


# Withdraw a live fact without replacement.
def mark_retired(db, fact_id, by, reason=""):
    row = get(db, fact_id)
    if row["status"] not in LIVE_STATUSES:
        raise FactError(f"fact {fact_id} is already {row['status']}")
    db.execute("UPDATE facts SET status = 'retired', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
    event(db, fact_id, "retired", f"by {by}: {reason}".strip())
    proposals.close_for_fact(db, fact_id)


# What Knowledge OS believed at a past moment: the facts that were live at
# record time `at` (ISO timestamp, UTC), with the status and dates they had
# then, rebuilt from the events. `on` (YYYY-MM-DD) keeps only those that,
# according to that belief, held on that day of the world.
def known_at(db, at, on=None):
    state = {}
    for row in db.execute("SELECT fact_id, event, detail FROM fact_events WHERE at <= ? ORDER BY id", (at,)):
        name = row["event"]
        if name == "created":
            state[row["fact_id"]] = "candidate" if row["detail"].startswith("candidate") else "active"
        elif name in ("promoted", "confirmed"):
            state[row["fact_id"]] = "active"
        elif name in ("superseded", "retired"):
            state[row["fact_id"]] = name
    result = []
    for fact_id, status in sorted(state.items()):
        if status not in LIVE_STATUSES:
            continue
        fact = fact_dict(get(db, fact_id))
        del fact["applies_now"], fact["superseded_by"], fact["evidence"], fact["updated_at"]
        fact["status"] = status
        # The oldest change made after `at` holds the dates known at `at`.
        later = db.execute("SELECT detail FROM fact_events WHERE fact_id = ? AND event = 'dated' AND at > ? "
                           "ORDER BY id LIMIT 1", (fact_id, at)).fetchone()
        if later is not None:
            change = json.loads(later["detail"])
            fact["valid_from"] = change["valid_from"][0]
            fact["valid_to"] = change["valid_to"][0]
        if on is None or holds_on(fact["valid_from"], fact["valid_to"], on):
            result.append(fact)
    return result
