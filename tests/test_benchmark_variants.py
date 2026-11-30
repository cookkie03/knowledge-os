"""Synthetic tests for variants, run_m0b CLI/orchestration and duplicate calibration (no Ollama)."""
import json, re, zlib
import numpy as np
import pytest
from bench import runner, run_m0b
from bench.variants import (
    build_contextual_header_chunks, build_markdown_chunks, load_markdown_docs, HEADER_TEXT_KEY,
)
from bench.runner import truncate_and_normalize
from bench.synthetic_fixtures import SYNTHETIC_CHUNKS, SYNTHETIC_QUERIES

ROW_KEYS = {"model", "dim", "variant", "quality_Q", "score_S", "s_per_chunk", "peak_ram_mb", "metrics"}


def fake_vec(text, dim=600):
    v = np.zeros(dim, dtype=np.float32)
    for w in re.findall(r"\w+", text.lower()):
        v[zlib.crc32(w.encode()) % dim] += 1.0
    return v.tolist()


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    calls = []

    def fake_embed(model, texts, batch_size=8):
        calls.append((model, list(texts)))
        return [fake_vec(t) for t in texts]

    monkeypatch.setattr(runner, "embed_texts", fake_embed)
    monkeypatch.setattr(run_m0b, "embed_texts", fake_embed)
    monkeypatch.setattr(runner, "DATA_DIR", str(tmp_path))
    return calls


# ---- fix 7: truncate_and_normalize ----

def test_truncate_and_normalize_shape_and_unit_norm():
    m = np.arange(1, 25, dtype=np.float32).reshape(3, 8)
    out = truncate_and_normalize(m, 4)
    assert out.shape == (3, 4)
    assert np.allclose(np.linalg.norm(out, axis=1), 1.0)
    assert np.allclose(out[0], m[0, :4] / np.linalg.norm(m[0, :4]))


def test_truncate_and_normalize_zero_row_and_bad_dim():
    out = truncate_and_normalize(np.zeros((1, 6), dtype=np.float32), 3)
    assert np.all(out == 0)
    with pytest.raises(ValueError):
        truncate_and_normalize(np.ones((2, 4)), 5)
    with pytest.raises(ValueError):
        truncate_and_normalize(np.ones((2, 4)), 0)


def test_calibrate_duplicates_respects_dim_and_names_thresholds():
    rng = np.random.RandomState(0)
    emb = rng.randn(30, 64).astype(np.float32)
    emb[1] = emb[0]  # one duplicate pair
    res = run_m0b.calibrate_duplicates(emb, dim=32, sample_size=30)
    assert res["dim"] == 32
    assert res["sample_pairs_analyzed"] == 30 * 29 // 2
    assert res["percentiles"]["max"] >= 0.99
    assert set(res["threshold_recommendations"]) == {"strong_near_duplicate", "near_duplicate_cluster"}
    assert "same_content_merge" not in json.dumps(res)
    assert sum(v for k, v in res["pairs_count"].items() if k.startswith(">= 0.95")) >= 1
    with pytest.raises(ValueError):
        run_m0b.calibrate_duplicates(emb[:1], dim=32)


def test_cli_defaults_and_only_parsing():
    args = run_m0b.build_parser().parse_args([])
    assert args.model == "qwen3-embedding:0.6b" and args.dim == 512 and args.only is None
    args = run_m0b.build_parser().parse_args(["--only", "contextual_header,structural_chunking", "--dim", "256"])
    assert run_m0b.parse_only(args.only) == ["contextual_header", "structural_chunking"] and args.dim == 256
    with pytest.raises(ValueError):
        run_m0b.parse_only("baseline,nope")
    assert run_m0b.parse_only(None) == run_m0b.ALL_VARIANTS


# ---- fix 8: variant builders ----

def test_contextual_header_chunks():
    chunks = [dict(c, title="Synthetic title") for c in SYNTHETIC_CHUNKS[:2]]
    out = build_contextual_header_chunks(chunks)
    assert out[0][HEADER_TEXT_KEY] == f"[SOURCE: synthetic_doc | DATE: 2024-01-15 | TITLE: Synthetic title]\n{chunks[0]['text']}"
    assert out[0]["text"] == chunks[0]["text"]  # original text untouched
    assert HEADER_TEXT_KEY not in chunks[0]  # input not mutated
    bare = build_contextual_header_chunks([{"chunk_id": "x", "conversation_id": "conv_x", "text": "t"}])
    assert bare[0][HEADER_TEXT_KEY].startswith("[SOURCE: chat | DATE: unknown | TITLE: conv_x]\n")


def _docs():
    code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(40)) + "\n```"
    return [
        {"doc_id": "doc_a", "content": "# A\n\nIntro text.\n\n" + code + "\n\nEnd of A.", "date": ""},
        {"doc_id": "doc_b", "content": "# B\n\n| h1 | h2 |\n|---|---|\n| 1 | 2 |\n\nTail.", "date": ""},
    ]


def test_markdown_chunk_builders_schema_and_modes():
    base = build_markdown_chunks(_docs(), "baseline", target_tokens=60, overlap_tokens=5)
    struct = build_markdown_chunks(_docs(), "structural", target_tokens=60, overlap_tokens=5, hard_max_tokens=500)
    for chunks in (base, struct):
        assert {"chunk_id", "conversation_id", "role", "date", "text", "source"} <= set(chunks[0])
        assert len({c["chunk_id"] for c in chunks}) == len(chunks)
        # chunks of a document are contiguous
        order = [c["conversation_id"] for c in chunks]
        assert order == sorted(order)
    # structural keeps the 40-line code block in a single chunk, baseline slices it
    assert sum("line_0 =" in c["text"] for c in struct) == 1
    assert any("line_0 =" in c["text"] and "line_39 =" in c["text"] for c in struct)
    assert not any("line_0 =" in c["text"] and "line_39 =" in c["text"] for c in base)
    with pytest.raises(ValueError):
        build_markdown_chunks(_docs(), "other")


def test_load_markdown_docs(tmp_path):
    (tmp_path / "b.md").write_text("# B", encoding="utf-8")
    (tmp_path / "a.md").write_text("# A", encoding="utf-8")
    (tmp_path / "skip.txt").write_text("x", encoding="utf-8")
    assert [d["doc_id"] for d in load_markdown_docs(str(tmp_path))] == ["a", "b"]


# ---- orchestration smoke test with stubbed embeddings ----

def _loader():
    chunks = [dict(c) for c in SYNTHETIC_CHUNKS]
    return chunks, [dict(q) for q in SYNTHETIC_QUERIES], {}


def test_run_subset_rows_share_schema(fake_env, tmp_path):
    docs_dir = tmp_path / "markdown_sample"
    docs_dir.mkdir()
    for d in _docs():
        (docs_dir / f"{d['doc_id']}.md").write_text(d["content"], encoding="utf-8")
    (tmp_path / "markdown_queries.jsonl").write_text(json.dumps(
        {"query_id": "m1", "target_conversation_id": "doc_b", "query": "table with h1 and h2"}) + "\n", encoding="utf-8")

    out_dir = tmp_path / "res"
    only = ["baseline", "truncation", "exact_ident", "small_to_big", "contextual_header",
            "structural_chunking", "duplicate_calibration", "bge_m3", "paired"]
    report = run_m0b.run(only=only, loader=_loader, results_dir=str(out_dir), dim=512)
    rows = report["benchmark_results"]
    for key in ("qwen3_600_dense_baseline", "qwen3_512_dense_mrl", "qwen3_256_dense_mrl",
                "qwen3_600_exact_ident_boost", "qwen3_600_small_to_big_k1",
                "qwen3_512_contextual_header", "qwen3_512_ab_baseline_dense",
                "qwen3_512_md_baseline", "qwen3_512_md_structural",
                "bge_m3_600_dense_baseline", "bge_m3_512_truncation_512"):
        assert key in rows, key
        assert set(rows[key]) == ROW_KEYS, key
    assert rows["bge_m3_512_truncation_512"]["variant"] == "truncation_512"
    assert "mrl" not in json.dumps({k: v for k, v in rows.items() if k.startswith("bge")})
    assert report["duplicate_calibration"]["dim"] == 512
    assert report["paired_comparison_qwen3_vs_bge"]["total_queries"] == 2
    # subset run must not overwrite the full report filename
    assert not (out_dir / "m0b_benchmark_report.json").exists()
    assert list(out_dir.glob("m0b_benchmark_report_*.json"))


def test_header_variant_embeds_header_text(fake_env, tmp_path):
    run_m0b.run(only=["contextual_header"], loader=_loader, results_dir=str(tmp_path / "r"), dim=512)
    embedded = [t for _, ts in fake_env for t in ts]
    assert any(t.startswith("[SOURCE: synthetic_doc | DATE: 2024-01-15 | TITLE: conv_target_1]\n") for t in embedded)
