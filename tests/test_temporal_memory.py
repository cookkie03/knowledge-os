"""Temporal facts, conflicts and dreaming on a real (temporary) store, with synthetic facts only (ADR 11)."""

import json
import sqlite3
from pathlib import Path

import pytest

from knowledge_os import cli, dreaming, memory, review
from knowledge_os.agents import hooks
from knowledge_os.store import facts, proposals
from knowledge_os.store.db import SCHEMA_VERSION, get_meta, open_store

OLD = "The API port is 8080"
NEW = "The API port is 9090 since 2026-05-01"


# Remember a synthetic fact as if it had been recorded on `day`.
def _remember(rt, text, day="2026-01-10", **options):
    result = memory.remember(rt["db"], rt["embedder"], rt["config"], text, **options)
    fact_id = result["fact"]["id"]
    if result["action"] == "created":
        rt["db"].execute("UPDATE facts SET created_at = ? WHERE id = ?", (day + "T08:00:00+00:00", fact_id))
        rt["db"].execute("UPDATE fact_events SET at = ? WHERE fact_id = ?", (day + "T08:00:00+00:00", fact_id))
    return result


def _dream(rt):
    return dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions)


def _status(rt, fact_id):
    return facts.get(rt["db"], fact_id)["status"]


# ------------------------------------------------------------------ schema

# The facts part of a version 2 file, as released before this change.
V2_FACTS = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO meta VALUES ('schema_version', '2');
CREATE TABLE facts (
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, hash TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'general',
    scope TEXT NOT NULL DEFAULT 'global',
    status TEXT NOT NULL CHECK (status IN ('candidate', 'active', 'superseded', 'retired')),
    origin TEXT NOT NULL, evidence INTEGER NOT NULL DEFAULT 1, superseded_by INTEGER REFERENCES facts (id),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, vector BLOB NOT NULL
);
CREATE TABLE fact_events (
    id INTEGER PRIMARY KEY, fact_id INTEGER NOT NULL REFERENCES facts (id), event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '', at TEXT NOT NULL
);
"""


def test_a_version_2_database_is_upgraded_in_place(tmp_path, runtime):
    path = tmp_path / "v2.db"
    old = sqlite3.connect(path)
    old.executescript(V2_FACTS)
    for fact_id, text in ((1, OLD), (2, "The API port is 7070")):
        vector = runtime["embedder"].embed_documents([text])[0].tobytes()
        old.execute("INSERT INTO facts VALUES (?, ?, ?, 'ops', 'global', 'active', 'user', 1, NULL, ?, ?, ?)",
                    (fact_id, text, memory.fact_hash(text), "2026-01-10T08:00:00+00:00", "2026-01-10T08:00:00+00:00",
                     vector))
        old.execute("INSERT INTO fact_events (fact_id, event, detail, at) VALUES (?, 'created', 'active by user', "
                    "'2026-01-10T08:00:00+00:00')", (fact_id,))
    old.commit()
    old.close()
    db = open_store(path)
    try:
        assert get_meta(db, "schema_version") == str(SCHEMA_VERSION)
        listed = memory.list_facts(db)
        assert sorted(fact["text"] for fact in listed) == ["The API port is 7070", OLD]
        assert {fact["valid_from"] for fact in listed} == {None}
        # The first cycle also compares the facts stored before the upgrade.
        report = dreaming.dream(db, runtime["config"], runtime["embedder"].dimensions)
        assert [entry["kind"] for entry in report["review"]] == ["contradiction"]
    finally:
        db.close()
    open_store(path).close()  # opening an upgraded file again changes nothing


# --------------------------------------------------------------- conflicts


def test_a_dated_confirmed_change_supersedes_at_once_and_keeps_history(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD)["fact"]
    result = _remember(runtime, NEW, origin="agent")
    assert [fact["id"] for fact in result["replaced"]] == [old["id"]]
    assert result["fact"]["valid_from"] == "2026-05-01" and not result["fact"]["contested"]
    replaced = result["replaced"][0]
    assert (replaced["status"], replaced["valid_to"]) == ("superseded", "2026-05-01")
    decided = proposals.select(db, proposals.ACCEPTED)
    assert decided[0]["kind"] == "update" and decided[0]["decided_by"] == "rule"
    assert [entry["fact_id"] for entry in decided[0]["evidence"]] == [old["id"], result["fact"]["id"]]
    assert [entry["event"] for entry in memory.history(db, old["id"])] == ["created", "dated", "superseded"]


def test_simultaneous_contradiction_is_contested_and_returned_with_both_sides(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, "The API port is 9090", origin="agent", status="candidate")["fact"]
    assert _status(runtime, old["id"]) == "active"
    recalled = memory.recall(db, runtime["embedder"], "API port 8080", k=1)
    assert recalled[0]["id"] == old["id"] and recalled[0]["contested"]
    conflict = recalled[0]["conflicts"][0]
    assert conflict["kind"] == "contradiction"
    assert conflict["fact"]["id"] == new["id"]
    assert conflict["fact"]["origin"] == "agent" and conflict["fact"]["created_at"]


def test_retroactive_correction_waits_for_review(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD, day="2026-06-01")["fact"]
    new = _remember(runtime, NEW)["fact"]
    assert _status(runtime, old["id"]) == "active"
    proposal = proposals.select(db)[0]
    assert proposal["kind"] == "contradiction" and "retroactive" in proposal["reason"]
    accepted = review.accept(db, proposal["id"])
    assert accepted["older"]["status"] == "superseded" and accepted["older"]["superseded_by"] == new["id"]
    # Record time is kept: in June we did believe the old value.
    believed = memory.known_at(db, "2026-06-02T00:00:00+00:00")
    assert sorted(fact["id"] for fact in believed) == [old["id"], new["id"]]


def test_conflicting_sources_are_reviewed_with_their_origins(runtime):
    db = runtime["db"]
    _remember(runtime, OLD, origin="user")
    _remember(runtime, NEW, origin="agent", status="candidate")
    proposal = proposals.select(db)[0]
    assert proposal["kind"] == "update", "a dated change is not called a contradiction"
    assert [(entry["origin"], entry["confirmed"]) for entry in proposal["evidence"]] == [
        ("user", True), ("agent", False)]


def test_confirming_the_candidate_lets_the_automatic_rule_apply(runtime):
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, NEW, origin="agent", status="candidate")["fact"]
    assert _status(runtime, old["id"]) == "active"
    memory.confirm(runtime["db"], new["id"])
    assert _status(runtime, old["id"]) == "superseded"


def test_promotion_by_evidence_alone_is_not_a_confirmation(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, NEW, origin="agent", status="candidate")["fact"]
    db.execute("UPDATE facts SET evidence = 5 WHERE id = ?", (new["id"],))
    report = _dream(runtime)
    assert report["promoted"] == [new["id"]] and report["superseded"] == []
    assert _status(runtime, old["id"]) == "active"


def test_reinforcement_and_duplicates(runtime):
    db = runtime["db"]
    first = _remember(runtime, "Backups run at night")["fact"]
    again = _remember(runtime, "backups run at night", valid_from="2026-02-01")
    assert again["action"] == "reinforced" and again["fact"]["id"] == first["id"]
    assert again["fact"]["evidence"] == 2 and again["fact"]["valid_from"] == "2026-02-01"
    second = _remember(runtime, "Backups run at night!")["fact"]
    assert not second["contested"], "a duplicate puts nothing in doubt"
    proposal = proposals.select(db)[0]
    assert proposal["kind"] == "duplicate"
    kept = review.accept(db, proposal["id"])
    assert kept["older"]["evidence"] == 3 and kept["newer"]["superseded_by"] == first["id"]
    assert kept["newer"]["valid_to"] is None


def test_retraction_and_invalidation_close_the_conflict(runtime):
    db = runtime["db"]
    old = _remember(runtime, "The project uses tabs")["fact"]
    new = _remember(runtime, "The project no longer uses tabs", status="candidate")["fact"]
    assert proposals.select(db)[0]["kind"] == "retraction"
    memory.retire(db, new["id"], reason="misheard")
    assert proposals.select(db) == []
    assert proposals.select(db, proposals.OBSOLETE)[0]["decided_by"] == "rule"
    assert not memory.recall(db, runtime["embedder"], "project tabs")[0]["contested"]
    assert _status(runtime, old["id"]) == "active"


def test_known_at_rebuilds_a_past_belief(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, NEW, day="2026-06-01")["fact"]
    before = memory.known_at(db, "2026-02-01T00:00:00+00:00")
    assert [(fact["id"], fact["status"], fact["valid_to"]) for fact in before] == [(old["id"], "active", None)]
    now = memory.known_at(db, "2999-01-01T00:00:00+00:00")
    assert [fact["id"] for fact in now] == [new["id"]]
    assert memory.known_at(db, "2999-01-01T00:00:00+00:00", on="2026-04-01") == []


def test_hooks_never_show_one_side_as_certain(runtime):
    _remember(runtime, OLD)
    _remember(runtime, "The API port is 9090")
    _remember(runtime, "The code freeze is on until 2020-01-01")
    context = hooks.session_start(runtime, {"cwd": "/work"})
    assert context.count("do not treat as certain") == 2 and "code freeze" not in context
    prompt = hooks.prompt_context(runtime, {"prompt": "which is the API port 8080", "cwd": "/work"})
    assert "contested by" in prompt and "9090" in prompt


# ------------------------------------------------------------------ review


def test_review_choices(runtime):
    db = runtime["db"]
    old = _remember(runtime, "The staging server is Debian")["fact"]
    new = _remember(runtime, "The staging server is offline")["fact"]
    proposal = proposals.select(db)[0]
    with pytest.raises(review.ReviewError, match="choose one"):
        db.execute("UPDATE proposals SET resolution = '' WHERE id = ?", (proposal["id"],))
        review.accept(db, proposal["id"])
    with pytest.raises(review.ReviewError, match="no meaning"):
        review.accept(db, proposal["id"], "retire-older", date="2026-05-01")
    assert proposals.get(db, proposal["id"])["status"] == "open", "a refused decision changes nothing"
    done = review.accept(db, proposal["id"], "keep-both", date="2026-03-01")
    assert done["older"]["valid_to"] == done["newer"]["valid_from"] == "2026-03-01"
    assert _status(runtime, old["id"]) == _status(runtime, new["id"]) == "active"
    with pytest.raises(review.ReviewError, match="already accepted"):
        review.reject(db, proposal["id"])
    with pytest.raises(review.ReviewError, match="does not exist"):
        review.show(db, 999)


def test_a_rejected_pair_is_not_proposed_again(runtime):
    db = runtime["db"]
    _remember(runtime, "The staging server is Debian")
    _remember(runtime, "The staging server is offline")
    review.reject(db, proposals.select(db)[0]["id"], "two attributes")
    db.execute("DELETE FROM meta WHERE key = ?", (dreaming.CHECKPOINT,))
    assert _dream(runtime)["review"] == []


@pytest.mark.parametrize("resolution, gone", [("retire-older", 0), ("retire-newer", 1), ("supersede", 0)])
def test_review_resolutions_that_drop_one_side(runtime, resolution, gone):
    pair = [_remember(runtime, OLD)["fact"], _remember(runtime, "The API port is 9090")["fact"]]
    review.accept(runtime["db"], proposals.select(runtime["db"])[0]["id"], resolution)
    assert _status(runtime, pair[gone]["id"]) in ("retired", "superseded")
    assert _status(runtime, pair[1 - gone]["id"]) == "active"


def test_review_command(runtime, capsys):
    assert cli.main(["review"]) == 0
    assert "nothing to review" in capsys.readouterr().out
    cli.main(["remember", OLD])
    cli.main(["remember", "The API port is 9090"])
    assert "contradiction with #1" in capsys.readouterr().out
    assert cli.main(["recall", "API port"]) == 0
    assert "kos review show 1" in capsys.readouterr().out
    assert cli.main(["review", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["older"]["text"] == OLD
    assert cli.main(["review", "accept"]) == 2
    assert cli.main(["review", "accept", "1"]) == 1, "no suggestion: the choice must be explicit"
    assert cli.main(["review", "accept", "1", "--resolution", "supersede", "--date", "2026-05-01"]) == 0
    assert "valid ? to 2026-05-01" in capsys.readouterr().out
    assert cli.main(["review", "reject", "1"]) == 1
    assert cli.main(["review", "--status", "all"]) == 0
    assert "decided" in capsys.readouterr().out


# ---------------------------------------------------------------- dreaming


def test_a_cycle_examines_only_what_changed_and_writes_a_report(runtime):
    _remember(runtime, OLD)
    _remember(runtime, "The API port is 9090")
    first = _dream(runtime)
    assert first["facts_examined"] == [1, 2] and len(first["review"]) == 1
    second = _dream(runtime)
    assert second["facts_examined"] == [] and second["review"] == first["review"]
    assert second["checkpoint"]["from"] == first["checkpoint"]["to"]
    written = sorted((Path(runtime["config"]["data_dir"]) / "dreams").glob("dream-*.json"))
    assert json.loads(written[-1].read_text()) == second
    assert second["status"] == "ok" and second["seconds"] >= 0


def test_a_start_date_in_the_future_is_applied_when_it_arrives(runtime, monkeypatch):
    old = _remember(runtime, OLD)["fact"]
    _remember(runtime, "The API port is 9090 since 2999-05-01")
    assert _dream(runtime)["superseded"] == [] and _status(runtime, old["id"]) == "active"
    monkeypatch.setattr(dreaming.resolution, "now_iso", lambda: "2999-05-01T03:00:00+00:00")
    assert _dream(runtime)["superseded"] == [old["id"]]
    assert _status(runtime, old["id"]) == "superseded"


def test_an_interrupted_cycle_resumes_without_repeating_or_losing_work(runtime, monkeypatch):
    db = runtime["db"]
    # Stored without detection, like facts written before the upgrade.
    monkeypatch.setattr(memory.resolution, "detect", lambda *args: {"proposed": [], "replaced": []})
    for text in (OLD, "The API port is 9090", "The mail quota is 5 GB", "The mail quota is 9 GB"):
        _remember(runtime, text)
    monkeypatch.undo()
    real = dreaming.resolution.detect
    seen = []

    def killed_at_the_third(db, fact_id, *args):
        if len(seen) == 2:
            raise KeyboardInterrupt
        seen.append(fact_id)
        return real(db, fact_id, *args)

    monkeypatch.setattr(dreaming.resolution, "detect", killed_at_the_third)
    with pytest.raises(KeyboardInterrupt):
        _dream(runtime)
    report = json.loads(next((Path(runtime["config"]["data_dir"]) / "dreams").glob("dream-*.json")).read_text())
    assert report["status"] == "interrupted" and report["facts_examined"] == [1, 2]
    assert len(proposals.select(db)) == 1
    monkeypatch.setattr(dreaming.resolution, "detect", real)
    resumed = _dream(runtime)
    assert resumed["facts_examined"] == [3, 4]
    assert len(proposals.select(db)) == 2


def test_italian_places_are_contested_until_reviewed(runtime):
    old = _remember(runtime, "La serra si trova a Milano")["fact"]
    new = _remember(runtime, "La serra si trova a Genova dal 2026-05-01")["fact"]
    [proposal] = proposals.select(runtime["db"])
    assert (proposal["kind"], proposal["resolution"]) == ("update", "supersede")
    assert {proposal["fact_id"], proposal["other_id"]} == {old["id"], new["id"]}
    assert len(memory.list_facts(runtime["db"], status="active")) == 2


def test_proposals_of_the_previous_rules_are_still_settled(runtime):
    db = runtime["db"]
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, NEW, origin="agent", status="candidate")["fact"]
    db.execute("UPDATE proposals SET process = 'rules-1'")
    memory.confirm(db, new["id"])
    assert memory.history(db, old["id"])[-1]["event"] == "superseded"


def test_the_command_lists_what_was_believed_on_a_day(runtime, capsys):
    old = _remember(runtime, OLD, day="2026-01-10")["fact"]
    guess = _remember(runtime, "Backups run at noon", day="2026-01-12", status="candidate", category="ops")["fact"]
    memory.retire(runtime["db"], old["id"])

    def believed(*options):
        assert cli.main(["facts", "list", "--json", *options]) == 0
        return [fact["id"] for fact in json.loads(capsys.readouterr().out)]

    assert believed("--at", "2026-01-08") == []
    assert believed("--at", "2026-01-10") == [old["id"]], "the whole day counts"
    assert believed("--at", "2026-01-20") == [guess["id"], old["id"]], "newest first, though one was retired since"
    assert believed("--at", "2026-01-20", "--status", "candidate") == [guess["id"]]
    assert believed("--at", "2026-01-20", "--category", "ops") == [guess["id"]]
    assert believed("--at", "2026-01-20", "--limit", "1") == [guess["id"]]
    assert believed("--status", "active") == [], "without --at nothing changes"


@pytest.mark.parametrize("command, code, message", [
    (["facts", "list", "--at", "last week"], 1, "use YYYY-MM-DD"),
    (["facts", "list", "--at", "2026-02-30"], 1, "use YYYY-MM-DD"),
    (["facts", "list", "--at", "2026-02-01", "--status", "retired"], 1, "live then"),
    (["facts", "retire", "1", "--at", "2026-02-01"], 2, "works only with"),
])
def test_a_bad_use_of_at_is_explained(runtime, capsys, command, code, message):
    _remember(runtime, OLD)
    assert cli.main(command) == code
    assert message in capsys.readouterr().err
    assert _status(runtime, 1) == "active"
