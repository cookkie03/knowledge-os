"""Knowledge pages (ADR 22): computed from facts, conflicts and sources. Synthetic data only."""

import asyncio
import json

import pytest

from knowledge_os import cli, memory, pages, review
from knowledge_os.agents.mcp_server import build_server
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.store import documents, fact_sources, proposals
from knowledge_os.store.db import run_in_transaction

UV = "Uso sempre uv per i pacchetti Python."
ALPHA = "/work/alpha"


def _remember(rt, text, **options):
    return memory.remember(rt["db"], rt["embedder"], rt["config"], text, **options)["fact"]["id"]


def _document(rt, text, name="one"):
    doc = {"uri": f"claude-code:{name}", "title": f"alpha: {name}", "kind": "transcript", "text": text,
           "updated_at": "2026-05-01T10:00:00+00:00"}
    index_document(rt["db"], rt["embedder"], rt["config"], "sessions", doc, name + text)


def _cite(rt, fact_id, quote, name="one"):
    entry = {"source": "sessions", "uri": f"claude-code:{name}", "title": f"alpha: {name}",
             "date": "2026-05-01T10:00:00+00:00", "quote": quote, "chunk_hash": "x"}
    run_in_transaction(rt["db"], fact_sources.add, fact_id, [entry])


# Pretend that everything recorded so far happened on `day`.
def _move_to(db, day):
    stamp = f"{day}T12:00:00+00:00"
    for table, column in (("fact_events", "at"), ("fact_sources", "recorded_at"), ("proposals", "created_at"),
                          ("proposals", "decided_at"), ("facts", "created_at"), ("facts", "updated_at")):
        db.execute(f"UPDATE {table} SET {column} = ? WHERE {column} > '2026-11-01'", (stamp,))


# The ids in each part of a page.
def _ids(page):
    found = {name: [fact["id"] for fact in page[name]] for name in ("contested", "candidates", "not_in_force")}
    found["sections"] = {part["category"]: [fact["id"] for fact in part["facts"]] for part in page["sections"]}
    return found


def _changes(page):
    return [(change["change"], change["fact_id"]) for change in page["changes"]]


def _call(rt, arguments):
    result = asyncio.run(build_server(rt).call_tool("get_knowledge_page", arguments))
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def test_a_page_groups_facts_and_keeps_doubts_apart(runtime):
    habit = _remember(runtime, UV, category="habit")
    decision = _remember(runtime, "We decided to publish on Mondays", category="decision")
    other = _remember(runtime, "La gatta dorme sul divano", category="casa")
    guess = _remember(runtime, "Forse beve tisane", status="candidate", origin="agent")
    past = _remember(runtime, "Deploys were frozen until 2020-01-01")
    port, new_port = _remember(runtime, "The api port is 8080"), _remember(runtime, "The api port is 9090")
    page = pages.build(runtime["db"])
    assert _ids(page) == {"contested": [new_port, port], "candidates": [guess], "not_in_force": [past],
                          "sections": {"decision": [decision], "habit": [habit], "casa": [other]}}
    assert list(_ids(page)["sections"]) == ["decision", "habit", "casa"]
    assert page["contested"][0]["conflicts"][0]["fact"]["id"] == port
    assert page["sections"][1]["facts"][0]["text"] == UV, "nothing is translated or rewritten"
    assert page["sections"][1]["facts"][0]["sources"] == []


def test_a_page_never_shows_another_project(runtime):
    everywhere = _remember(runtime, UV)
    above = _remember(runtime, "Il gruppo usa Forgejo", scope="/work")
    mine = _remember(runtime, "Il progetto usa Rust", scope=ALPHA + "/")
    _remember(runtime, "Segreto di un altro progetto", scope="/work/alphabet")
    page = pages.build(runtime["db"], ALPHA)
    assert _ids(page)["sections"] == {"general": [mine, above]}
    assert "Segreto" not in json.dumps(page) and UV not in json.dumps(page)
    assert _ids(pages.build(runtime["db"]))["sections"] == {"general": [everywhere]}
    assert pages.list_pages(runtime["db"]) == [{"scope": name, "facts": 1} for name in
                                               ("global", "/work", ALPHA, "/work/alphabet")]
    assert [entry["scope"] for entry in page["other_pages"]] == ["global", "/work", "/work/alphabet"]
    empty = pages.build(runtime["db"], "/nowhere")
    assert empty["sections"] == [] and empty["last_change"] is None


def test_each_source_says_whether_the_document_still_holds_it(runtime):
    db = runtime["db"]
    fact_id = _remember(runtime, UV)
    _document(runtime, f"**User:** {UV}")
    _cite(runtime, fact_id, UV)

    def state():
        [source] = pages.build(db)["sections"][0]["facts"][0]["sources"]
        return source["state"], source["quote"]

    assert state() == ("current", UV)
    _document(runtime, f"**User:** Ciao.\n\nUso sempre  uv\nper i pacchetti Python. {'Altro testo. ' * 40}")
    assert state() == ("current", UV), "the session went on and was cut differently"
    _document(runtime, "**User:** Uso sempre pip.")
    assert state() == ("changed", UV)
    documents.delete_documents(db, "sessions", ["claude-code:one"])
    assert state() == ("gone", UV)


# A quotation longer than what is shown is still compared whole.
def test_a_long_quotation_is_checked_whole(runtime):
    long = "Ricordati che " + "il server di prova si spegne di notte e " * 10 + "riparte."
    fact_id = _remember(runtime, "Il server di prova si spegne di notte")
    _document(runtime, f"**User:** {long}")
    _cite(runtime, fact_id, long)
    [source] = pages.build(runtime["db"])["sections"][0]["facts"][0]["sources"]
    assert source["state"] == "current" and len(source["quote"]) <= 301


def test_a_past_page_is_rebuilt_and_compared(runtime):
    db = runtime["db"]
    kept, old = _remember(runtime, UV), _remember(runtime, "The editor is vim")
    withdrawn = _remember(runtime, "La stampante è rotta")
    _move_to(db, "2026-05-01")
    replaced = memory.supersede(db, runtime["embedder"], runtime["config"], old, "The editor is helix")["fact"]["id"]
    memory.retire(db, withdrawn)
    _cite(runtime, kept, UV)
    guess = _remember(runtime, "Beve tisane", status="candidate", origin="agent")
    _move_to(db, "2026-06-01")
    memory.confirm(db, guess)

    before = pages.build(db, at="2026-05-10")
    assert _ids(before)["sections"] == {"general": [withdrawn, old, kept]}
    assert before["sections"][0]["facts"][2]["sources"] == [], "the source was added later"
    assert before["last_change"].startswith("2026-05-01")
    middle = pages.build(db, at="2026-06-10", since="2026-05-10")
    assert _ids(middle)["candidates"] == [guess]
    assert middle["sections"][0]["facts"][-1]["sources"][0]["state"] is None
    assert sorted(_changes(middle)) == sorted([("added", replaced), ("replaced", old), ("withdrawn", withdrawn),
                                               ("source added", kept), ("added", guess)])
    [change] = [change for change in middle["changes"] if change["change"] == "replaced"]
    assert (change["other_id"], change["other_text"]) == (replaced, "The editor is helix")
    assert _changes(pages.build(db, since="2026-06-10")) == [("confirmed", guess)]
    assert "changes" not in pages.build(db)
    assert pages.list_pages(db, at="2026-04-01") == []


def test_past_conflicts_are_contested_only_while_open(runtime):
    db = runtime["db"]
    first, second = _remember(runtime, "The api port is 8080"), _remember(runtime, "The api port is 9090")
    _move_to(db, "2026-05-01")
    [proposal] = proposals.select(db)
    review.accept(db, proposal["id"], resolution="keep-both", date="2026-05-20")
    _move_to(db, "2026-06-01")
    then = pages.build(db, at="2026-05-10")
    assert _ids(then)["contested"] == [second, first]
    assert then["contested"][0]["conflicts"][0]["fact"]["id"] == first
    json.dumps(then)
    now = pages.build(db, since="2026-05-10")
    assert _ids(now)["contested"] == [] and _ids(now)["not_in_force"] == [first]
    assert sorted(_changes(now)) == [("conflict closed", first), ("dated", first), ("dated", second)]


def test_a_merged_duplicate_is_not_called_replaced(runtime):
    db = runtime["db"]
    first, second = _remember(runtime, "The api port is 8080"), _remember(runtime, "The api port is 9090")
    [proposal] = proposals.select(db)
    review.accept(db, proposal["id"], resolution="duplicate")
    changes = _changes(pages.build(db, since="2026-05-10"))
    assert ("merged", second) in changes and ("replaced", second) not in changes
    assert _ids(pages.build(db))["sections"] == {"general": [first]}


@pytest.mark.parametrize("days", [{"at": "ieri"}, {"since": "2026-13-01"}, {"at": "2999-01-01"},
                                  {"since": "2999-01-01"}, {"at": "2026-05-01", "since": "2026-05-02"}])
def test_wrong_days_are_refused(runtime, days):
    with pytest.raises(ValueError):
        pages.build(runtime["db"], **days)


def test_the_tool_is_bounded_and_reads_only(runtime, monkeypatch):
    monkeypatch.setattr(pages, "MCP_FACTS", 3)
    monkeypatch.setattr(pages, "MCP_CHANGES", 2)
    port, new_port = _remember(runtime, "The api port is 8080"), _remember(runtime, "The api port is 9090")
    cited = _remember(runtime, UV)
    for name in ("one", "two", "three"):
        _cite(runtime, cited, UV, name)
    _remember(runtime, "Beve tisane", status="candidate", origin="agent")
    before = runtime["db"].total_changes
    page = _call(runtime, {"since": "2026-05-10"})
    assert runtime["db"].total_changes == before
    assert set(page) == {"scope", "at", "last_change", "sections", "contested", "candidates", "not_in_force",
                         "changes", "omitted", "other_pages"}
    assert _ids(page)["contested"] == [new_port, port] and _ids(page)["candidates"] == []
    assert len(page["sections"][0]["facts"][0]["sources"]) == 2
    assert len(page["changes"]) == 2 and page["omitted"]["facts"] == 1 and page["omitted"]["changes"] > 0
    assert _call(runtime, {"scope": ALPHA})["other_pages"] == [{"scope": "global", "facts": 4}]


def test_the_command_lists_and_shows_pages(runtime, capsys):
    assert cli.main(["pages"]) == 0
    assert "no facts yet" in capsys.readouterr().out
    fact_id = _remember(runtime, UV, category="habit")
    _remember(runtime, "The api port is 8080")
    _remember(runtime, "The api port is 9090")
    _cite(runtime, fact_id, UV)
    assert cli.main(["pages"]) == 0
    assert capsys.readouterr().out.split() == ["3", "global"]
    assert cli.main(["pages", "global", "--since", "2026-05-10"]) == 0
    shown = capsys.readouterr().out
    assert "## habit" in shown and UV in shown and "[document no longer indexed]" in shown
    assert "against #" in shown and "no recorded source" in shown and "source added" in shown
    assert cli.main(["pages", "global", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "global"
    assert cli.main(["pages", "--since", "2026-05-10"]) == 2
    assert cli.main(["pages", "global", "--at", "ieri"]) == 1
