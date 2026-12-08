import pytest

from knowledge_os import store
from knowledge_os.ingest import index_document, prepare_chunks


def _doc(uri, text, title="t", kind="note"):
    return {"uri": uri, "title": title, "kind": kind, "text": text, "meta": {}}


def test_identical_text_is_stored_once_with_all_provenance(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    shared = "The quarterly report is due on Friday."
    embedded_a = index_document(db, embedder, config, "mail", _doc("a", shared), "f1")
    embedded_b = index_document(db, embedder, config, "notes", _doc("b", shared), "f1")
    assert embedded_a == 1
    assert embedded_b == 0  # content addressing: no second embedding call
    assert store.totals(db)["chunks"] == 1
    chunk_id = db.execute("SELECT id FROM chunks").fetchone()["id"]
    sources = []
    for entry in store.provenance(db, [chunk_id])[chunk_id]:
        sources.append(entry["source"])
    assert sorted(sources) == ["mail", "notes"]


def test_get_document_rebuilds_text(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    text = "# Title\n\n" + "\n\n".join([f"Paragraph {i} with some words in it." for i in range(20)])
    index_document(db, embedder, config, "notes", _doc("long", text), "f1")
    document_id = db.execute("SELECT id FROM documents WHERE source = ? AND uri = ?", ("notes", "long")).fetchone()["id"]
    document = store.get_document(db, document_id)
    assert document["chunks"] > 1
    assert document["text"] == text


def test_rewrite_reuses_chunks_and_garbage_collects_orphans(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    index_document(db, embedder, config, "notes", _doc("n", "first paragraph\n\nsecond paragraph"), "f1")
    assert store.totals(db)["chunks"] == 1
    index_document(db, embedder, config, "notes", _doc("n", "brand new text"), "f2")
    assert store.collect_garbage(db) == 1
    assert store.totals(db)["chunks"] == 1
    assert store.document_fingerprints(db, "notes") == {"n": "f2"}


def test_delete_documents_then_gc(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    index_document(db, embedder, config, "notes", _doc("x", "only here"), "f")
    assert store.delete_documents(db, "notes", ["x"]) == 1
    store.collect_garbage(db)
    assert store.totals(db) == {"documents": 0, "chunks": 0, "chunk_links": 0, "live_facts": 0}


def test_missing_vector_rolls_back_whole_document(runtime):
    db = runtime["db"]
    digest, chunks = prepare_chunks("needs a vector", runtime["config"])
    with pytest.raises(store.StoreError):
        store.write_document(db, "notes", _doc("v", "needs a vector"), "f", digest, chunks, vectors={})
    assert store.totals(db)["documents"] == 0


def test_generation_increases_on_every_change(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    start = store.generation(db)
    index_document(db, embedder, config, "notes", _doc("g", "some text"), "f")
    after_write = store.generation(db)
    store.delete_documents(db, "notes", ["g"])
    assert start < after_write < store.generation(db)


def test_embedding_identity_is_enforced(runtime):
    db = runtime["db"]
    store.check_embedding_identity(db, "model-a", 64)
    store.check_embedding_identity(db, "model-a", 64)
    with pytest.raises(store.StoreError, match="reindex"):
        store.check_embedding_identity(db, "model-b", 64)
    with pytest.raises(store.StoreError):
        store.check_embedding_identity(db, "model-a", 128)


def test_filters_and_keyword_search(runtime):
    db, embedder, config = runtime["db"], runtime["embedder"], runtime["config"]
    index_document(db, embedder, config, "notes", _doc("1", "apples and pears", kind="note"), "f")
    index_document(db, embedder, config, "mail", _doc("2", "pears are ripe", kind="mail"), "f")
    pear_hits = store.keyword_search(db, "pears", 10)
    assert len(pear_hits) == 2
    allowed = store.filtered_chunk_ids(db, sources=["mail"])
    assert len(store.keyword_search(db, "pears", 10, allowed)) == 1
    assert store.filtered_chunk_ids(db) is None
    # FTS syntax in user input must not raise.
    assert store.keyword_search(db, 'pears" OR NEAR(', 10) is not None


def test_newer_schema_is_refused(tmp_path):
    db = store.open_store(tmp_path / "x.db")
    store.set_meta(db, "schema_version", "999")
    db.close()
    with pytest.raises(store.StoreError):
        store.open_store(tmp_path / "x.db")
