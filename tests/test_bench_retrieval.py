"""Offline tests of the retrieval benchmark: corpus, ranking variants, metrics. No model is called."""

import sys
from pathlib import Path

import numpy as np
import pytest

# `bench` is not installed with the package; it is imported from the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.retrieval import corpus, run, scoring  # noqa: E402

from knowledge_os.embedding import HashEmbedder  # noqa: E402
from knowledge_os.ingest.chunking import chunk_text  # noqa: E402

# --- Corpus ---

def test_every_query_can_be_answered_and_languages_are_balanced():
    documents, queries = corpus.build()
    groups = {document["group"] for document in documents}
    texts = "\n".join(document["text"] for document in documents)
    for query in queries:
        assert set(query["targets"]) <= groups, query["id"]
        assert query["answer"] in texts, query["id"]
    assert len({query["id"] for query in queries}) == len(queries)
    for kind in {query["kind"] for query in queries}:
        languages = [query["lang"] for query in queries if query["kind"] == kind]
        assert languages.count("it") == languages.count("en"), kind


def test_the_benchmark_ranks_like_the_product(tmp_path):
    documents, queries = corpus.build()
    embedder = HashEmbedder(dimensions=128)
    embedder.query_instruction = ""
    index = run.build_index(tmp_path, embedder, documents, chunk_text)
    answerable = [query for query in queries if query["targets"]]
    run.check_against_product(index, embedder, answerable)
    assert len(run.evaluate_product(index, embedder, answerable)) == len(answerable)
    index["db"].close()


# --- Variants and metrics ---

def test_ranking_caps_the_chunks_of_one_document():
    assert scoring.ranked(np.array([0.9, 0.8, 0.7, 0.1]), [1, 1, 1, 2], per_document=2) == [0, 1, 3]


def test_fusions_use_both_rankings():
    dense = np.array([0.5, 0.6, 0.1])
    keyword = np.array([4.0, 0.0, 0.0])
    assert scoring.weighted_fusion(dense, keyword, 0.5) == pytest.approx([0.75, 0.3, 0.05])
    assert scoring.weighted_fusion(dense, np.zeros(3), 0.5) == pytest.approx(dense / 2)
    assert int(np.argmax(scoring.reciprocal_rank_fusion(dense, keyword))) == 0


def test_recency_bonus_halves_with_age():
    assert scoring.recency_bonus(["2026-01-11", "2026-01-01"], 0.1, 10) == pytest.approx([0.1, 0.05])


def test_collapse_and_diversify_avoid_copies():
    vectors = np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    assert scoring.collapse([0, 1, 2], vectors, 0.95) == [0, 2]
    assert scoring.diversify([0, 1, 2], np.array([0.9, 0.89, 0.5]), vectors, 0.5) == [0, 2, 1]


def test_measures_of_one_query():
    query = {"targets": ["a", "b"], "answer": "port 1"}
    assert scoring.matched(query, ["a", "c"], "port 1") == {"a"}
    assert scoring.matched(query, ["a"], "port 2") == set()
    row = scoring.measure([set(), {"a"}, {"a"}, {"b"}], 2)
    assert (row["mrr"], row["r1"], row["r3"], row["r5"]) == (0.5, 0.0, 0.5, 1.0)
    better = dict(row, mrr=1.0)
    assert scoring.wins_and_losses([row, row], [better, row]) == (1, 0)
    assert scoring.average([row, better])["mrr"] == 0.75


def test_perfect_rerank_only_reorders_the_head():
    assert scoring.perfect_rerank([3, 1, 2, 0], [{"a"}, set(), {"a"}, set()], 3) == [2, 3, 1, 0]


def test_threshold_table_counts_both_sides():
    assert scoring.threshold_table([0.7, 0.5], [0.4, 0.6], [0.55]) == [{"threshold": 0.55, "kept": 0.5, "noise": 0.5}]
