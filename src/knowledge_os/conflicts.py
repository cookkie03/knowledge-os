"""Deterministic comparison of two facts: do they conflict, and how (ADR 11).

Pure functions, no database and no model. `compare` decides whether a pair
needs a proposal, of which kind, and whether the automatic-supersession rule
holds. The rules prefer "ask for review" to a guess: embedding similarity finds
pairs worth looking at but cannot tell a new value from another subject or from
a negation (ADR 11), so nothing is ever resolved on similarity alone.
"""

import re

from . import validity
from .text import normalize

CONTRADICTION = "contradiction"
UPDATE = "update"
SUPERSESSION = "supersession"
RETRACTION = "retraction"
DUPLICATE = "duplicate"

_ARTICLES = {"the", "a", "an", "il", "lo", "la", "i", "gli", "le", "un", "uno", "una"}
_NEGATIONS = {"not", "no", "never", "cannot", "non", "mai"}
# Words that only accompany a negation ("does not", "no longer", "non ... più").
_NEGATION_HELPERS = {"do", "does", "did", "longer", "anymore", "più"}
_NO_LONGER = {"longer", "anymore", "più"}
_STRIPPED = ".,;:!?()[]{}\"'`"
# "Subject is value", "Subject: value", "Subject = value". Plural verbs are
# left out: "the admins are X" and "the admins are Y" can both be true.
_SUBJECT = re.compile(r"^(.+?)(?:\s+(?:is|è)\s+|:\s+|\s+=\s+)(.+)$")


# Words of a statement, lower case, without punctuation and articles.
def _words(core):
    words = []
    for word in normalize(core).casefold().split():
        word = word.strip(_STRIPPED)
        if word and word not in _ARTICLES:
            words.append(word)
    return words


def _is_negation(word):
    return word in _NEGATIONS or word.endswith("n't")


# The statement without its negation, for "uses tabs" against "does not use
# tabs". A final "s" is dropped so that both verb forms compare equal.
def _without_negation(words):
    kept = []
    for word in words:
        if _is_negation(word) or word in _NEGATION_HELPERS:
            continue
        kept.append(word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return kept


# Split "The API port is 8080" into (["api", "port"], "8080"). None when the
# statement has another form, or a subject of one word: "the user is X" and
# "the user is Y" usually describe two different attributes.
def subject_and_value(core):
    found = _SUBJECT.match(normalize(core).casefold())
    if not found:
        return None
    subject = _words(found.group(1))
    value = " ".join(_words(found.group(2)))
    if len(subject) < 2 or not value or _is_negation(value.split()[0]):
        return None
    return subject, value


# True when two values are the same text apart from their numbers ("8080" and
# "9090", "7 days" and "30 days"). Only then is the pair certainly about the same
# attribute: "the server is offline" does not replace "the server is Debian".
def _same_kind_of_number(first, second):
    if not re.search(r"\d", first) or not re.search(r"\d", second):
        return False
    return re.sub(r"\d+", "0", first) == re.sub(r"\d+", "0", second)


# True when `shorter` appears in `longer` in the same order, and the extra
# words carry neither a negation nor a number.
def _is_refinement(shorter, longer):
    position = 0
    for word in longer:
        if position < len(shorter) and word == shorter[position]:
            position += 1
        elif _is_negation(word) or re.search(r"\d", word):
            return False
    return position == len(shorter)


# The day a fact is known to hold from: its explicit date, else the day it was
# recorded (it was stated as true that day).
def _known_start(fact):
    return fact["valid_from"] or fact["created_at"][:10]


# Build the result of `compare`.
def _finding(older, newer, kind, reason, resolution="", automatic=False):
    return {"older": older, "newer": newer, "kind": kind, "reason": reason, "resolution": resolution,
            "automatic": automatic}


# True when two facts could conflict at all: same scope, and periods that are
# not known to be separate.
def comparable(first, second):
    return first["scope"] == second["scope"] and not validity.disjoint(first, second)


# The finding for a pair that something else (the local model) judged to be in
# conflict, or to be the same statement (`same`). Dates still decide the kind.
def describe(first, second, same):
    if same:
        return _finding(first, second, DUPLICATE, "different wording", "duplicate")
    older, newer = _world_order(first, second)
    return _changed_value(older, newer, True, False, "")


# Two facts ordered by when they started to hold, when both say so; otherwise
# in the given order, which is that of recording.
def _world_order(first, second):
    if first["valid_from"] and second["valid_from"] and second["valid_from"] < first["valid_from"]:
        return second, first
    return first, second


# Compare two live facts, given in the order they were recorded. Each is a dict
# with id, text, scope, status, created_at, valid_from, valid_to and
# `confirmed` (stated or confirmed by the owner, or by an agent for the owner).
# `similar` tells whether their embeddings reach the near-duplicate threshold.
#
# Returns None when the two can simply coexist: different scopes, periods that
# do not overlap, or nothing in common. Otherwise returns a dict with `older`
# and `newer` (in the order of the world when both are dated, not of recording:
# an old export imported today is older), `kind`, `reason`, the suggested
# `resolution` ("" when only a person can choose) and `automatic`.
def compare(first, second, similar, today):
    if not comparable(first, second):
        return None
    older, newer = first, second
    old_core = validity.from_text(first["text"])["core"]
    new_core = validity.from_text(second["text"])["core"]
    old_words = _words(old_core)
    new_words = _words(new_core)

    if old_words == new_words:
        if _dates_differ(first, second):
            return _finding(older, newer, CONTRADICTION, "same statement with different dates of validity "
                            "(a retroactive correction?)", "supersede")
        return _finding(older, newer, DUPLICATE, "same statement in other words", "duplicate")

    old_negated = any(_is_negation(word) for word in old_words)
    new_negated = any(_is_negation(word) for word in new_words)
    if old_negated != new_negated and _without_negation(old_words) == _without_negation(new_words):
        if new_negated and _NO_LONGER & set(new_words):
            return _finding(older, newer, RETRACTION, "the newer fact says the older one no longer holds", "supersede")
        return _finding(older, newer, CONTRADICTION, "one fact is the negation of the other")

    old_split = subject_and_value(old_core)
    new_split = subject_and_value(new_core)
    same_subject = bool(old_split and new_split and old_split[0] == new_split[0])
    if not same_subject and not similar:
        return None
    if _is_refinement(old_words, new_words) or _is_refinement(new_words, old_words):
        return _finding(older, newer, DUPLICATE, "one statement adds detail to the other", "duplicate")

    older, newer = _world_order(first, second)
    return _changed_value(older, newer, same_subject,
                          same_subject and _same_kind_of_number(old_split[1], new_split[1]), today)


# True when both facts give a date and the dates disagree.
def _dates_differ(first, second):
    for key in ("valid_from", "valid_to"):
        if first[key] and second[key] and first[key] != second[key]:
            return True
    return False


# Classify two different statements about (probably) the same thing.
def _changed_value(older, newer, same_subject, same_attribute, today):
    start = newer["valid_from"]
    if start and start > _known_start(older):
        reason = f"the newer value holds from {start}"
        # The automatic rule (ADR 11): same subject and scope, an explicit and
        # later start that has arrived, and a confirmed source. A newer fact
        # that ends again may be a temporary exception, so it is reviewed.
        automatic = bool(same_attribute and newer["confirmed"] and newer["status"] == "active"
                         and start <= today and not newer["valid_to"])
        return _finding(older, newer, UPDATE, reason, "supersede", automatic)
    if start:
        return _finding(older, newer, CONTRADICTION,
                        f"the newer fact says another value already held on {start} (a retroactive correction?)",
                        "supersede" if same_subject else "")
    if same_subject and newer["confirmed"] and newer["created_at"][:10] > _known_start(older):
        return _finding(older, newer, SUPERSESSION,
                        "a later confirmed statement gives another value, without saying since when", "supersede")
    return _finding(older, newer, CONTRADICTION, "different statements about the same thing, without dates that "
                    "separate them")
