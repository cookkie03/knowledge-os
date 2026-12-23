"""Agent memory: facts with a lifecycle and a preserved history.

A *fact* is a short statement worth remembering across sessions ("the user
prefers uv over pip", "project X deploys with systemd"). Facts differ from
chunks: they are written on purpose, by the user or by an agent, and they
change over time. Lifecycle (issues #3 and #8):

- ``candidate``: stated by an agent without confirmation. Visible in recall
  but flagged. Promoted to ``active`` when it is confirmed, when the user
  states it, or when independent restatements (on different days) bring its
  ``evidence`` to ``memory.promote_evidence``;
- ``active``: trusted;
- ``superseded``: replaced by a newer fact (``superseded_by`` points to it);
- ``retired``: withdrawn without replacement.

A fact may also say from when to when it holds in the world (validity.py).
A new fact that conflicts with a live one opens a proposal at once, and both
are *contested* until somebody decides (ADR 11, resolution.py, review.py).

Nothing is ever deleted: every transition is appended to ``fact_events``, so
the history of what was believed and when stays inspectable.
"""

import datetime

import numpy as np

from . import resolution, validity
from .scrub import scrub
from .store import facts
from .store.db import run_in_transaction
from .store.facts import LIVE_STATUSES, FactError, known_at, scope_applies
from .text import content_hash, now_iso

# known_at and scope_applies are part of this module's interface too.
__all__ = ["FactError", "believed_on", "confirm", "conflict_note", "end_of_day", "fact_hash", "history", "known_at", "list_facts",
           "prepare_fact", "recall", "remember", "remember_and_compare", "retire", "scope_applies", "supersede"]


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


# Fact dicts by id, with their open conflicts.
def _load(db, fact_ids):
    result = []
    for fact_id in fact_ids:
        result.append(facts.fact_dict(facts.get(db, fact_id)))
    return facts.add_conflicts(db, result)


# True when `origin` already restated or created this fact today. Repeating a
# fact within one day (typically one agent in one session) is not independent
# evidence and must not promote it.
def _restated_today(db, fact_id, origin):
    row = db.execute(
        "SELECT 1 FROM fact_events WHERE fact_id = ? AND substr(at, 1, 10) = ? AND detail LIKE ? LIMIT 1",
        (fact_id, now_iso()[:10], f"%by {origin}"),
    ).fetchone()
    return row is not None


# The live fact that says the same thing in the same scope, or None. A
# statement about a separate period ("again since 2026") is another fact.
def _same_statement(db, new):
    for row in db.execute(
        "SELECT * FROM facts WHERE hash = ? AND scope = ? AND status IN ('active', 'candidate') ORDER BY id",
        (new["hash"], new["scope"]),
    ):
        if not validity.disjoint(row, new):
            return row
    return None


# Restate a live fact: count independent evidence, promote it when that is
# enough or the statement is confirmed, and fill in dates it did not have.
def _reinforce(db, existing, new):
    fact_id = existing["id"]
    evidence = existing["evidence"]
    if not _restated_today(db, fact_id, new["origin"]):
        evidence += 1
    status = existing["status"]
    action = "reinforced"
    if status == "candidate" and (new["status"] == "active" or evidence >= new["promote_at"]):
        status = "active"
        action = "promoted"
    db.execute("UPDATE facts SET evidence = ?, status = ?, updated_at = ? WHERE id = ?",
               (evidence, status, now_iso(), fact_id))
    how = facts.CONFIRMED_RESTATEMENT if new["status"] == "active" else "restated"
    facts.event(db, fact_id, action, f"{how} by {new['origin']}")
    if new["status"] == "active":
        _fill_dates(db, existing, new)
        resolution.reconsider_fact(db, fact_id)
    return action


# Take over dates the stored fact lacks. A date it already has is never
# overwritten: a different one is a correction, made with `kos review` or
# `supersede`. Dates that would not form a period are ignored.
def _fill_dates(db, existing, new):
    start = existing["valid_from"] or new["valid_from"]
    stop = existing["valid_to"] or new["valid_to"]
    if start and stop and start >= stop:
        return
    facts.set_period(db, existing["id"], start, stop, new["origin"])


# Body of `remember`, run inside the caller's transaction. Returns
# (fact_id, action, similar), where similar is a list of fact dicts.
def _remember_in(db, new):
    existing = _same_statement(db, new)
    if existing is not None:
        return existing["id"], _reinforce(db, existing, new), []
    similar = []
    for row, score in facts.similar(facts.live_rows(db, new["scope"]), new["vector"], new["dimensions"]):
        if score < new["threshold"]:
            break
        similar.append(facts.fact_dict(row, score))
    stamp = now_iso()
    row = db.execute(
        """
        INSERT INTO facts (text, hash, category, scope, status, origin, evidence, created_at,
                           updated_at, vector, valid_from, valid_to)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?) RETURNING id
        """,
        (new["text"], new["hash"], new["category"], new["scope"], new["status"], new["origin"], stamp, stamp,
         np.asarray(new["vector"], dtype=np.float32).tobytes(), new["valid_from"], new["valid_to"]),
    ).fetchone()
    facts.event(db, row["id"], "created", f"{new['status']} by {new['origin']}")
    return row["id"], "created", similar


# `_remember_in` plus the search for conflicts of a new fact. Runs inside the
# caller's transaction, with the result of `prepare_fact`. Returns
# (fact_id, action, similar, ids of the facts replaced).
def remember_and_compare(db, new):
    fact_id, action, similar = _remember_in(db, new)
    outcome = {"proposed": [], "replaced": []}
    if action == "created":
        outcome = resolution.detect(db, fact_id, new["threshold"], new["dimensions"])
    return fact_id, action, similar, outcome["replaced"]


# Validate and embed a fact outside any transaction (embedding is slow).
# Dates given by the caller win over dates written in the text ("... since
# 2026-05-01"). Returns the dict `_remember_in` needs.
def prepare_fact(embedder, config, text, category, scope, origin, status, valid_from=None, valid_to=None):
    if status not in LIVE_STATUSES:
        raise FactError("status must be 'active' or 'candidate'")
    text = _clean(text)
    written = validity.from_text(text)
    valid_from = validity.parse_day(valid_from) or written["valid_from"]
    valid_to = validity.parse_day(valid_to) or written["valid_to"]
    validity.check_period(valid_from, valid_to)
    return {
        "text": text, "hash": fact_hash(text), "vector": embedder.embed_documents([text])[0],
        "category": category or "general", "scope": (scope or "global").strip() or "global",
        "origin": origin, "status": status, "valid_from": valid_from, "valid_to": valid_to,
        "threshold": float(config["memory"]["near_duplicate"]),
        "promote_at": int(config["memory"]["promote_evidence"]), "dimensions": embedder.dimensions,
    }


# Remember a fact.
#
# `status` is "active" for statements the user made or explicitly confirmed,
# "candidate" for an agent's own inference. Re-stating a live fact (same
# normalized text and scope) reinforces it instead of duplicating it.
# `valid_from` / `valid_to` say when the statement holds in the world; without
# them, dates written in the text are used, and otherwise they stay unknown.
# Returns {"fact", "action" ("created" | "reinforced" | "promoted"), "similar",
# "replaced"}: "similar" lists live facts that look like near-duplicates or
# contradictions, the fact's own "conflicts" those already waiting for review,
# and "replaced" the facts the automatic rule superseded.
def remember(db, embedder, config, text, category="general", scope="global", origin="user",
             status="active", valid_from=None, valid_to=None):
    new = prepare_fact(embedder, config, text, category, scope, origin, status, valid_from, valid_to)
    fact_id, action, similar, replaced = run_in_transaction(db, remember_and_compare, new)
    return {"fact": _load(db, [fact_id])[0], "action": action, "similar": similar, "replaced": _load(db, replaced)}


# Recall live facts relevant to a query, best first. Candidates are included
# by default and marked by their status so the caller can weigh them. A
# contested fact carries the facts it conflicts with.
def recall(db, embedder, query, k=5, scope=None, include_candidates=True, min_score=0.0):
    query = (query or "").strip()
    if not query:
        return []
    vector = embedder.embed_query(query)
    result = []
    for row, score in facts.similar(facts.live_rows(db, scope, include_candidates), vector, embedder.dimensions):
        if score < min_score or len(result) >= k:
            break
        result.append(facts.fact_dict(row, score))
    return facts.add_conflicts(db, result)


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
        result.append(facts.fact_dict(row))
    return facts.add_conflicts(db, result)


# The last second of a day (YYYY-MM-DD, in local time), or of an earlier one, as
# a UTC timestamp like those of the events. Raises ValueError for a bad date.
def end_of_day(day, days_before=0):
    try:
        end = datetime.datetime.strptime(day, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        end -= datetime.timedelta(days=days_before)
        return end.astimezone(datetime.UTC).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        raise ValueError(f"{day!r} is not a date; use YYYY-MM-DD") from None


# What Knowledge OS believed at the end of a past day (YYYY-MM-DD, in local
# time), newest first: the facts live then, with the status and dates they had.
# This is record time, not validity: a fact recorded later is absent even if it
# already held. Raises ValueError for a bad date or a status that is not live.
def believed_on(db, day, status=None, category=None, limit=100):
    last_second = end_of_day(day)
    if status and status not in LIVE_STATUSES:
        raise ValueError(f"a past day shows only the facts live then; status can be {' or '.join(LIVE_STATUSES)}")
    result = []
    for fact in reversed(known_at(db, last_second)):
        if (not status or fact["status"] == status) and (not category or fact["category"] == category):
            result.append(fact)
    return result if limit < 0 else result[:limit]


# Confirm a candidate (it becomes active). Confirming an active fact is a no-op.
def confirm(db, fact_id, origin="user"):
    # Confirm a candidate fact, then see whether its conflicts are now settled.
    def work(db):
        row = facts.get(db, fact_id)
        if row["status"] == "active":
            return
        if row["status"] != "candidate":
            raise FactError(f"fact {fact_id} is {row['status']} and cannot be confirmed")
        db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        facts.event(db, fact_id, "confirmed", f"by {origin}")
        resolution.reconsider_fact(db, fact_id)

    run_in_transaction(db, work)
    return _load(db, [fact_id])[0]


# Withdraw a fact without replacement.
def retire(db, fact_id, reason="", origin="user"):
    run_in_transaction(db, facts.mark_retired, fact_id, origin, reason)
    return _load(db, [fact_id])[0]


# Replace a fact with a corrected one. The new fact is active, inherits the
# category and scope, and the old one points to it through superseded_by.
def supersede(db, embedder, config, fact_id, new_text, origin="user"):
    old = facts.get(db, fact_id)
    new = prepare_fact(embedder, config, new_text, old["category"], old["scope"], origin, "active")

    # One transaction: the replacement and the retirement of the old fact
    # commit together, after re-checking the old fact is still live. The old
    # fact is closed first, so it is not reported as a conflict of the new one.
    def work(db):
        current = facts.get(db, fact_id)
        if current["status"] not in LIVE_STATUSES:
            raise FactError(f"fact {fact_id} is {current['status']} and cannot be superseded")
        new_id, action, similar = _remember_in(db, new)
        if new_id != fact_id:
            facts.mark_superseded(db, fact_id, new_id, origin)
        if action == "created":
            resolution.detect(db, new_id, new["threshold"], new["dimensions"])
        return new_id, action, similar

    new_id, action, similar = run_in_transaction(db, work)
    result = {"fact": _load(db, [new_id])[0], "action": action, "similar": similar}
    if new_id != fact_id:
        result["superseded"] = _load(db, [fact_id])[0]
    return result


# Event history of one fact, oldest first.
def history(db, fact_id):
    facts.get(db, fact_id)
    events = []
    for row in db.execute("SELECT event, detail, at FROM fact_events WHERE fact_id = ? ORDER BY id", (fact_id,)):
        events.append({"event": row["event"], "detail": row["detail"], "at": row["at"]})
    return events


# The status of open conflicts for display: "" or a short sentence naming the
# facts on the other side. Used where only one line per fact is shown.
def conflict_note(fact):
    if not fact.get("conflicts"):
        return ""
    others = []
    for conflict in fact["conflicts"]:
        other = conflict["fact"]
        since = f", valid from {other['valid_from']}" if other["valid_from"] else ""
        others.append(f"fact {other['id']} \"{other['text']}\" (from {other['origin']}, "
                      f"recorded {other['created_at'][:10]}{since})")
    return "contested by " + " and ".join(others)
