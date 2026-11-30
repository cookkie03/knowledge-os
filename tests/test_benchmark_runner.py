"""Synthetic tests for bench.runner (retrieval eval, embedding cache, identifier detector)."""
import sqlite3
import numpy as np
import pytest
from bench import runner
from bench.runner import (
    evaluate_retrieval, expand_context, get_or_create_embeddings, extract_identifiers,
    truncate_and_normalize,
)


def _mk_chunks(conv_ids):
    return [{"chunk_id": f"c{i}", "conversation_id": cid, "text": f"synthetic text {i}"}
            for i, cid in enumerate(conv_ids)]


def _one_hot(n):
    return np.eye(n, dtype=np.float32)


# ---- fix 1: neighbor expansion ----

def _cross_conv_setup():
    # 10 distractor convs (idx 0-9), then the target conv at idx 10 (adjacent to idx 9),
    # then one more distractor. Query ranks idx 0..9 first; target ranks 11th (outside top 10).
    convs = [f"d{i}" for i in range(10)] + ["target", "d_last"]
    chunks = _mk_chunks(convs)
    emb = _one_hot(len(chunks))
    q = np.zeros(len(chunks), dtype=np.float32)
    for i in range(10):
        q[i] = 1.0 - 0.05 * i
    q[10] = 0.1
    q[11] = 0.05
    q /= np.linalg.norm(q)
    queries = [{"query_id": "q1", "target_conversation_id": "target", "query": "plain words only"}]
    return chunks, queries, emb, np.array([q])


def test_neighbor_expansion_never_crosses_conversations_or_creates_hits():
    chunks, queries, emb, qemb = _cross_conv_setup()
    for window in (0, 1, 2):
        res = evaluate_retrieval(chunks, queries, emb, None, qemb, neighbor_window=window)
        assert res["all"]["recall@10"] == 0.0
        assert res["all"]["recall@5"] == 0.0
        assert res["all"]["mrr"] == 0.0
        assert "c10" not in res["per_query"][0]["context_chunks"]


def test_neighbor_expansion_adds_same_conversation_neighbors_to_context_only():
    convs = ["a", "a", "a", "b", "b"] + [f"d{i}" for i in range(12)]
    chunks = _mk_chunks(convs)
    emb = _one_hot(len(chunks))
    q = np.zeros(len(chunks), dtype=np.float32)
    q[1] = 1.0  # top-ranked chunk is the middle chunk of conv "a"
    q[3] = q[4] = -1.0  # conv "b" ranks last, so it is only reachable as a (forbidden) neighbor
    q[5:] = 0.1
    queries = [{"query_id": "q", "target_conversation_id": "a", "query": "x"}]
    base = evaluate_retrieval(chunks, queries, emb, None, np.array([q]), neighbor_window=0)
    exp = evaluate_retrieval(chunks, queries, emb, None, np.array([q]), neighbor_window=1)
    ctx = exp["per_query"][0]["context_chunks"]
    assert {"c0", "c1", "c2"} <= set(ctx)
    assert "c3" not in ctx  # chunk 3 is adjacent to c2 but belongs to another conversation
    for key in ("all", "standard_30", "cross_lingual_10"):
        assert base[key] == exp[key]
    assert [p["ranked_chunk_ids"] for p in base["per_query"]] == [p["ranked_chunk_ids"] for p in exp["per_query"]]


def test_expand_context_boundaries():
    assert expand_context([0], ["a", "b"], 1) == [0]
    assert expand_context([1], ["a", "a", "a"], 1) == [1, 0, 2]
    assert expand_context([0, 1], ["a", "a"], 1) == [0, 1]  # de-duplicated


# ---- fix 2: embedding cache ----

@pytest.fixture
def stub_embed(monkeypatch, tmp_path):
    calls = []

    def fake(model, texts, batch_size=8):
        calls.append((model, list(texts)))
        out = []
        for t in texts:
            v = np.zeros(8, dtype=np.float32)
            v[sum(map(ord, t)) % 8] = 1.0
            v[0] += 0.5
            out.append(v.tolist())
        return out

    monkeypatch.setattr(runner, "embed_texts", fake)
    monkeypatch.setattr(runner, "DATA_DIR", str(tmp_path))
    return calls


def test_cache_reuses_unchanged_text(stub_embed):
    chunks = [{"chunk_id": "a", "text": "one"}, {"chunk_id": "b", "text": "two"}]
    get_or_create_embeddings("m", chunks, "c.sqlite")
    assert sum(len(t) for _, t in stub_embed) == 2
    get_or_create_embeddings("m", chunks, "c.sqlite")
    assert sum(len(t) for _, t in stub_embed) == 2  # nothing re-embedded


def test_cache_reembeds_when_text_changes_under_same_chunk_id(stub_embed):
    get_or_create_embeddings("m", [{"chunk_id": "a", "text": "old text"}], "c.sqlite")
    emb_new, _ = get_or_create_embeddings("m", [{"chunk_id": "a", "text": "new text!"}], "c.sqlite")
    assert [t for _, ts in stub_embed for t in ts] == ["old text", "new text!"]
    expected = np.array(runner.embed_texts("m", ["new text!"])[0], dtype=np.float32)
    expected /= np.linalg.norm(expected)
    assert np.allclose(emb_new[0], expected)


def test_cache_is_per_model_and_text_key(stub_embed):
    chunks = [{"chunk_id": "a", "text": "body", "text_with_header": "[H]\nbody"}]
    get_or_create_embeddings("m1", chunks, "c.sqlite")
    get_or_create_embeddings("m2", chunks, "c.sqlite")
    get_or_create_embeddings("m1", chunks, "c.sqlite", text_key="text_with_header")
    assert [(m, t) for m, ts in stub_embed for t in ts] == [("m1", "body"), ("m2", "body"), ("m1", "[H]\nbody")]


def test_legacy_chunk_id_table_is_ignored_and_preserved(stub_embed, tmp_path):
    db = tmp_path / "c.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE embeddings (chunk_id TEXT PRIMARY KEY, embedding BLOB)")
    conn.execute("INSERT INTO embeddings VALUES (?, ?)", ("a", np.ones(8, dtype=np.float32).tobytes()))
    conn.commit(); conn.close()
    get_or_create_embeddings("m", [{"chunk_id": "a", "text": "fresh"}], "c.sqlite")
    assert len(stub_embed) == 1  # legacy row not trusted
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 1  # legacy preserved
    assert conn.execute("SELECT COUNT(*) FROM embeddings_v2").fetchone()[0] == 1
    conn.close()


def test_duplicate_texts_embedded_once(stub_embed):
    chunks = [{"chunk_id": "a", "text": "same"}, {"chunk_id": "b", "text": "same"}]
    emb, dim = get_or_create_embeddings("m", chunks, "c.sqlite")
    assert sum(len(t) for _, t in stub_embed) == 1
    assert dim == 8 and np.allclose(emb[0], emb[1])


# ---- fix 6: strict identifier detector ----

@pytest.mark.parametrize("query,expected", [
    ("find 123e4567-e89b-12d3-a456-426614174000 please", {"123e4567-e89b-12d3-a456-426614174000"}),
    ("commit 9fceb02d3a1b", {"9fceb02d3a1b"}),
    ("write to jane.doe@example.org now", {"jane.doe@example.org"}),
    ("open /etc/app/settings.yaml", {"/etc/app/settings.yaml"}),
    ("see notes.md for details", {"notes.md"}),
    ("error ERR_4021 occurred", {"err_4021"}),
    ("ticket PROJ-123.", {"proj-123"}),
    ("model gpt4 and v1.2.3", {"gpt4", "v1.2.3"}),
])
def test_identifiers_detected(query, expected):
    assert extract_identifiers(query) == expected


@pytest.mark.parametrize("query", [
    "what is the capital of France",
    "explain distributed consensus protocols",
    "in 2024 we had 3 meetings and 42 tasks",
    "released on 2024-01-15",
    "pi is about 3.14",
    "and/or he/she",
    "deployment pipeline_stage overview",  # underscore but no digit
    "well-known state-of-the-art",         # hyphens but no digit
    "",
])
def test_plain_text_does_not_trigger(query):
    assert extract_identifiers(query) == set()


def test_exact_boost_only_fires_on_strict_identifiers():
    chunks = [
        {"chunk_id": "c0", "conversation_id": "a", "text": "generic discussion about deployment"},
        {"chunk_id": "c1", "conversation_id": "b", "text": "stack trace ERR_4021 raised in module"},
    ]
    emb = np.array([[1.0, 0.0], [0.9, 0.4359]], dtype=np.float32)  # c0 is the dense winner
    qe = np.array([[1.0, 0.0]], dtype=np.float32)

    def top(text):
        qs = [{"query_id": "q", "target_conversation_id": "b", "query": text}]
        r = evaluate_retrieval(chunks, qs, emb, None, qe, exact_ident_boost=True)
        return r["per_query"][0]["ranked_chunk_ids"][0]

    assert top("where does ERR_4021 come from") == "c1"   # 0.9 + 0.2 beats 1.0
    assert top("which module raised the trace") == "c0"   # plain words must not boost
