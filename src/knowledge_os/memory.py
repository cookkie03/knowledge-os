"""Agent memory: facts with a lifecycle and a preserved history.

A *fact* is a short statement worth remembering across sessions ("the user
prefers uv over pip", "project X deploys with systemd"). Facts differ from
chunks: they are written on purpose, by the user or by an agent, and they
change over time. Lifecycle (issues #3 and #8):

- ``candidate``: stated by an agent without confirmation. Visible in recall
  but flagged. Promoted to ``active`` when it is confirmed, when the user
  states it, or when independent restatements (on different days) bring its
  ``evidence`` to ``memory.promote_evidence``. A candidate that resembles an
  active fact is reported for review, never merged automatically, because a
  near-identical sentence may be its negation;
- ``active``: trusted;
- ``superseded``: replaced by a newer fact (``superseded_by`` points to it);
- ``retired``: withdrawn without replacement.

Nothing is ever deleted: every transition is appended to ``fact_events``, so
the history of what was believed and when stays inspectable.
"""

import numpy as np

from .scrub import scrub
from .store.db import run_in_transaction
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


# Record a fact event row.
def _event(db, fact_id, event, detail=""):
    db.execute(
        "INSERT INTO fact_events (fact_id, event, detail, at) VALUES (?, ?, ?, ?)",
        (fact_id, event, detail, now_iso()),
    )


# Fetch a fact row by id.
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


# True when a fact with `scope` applies to work in `where`: global facts apply
# everywhere, a directory scope applies to that directory and below it.
def scope_applies(scope, where):
    if scope == "global" or not where or where == "global":
        return True
    return where == scope or where.startswith(scope.rstrip("/") + "/")


# Live facts visible from a scope: global ones plus those whose scope
# contains it.
def _live_rows(db, scope=None, include_candidates=True):
    statuses = ["active"]
    if include_candidates:
        statuses.append("candidate")
    query = "SELECT * FROM facts WHERE status IN (" + ",".join("?" * len(statuses)) + ")"
    rows = []
    for row in db.execute(query, statuses):
        if scope_applies(row["scope"], scope):
            rows.append(row)
    return rows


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


# Sort key for descending score.
def _by_score_desc(pair):
    return (-pair[1], pair[0]["id"])


# True when `origin` already restated or created this fact today. Repeating a
# fact within one day (typically one agent in one session) is not independent
# evidence and must not promote it.
def _restated_today(db, fact_id, origin):
    row = db.execute(
        "SELECT 1 FROM fact_events WHERE fact_id = ? AND substr(at, 1, 10) = ? AND detail LIKE ? LIMIT 1",
        (fact_id, now_iso()[:10], f"%by {origin}"),
    ).fetchone()
    return row is not None


# Body of `remember`, run inside the caller's transaction. Returns
# (fact_id, action, similar).
def _remember_in(db, text, digest, vector, category, scope, origin, status, threshold, promote_at, dimensions):
    existing = db.execute(
        "SELECT * FROM facts WHERE hash = ? AND scope = ? AND status IN ('active', 'candidate')",
        (digest, scope),
    ).fetchone()
    if existing is not None:
        evidence = existing["evidence"]
        if not _restated_today(db, existing["id"], origin):
            evidence += 1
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
        return existing["id"], action, []
    similar = []
    for row, score in _similar(_live_rows(db, scope), vector, dimensions):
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
    return row["id"], "created", similar


# Validate and embed a fact outside any transaction (embedding is slow).
# Returns the arguments `_remember_in` needs.
def _prepare_fact(embedder, config, text, category, scope, origin, status):
    if status not in LIVE_STATUSES:
        raise FactError("status must be 'active' or 'candidate'")
    text = _clean(text)
    scope = (scope or "global").strip() or "global"
    vector = embedder.embed_documents([text])[0]
    return (text, fact_hash(text), vector, category, scope, origin, status,
            float(config["memory"]["near_duplicate"]), int(config["memory"]["promote_evidence"]),
            embedder.dimensions)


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
    prepared = _prepare_fact(embedder, config, text, category, scope, origin, status)
    fact_id, action, similar = run_in_transaction(db, _remember_in, *prepared)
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


# List facts, newest first, optionally filtered by status, category and a
# piece of text. The text filter uses instr() rather than LIKE, so "%" and "_"
# in it are matched literally; SQLite's lower() folds ASCII letters only.
def list_facts(db, status=None, category=None, limit=100, text=None):
    query = "SELECT * FROM facts WHERE 1 = 1"
    params = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if category:
        query += " AND category = ?"
        params.append(category)
    if text:
        query += " AND instr(lower(text), lower(?)) > 0"
        params.append(text)
    query += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    params.append(int(limit))
    result = []
    for row in db.execute(query, params):
        result.append(_fact_dict(row))
    return result


# Confirm a candidate (it becomes active). Confirming an active fact is a no-op.
def confirm(db, fact_id, origin="user"):
    # Confirm a candidate fact.
    def work(db):
        row = _get(db, fact_id)
        if row["status"] == "active":
            return
        if row["status"] != "candidate":
            raise FactError(f"fact {fact_id} is {row['status']} and cannot be confirmed")
        db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        _event(db, fact_id, "confirmed", f"by {origin}")

    run_in_transaction(db, work)
    return _fact_dict(_get(db, fact_id))


# Withdraw a fact without replacement.
def retire(db, fact_id, reason="", origin="user"):
    # Retire a fact.
    def work(db):
        row = _get(db, fact_id)
        if row["status"] not in LIVE_STATUSES:
            raise FactError(f"fact {fact_id} is already {row['status']}")
        db.execute("UPDATE facts SET status = 'retired', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        _event(db, fact_id, "retired", f"by {origin}: {reason}".strip())

    run_in_transaction(db, work)
    return _fact_dict(_get(db, fact_id))


# Replace a fact with a corrected one. The new fact is active, inherits the
# category and scope, and the old one points to it through superseded_by.
def supersede(db, embedder, config, fact_id, new_text, origin="user"):
    old = _get(db, fact_id)
    prepared = _prepare_fact(embedder, config, new_text, old["category"], old["scope"], origin, "active")

    # One transaction: the replacement and the retirement of the old fact
    # commit together, after re-checking the old fact is still live.
    def work(db):
        current = _get(db, fact_id)
        if current["status"] not in LIVE_STATUSES:
            raise FactError(f"fact {fact_id} is {current['status']} and cannot be superseded")
        new_id, action, similar = _remember_in(db, *prepared)
        if new_id != fact_id:
            db.execute(
                "UPDATE facts SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ?",
                (new_id, now_iso(), fact_id),
            )
            _event(db, fact_id, "superseded", f"by fact {new_id} ({origin})")
        return new_id, action, similar

    new_id, action, similar = run_in_transaction(db, work)
    result = {"fact": _fact_dict(_get(db, new_id)), "action": action, "similar": similar}
    if new_id != fact_id:
        result["superseded"] = _fact_dict(_get(db, fact_id))
    return result


# Event history of one fact, oldest first.
def history(db, fact_id):
    _get(db, fact_id)
    events = []
    for row in db.execute("SELECT event, detail, at FROM fact_events WHERE fact_id = ? ORDER BY id", (fact_id,)):
        events.append({"event": row["event"], "detail": row["detail"], "at": row["at"]})
    return events


# Nightly consolidation ("dreaming"), deterministic and LLM-free:
# 1. candidates with enough independent evidence become active;
# 2. candidates resembling an active fact, and pairs of similar active facts,
#    are reported as possible duplicates or contradictions to resolve with
#    `confirm`, `retire` or `supersede`. Nothing is merged on similarity.
# Returns a report dict; only step 1 changes data.
def dream(db, config, dimensions):
    threshold = float(config["memory"]["near_duplicate"])
    promote_at = int(config["memory"]["promote_evidence"])
    report = {"promoted": [], "review": []}

    # Promote eligible candidate facts.
    def work(db):
        rows = db.execute(
            "SELECT * FROM facts WHERE status = 'candidate' AND evidence >= ?", (promote_at,)
        ).fetchall()
        for row in rows:
            db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), row["id"]))
            _event(db, row["id"], "promoted", f"evidence {row['evidence']} >= {promote_at}")
            report["promoted"].append(row["id"])

    run_in_transaction(db, work)

    active = db.execute("SELECT * FROM facts WHERE status = 'active' ORDER BY id").fetchall()
    candidates = db.execute("SELECT * FROM facts WHERE status = 'candidate' ORDER BY id").fetchall()
    for row in candidates:
        _report_similar(report, row, active, threshold, dimensions, "candidate resembles active fact")
    for index, row in enumerate(active):
        _report_similar(report, row, active[index + 1:], threshold, dimensions, "similar active facts")
    return report


# Append to the review list every fact in `others` (same scope) at least
# `threshold` similar to `row`.
def _report_similar(report, row, others, threshold, dimensions, reason):
    vector = np.frombuffer(row["vector"], dtype=np.float32, count=dimensions)
    for other, score in _similar(others, vector, dimensions):
        if score < threshold:
            break
        if other["scope"] != row["scope"]:
            continue
        report["review"].append({"facts": [row["id"], other["id"]], "score": round(score, 4), "reason": reason})
