"""Conflict classification with the local model (issue #12, ADR 11 and 12).

The deterministic rules (conflicts.py) run first and need no model. At night,
when `[llm] conflicts` is on, the model helps in two places:

1. it gives a second opinion on the open proposals about two facts. Only the
   suggestion and a note change: the proposal stays open and the facts stay
   contested until a person decides;
2. it reads pairs of similar facts that the rules found nothing about, and
   opens a proposal when it finds them incompatible.

It never changes a fact. For each pair it answers two narrow questions, and the
second is asked twice with the facts swapped: small models often answer by
position, and their own confidence numbers mean little, so an answer counts
only when both orders agree.
"""

import json

from . import conflicts, resolution
from .llm import BadAnswer
from .nightshift import ShiftOver
from .store import facts, proposals
from .store.db import get_meta, run_in_transaction, set_meta
from .text import normalize

# Version of the questions, recorded on every result.
PROCESS = "classifier-2"
# Where the work arrived: {"event", "done", "proposal"}, see `_position`.
POSITION = "dream_classifier"
# Similar facts read for each changed fact, most similar first.
PAIRS_PER_FACT = 5

SAME_THING = {
    "type": "object", "required": ["answer"],
    "properties": {"answer": {"type": "string", "enum": ["yes", "no", "unsure"]}},
}
RELATION = {
    "type": "object", "required": ["words_1", "words_2", "answer"],
    "properties": {
        "words_1": {"type": "string", "minLength": 1, "maxLength": 200},
        "words_2": {"type": "string", "minLength": 1, "maxLength": 200},
        "answer": {"type": "string", "enum": ["same", "compatible", "incompatible", "unsure"]},
    },
}

# What each verdict suggests for an open proposal; "incompatible" and "unsure"
# leave the suggestion of the rules.
SUGGESTIONS = {"different": "keep-both", "compatible": "keep-both", "same": "duplicate"}
NOTES = {
    "different": "the facts are about different things",
    "compatible": "both facts can be true at the same time",
    "same": "the facts say the same thing",
    "incompatible": "the facts cannot both be true at the same time",
    "unsure": "no clear answer",
}


# The two statements as data, one per line. They are quoted as JSON so that
# nothing in them reads as part of the instructions.
def _statements(first, second):
    lines = []
    for number, fact in ((1, first), (2, second)):
        lines.append(f"Statement {number}: {json.dumps(fact['text'], ensure_ascii=False)}")
    return "\n".join(lines)


# Asks about the attribute and says that values may differ: small models read
# two values of one attribute as two different things, which hides the conflict.
def _same_thing_prompt(first, second):
    return ("Two statements from a personal memory, in Italian or English.\n" + _statements(first, second) +
            "\nDo they speak about the same attribute of the same thing, even if the values differ? "
            "For example, \"the car is red\" and \"the car is blue\" give two values of one attribute, the "
            "colour of the car: \"yes\". Answer \"no\" only when the thing, the project or the attribute is "
            "another one. Answer \"unsure\" when you cannot tell.")


def _relation_prompt(first, second):
    return ("Two statements from a personal memory, in Italian or English.\n" + _statements(first, second) +
            "\nFirst copy into words_1 the exact words of statement 1 that matter for the comparison, and into "
            "words_2 those of statement 2. Then answer:\n"
            "- \"same\": they say the same thing in other words\n"
            "- \"compatible\": they say different things that can both be true at the same time\n"
            "- \"incompatible\": they cannot both be true at the same time\n"
            "- \"unsure\": you cannot tell")


# One relation question. The quoted words must really be in the statements:
# otherwise the model was not reading them.
def _relation(shift, first, second):
    answer = shift.ask(_relation_prompt(first, second), RELATION)
    for key, fact in (("words_1", first), ("words_2", second)):
        words = normalize(answer[key]).casefold()
        if not words or words not in normalize(fact["text"]).casefold():
            raise BadAnswer(f"{key} is not a quotation of the statement")
    return answer["answer"]


# The verdict of the model on two facts: a key of NOTES.
def judge(shift, first, second):
    if shift.ask(_same_thing_prompt(first, second), SAME_THING)["answer"] == "no":
        return "different"
    answer = _relation(shift, first, second)
    if answer == "unsure" or _relation(shift, second, first) != answer:
        return "unsure"
    return answer


# Newest ids now: facts and proposals up to here are not the model's business.
def _latest(db):
    event = db.execute("SELECT COALESCE(MAX(id), 0) FROM fact_events").fetchone()[0]
    proposal = db.execute("SELECT COALESCE(MAX(id), 0) FROM proposals").fetchone()[0]
    return {"event": event, "done": [], "proposal": proposal}


# Take note of where memory is while the classifier is off, so that turning it
# on starts from there: ADR 12 excludes an automatic backfill.
def skip(db):
    run_in_transaction(db, _save, _latest(db))


# Where the work arrived. `event` is the last fact event whose pairs were all
# read, `done` the facts already compared with the next one, and `proposal` the
# last proposal judged.
def _position(db):
    stored = get_meta(db, POSITION)
    return _latest(db) if stored is None else json.loads(stored)


def _save(db, position):
    set_meta(db, POSITION, json.dumps(position))


# Do as much work as the shift allows and return what was done:
# {"judged", "proposed" (proposal ids), "failed" (questions without a usable
# answer), "stopped" ("" or the reason)}. An answer and the new position commit
# together, so an interruption loses at most the pair being read.
def run(db, config, dimensions, shift):
    outcome = {"judged": [], "proposed": [], "failed": 0, "stopped": ""}
    position = _position(db)
    run_in_transaction(db, _save, position)
    try:
        _judge_proposals(db, shift, position, outcome)
        _read_new_pairs(db, config, dimensions, shift, position, outcome)
    except ShiftOver as over:
        outcome["stopped"] = str(over)
    return outcome


# Ask for a verdict; a useless answer counts as "no verdict" (None), which
# leaves the result of the rules as it is.
def _verdict(shift, first, second, outcome):
    try:
        return judge(shift, first, second)
    except BadAnswer:
        outcome["failed"] += 1
        return None


# Part 1: a second opinion on the open proposals about two facts.
def _judge_proposals(db, shift, position, outcome):
    for proposal in proposals.select(db):
        if proposal["id"] <= position["proposal"] or proposal["model"]:
            continue
        if proposal["fact_id"] is not None and proposal["other_id"] is not None:
            older = facts.fact_dict(facts.get(db, proposal["fact_id"]))
            newer = facts.fact_dict(facts.get(db, proposal["other_id"]))
            verdict = _verdict(shift, older, newer, outcome)
            if verdict is not None:
                run_in_transaction(db, proposals.add_opinion, proposal["id"], shift.model.name,
                                   f"{NOTES[verdict]} ({PROCESS})", SUGGESTIONS.get(verdict))
                outcome["judged"].append(proposal["id"])
        position["proposal"] = proposal["id"]
        run_in_transaction(db, _save, position)


# Part 2: pairs of similar facts without a proposal, for facts that changed.
def _read_new_pairs(db, config, dimensions, shift, position, outcome):
    changed = db.execute(
        "SELECT fact_id, MAX(id) AS last_event FROM fact_events WHERE id > ? GROUP BY fact_id ORDER BY last_event",
        (position["event"],),
    ).fetchall()
    finished = set()  # facts whose pairs were all read in this run
    for row in changed:
        for other_id in _candidates(db, config, dimensions, row["fact_id"]):
            if other_id in position["done"] or other_id in finished:
                continue
            pair = resolution.load_pair(db, row["fact_id"], other_id)
            verdict = _verdict(shift, pair[0], pair[1], outcome)
            position["done"].append(other_id)
            proposal_id = run_in_transaction(db, _record_pair, pair, verdict, shift.model.name, position)
            if proposal_id is not None:
                outcome["proposed"].append(proposal_id)
        position["event"] = row["last_event"]
        position["done"] = []
        finished.add(row["fact_id"])
        run_in_transaction(db, _save, position)


# Live facts of the same scope worth reading next to `fact_id`: similar
# enough, periods that may overlap, and no proposal about the pair yet.
def _candidates(db, config, dimensions, fact_id):
    row = facts.get(db, fact_id)
    if row["status"] not in facts.LIVE_STATUSES:
        return []
    others = []
    for other in facts.live_rows(db, row["scope"]):
        if other["id"] != fact_id and other["scope"] == row["scope"]:
            others.append(other)
    chosen = []
    for other, score in facts.similar(others, facts.vector_of(row, dimensions), dimensions):
        if score < float(config["llm"]["conflict_similarity"]) or len(chosen) >= PAIRS_PER_FACT:
            break
        if conflicts.comparable(row, other) and not proposals.exists(db, proposals.pair_key(fact_id, other["id"])):
            chosen.append(other["id"])
    return chosen


# Store the result for one pair with the new position. Returns the id of the
# proposal opened, or None. The automatic rule is never applied to a pair that
# only a model found.
def _record_pair(db, pair, verdict, model, position):
    _save(db, position)
    if verdict not in ("incompatible", "same"):
        return None
    # The model took its time: either fact may have been closed meanwhile.
    for fact in pair:
        if facts.get(db, fact["id"])["status"] not in facts.LIVE_STATUSES:
            return None
    finding = conflicts.describe(pair[0], pair[1], verdict == "same")
    return proposals.add(
        db, proposals.pair_key(pair[0]["id"], pair[1]["id"]), finding["kind"], PROCESS,
        fact_id=finding["older"]["id"], other_id=finding["newer"]["id"], resolution=finding["resolution"],
        reason=f"{NOTES[verdict]}, according to the model; {finding['reason']}",
        evidence=resolution.evidence(finding["older"], finding["newer"]), model=model,
    )
