"""Valid time: from when to when a statement holds in the world (ADR 11).

Valid time is not record time. Record time (when Knowledge OS learned
something) is `created_at` plus the `fact_events` history. Valid time is the
optional pair `valid_from` / `valid_to`, written as days (YYYY-MM-DD):
`valid_from` is the first day the statement holds, `valid_to` the first day it
no longer does. An empty date means "unknown" or "still valid"; it is never
filled with the day the statement was recorded.
"""

import datetime
import re

_DAY = r"(\d{4}-\d{2}(?:-\d{2})?)"
_FULL_DAY = r"(\d{4}-\d{2}-\d{2})"
# A phrase counts only at the very start or end of the statement, where it
# dates the whole sentence. "Mail from 2024-01-01 is archived" dates the mail.
# A bare "from X" at the end is ambiguous in the same way, so it is not read.
_START_AT_BEGINNING = re.compile(
    rf"^(?:since|as of|from|starting(?: from| on)?|effective(?: from)?|a partire dal|dal)\s+{_DAY}(?!\d|-)[\s,:;]*",
    re.IGNORECASE)
_START_AT_END = re.compile(
    rf"[\s,;(]+(?:since|as of|starting(?: from| on)?|effective(?: from)?|a partire dal|dal)\s+{_DAY}[\s.)]*$",
    re.IGNORECASE)
_RANGE_AT_END = re.compile(
    rf"[\s,;(]+(?:from|dal)\s+{_DAY}\s+(?:to|until|al|fino al)\s+{_FULL_DAY}[\s.)]*$", re.IGNORECASE)
_STOP_AT_END = re.compile(rf"[\s,;(]+(?:until|fino al)\s+{_FULL_DAY}[\s.)]*$", re.IGNORECASE)


# Check a date given by a caller and return it as YYYY-MM-DD, or None when it
# is empty. A month alone means its first day. Raises ValueError otherwise.
def parse_day(value):
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()[:10]
    if re.fullmatch(r"\d{4}-\d{2}", text):
        text += "-01"
    try:
        return datetime.date.fromisoformat(text).isoformat()
    except ValueError as error:
        raise ValueError(f"{value!r} is not a date; use YYYY-MM-DD") from error


# Like parse_day, but None for something that only looks like a date
# ("2026-13-45"): free text must never make `remember` fail.
def _day_or_none(value):
    try:
        return parse_day(value)
    except ValueError:
        return None


# Read explicit dates out of a statement: "The API port is 9090 since
# 2026-05-01". Returns {"valid_from", "valid_to", "core"}, where `core` is the
# statement without the dating phrase, so two versions can be compared.
def from_text(text):
    core = " ".join(text.split())
    found = _RANGE_AT_END.search(core)
    if found:
        start, stop = _day_or_none(found.group(1)), _day_or_none(found.group(2))
        if start and stop and start < stop:
            return {"valid_from": start, "valid_to": stop, "core": core[:found.start()]}
    start = None
    stop = None
    found = _STOP_AT_END.search(core)
    if found and _day_or_none(found.group(1)):
        stop = _day_or_none(found.group(1))
        core = core[:found.start()]
    for pattern in (_START_AT_BEGINNING, _START_AT_END):
        found = pattern.search(core)
        if found and _day_or_none(found.group(1)):
            start = _day_or_none(found.group(1))
            core = core[:found.start()] + core[found.end():]
            break
    if start and stop and start >= stop:
        stop = None
    return {"valid_from": start, "valid_to": stop, "core": core}


# Refuse a period that ends before it starts.
def check_period(valid_from, valid_to):
    if valid_from and valid_to and valid_from >= valid_to:
        raise ValueError(f"valid_to {valid_to} must be after valid_from {valid_from}")


# True when the statement holds on `day`. Unknown dates do not exclude it.
def holds_on(valid_from, valid_to, day):
    if valid_from and day < valid_from:
        return False
    if valid_to and day >= valid_to:
        return False
    return True


# True when two periods are known not to share any day. Two such facts are a
# change over time, not a contradiction.
def disjoint(first, second):
    if first["valid_to"] and second["valid_from"] and first["valid_to"] <= second["valid_from"]:
        return True
    return bool(second["valid_to"] and first["valid_from"] and second["valid_to"] <= first["valid_from"])
