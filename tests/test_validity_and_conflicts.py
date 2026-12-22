"""Pure rules: dates in statements, periods and the comparison of two facts. Synthetic statements only."""

import pytest

from knowledge_os import conflicts, validity


@pytest.mark.parametrize("text, start, stop, core", [
    ("The API port is 9090 since 2026-05-01.", "2026-05-01", None, "The API port is 9090"),
    ("Since 2026-05, the API port is 9090", "2026-05-01", None, "the API port is 9090"),
    ("La porta è 9090 dal 2026-05-01", "2026-05-01", None, "La porta è 9090"),
    ("Support is outsourced from 2026-05-01 to 2026-06-01", "2026-05-01", "2026-06-01", "Support is outsourced"),
    ("The freeze holds until 2026-06-01", None, "2026-06-01", "The freeze holds"),
    ("Mail from 2024-01-01 is archived", None, None, "Mail from 2024-01-01 is archived"),
    ("We import mail from 2024-01-01", None, None, "We import mail from 2024-01-01"),
    ("The API port is 9090 since 2026-13-45", None, None, "The API port is 9090 since 2026-13-45"),
])
def test_dates_are_read_only_where_they_date_the_statement(text, start, stop, core):
    assert validity.from_text(text) == {"valid_from": start, "valid_to": stop, "core": core}


def test_days_and_periods_are_checked():
    assert validity.parse_day("") is None
    assert validity.parse_day("2026-05-01T10:00:00+00:00") == "2026-05-01"
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        validity.parse_day("last week")
    with pytest.raises(ValueError, match="after"):
        validity.check_period("2026-05-01", "2026-05-01")
    assert validity.holds_on("2026-05-01", "2026-06-01", "2026-05-01")
    assert not validity.holds_on("2026-05-01", "2026-06-01", "2026-06-01")


def _fact(fact_id, text, recorded="2026-01-10", scope="global", confirmed=True, status="active"):
    dates = validity.from_text(text)
    return {"id": fact_id, "text": text, "scope": scope, "status": status, "created_at": recorded + "T08:00:00+00:00",
            "valid_from": dates["valid_from"], "valid_to": dates["valid_to"], "confirmed": confirmed}


def _compare(old, new, similar=False, today="2026-12-01", **newer):
    recorded = newer.pop("recorded", "2026-06-01")
    return conflicts.compare(_fact(1, old), _fact(2, new, recorded, **newer), similar, today)


@pytest.mark.parametrize("old, new, similar, kind", [
    ("The API port is 8080", "The API port is 9090 since 2026-05-01", False, "update"),
    ("The API port is 8080", "The API port is 9090", False, "supersession"),
    ("The API port is 8080", "The API port is 9090 since 2025-12-01", False, "contradiction"),
    ("The API port is 9090 since 2026-05-01", "The API port is 9090 since 2026-04-01", False, "contradiction"),
    ("The project uses tabs", "The project does not use tabs", False, "contradiction"),
    ("The project uses tabs", "The project no longer uses tabs", False, "retraction"),
    ("Backups run at night", "Backups run at night!", False, "duplicate"),
    ("Backups run at night", "Backups run at night on weekdays", True, "duplicate"),
    ("Backups run at night", "Backups run at noon", True, "contradiction"),
    ("Backups run at night", "Backups run at noon", False, None),
])
def test_kinds(old, new, similar, kind):
    finding = _compare(old, new, similar)
    assert (finding["kind"] if finding else None) == kind


def test_changes_over_time_and_other_contexts_are_not_conflicts():
    assert _compare("The API port is 8080 until 2026-05-01", "The API port is 9090 since 2026-05-01") is None
    assert _compare("The API port is 8080", "The API port is 9090", similar=True, scope="/work/alpha") is None


def test_the_automatic_rule_needs_every_condition():
    old, new = "The API port is 8080", "The API port is 9090 since 2026-05-01"
    assert _compare(old, new)["automatic"]
    assert not _compare(old, new, confirmed=False)["automatic"]
    assert not _compare(old, new, status="candidate")["automatic"]
    assert not _compare(old, new, today="2026-04-30")["automatic"], "the change has not happened yet"
    assert not _compare(old, "The API port is 9090")["automatic"], "no explicit date"
    assert not _compare(old, new + " until 2026-06-01")["automatic"], "maybe a temporary exception"
    # The same sentence form does not prove the same attribute.
    assert not _compare("The staging server is Debian", "The staging server is offline since 2026-05-01")["automatic"]
    assert not _compare("Server 1 runs Debian", "Server 2 runs Debian since 2026-05-01", similar=True)["automatic"]


def test_an_old_statement_recorded_late_is_the_older_one():
    finding = _compare("The API port is 9090 since 2026-05-01", "The API port is 8080 since 2025-01-01")
    assert (finding["older"]["id"], finding["newer"]["id"]) == (2, 1)
    assert finding["kind"] == "update" and finding["automatic"]
