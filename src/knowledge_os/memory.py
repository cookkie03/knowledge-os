"""Agent memory: facts with a lifecycle and a preserved history.

A *fact* is a short statement worth remembering across sessions ("the user
prefers uv over pip", "project X deploys with systemd"). Facts differ from
chunks: they are written on purpose, by the user or by an agent, and they
change over time. Lifecycle (issues #3 and #8):

- ``candidate``: stated by an agent without confirmation. Visible in recall
  but flagged. Promoted to ``active`` when an agent confirms it, when it is
  stated again (``evidence`` reaches ``memory.promote_evidence``), or when it
  matches an existing active fact (then it is merged into that fact);
- ``active``: trusted;
- ``superseded``: replaced by a newer fact (``superseded_by`` points to it);
- ``retired``: withdrawn without replacement.

Nothing is ever deleted: every transition is appended to ``fact_events``, so
the history of what was believed and when stays inspectable.
"""

import numpy as np

from .scrub import scrub
from .store import bump_generation, run_in_transaction
from .text import content_hash, now_iso

LIVE_STATUSES = ("active", "candidate")


class FactError(ValueError):
    """Raised for invalid memory operations (unknown fact, bad transition)."""


# Convert a facts row into a plain dict.
def _fact_dict(row, score=None):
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
    }
    if score is not None:
        fact["score"] = round(float(score), 4)
    return fact


def _event(db, fact_id, event, detail=""):
    db.execute(
        "INSERT INTO fact_events (fact_id, event, detail, at) VALUES (?, ?, ?, ?)",
        (fact_id, event, detail, now_iso()),
    )


def _get(db, fact_id):
    row = db.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()
    if row is None:
        raise FactError(f"fact {fact_id} does not exist")
    return row


# Identity of a fact: like chunk hashes, but case-insensitive, because
# "Uses uv" and "uses uv" state the same fact.
def fact_hash(text):
    return content_hash(text.casefold())


# Clean and validate fact text: secrets are scrubbed like any other content.
def _clean(text):
    text = scrub((text or "").strip())
    if not text:
        raise FactError("a fact needs some text")
    if len(text) > 2000:
        raise FactError("a fact must be at most 2000 characters; store long content as a document")
    return text


# Live facts visible from a scope: global ones plus the scope's own.
def _live_rows(db, scope=None, include_candidates=True):
    statuses = ["active"]
    if include_candidates:
        statuses.append("candidate")
    query = "SELECT * FROM facts WHERE status IN (" + ",".join("?" * len(statuses)) + ")"
    params = list(statuses)
    if scope and scope != "global":
        query += " AND scope IN ('global', ?)"
        params.append(scope)
    return db.execute(query, params).fetchall()


# Score live facts against a normalized vector; returns [(row, score)] best first.
def _similar(rows, vector, dimensions):
    if not rows:
        return []
    matrix = np.zeros((len(rows), dimensions), dtype=np.float32)
    for index, row in enumerate(rows):
        matrix[index] = np.frombuffer(row["vector"], dtype=np.float32, count=dimensions)
    scores = matrix @ vector
    pairs = []
    for index, row in enumerate(rows):
        pairs.append((row, float(scores[index])))
    pairs.sort(key=_by_score_desc)
    return pairs


def _by_score_desc(pair):
    return (-pair[1], pair[0]["id"])


# Remember a fact.
#
# `status` is "active" for statements the user made or explicitly confirmed,
# "candidate" for an agent's own inference. Re-stating a live fact (same
# normalized text and scope) reinforces it instead of duplicating it.
# Returns {"fact", "action" ("created" | "reinforced" | "promoted"), "similar"}
# where "similar" lists live facts that look like near-duplicates or
# contradictions the caller may want to supersede.
def remember(db, embedder, config, text, category="general", scope="global", origin="user",
             status="active"):
    if status not in LIVE_STATUSES:
        raise FactError("status must be 'active' or 'candidate'")
    text = _clean(text)
    scope = (scope or "global").strip() or "global"
    digest = fact_hash(text)
    vector = embedder.embed_documents([text])[0]
    threshold = float(config["memory"]["near_duplicate"])
    promote_at = int(config["memory"]["promote_evidence"])

    def work(db):
        existing = db.execute(
            "SELECT * FROM facts WHERE hash = ? AND scope = ? AND status IN ('active', 'candidate')",
            (digest, scope),
        ).fetchone()
        if existing is not None:
            evidence = existing["evidence"] + 1
            new_status = existing["status"]
            action = "reinforced"
            if new_status == "candidate" and (status == "active" or evidence >= promote_at):
                new_status = "active"
                action = "promoted"
            db.execute(
                "UPDATE facts SET evidence = ?, status = ?, updated_at = ? WHERE id = ?",
                (evidence, new_status, now_iso(), existing["id"]),
            )
            _event(db, existing["id"], action, f"restated by {origin}")
            bump_generation(db)
            return existing["id"], action, []
        similar = []
        for row, score in _similar(_live_rows(db, scope), vector, embedder.dimensions):
            if score < threshold:
                break
            similar.append(_fact_dict(row, score))
        stamp = now_iso()
        row = db.execute(
            """
            INSERT INTO facts (text, hash, category, scope, status, origin, evidence, created_at,
                               updated_at, vector)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?) RETURNING id
            """,
            (text, digest, category or "general", scope, status, origin, stamp, stamp,
             np.asarray(vector, dtype=np.float32).tobytes()),
        ).fetchone()
        _event(db, row["id"], "created", f"{status} by {origin}")
        bump_generation(db)
        return row["id"], "created", similar

    fact_id, action, similar = run_in_transaction(db, work)
    return {"fact": _fact_dict(_get(db, fact_id)), "action": action, "similar": similar}


# Recall live facts relevant to a query, best first. Candidates are included
# by default and marked by their status so the caller can weigh them.
def recall(db, embedder, query, k=5, scope=None, include_candidates=True, min_score=0.0):
    query = (query or "").strip()
    if not query:
        return []
    vector = embedder.embed_query(query)
    result = []
    for row, score in _similar(_live_rows(db, scope, include_candidates), vector, embedder.dimensions):
        if score < min_score or len(result) >= k:
            break
        result.append(_fact_dict(row, score))
    return result


# List facts, newest first, optionally filtered by status and category.
def list_facts(db, status=None, category=None, limit=100):
    query = "SELECT * FROM facts WHERE 1 = 1"
    params = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if category:
        query += " AND category = ?"
        params.append(category)
    query += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    result = []
    for row in db.execute(query, params):
        result.append(_fact_dict(row))
    return result


# Confirm a candidate (it becomes active). Confirming an active fact is a no-op.
def confirm(db, fact_id, origin="user"):
    def work(db):
        row = _get(db, fact_id)
        if row["status"] == "active":
            return
        if row["status"] != "candidate":
            raise FactError(f"fact {fact_id} is {row['status']} and cannot be confirmed")
        db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        _event(db, fact_id, "confirmed", f"by {origin}")
        bump_generation(db)

    run_in_transaction(db, work)
    return _fact_dict(_get(db, fact_id))


# Withdraw a fact without replacement.
def retire(db, fact_id, reason="", origin="user"):
    def work(db):
        row = _get(db, fact_id)
        if row["status"] not in LIVE_STATUSES:
            raise FactError(f"fact {fact_id} is already {row['status']}")
        db.execute("UPDATE facts SET status = 'retired', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        _event(db, fact_id, "retired", f"by {origin}: {reason}".strip())
        bump_generation(db)

    run_in_transaction(db, work)
    return _fact_dict(_get(db, fact_id))


# Replace a fact with a corrected one. The new fact is active, inherits the
# category and scope, and the old one points to it through superseded_by.
def supersede(db, embedder, config, fact_id, new_text, origin="user"):
    old = _get(db, fact_id)
    if old["status"] not in LIVE_STATUSES:
        raise FactError(f"fact {fact_id} is {old['status']} and cannot be superseded")
    created = remember(db, embedder, config, new_text, category=old["category"], scope=old["scope"],
                       origin=origin, status="active")
    new_id = created["fact"]["id"]
    if new_id == fact_id:
        return created

    def work(db):
        db.execute(
            "UPDATE facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ?",
            (new_id, now_iso(), fact_id),
        )
        _event(db, fact_id, "superseded", f"by fact {new_id} ({origin})")
        bump_generation(db)

    run_in_transaction(db, work)
    created["superseded"] = _fact_dict(_get(db, fact_id))
    return created


# Event history of one fact, oldest first.
def history(db, fact_id):
    _get(db, fact_id)
    events = []
    for row in db.execute("SELECT event, detail, at FROM fact_events WHERE fact_id = ? ORDER BY id", (fact_id,)):
        events.append({"event": row["event"], "detail": row["detail"], "at": row["at"]})
    return events


# Nightly consolidation ("dreaming"), deterministic and LLM-free:
# 1. candidates restated often enough become active;
# 2. a candidate nearly identical to an active fact of the same scope is merged
#    into it (evidence added, candidate superseded by the active fact);
# 3. pairs of active facts that are similar but not identical are reported as
#    possible duplicates or contradictions for a human or agent to resolve.
# Returns a report dict; only steps 1 and 2 change data.
def dream(db, config, dimensions):
    threshold = float(config["memory"]["near_duplicate"])
    promote_at = int(config["memory"]["promote_evidence"])
    report = {"promoted": [], "merged": [], "review": []}

    def work(db):
        rows = db.execute(
            "SELECT * FROM facts WHERE status = 'candidate' AND evidence >= ?", (promote_at,)
        ).fetchall()
        for row in rows:
            db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), row["id"]))
            _event(db, row["id"], "promoted", f"evidence {row['evidence']} >= {promote_at}")
            report["promoted"].append(row["id"])
        active = db.execute("SELECT * FROM facts WHERE status = 'active'").fetchall()
        candidates = db.execute("SELECT * FROM facts WHERE status = 'candidate'").fetchall()
        for candidate in candidates:
            same_scope = []
            for row in active:
                if row["scope"] == candidate["scope"]:
                    same_scope.append(row)
            vector = np.frombuffer(candidate["vector"], dtype=np.float32, count=dimensions)
            matches = _similar(same_scope, vector, dimensions)
            if not matches or matches[0][1] < threshold:
                continue
            target = matches[0][0]
            db.execute(
                "UPDATE facts SET evidence = evidence + ?, updated_at = ? WHERE id = ?",
                (candidate["evidence"], now_iso(), target["id"]),
            )
            db.execute(
                "UPDATE facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ?",
                (target["id"], now_iso(), candidate["id"]),
            )
            _event(db, candidate["id"], "merged", f"into active fact {target['id']}")
            _event(db, target["id"], "reinforced", f"merged candidate {candidate['id']}")
            report["merged"].append({"candidate": candidate["id"], "into": target["id"]})
        if report["promoted"] or report["merged"]:
            bump_generation(db)

    run_in_transaction(db, work)

    active = db.execute("SELECT * FROM facts WHERE status = 'active' ORDER BY id").fetchall()
    for index, row in enumerate(active):
        vector = np.frombuffer(row["vector"], dtype=np.float32, count=dimensions)
        later = active[index + 1:]
        for other, score in _similar(later, vector, dimensions):
            if score < threshold:
                break
            if other["scope"] != row["scope"]:
                continue
            report["review"].append({"facts": [row["id"], other["id"]], "score": round(score, 4)})
    return report
