"""Where facts come from (ADR 21): the table, its migration, and what keeps a source. Synthetic data only."""

import asyncio
import json
import os
import sqlite3

import pytest

from knowledge_os import dreaming, maintenance, memory, purge, restore, retain, review
from knowledge_os.agents import hooks
from knowledge_os.agents.mcp_server import build_server
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.store import db as store_db
from knowledge_os.store import documents, fact_sources, facts, proposals
from knowledge_os.store.db import StoreError, get_meta, open_store, run_in_transaction

UV = "Uso sempre uv per i pacchetti Python."
BRIEF = "Preferisco le risposte brevi."
PAST = "2020-01-01T10:00:00+00:00"
FUTURE = "2999-01-01T10:00:00+00:00"


@pytest.fixture
def rt(runtime):
    runtime["config"]["memory"]["learn_from_sessions"] = True
    retain.skip(runtime["db"])
    return runtime


def _session(rt, name, text, began=PAST, reply="Va bene.", cwd="/work/alpha"):
    doc = {"uri": f"claude-code:{name}", "title": f"alpha: {name}", "kind": "transcript",
           "text": f"**User:** {text}\n\n**Assistant:** {reply} {name}", "created_at": began, "updated_at": began,
           "meta": {"cwd": cwd}}
    index_document(rt["db"], rt["embedder"], rt["config"], "sessions", doc, name + text)


def _dream(rt):
    return dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions)["learned"]


# Learn a fact from a session and accept it. Returns its id.
def _learned(rt, name="one", text=UV, **options):
    _session(rt, name, text, **options)
    [proposal_id] = _dream(rt)["proposed"]
    shown = review.accept(rt["db"], proposal_id, embedder=rt["embedder"], config=rt["config"])
    return shown["older"]["id"]


def _sources(db, fact_id):
    return fact_sources.attach(db, [{"id": fact_id}])[0]["sources"]


def _rows(db):
    return [tuple(row) for row in db.execute(
        "SELECT fact_id, source, uri, title, date, quote, chunk_hash, position, proposal_id FROM fact_sources "
        "ORDER BY fact_id, uri, quote")]


# Turn a database into what version 4 left on disk: the same without the table.
def _as_version_4(db):
    db.execute("DROP TABLE fact_sources")
    db.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")


def _history(db):
    return [[tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("facts", "fact_events", "proposals")]


# ------------------------------------------------------------- acceptance


def test_an_accepted_fact_cites_its_passage(rt):
    db = rt["db"]
    fact_id = _learned(rt)
    [source] = _sources(db, fact_id)
    assert (source["source"], source["uri"], source["quote"]) == ("sessions", "claude-code:one", UV)
    assert source["quote"] in documents.get_document(db, source["document_id"])["text"]
    row = db.execute("SELECT * FROM fact_sources").fetchone()
    text = db.execute("SELECT text FROM chunks WHERE hash = ?", (row["chunk_hash"],)).fetchone()["text"]
    assert text[row["position"]:].startswith(UV)
    assert proposals.get(db, row["proposal_id"])["fact_id"] == fact_id


# ---------------------------------------------------------------- migration


def test_version_4_is_filled_from_accepted_proposals_only(rt, tmp_path):
    db = rt["db"]
    first = _learned(rt)
    second = _learned(rt, "two", "Uso sempre uv per tutti i pacchetti Python.")
    plain = memory.remember(db, rt["embedder"], rt["config"], "The backup server is in the cellar")["fact"]["id"]
    _session(rt, "three", BRIEF)
    [waiting] = _dream(rt)["proposed"]
    _session(rt, "four", "Preferisco le tabelle corte.")
    [rejected] = _dream(rt)["proposed"]
    review.reject(db, rejected)
    pair = run_in_transaction(db, lambda db: proposals.add(
        db, "test-pair", "duplicate", "test", fact_id=first, other_id=second, resolution="duplicate"))
    review.accept(db, pair)
    expected, history = _rows(db), _history(db)
    assert {row[0] for row in expected} == {first, second} and len(expected) == 3
    _as_version_4(db)

    path = tmp_path / "data" / "kos.db"
    upgraded = open_store(path)
    try:
        assert get_meta(upgraded, "schema_version") == "5"
        assert _rows(upgraded) == expected, "the same rows as if version 5 had always been there"
        assert _history(upgraded) == history, "nothing else changed"
        assert _sources(upgraded, plain) == [], "no source is guessed"
        assert proposals.get(upgraded, waiting)["status"] == "open"
    finally:
        upgraded.close()
    again = open_store(path)
    assert _rows(again) == expected
    again.close()


def test_an_interrupted_migration_starts_again(rt, tmp_path, monkeypatch):
    fact_id = _learned(rt)
    expected = _rows(rt["db"])
    _as_version_4(rt["db"])
    path = tmp_path / "data" / "kos.db"
    original = fact_sources.fill_from_proposals

    def failing(db):
        original(db)
        raise KeyboardInterrupt

    monkeypatch.setattr(fact_sources, "fill_from_proposals", failing)
    with pytest.raises(KeyboardInterrupt):
        open_store(path)
    assert get_meta(rt["db"], "schema_version") == "4"
    assert not rt["db"].execute("SELECT 1 FROM sqlite_master WHERE name = 'fact_sources'").fetchone()
    monkeypatch.setattr(fact_sources, "fill_from_proposals", original)
    open_store(path).close()
    assert _rows(rt["db"]) == expected and expected[0][0] == fact_id


def test_a_reused_chunk_id_is_not_believed(rt, tmp_path):
    db = rt["db"]
    fact_id = _learned(rt)
    # Evidence of version 4: no hash. Its chunk is gone and the id has another text.
    db.execute("UPDATE proposals SET evidence = json_remove(evidence, '$[0].chunk_hash')")
    db.execute("UPDATE chunks SET text = 'something else', hash = 'other'")
    _as_version_4(db)
    open_store(tmp_path / "data" / "kos.db").close()
    row = db.execute("SELECT * FROM fact_sources").fetchone()
    assert (row["fact_id"], row["quote"], row["chunk_hash"], row["position"]) == (fact_id, UV, "", None)


def test_an_empty_database_gets_an_empty_table(tmp_path):
    db = open_store(tmp_path / "new.db")
    assert get_meta(db, "schema_version") == "5" and _rows(db) == []
    db.close()


def test_an_older_program_refuses_the_new_database(runtime, tmp_path, monkeypatch):
    monkeypatch.setattr(store_db, "SCHEMA_VERSION", 4)
    with pytest.raises(StoreError, match=r"schema 5 is newer than this program \(4\)"):
        open_store(tmp_path / "data" / "kos.db")


def test_backups_of_both_versions_can_be_restored(rt):
    db, config = rt["db"], rt["config"]
    fact_id = _learned(rt)
    expected = _rows(db)
    new = maintenance.backup(db, config).name
    old = "kos-old.db"
    folder = os.path.join(config["data_dir"], "backups")
    with open(os.path.join(folder, new), "rb") as source, open(os.path.join(folder, old), "wb") as target:
        target.write(source.read())
    copy = sqlite3.connect(os.path.join(folder, old), isolation_level=None)
    _as_version_4(copy)
    copy.close()
    for name in (old, new):
        db.execute("DELETE FROM fact_sources")
        restore.restore(db, config, name)
        assert get_meta(db, "schema_version") == "5"
        assert _rows(db) == expected and _sources(db, fact_id)
    check = sqlite3.connect(os.path.join(folder, old))
    assert check.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "4"
    check.close()


# --------------------------------------------------------------- provenance


def test_a_source_outlives_its_document_and_finds_it_again(rt):
    db = rt["db"]
    fact_id = _learned(rt)
    before = _rows(db)
    documents.delete_documents(db, "sessions", ["claude-code:one"])
    documents.collect_garbage(db)
    [source] = _sources(db, fact_id)
    assert source["document_id"] is None and source["quote"] == UV and source["title"] == "alpha: one"
    _session(rt, "one", UV + " Altro testo.")
    [source] = _sources(db, fact_id)
    assert documents.get_document(db, source["document_id"])["uri"] == "claude-code:one"
    purge.purge_source(db, rt["config"], "sessions")
    assert _sources(db, fact_id)[0]["document_id"] is None
    assert _rows(db) == before


def test_a_replacement_does_not_inherit_the_sources(rt):
    old = _learned(rt)
    new = memory.supersede(rt["db"], rt["embedder"], rt["config"], old, "Uso poetry per i pacchetti")["fact"]["id"]
    assert len(_sources(rt["db"], old)) == 1 and _sources(rt["db"], new) == []


# --------------------------------------------------------- repeated evidence


# (when the session began, whether it counts as one more piece of evidence)
@pytest.mark.parametrize("began, counted", [(FUTURE, True), (PAST, False), (None, False), ("2999-01-01", False)])
def test_only_a_session_begun_later_is_independent(rt, began, counted):
    db = rt["db"]
    fact_id = memory.remember(db, rt["embedder"], rt["config"], UV)["fact"]["id"]
    _session(rt, "later", UV, began=began)
    learned = _dream(rt)
    assert learned["restated"] == [fact_id] and learned["proposed"] == []
    assert facts.get(db, fact_id)["evidence"] == (2 if counted else 1)
    assert len(_sources(db, fact_id)) == 1, "the source is recorded either way"


def test_a_session_counts_once_and_two_sessions_twice(rt):
    db = rt["db"]
    fact_id = memory.remember(db, rt["embedder"], rt["config"], UV)["fact"]["id"]
    _session(rt, "a", UV, began=FUTURE)
    _session(rt, "b", UV, began=FUTURE)
    _dream(rt)
    assert facts.get(db, fact_id)["evidence"] == 3
    _session(rt, "a", UV, began=FUTURE, reply="Certo.")
    assert _dream(rt)["read"] == 1
    db.execute("UPDATE meta SET value = '0' WHERE key = ?", (retain.POSITION,))
    _dream(rt)
    assert facts.get(db, fact_id)["evidence"] == 3 and len(_sources(db, fact_id)) == 2


def test_other_projects_retired_facts_and_the_model_do_not_count(rt):
    db = rt["db"]
    fact_id = memory.remember(db, rt["embedder"], rt["config"], UV, scope="/work/beta")["fact"]["id"]
    _session(rt, "elsewhere", UV, began=FUTURE)
    assert _dream(rt)["restated"] == []
    _session(rt, "here", UV, began=FUTURE, cwd="/work/beta")
    chunk = db.execute("SELECT id, text FROM chunks ORDER BY id DESC LIMIT 1").fetchone()
    outcome = {"proposed": [], "reinforced": [], "restated": []}
    found = [{"text": UV, "quote": UV, "confidence": 1.0}]
    retain.record(db, chunk, found, "extraction-test", "", outcome, model="fake-small")
    assert outcome["restated"] == [fact_id] and facts.get(db, fact_id)["evidence"] == 1
    memory.retire(db, fact_id)
    _session(rt, "again", UV, began=FUTURE, cwd="/work/beta")
    learned = _dream(rt)
    assert learned["restated"] == learned["proposed"] == []


# ------------------------------------------------------------------ reading


def _call(server, name, arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result.content
    return result.structured_content["result"]


def test_mcp_facts_have_a_bounded_list_of_sources(rt):
    db = rt["db"]
    fact_id = memory.remember(db, rt["embedder"], rt["config"], UV)["fact"]["id"]
    entries = []
    for number in range(8):
        entries.append({"source": "s", "uri": f"u{number}", "title": "t", "date": PAST, "quote": "word " * 200})
    run_in_transaction(db, fact_sources.add, fact_id, entries)
    server = build_server(rt)
    plain = memory.list_facts(db)[0]
    for name, arguments in (("recall", {"query": UV}), ("list_facts", {})):
        [fact] = _call(server, name, arguments)
        found = fact.pop("sources")
        fact.pop("score", None)
        assert fact == plain, "the other fields are as before"
        assert [source["uri"] for source in found] == ["u7", "u6", "u5", "u4", "u3"]
        assert max(len(source["quote"]) for source in found) <= fact_sources.QUOTE_CHARS + 3


def test_hooks_inject_no_sources(rt):
    _learned(rt)
    payload = {"cwd": "/work/alpha", "prompt": UV}
    text = hooks.session_start(rt, payload) + hooks.prompt_context(rt, payload)
    without = json.dumps(text)
    rt["db"].execute("DELETE FROM fact_sources")
    assert json.dumps(hooks.session_start(rt, payload) + hooks.prompt_context(rt, payload)) == without
