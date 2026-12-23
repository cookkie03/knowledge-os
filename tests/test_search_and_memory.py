import pytest

from knowledge_os import dreaming, memory
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.search import extract_identifiers, search, title_overlap
from knowledge_os.store import runs, vectors


def _add(rt, source, uri, text, kind="note", updated_at=None):
    doc = {"uri": uri, "title": uri.title(), "kind": kind, "text": text, "updated_at": updated_at, "meta": {}}
    index_document(rt["db"], rt["embedder"], rt["config"], source, doc, "f")


@pytest.fixture
def corpus(runtime):
    _add(runtime, "notes", "garden", "tomatoes need sun and water every morning", updated_at="2024-01-01")
    _add(runtime, "notes", "bikes", "lubricate the bicycle chain regularly", updated_at="2025-06-01")
    _add(runtime, "mail", "invoice", "invoice INV-2024-0042 was paid by bank transfer", kind="mail", updated_at="2025-07-01")
    _add(runtime, "mail", "server", "the job writes backups to /srv/backups/nightly", kind="mail", updated_at="2025-08-01")
    return runtime


def test_semantic_search_ranks_word_overlap_first(corpus):
    hits = search(corpus["db"], corpus["embedder"], corpus["config"], "sun for tomatoes")
    assert hits[0]["sources"][0]["uri"] == "garden"
    assert hits[0]["score"] > hits[-1]["score"]
    assert {"document_id", "source", "uri", "title", "kind", "date", "position"} <= set(hits[0]["sources"][0])


def test_filters(corpus):
    db, emb, cfg = corpus["db"], corpus["embedder"], corpus["config"]
    only_mail = search(db, emb, cfg, "chain backups invoice", sources=["mail"])
    for hit in only_mail:
        assert hit["sources"][0]["source"] == "mail"
    recent = search(db, emb, cfg, "chain backups invoice tomatoes", since="2025-07-01")
    uris = sorted(hit["sources"][0]["uri"] for hit in recent)
    assert uris == ["invoice", "server"]
    assert search(db, emb, cfg, "anything", sources=["no-such-source"]) == []


def test_keyword_mode(corpus):
    hits = search(corpus["db"], corpus["embedder"], corpus["config"], "bicycle", mode="keyword")
    assert [hit["sources"][0]["uri"] for hit in hits] == ["bikes"]


def test_identifier_boost_brings_exact_match_first(corpus):
    hits = search(corpus["db"], corpus["embedder"], corpus["config"], "status of INV-2024-0042 please")
    assert hits[0]["sources"][0]["uri"] == "invoice"
    path_hits = search(corpus["db"], corpus["embedder"], corpus["config"], "where is /srv/backups/nightly")
    assert path_hits[0]["sources"][0]["uri"] == "server"


def test_title_overlap_counts_the_longer_words_of_the_query():
    assert title_overlap("Il preventivo del progetto Airone", "Airone - preventivo di spesa") == pytest.approx(2 / 3)
    assert title_overlap("the end of it", "the end of it") == 0.0  # only short words
    assert title_overlap("garden plan", "") == 0.0


def test_title_boost_finds_the_note_that_names_its_subject_only_in_the_title(runtime):
    for name, days in (("heron", "eleven"), ("falcon", "twelve"), ("osprey", "thirteen")):
        _add(runtime, "notes", name, f"the supplier delivers {days} days late")
    query = "how late is the supplier of osprey"
    config = runtime["config"]
    trace = {}
    hits = search(runtime["db"], runtime["embedder"], config, query, trace=trace)
    assert hits[0]["sources"][0]["title"] == "Osprey"
    # Query words: late, supplier, osprey. One of three is in the title.
    dense = trace["dense_scores"][hits[0]["chunk_id"]]
    assert hits[0]["score"] == pytest.approx(dense + config["search"]["title_boost"] / 3, abs=1e-3)
    config["search"]["title_boost"] = 0
    without = search(runtime["db"], runtime["embedder"], config, query)
    assert max(hit["score"] for hit in without) < hits[0]["score"]


def test_extract_identifiers_ignores_plain_words():
    assert extract_identifiers("what did we decide about the garden") == []
    found = extract_identifiers("error ERR_CONN_RESET in kb_router.py for user@example.org at /var/log/app")
    assert "ERR_CONN_RESET" in found
    assert "kb_router.py" in found
    assert "user@example.org" in found
    assert "/var/log/app" in found


def test_context_and_per_document_cap(runtime):
    paragraphs = []
    for index in range(12):
        paragraphs.append(f"section {index} talks about rivers and lakes " + "filler " * 20)
    _add(runtime, "notes", "water", "\n\n".join(paragraphs))
    hits = search(runtime["db"], runtime["embedder"], runtime["config"], "rivers and lakes", k=10, context=1)
    assert 1 <= len(hits) <= runtime["config"]["search"]["max_per_document"]
    assert hits[0]["context_before"] or hits[0]["context_after"]


def test_snapshot_refreshes_after_changes(runtime):
    _add(runtime, "notes", "one", "alpha beta gamma")
    search(runtime["db"], runtime["embedder"], runtime["config"], "alpha")
    first = vectors.load(runtime["db"], runtime["config"]["data_dir"], 64)["generation"]
    _add(runtime, "notes", "two", "delta epsilon")
    hits = search(runtime["db"], runtime["embedder"], runtime["config"], "delta epsilon")
    assert hits[0]["sources"][0]["uri"] == "two"
    assert vectors.load(runtime["db"], runtime["config"]["data_dir"], 64)["generation"] > first


def test_empty_index_and_empty_query(runtime):
    assert search(runtime["db"], runtime["embedder"], runtime["config"], "anything") == []
    assert search(runtime["db"], runtime["embedder"], runtime["config"], "   ") == []


# ------------------------------------------------------------------- memory


def _age_events(db, days):
    db.execute("UPDATE fact_events SET at = datetime(at, ?)", (f"-{days} days",))


def test_restating_promotes_only_on_independent_evidence(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    first = memory.remember(db, emb, cfg, "The user prefers uv over pip", origin="agent", status="candidate")
    assert first["action"] == "created" and first["fact"]["status"] == "candidate"
    same_day = memory.remember(db, emb, cfg, "the user  prefers uv over pip", origin="agent", status="candidate")
    assert same_day["action"] == "reinforced"
    assert same_day["fact"]["status"] == "candidate" and same_day["fact"]["evidence"] == 1
    _age_events(db, 1)
    next_day = memory.remember(db, emb, cfg, "The user prefers uv over pip", origin="agent", status="candidate")
    assert next_day["action"] == "promoted"
    assert next_day["fact"]["id"] == first["fact"]["id"]
    assert next_day["fact"]["status"] == "active" and next_day["fact"]["evidence"] == 2


def test_user_statement_promotes_a_candidate(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, emb, cfg, "staging runs on port 8080", origin="agent", status="candidate")
    result = memory.remember(db, emb, cfg, "staging runs on port 8080", origin="user")
    assert result["action"] == "promoted" and result["fact"]["status"] == "active"


def test_remember_reports_similar_and_scrubs(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, emb, cfg, "deploys use systemd user units on the server")
    result = memory.remember(db, emb, cfg, "deploys use systemd user units on the mini server")
    assert result["similar"] and result["similar"][0]["score"] >= cfg["memory"]["near_duplicate"]
    secret = memory.remember(db, emb, cfg, "the api_key=supersecretvalue is in the vault")
    assert "supersecretvalue" not in secret["fact"]["text"]


def test_supersede_retire_and_history(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    old = memory.remember(db, emb, cfg, "the meeting is on Monday")["fact"]
    result = memory.supersede(db, emb, cfg, old["id"], "the meeting moved to Tuesday")
    assert result["superseded"]["status"] == "superseded"
    assert result["superseded"]["superseded_by"] == result["fact"]["id"]
    events = [event["event"] for event in memory.history(db, old["id"])]
    assert events == ["created", "superseded"]
    memory.retire(db, result["fact"]["id"], reason="meeting cancelled")
    with pytest.raises(memory.FactError):
        memory.retire(db, result["fact"]["id"])
    with pytest.raises(memory.FactError):
        memory.confirm(db, old["id"])
    live = memory.recall(db, emb, "meeting day")
    assert live == []


def test_recall_flags_candidates_and_respects_scope(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, emb, cfg, "tests run with pytest in project alpha", scope="/work/alpha", status="candidate")
    memory.remember(db, emb, cfg, "tests run with jest in project beta", scope="/work/beta")
    alpha = memory.recall(db, emb, "how do tests run", scope="/work/alpha")
    assert [fact["scope"] for fact in alpha] == ["/work/alpha"]
    assert alpha[0]["status"] == "candidate"
    assert memory.recall(db, emb, "how do tests run", include_candidates=False, scope="/work/alpha") == []
    nested = memory.recall(db, emb, "how do tests run", scope="/work/alpha/src")
    assert [fact["scope"] for fact in nested] == ["/work/alpha"]


def test_dream_promotes_and_reports_without_merging(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    active = memory.remember(db, emb, cfg, "backups run every night at two")["fact"]
    candidate = memory.remember(db, emb, cfg, "backups run every night at two am", status="candidate", origin="agent")["fact"]
    base = "coffee tastes better without sugar when brewed slowly with fresh beans and filtered water"
    memory.remember(db, emb, cfg, base)
    memory.remember(db, emb, cfg, base + " daily")
    evidenced = memory.remember(db, emb, cfg, "the cache lives in redis", status="candidate", origin="agent")["fact"]
    db.execute("UPDATE facts SET evidence = 2 WHERE id = ?", (evidenced["id"],))
    report = dreaming.dream(db, cfg, emb.dimensions)
    assert report["promoted"] == [evidenced["id"]]
    pairs = [entry["facts"] for entry in report["review"]]
    assert [candidate["id"], active["id"]] in pairs, "a near match is reported, never merged"
    assert memory.list_facts(db, status="superseded") == []
    assert runs.totals(db)["live_facts"] == 5


def test_supersede_refuses_a_fact_that_is_no_longer_live(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    old = memory.remember(db, emb, cfg, "the build uses make")["fact"]
    memory.retire(db, old["id"])
    with pytest.raises(memory.FactError):
        memory.supersede(db, emb, cfg, old["id"], "the build uses just")
    assert runs.totals(db)["live_facts"] == 0


def test_ollama_query_is_tried_once_and_cached(monkeypatch):
    from knowledge_os.embedding import EmbeddingError, OllamaEmbedder

    embedder = OllamaEmbedder("http://127.0.0.1:1", "m", 4, query_instruction="Q: ", query_timeout=2)
    calls = []

    def fake_post(texts, timeout, attempts=4):
        calls.append((texts, timeout, attempts))
        return [[1.0, 0.0, 0.0, 0.0]]

    monkeypatch.setattr(embedder, "_post", fake_post)
    first = embedder.embed_query("where is the garden")
    second = embedder.embed_query("where is the garden")
    assert first is second
    assert calls == [(["Q: where is the garden"], 2, 1)]

    def failing_post(texts, timeout, attempts=4):
        raise EmbeddingError("busy")

    monkeypatch.setattr(embedder, "_post", failing_post)
    with pytest.raises(EmbeddingError):
        embedder.embed_query("another question")


def test_snapshot_replaced_by_another_process_is_reloaded(runtime, monkeypatch):
    # D8: between refresh() and np.load another process may publish a newer
    # snapshot and delete the one we were about to read.
    doc = {"uri": "k", "title": "K", "kind": "note", "text": "kettles boil water quickly", "meta": {}}
    index_document(runtime["db"], runtime["embedder"], runtime["config"], "notes", doc, "f")
    real = vectors.refresh
    calls = []

    def vanished_first(db, data_dir, dimensions):
        calls.append(1)
        published = real(db, data_dir, dimensions)
        return published + 1000 if len(calls) == 1 else published

    monkeypatch.setattr(vectors, "refresh", vanished_first)
    vectors._CACHE.clear()
    index = vectors.load(runtime["db"], runtime["config"]["data_dir"], runtime["embedder"].dimensions)
    assert index["ids"].shape[0] == 1 and len(calls) == 2


def test_since_must_be_an_iso_date(runtime):
    # D12: "last week" was compared as a string and silently filtered wrongly.
    doc = {"uri": "k", "title": "K", "kind": "note", "text": "kettles boil water quickly", "meta": {},
           "updated_at": "2026-03-01T10:00:00+00:00"}
    index_document(runtime["db"], runtime["embedder"], runtime["config"], "notes", doc, "f")
    with pytest.raises(ValueError, match="ISO date"):
        search(runtime["db"], runtime["embedder"], runtime["config"], "kettles", since="last week")
    assert search(runtime["db"], runtime["embedder"], runtime["config"], "kettles", since="2026-02-01")
    assert search(runtime["db"], runtime["embedder"], runtime["config"], "kettles", since="2026-02-01T00:00:00Z")
    assert not search(runtime["db"], runtime["embedder"], runtime["config"], "kettles", since="2026-04-01")


def test_list_facts_filters_by_text_ignoring_case(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, embedder, config, "Prefers Green tea in the morning.", status="active")
    memory.remember(db, embedder, config, "Uses metric units.", status="active")
    memory.remember(db, embedder, config, "Green is the favourite colour.", status="candidate")
    found = memory.list_facts(db, text="green")
    assert sorted(fact["text"] for fact in found) == ["Green is the favourite colour.",
                                                      "Prefers Green tea in the morning."]
    assert [fact["text"] for fact in memory.list_facts(db, status="active", text="GREEN")] == [
        "Prefers Green tea in the morning."]
    assert memory.list_facts(db, text="100%") == []
