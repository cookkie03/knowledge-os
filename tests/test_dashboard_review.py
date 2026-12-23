"""Dashboard review queue tests (docs/specs/dashboard-v4.md section 6): the
queue of proposals, accept and reject, the confirmation of outcomes that
withdraw or replace a fact, contested facts in the Facts list, and the notice
for a database that still needs its upgrade. Facts are synthetic."""

from contextlib import closing
from pathlib import Path

import test_dashboard
import test_temporal_memory
from knowledge_os.dashboard import views
from knowledge_os.embedding import EmbeddingError, HashEmbedder
from knowledge_os.store import facts, proposals
from knowledge_os.store.db import SCHEMA_VERSION, open_store_readonly, set_meta

dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system
_remember = test_temporal_memory._remember

OLD = "The API port is 8080"
NEW = "The API port is 9090"


# Two facts in conflict: the first is confirmed, the second is a candidate
# from an agent. Returns (older id, newer id, proposal id).
def _conflict(runtime):
    old = _remember(runtime, OLD)["fact"]
    new = _remember(runtime, NEW, origin="agent", status="candidate")["fact"]
    proposal = proposals.select(runtime["db"])[0]
    return old["id"], new["id"], proposal["id"]


def _status(runtime, fact_id):
    return facts.get(runtime["db"], fact_id)["status"]


# --- reading the queue -----------------------------------------------------------

def test_an_empty_queue_lists_the_resolutions(dashboard):
    status, body = dashboard.get("/api/review")
    assert status == 200
    assert body["proposals"] == [] and body["counts"]["open"] == 0
    assert {"supersede", "keep-both", "retire-older", "retire-newer", "duplicate"} <= set(body["resolutions"])
    assert body["confirm_for"] == ["duplicate", "retire-newer", "retire-older", "supersede"]


def test_an_open_proposal_is_listed_with_both_facts_and_its_evidence(dashboard, runtime):
    older, newer, proposal_id = _conflict(runtime)
    body = dashboard.get("/api/review")[1]
    assert body["counts"] == {"open": 1, "accepted": 0, "rejected": 0, "obsolete": 0}
    entry = body["proposals"][0]
    assert entry["id"] == proposal_id and entry["kind"] == "contradiction"
    assert (entry["older"]["id"], entry["newer"]["id"]) == (older, newer)
    assert entry["older"]["text"] == OLD and entry["newer"]["origin"] == "agent"
    assert [item["origin"] for item in entry["evidence"]] == ["user", "agent"]
    # A contradiction has no suggested resolution: the owner must choose one.
    assert entry["resolution"] in ("", *body["resolutions"])


def test_the_queue_can_be_filtered_by_status(dashboard, runtime):
    _older, _newer, proposal_id = _conflict(runtime)
    assert dashboard.post(f"/api/review/{proposal_id}/reject", {"reason": "same port"})[0] == 200
    assert dashboard.get("/api/review")[1]["proposals"] == []
    closed = dashboard.get("/api/review?status=rejected")[1]["proposals"]
    assert [entry["id"] for entry in closed] == [proposal_id]
    assert closed[0]["decided_by"] == "dashboard" and closed[0]["decision"] == "same port"
    assert len(dashboard.get("/api/review?status=all")[1]["proposals"]) == 1
    assert dashboard.get("/api/review?status=bogus")[0] == 400


def test_one_proposal_can_be_read_and_an_unknown_one_is_404(dashboard, runtime):
    _older, _newer, proposal_id = _conflict(runtime)
    status, body = dashboard.get(f"/api/review/{proposal_id}")
    assert status == 200 and body["id"] == proposal_id
    assert dashboard.get("/api/review/9999")[0] == 404


# --- deciding ------------------------------------------------------------------------

def test_withdrawing_a_fact_needs_the_confirmation_flag(dashboard, runtime):
    older, _newer, proposal_id = _conflict(runtime)
    path = f"/api/review/{proposal_id}/accept"
    status, body = dashboard.post(path, {"resolution": "retire-older"})
    assert status == 400 and "confirm" in body["error"]
    assert proposals.get(runtime["db"], proposal_id)["status"] == "open"
    assert _status(runtime, older) == "active"
    status, body = dashboard.post(path, {"resolution": "retire-older", "confirmed": True})
    assert status == 200 and body["status"] == "accepted" and body["decided_by"] == "dashboard"
    assert _status(runtime, older) == "retired"


def test_the_suggested_resolution_is_checked_for_confirmation_too(dashboard, runtime):
    older, newer, proposal_id = _conflict(runtime)
    runtime["db"].execute("UPDATE proposals SET resolution = 'supersede' WHERE id = ?", (proposal_id,))
    path = f"/api/review/{proposal_id}/accept"
    assert dashboard.post(path, {})[0] == 400
    assert dashboard.post(path, {"confirmed": True})[0] == 200
    assert _status(runtime, older) == "superseded"
    assert facts.get(runtime["db"], older)["superseded_by"] == newer


def test_keeping_both_needs_no_confirmation_and_takes_a_date(dashboard, runtime):
    older, newer, proposal_id = _conflict(runtime)
    path = f"/api/review/{proposal_id}/accept"
    status, body = dashboard.post(path, {"resolution": "keep-both", "date": "2026-03-01"})
    assert status == 200
    assert body["older"]["valid_to"] == body["newer"]["valid_from"] == "2026-03-01"
    assert (_status(runtime, older), _status(runtime, newer)) == ("active", "candidate")


def test_bad_decisions_are_refused_and_change_nothing(dashboard, runtime):
    _older, _newer, proposal_id = _conflict(runtime)
    path = f"/api/review/{proposal_id}/accept"
    assert dashboard.post(path, {})[0] == 400  # a contradiction has no suggested resolution
    assert dashboard.post(path, {"resolution": "explode"})[0] == 400
    assert dashboard.post(path, {"resolution": "keep-both", "date": "last week"})[0] == 400
    assert dashboard.post(path, {"resolution": "keep-both", "date": 5})[0] == 400
    assert dashboard.post(f"/api/review/{proposal_id}/reject", {"reason": "x" * 501})[0] == 400
    assert dashboard.post("/api/review/9999/accept", {"resolution": "keep-both"})[0] == 404
    assert proposals.get(runtime["db"], proposal_id)["status"] == "open"


def test_a_decided_proposal_cannot_be_decided_again(dashboard, runtime):
    _older, _newer, proposal_id = _conflict(runtime)
    assert dashboard.post(f"/api/review/{proposal_id}/reject", {})[0] == 200
    status, body = dashboard.post(f"/api/review/{proposal_id}/accept", {"resolution": "keep-both"})
    assert status == 409 and "already rejected" in body["error"]


def test_decisions_are_written_to_the_audit_log(dashboard, runtime):
    _older, _newer, proposal_id = _conflict(runtime)
    dashboard.post(f"/api/review/{proposal_id}/reject", {"reason": "private reason text"})
    log = (Path(runtime["config"]["data_dir"]) / "dashboard-jobs.log").read_text()
    assert f"proposal {proposal_id} rejected by dashboard" in log
    assert "private reason text" not in log


# --- proposed new facts ------------------------------------------------------------------

# A statement the nightly cycle found in a session: no older or newer fact, only
# the text and its quotation. Returns the proposal id.
def _new_fact(runtime, project="/work/demo"):
    evidence = [{"chunk_id": 1, "document_id": 7, "source": "sessions", "uri": "demo", "title": "Demo session",
                 "date": "2026-03-01T10:00:00+00:00", "quote": "please always use tabs"}]
    return proposals.add(runtime["db"], "new-fact:demo", "new-fact", "extraction-1", resolution="remember",
                         payload={"text": "The user prefers tabs", "project": project}, evidence=evidence, model="demo")


def test_a_new_fact_is_listed_with_its_text_quotation_and_choices(dashboard, runtime):
    _new_fact(runtime)
    entry = dashboard.get("/api/review")[1]["proposals"][0]
    assert entry["older"] is None and entry["newer"] is None
    assert entry["payload"]["text"] == "The user prefers tabs"
    assert entry["evidence"][0]["quote"] == "please always use tabs"
    assert entry["choices"] == ["remember", "remember-in-project"]


def test_each_proposal_offers_only_the_resolutions_that_apply(dashboard, runtime):
    _older, _newer, pair = _conflict(runtime)
    without_project = _new_fact(runtime, project=None)
    assert dashboard.get(f"/api/review/{pair}")[1]["choices"] == [
        "supersede", "keep-both", "retire-older", "retire-newer", "duplicate"]
    assert dashboard.get(f"/api/review/{without_project}")[1]["choices"] == ["remember"]
    # The server refuses the others too.
    assert dashboard.post(f"/api/review/{pair}/accept", {"resolution": "remember"})[0] == 400
    for resolution in ("remember-in-project", "keep-both"):
        assert dashboard.post(f"/api/review/{without_project}/accept", {"resolution": resolution})[0] == 400
    assert proposals.get(runtime["db"], without_project)["status"] == "open"


def test_accepting_a_new_fact_stores_it_everywhere(dashboard, runtime):
    proposal_id = _new_fact(runtime)
    status, body = dashboard.post(f"/api/review/{proposal_id}/accept", {"date": "2026-03-01"})
    assert status == 200 and body["status"] == "accepted" and body["decided_by"] == "dashboard"
    fact = facts.get(runtime["db"], body["fact_id"])
    assert (fact["text"], fact["status"], fact["scope"]) == ("The user prefers tabs", "active", "global")
    assert fact["valid_from"] == "2026-03-01"


def test_accepting_a_new_fact_for_its_project_only(dashboard, runtime):
    proposal_id = _new_fact(runtime)
    status, body = dashboard.post(f"/api/review/{proposal_id}/accept", {"resolution": "remember-in-project"})
    assert status == 200
    assert facts.get(runtime["db"], body["fact_id"])["scope"] == "/work/demo"


def test_rejecting_a_new_fact_stores_nothing(dashboard, runtime):
    proposal_id = _new_fact(runtime)
    status, body = dashboard.post(f"/api/review/{proposal_id}/reject", {"reason": "not a preference"})
    assert status == 200 and body["status"] == "rejected" and body["fact_id"] is None
    assert runtime["db"].execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 0


def test_a_new_fact_stays_open_when_the_embedder_is_unavailable(dashboard, runtime, monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise EmbeddingError("cannot reach the internal address")

    proposal_id = _new_fact(runtime)
    monkeypatch.setattr(HashEmbedder, "embed_documents", unavailable)
    status, body = dashboard.post(f"/api/review/{proposal_id}/accept", {})
    assert status == 503 and "embedding" in body["error"] and "stays open" in body["error"]
    assert "internal address" not in body["error"]
    assert proposals.get(runtime["db"], proposal_id)["status"] == "open"


# --- contested facts -------------------------------------------------------------------

def test_a_contested_fact_is_listed_with_the_other_side(dashboard, runtime):
    older, newer, _proposal_id = _conflict(runtime)
    listed = dashboard.get("/api/facts?status=active")[1]["facts"]
    fact = [item for item in listed if item["id"] == older][0]
    assert fact["contested"] is True
    other = fact["conflicts"][0]
    assert other["kind"] == "contradiction" and other["fact"]["id"] == newer
    assert other["fact"]["text"] == NEW and other["fact"]["origin"] == "agent"


# --- live updates and the overview --------------------------------------------------------

def test_opening_a_proposal_changes_the_fingerprint_and_the_overview(dashboard, runtime):
    config = runtime["config"]
    path = config["data_dir"] + "/kos.db"
    with closing(open_store_readonly(path)) as db:
        before = views.fingerprint(config, db)["proposals"]
    _conflict(runtime)
    with closing(open_store_readonly(path)) as db:
        after = views.fingerprint(config, db)["proposals"]
    assert before != after
    assert dashboard.get("/api/overview")[1]["review_open"] == 1


# --- a database that needs its upgrade --------------------------------------------------------

def test_an_old_database_gets_a_plain_message_instead_of_an_error(dashboard, runtime):
    set_meta(runtime["db"], "schema_version", "2")
    status, body = dashboard.get("/api/facts")
    assert status == 503
    assert "needs its upgrade" in body["error"] and "kos init" in body["error"]
    assert dashboard.get("/api/review")[0] == 503
    assert dashboard.get("/healthz")[0] == 200
    set_meta(runtime["db"], "schema_version", str(SCHEMA_VERSION))
    assert dashboard.get("/api/facts")[0] == 200
