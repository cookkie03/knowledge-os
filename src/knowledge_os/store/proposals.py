"""Proposals: changes to memory waiting for (or recording) a decision (ADR 11).

A proposal is the only way a job may suggest a change it is not allowed to
make. Its columns are deliberately general, so later kinds reuse the table:

- ``key`` identifies the input, and is unique: running a job again never opens
  the same proposal twice, and a rejected one stays rejected;
- ``fact_id`` and ``other_id`` are the older and the newer fact of a conflict;
- ``payload`` is JSON for kinds that propose something new;
- ``evidence`` is a JSON list of the sources that justify the proposal;
- ``process`` and ``model`` say what produced it.

An open proposal of a conflict kind makes both facts *contested*. That state is
derived here and never stored on the fact.
"""

import json

from ..text import now_iso

OPEN = "open"
ACCEPTED = "accepted"
REJECTED = "rejected"
# Closed without a decision: a fact it is about stopped being live.
OBSOLETE = "obsolete"
STATUSES = (OPEN, ACCEPTED, REJECTED, OBSOLETE)

# Kinds that put a fact in doubt. A duplicate does not.
CONTESTING_KINDS = ("contradiction", "update", "supersession", "retraction")


# Convert a proposals row into a plain dict.
def _proposal_dict(row):
    proposal = dict(row)
    proposal["payload"] = json.loads(row["payload"])
    proposal["evidence"] = json.loads(row["evidence"])
    return proposal


# Key of a proposal about two facts, the same whichever is named first.
def pair_key(first_id, second_id):
    return f"facts:{min(first_id, second_id)}:{max(first_id, second_id)}"


# Open a proposal; call it inside a transaction. Returns its id, or None when
# one with the same key exists, whatever its status.
def add(db, key, kind, process, fact_id=None, other_id=None, payload=None, resolution="", reason="",
        score=None, confidence=None, evidence=None, model=""):
    row = db.execute(
        """
        INSERT INTO proposals (key, kind, status, fact_id, other_id, payload, resolution, reason, score,
                               confidence, evidence, process, model, created_at)
        VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (key) DO NOTHING RETURNING id
        """,
        (key, kind, fact_id, other_id, json.dumps(payload or {}, ensure_ascii=False), resolution, reason, score,
         confidence, json.dumps(evidence or [], ensure_ascii=False), process, model, now_iso()),
    ).fetchone()
    return None if row is None else row["id"]


# One proposal, or None.
def get(db, proposal_id):
    row = db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return None if row is None else _proposal_dict(row)


# True when a proposal with this key was ever opened.
def exists(db, key):
    return db.execute("SELECT 1 FROM proposals WHERE key = ?", (key,)).fetchone() is not None


# Add the opinion of a model to an open proposal; call it inside a transaction.
# The kind stays, so the facts stay contested. `resolution` replaces the
# suggestion when given; the one of the rules is kept in the payload.
def add_opinion(db, proposal_id, model, note, resolution=None):
    proposal = get(db, proposal_id)
    payload = dict(proposal["payload"], opinion=note, rule_resolution=proposal["resolution"])
    db.execute(
        "UPDATE proposals SET model = ?, payload = ?, resolution = ? WHERE id = ? AND status = 'open'",
        (model, json.dumps(payload, ensure_ascii=False), resolution or proposal["resolution"], proposal_id),
    )


# Add sources to the open proposal with this key; call it inside a transaction.
# Returns its id, or None when it is closed or already has these sources.
def add_evidence(db, key, entries):
    row = db.execute("SELECT id, evidence FROM proposals WHERE key = ? AND status = 'open'", (key,)).fetchone()
    if row is None:
        return None
    known = json.loads(row["evidence"])
    added = [entry for entry in entries if entry not in known]
    if not added:
        return None
    db.execute("UPDATE proposals SET evidence = ? WHERE id = ?",
               (json.dumps(known + added, ensure_ascii=False), row["id"]))
    return row["id"]


# How many proposals of one kind wait for a decision.
def waiting(db, kind):
    return db.execute("SELECT COUNT(*) FROM proposals WHERE kind = ? AND status = 'open'", (kind,)).fetchone()[0]


# Proposals of one kind, decided or not, with evidence from a chunk:
# [{"key", "evidence"}].
def quoting(db, kind, chunk_id):
    rows = db.execute(
        "SELECT key, evidence FROM proposals WHERE kind = ? AND EXISTS (SELECT 1 FROM json_each(evidence) "
        "WHERE json_extract(value, '$.chunk_id') = ?)", (kind, chunk_id)).fetchall()
    return [{"key": row["key"], "evidence": json.loads(row["evidence"])} for row in rows]


# Point a proposal at the fact its acceptance created.
def set_fact(db, proposal_id, fact_id):
    db.execute("UPDATE proposals SET fact_id = ? WHERE id = ?", (fact_id, proposal_id))


# Proposals of one status (None for all), oldest first. `fact_id` keeps only
# those about that fact.
def select(db, status=OPEN, fact_id=None, limit=-1):
    query = "SELECT * FROM proposals WHERE 1 = 1"
    params = []
    if status is not None:
        query += " AND status = ?"
        params.append(status)
    if fact_id is not None:
        query += " AND (fact_id = ? OR other_id = ?)"
        params.extend([fact_id, fact_id])
    params.append(int(limit))
    result = []
    for row in db.execute(query + " ORDER BY id LIMIT ?", params):
        result.append(_proposal_dict(row))
    return result


# Close an open proposal; call it inside a transaction. `decision` says what
# was done, `by` who or what decided. Returns False when it was not open.
def close(db, proposal_id, status, by, decision=""):
    cursor = db.execute(
        "UPDATE proposals SET status = ?, decided_at = ?, decided_by = ?, decision = ? WHERE id = ? AND status = 'open'",
        (status, now_iso(), by, decision, proposal_id),
    )
    return cursor.rowcount == 1


# Close the open proposals about a fact that is no longer live; call it inside
# the transaction that changed the fact.
def close_for_fact(db, fact_id):
    for proposal in select(db, OPEN, fact_id):
        close(db, proposal["id"], OBSOLETE, "rule", f"fact {fact_id} is no longer live")


# Open conflicts of live facts: fact id -> list of {"proposal", "kind",
# "reason", "fact"}, where "fact" is the row of the fact on the other side.
def open_conflicts(db):
    marks = ",".join("?" * len(CONTESTING_KINDS))
    result = {}
    for proposal in db.execute(
        f"SELECT * FROM proposals WHERE status = 'open' AND kind IN ({marks}) ORDER BY id", CONTESTING_KINDS
    ):
        sides = {}
        for row in db.execute(
            "SELECT * FROM facts WHERE id IN (?, ?) AND status IN ('active', 'candidate')",
            (proposal["fact_id"], proposal["other_id"]),
        ):
            sides[row["id"]] = row
        if len(sides) < 2:
            continue
        for mine, other in ((proposal["fact_id"], proposal["other_id"]), (proposal["other_id"], proposal["fact_id"])):
            result.setdefault(mine, []).append({
                "proposal": proposal["id"], "kind": proposal["kind"], "reason": proposal["reason"],
                "fact": sides[other],
            })
    return result
