"""Dashboard v2 tests (docs/specs/dashboard-v2.md): search, document browsing
and the fact text filter, through the HTTP API of a real server on an
ephemeral loopback port. All documents and facts are synthetic."""

import hashlib
import socket

import numpy as np

import test_dashboard
from knowledge_os import memory
from knowledge_os.dashboard import browse
from knowledge_os.embedding import EmbeddingError
from knowledge_os.store import documents

# The v1 server fixtures (a running dashboard with a fake systemd), reused
# under the same names so pytest finds them in this module.
dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system


# Write one synthetic document whose chunks are the given texts. Chunks with
# the same text are shared between documents, as after a real ingest.
def _add_document(runtime, source, uri, title, texts, kind="note", updated_at=None):
    chunks = []
    for text in texts:
        chunks.append({"hash": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text})
    matrix = runtime["embedder"].embed_documents(texts)
    vectors = {}
    for index, chunk in enumerate(chunks):
        vectors[chunk["hash"]] = np.asarray(matrix[index], dtype=np.float32).tobytes()
    doc = {"uri": uri, "title": title, "kind": kind, "updated_at": updated_at}
    return documents.write_document(runtime["db"], source, doc, uri, uri, chunks, vectors)


GARDEN = ["Tomatoes need full sun and regular watering.", "Basil grows well next to tomatoes."]
BIKES = ["Clean and lubricate the chain every 300 kilometres.", "Check tyre pressure weekly."]


def _seed(runtime):
    garden = _add_document(runtime, "notes", "notes/garden.md", "Garden", GARDEN, updated_at="2026-03-01")
    bikes = _add_document(runtime, "notes", "notes/bikes.md", "Bicycle maintenance", BIKES,
                          updated_at="2026-05-01")
    chat = _add_document(runtime, "chats", "chat/1", "Chat about basil", ["Basil grows well next to tomatoes."],
                         kind="conversation", updated_at="2026-04-01")
    return {"garden": garden, "bikes": bikes, "chat": chat}


# --- search -------------------------------------------------------------------

def test_keyword_search_returns_text_context_and_sources(dashboard, runtime):
    ids = _seed(runtime)
    status, body = dashboard.get("/api/search?q=lubricate&mode=keyword")
    assert status == 200
    assert body["mode"] == "keyword" and body["notice"] == ""
    hit = body["hits"][0]
    assert hit["text"] == BIKES[0]
    assert hit["context_after"] == BIKES[1]
    assert hit["sources"][0]["document_id"] == ids["bikes"]
    assert hit["sources"][0]["title"] == "Bicycle maintenance"


def test_semantic_search_applies_filters_and_lists_matching_facts(dashboard, runtime):
    _seed(runtime)
    memory.remember(runtime["db"], runtime["embedder"], runtime["config"], "Grows basil on the balcony.",
                    status="active")
    memory.remember(runtime["db"], runtime["embedder"], runtime["config"], "Basil is an old idea.",
                    status="active")
    memory.retire(runtime["db"], runtime["db"].execute("SELECT id FROM facts WHERE text LIKE 'Basil is%'")
                  .fetchone()["id"])
    status, body = dashboard.get("/api/search?q=basil+tomatoes&source=chats")
    assert status == 200 and body["mode"] == "semantic"
    assert [hit["text"] for hit in body["hits"]] == [GARDEN[1]]
    assert "chats" in [entry["source"] for entry in body["hits"][0]["sources"]]
    status, body = dashboard.get("/api/search?q=basil&kind=conversation")
    assert {hit["text"] for hit in body["hits"]} == {GARDEN[1]}
    assert [fact["text"] for fact in body["facts"]] == ["Grows basil on the balcony."]


def test_search_refuses_invalid_parameters(dashboard, runtime):
    _seed(runtime)
    for query in ("q=", "q=+++", "q=" + "x" * 501, "q=basil&mode=fuzzy", "q=basil&k=0", "q=basil&k=51",
                  "q=basil&k=many", "q=basil&since=yesterday"):
        status, body = dashboard.get("/api/search?" + query)
        assert status == 400, query
        assert body["error"]


class DownEmbedder:
    """An embedder whose server does not answer, like a stopped Ollama."""

    dimensions = 64

    def embed_query(self, text):
        raise EmbeddingError("cannot reach the embedding server")


def test_semantic_search_falls_back_to_keyword_when_the_embedder_is_down(dashboard, runtime):
    _seed(runtime)
    dashboard.httpd.embedder = DownEmbedder
    status, body = dashboard.get("/api/search?q=lubricate")
    assert status == 200
    assert body["mode"] == "keyword"
    assert "cannot reach the embedding server" in body["notice"]
    assert body["hits"][0]["text"] == BIKES[0]


def test_a_third_concurrent_search_is_refused(dashboard, runtime):
    _seed(runtime)
    for _ in range(browse.MAX_PARALLEL_SEARCHES):
        browse._search_slots.acquire()
    try:
        assert dashboard.get("/api/search?q=basil")[0] == 409
    finally:
        for _ in range(browse.MAX_PARALLEL_SEARCHES):
            browse._search_slots.release()
    assert dashboard.get("/api/search?q=basil")[0] == 200


def test_access_log_lines_never_contain_the_query(dashboard, runtime, capfd):
    _seed(runtime)
    assert dashboard.get("/api/search?q=secretword&mode=keyword")[0] == 200
    logged = capfd.readouterr().err
    assert "/api/search" in logged
    assert "secretword" not in logged


# --- documents ----------------------------------------------------------------

def test_document_list_filters_sorts_and_pages(dashboard, runtime):
    ids = _seed(runtime)
    status, body = dashboard.get("/api/documents")
    assert status == 200 and body["total"] == 3
    assert [doc["id"] for doc in body["documents"]] == [ids["bikes"], ids["chat"], ids["garden"]]
    assert body["documents"][0]["chunks"] == 2
    status, body = dashboard.get("/api/documents?sort=title&limit=2")
    assert [doc["title"] for doc in body["documents"]] == ["Bicycle maintenance", "Chat about basil"]
    status, body = dashboard.get("/api/documents?sort=title&limit=2&offset=2")
    assert [doc["title"] for doc in body["documents"]] == ["Garden"] and body["total"] == 3
    status, body = dashboard.get("/api/documents?source=notes&title=GARD")
    assert [doc["id"] for doc in body["documents"]] == [ids["garden"]] and body["total"] == 1
    status, body = dashboard.get("/api/documents?kind=conversation")
    assert [doc["id"] for doc in body["documents"]] == [ids["chat"]]
    status, body = dashboard.get("/api/documents?since=2026-04-01")
    assert {doc["id"] for doc in body["documents"]} == {ids["bikes"], ids["chat"]}
    for query in ("sort=size", "limit=0", "limit=201", "offset=-1", "since=soon", "title=" + "x" * 201):
        assert dashboard.get("/api/documents?" + query)[0] == 400, query


def test_document_facets_count_documents(dashboard, runtime):
    _seed(runtime)
    status, body = dashboard.get("/api/documents/facets")
    assert status == 200
    assert body["sources"] == [{"name": "chats", "documents": 1}, {"name": "notes", "documents": 2}]
    assert body["kinds"] == [{"name": "conversation", "documents": 1}, {"name": "note", "documents": 2}]


def test_document_page_pages_its_text_and_lists_shared_chunks(dashboard, runtime):
    ids = _seed(runtime)
    status, body = dashboard.get(f"/api/documents/{ids['garden']}")
    assert status == 200
    assert body["title"] == "Garden" and body["source"] == "notes"
    assert body["text"] == GARDEN[0] + "\n\n" + GARDEN[1]
    assert body["total_chars"] == len(body["text"]) and body["next_offset"] is None
    assert body["shared"] == [{"id": ids["chat"], "source": "chats", "title": "Chat about basil",
                               "uri": "chat/1", "shared_chunks": 1}]
    long_texts = [f"Paragraph {n} " + "word " * 60 for n in range(30)]
    long_id = _add_document(runtime, "notes", "notes/long.md", "Long", long_texts)
    status, first = dashboard.get(f"/api/documents/{long_id}?max_chars=1000")
    assert len(first["text"]) == 1000 and first["next_offset"] == 1000
    status, second = dashboard.get(f"/api/documents/{long_id}?offset=1000&max_chars=1000")
    assert (first["text"] + second["text"]) == "\n\n".join(long_texts)[:2000]
    assert dashboard.get(f"/api/documents/{ids['bikes']}")[1]["shared"] == []
    assert dashboard.get("/api/documents/999999")[0] == 404
    assert dashboard.get(f"/api/documents/{long_id}?max_chars=10")[0] == 400


# --- facts and read-only ------------------------------------------------------

def test_fact_list_filters_by_text(dashboard, runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, embedder, config, "Drinks Green tea.", status="active")
    memory.remember(db, embedder, config, "Green bikes are nice.", status="candidate")
    memory.remember(db, embedder, config, "Uses metric units.", status="candidate")
    status, body = dashboard.get("/api/facts?status=candidate&text=green")
    assert status == 200
    assert [fact["text"] for fact in body["facts"]] == ["Green bikes are nice."]
    assert dashboard.get("/api/facts?text=" + "x" * 201)[0] == 400


def test_browsing_never_changes_the_database_file(dashboard, runtime, tmp_path):
    ids = _seed(runtime)
    runtime["db"].execute("PRAGMA wal_checkpoint(TRUNCATE)")
    database = tmp_path / "data" / "kos.db"
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    for path in ("/api/search?q=basil", "/api/search?q=chain&mode=keyword", "/api/documents",
                 "/api/documents/facets", f"/api/documents/{ids['garden']}", "/api/facts?text=x"):
        assert dashboard.get(path)[0] == 200, path
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_search_lists_facts_that_contain_every_word_of_the_query(dashboard, runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    memory.remember(db, embedder, config, "Grows basil next to the tomatoes.", status="active")
    memory.remember(db, embedder, config, "Basil only, no vegetables.", status="candidate")
    status, body = dashboard.get("/api/search?q=Tomatoes+basil&mode=keyword")
    assert status == 200
    assert [fact["text"] for fact in body["facts"]] == ["Grows basil next to the tomatoes."]


def test_a_malformed_request_line_is_logged_without_its_query(dashboard, capfd):
    with socket.create_connection(("127.0.0.1", dashboard.port), timeout=5) as raw:
        raw.sendall(b"GET /api/search?q=secretword x HTTP/1.1\r\n\r\n")
        raw.recv(4096)
    logged = capfd.readouterr().err
    assert "400" in logged
    assert "secretword" not in logged
