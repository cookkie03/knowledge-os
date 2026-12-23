"""Knowledge pages: what is known in one scope, computed on each read (ADR 22).

There is one page for the user (scope `global`) and one for each project folder
that has facts. Nothing is stored and no model is used: a page is the facts,
their conflicts and their sources, put in order. A past page is rebuilt from the
history (`fact_events`, `proposals`, `fact_sources`), which is never deleted.

Everything here only reads.
"""

import json

from . import memory
from .store import fact_sources, facts, proposals
from .text import now_iso, preview

GLOBAL = "global"
# Sections in this order; categories not listed follow in alphabetical order.
CATEGORY_ORDER = ["decision", "rule", "preference", "habit", "profile", "experience"]
# What the MCP tool returns at most; the command line shows everything.
MCP_FACTS = 50
MCP_SOURCES = 2
MCP_CHANGES = 50
QUOTE_CHARS = 300


# One spelling for each scope: "/work/alpha/" and "/work/alpha" are one page.
def _clean(scope):
    scope = (scope or GLOBAL).strip() or GLOBAL
    return scope.rstrip("/") or scope


# True when a fact belongs on the page of `scope` (already cleaned): the facts
# of that folder and of the folders above it. Global facts are only on the
# global page.
def _belongs(fact_scope, scope):
    fact_scope = _clean(fact_scope)
    if fact_scope == scope:
        return True
    return GLOBAL not in (fact_scope, scope) and facts.scope_applies(fact_scope, scope)


# The conflicts open at a past moment, in the form `proposals.open_conflicts`
# gives those of today. `live` maps the id of each fact believed then to it.
def _add_past_conflicts(db, live, moment):
    for fact in live.values():
        fact["conflicts"] = []
    for proposal in proposals.select(db, status=None):
        if proposal["kind"] not in proposals.CONTESTING_KINDS or proposal["created_at"] > moment:
            continue
        if proposal["decided_at"] and proposal["decided_at"] <= moment:
            continue
        pair = [live.get(proposal["fact_id"]), live.get(proposal["other_id"])]
        if None in pair:
            continue
        for mine, other in (pair, reversed(pair)):
            shown = {key: value for key, value in other.items() if key not in ("conflicts", "contested")}
            mine["conflicts"].append({"proposal": proposal["id"], "kind": proposal["kind"],
                                      "reason": proposal["reason"], "fact": shown})
    for fact in live.values():
        fact["contested"] = bool(fact["conflicts"])


# Every fact believed now, or at the end of the day `at`, whatever its scope.
def _believed(db, at):
    if at is None:
        found = []
        for status in facts.LIVE_STATUSES:
            found.extend(memory.list_facts(db, status=status, limit=-1))
        return found
    found = memory.believed_on(db, at, limit=-1)
    for fact in found:
        fact["applies_now"] = facts.holds_on(fact["valid_from"], fact["valid_to"], at)
    _add_past_conflicts(db, {fact["id"]: fact for fact in found}, memory.end_of_day(at))
    return found


# The scopes that have facts, with how many: the user's page first.
def _scopes(believed):
    counts = {}
    for fact in believed:
        scope = _clean(fact["scope"])
        counts[scope] = counts.get(scope, 0) + 1
    names = sorted(counts, key=lambda name: (name != GLOBAL, name))
    return [{"scope": name, "facts": counts[name]} for name in names]


# The pages that exist: [{"scope", "facts"}].
def list_pages(db, at=None):
    _check_days(at, None)
    return _scopes(_believed(db, at))


# A day must be written as YYYY-MM-DD and cannot be in the future; `since` cannot
# come after the day of the page.
def _check_days(at, since):
    today = now_iso()
    for name, day in (("at", at), ("since", since)):
        # The start of the local day, not its end, so that today is accepted.
        if day is not None and memory.end_of_day(day, days_before=1) > today:
            raise ValueError(f"{name} {day} is in the future")
    if since and at and since > at:
        raise ValueError(f"since {since} is after the day of the page, {at}")


# One change to the facts of a page.
def _change(when, kind, row, **more):
    return dict({"at": when, "change": kind, "fact_id": row["id"], "text": row["text"]}, **more)


# What a fact event means to a reader, or None when it changes nothing on the
# page. A restatement is seen through the source it adds.
def _event_change(event, row, texts, merged):
    name = event["event"]
    if name == "created":
        return _change(event["at"], "added", row)
    if name in ("confirmed", "promoted"):
        return _change(event["at"], "confirmed", row, detail=event["detail"])
    if name == "retired":
        return _change(event["at"], "withdrawn", row, detail=event["detail"])
    if name == "superseded":
        other = row["superseded_by"]
        kind = "merged" if (row["id"], other) in merged else "replaced"
        return _change(event["at"], kind, row, other_id=other, other_text=texts.get(other, ""))
    if name == "dated":
        detail = json.loads(event["detail"])
        return _change(event["at"], "dated", row, valid_from=detail["valid_from"][1], valid_to=detail["valid_to"][1])
    return None


# Every change to the facts of `scope` up to `until`, newest first. Facts no
# longer live are included, because their end is one of the changes.
def _history(db, scope, until):
    rows, texts = {}, {}
    for row in db.execute("SELECT id, text, scope, superseded_by FROM facts"):
        texts[row["id"]] = row["text"]
        if _belongs(row["scope"], scope):
            rows[row["id"]] = row
    found = proposals.select(db, status=None)
    # Merging a duplicate also ends as "superseded"; only the decision tells.
    merged = set()
    for proposal in found:
        if proposal["status"] == proposals.ACCEPTED and proposal["decision"] == "duplicate":
            merged.add((proposal["other_id"], proposal["fact_id"]))

    changes = []
    for event in db.execute("SELECT * FROM fact_events WHERE at <= ? ORDER BY id", (until,)):
        if event["fact_id"] in rows:
            change = _event_change(event, rows[event["fact_id"]], texts, merged)
            if change is not None:
                changes.append(change)
    for source in db.execute("SELECT * FROM fact_sources WHERE recorded_at <= ? ORDER BY id", (until,)):
        if source["fact_id"] in rows:
            changes.append(_change(source["recorded_at"], "source added", rows[source["fact_id"]],
                                   title=source["title"], quote=preview(source["quote"], QUOTE_CHARS)))
    for proposal in found:
        if proposal["kind"] not in proposals.CONTESTING_KINDS or proposal["fact_id"] not in rows:
            continue
        other = {"other_id": proposal["other_id"], "other_text": texts.get(proposal["other_id"], ""),
                 "proposal": proposal["id"]}
        row = rows[proposal["fact_id"]]
        if proposal["created_at"] <= until:
            changes.append(_change(proposal["created_at"], "conflict opened", row, detail=proposal["reason"], **other))
        if proposal["decided_at"] and proposal["decided_at"] <= until:
            detail = f"{proposal['status']}: {proposal['decision']}".rstrip(": ")
            changes.append(_change(proposal["decided_at"], "conflict closed", row, detail=detail, **other))
    changes.sort(key=lambda change: change["at"], reverse=True)
    return changes


# The part of the page a fact goes to. Doubt comes first, so a contested fact is
# never shown as certain.
def _part(fact):
    if fact["contested"]:
        return "contested"
    if not fact["applies_now"]:
        return "not_in_force"
    if fact["status"] == "candidate":
        return "candidates"
    return "sections"


# Where a category comes among the sections.
def _category_place(category):
    if category in CATEGORY_ORDER:
        return (CATEGORY_ORDER.index(category), "")
    return (len(CATEGORY_ORDER), category)


# The page of a scope, today or at the end of the day `at`; with `since`, also
# what changed after that day. The limits are None for everything. When facts must
# be left out, contested ones are kept first, then what holds for certain.
def build(db, scope=GLOBAL, at=None, since=None, max_facts=None, max_sources=fact_sources.MAX_LISTED,
          max_changes=None):
    scope = _clean(scope)
    _check_days(at, since)
    believed = _believed(db, at)
    until = now_iso() if at is None else memory.end_of_day(at)

    parts = {"contested": [], "sections": [], "candidates": [], "not_in_force": []}
    mine = [fact for fact in believed if _belongs(fact["scope"], scope)]
    mine.sort(key=lambda fact: (fact["created_at"], fact["id"]), reverse=True)
    for fact in mine:
        parts[_part(fact)].append(fact)
    room = len(mine) if max_facts is None else max_facts
    for name, members in parts.items():
        parts[name] = members[:room]
        room -= len(parts[name])
    kept = [fact for members in parts.values() for fact in members]
    fact_sources.attach(db, kept, limit=max_sources, until=until, check=at is None)

    by_category = {}
    for fact in parts["sections"]:
        by_category.setdefault(fact["category"], []).append(fact)
    sections = []
    for category in sorted(by_category, key=_category_place):
        sections.append({"category": category, "facts": by_category[category]})

    history = _history(db, scope, until)
    page = {
        "scope": scope, "at": at, "last_change": history[0]["at"] if history else None, "sections": sections,
        "contested": parts["contested"], "candidates": parts["candidates"], "not_in_force": parts["not_in_force"],
        "omitted": {"facts": len(mine) - len(kept), "changes": 0},
        "other_pages": [entry for entry in _scopes(believed) if entry["scope"] != scope],
    }
    if since is not None:
        after = memory.end_of_day(since)
        changes = [change for change in history if change["at"] > after]
        page["changes"] = changes[:max_changes]
        page["omitted"]["changes"] = len(changes) - len(page["changes"])
    return page
