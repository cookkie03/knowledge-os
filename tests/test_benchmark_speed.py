"""Synthetic tests for bench.speed_bench (no Ollama: HTTP call is stubbed)."""
import json
import pytest
from bench import speed_bench as sb
from bench.chunker import count_tokens


@pytest.mark.parametrize("n", [250, 500, 1000])
def test_token_sized_texts_are_exact(n):
    text, actual = sb.build_text_with_tokens(["short synthetic sentence about retrieval."], n)
    assert actual == n == count_tokens(text)


def test_cycle_sample_handles_zero_one_and_many():
    assert len(sb.cycle_sample([], 5)) == 5
    assert sb.cycle_sample(["a"], 3) == ["a", "a", "a"]
    assert sb.cycle_sample(["a", "b"], 5) == ["a", "b", "a", "b", "a"]


def test_summarize_runs_median_min_max():
    s = sb.summarize_runs([0.3, 0.1, 0.2])
    assert s["median_s_per_chunk"] == 0.2
    assert s["min_s_per_chunk"] == 0.1 and s["max_s_per_chunk"] == 0.3
    assert s["repeats"] == 3


def _rows(medians):
    return {f"batch_{b}": {"batch_size": b, "median_s_per_chunk": m} for b, m in medians.items()}


def test_recommendation_computed_from_numbers():
    b, reason = sb.build_recommendation(_rows({1: 1.0, 2: 0.6, 4: 0.5, 8: 0.49}))
    assert b == 4  # smallest batch within 5% of best (0.49)
    assert "2.00x" in reason and "0.500" in reason and "1.000" in reason
    assert "3x" not in reason


def test_recommendation_when_batching_does_not_help():
    b, reason = sb.build_recommendation(_rows({1: 0.5, 2: 0.55, 4: 0.6}))
    assert b == 1
    assert "no larger batch" in reason


def test_run_speed_bench_with_stub_and_missing_results_dir(tmp_path):
    calls = []
    clock = {"t": 0.0}

    def fake_embed(model, texts):
        calls.append(len(texts))
        clock["t"] += 0.1 + 0.01 * len(texts)  # per-call overhead => batching helps
        return {"embeddings": [[0.0]] * len(texts)}

    out_dir = tmp_path / "does" / "not" / "exist"
    report = sb.run_speed_bench(embed_fn=fake_embed, corpus_texts=["only one chunk"],
                                results_dir=str(out_dir), timer=lambda: clock["t"])
    assert (out_dir / "speed_levers_report.json").exists()
    saved = json.loads((out_dir / "speed_levers_report.json").read_text())
    assert saved["recommended_batch_size"] == report["recommended_batch_size"] == 32
    assert calls[0] == 1  # untimed warm-up first
    for v in report["chunk_size_scaling"].values():
        assert v["actual_tokens"] == v["target_tokens"]
    assert set(report["batch_scaling"]) == {f"batch_{b}" for b in sb.BATCH_SIZES}
    assert report["batch_scaling"]["batch_32"]["chunks_per_pass"] == 32
    assert "32" in report["recommendation_reason"]


def test_run_speed_bench_empty_corpus_does_not_crash(tmp_path):
    rep = sb.run_speed_bench(embed_fn=lambda m, t: {}, corpus_texts=[], results_dir=str(tmp_path))
    assert rep["batch_scaling"]
