"""Offline tests of the evidence benchmark: its cases, strategies and counts. No model is called."""

import sys
from pathlib import Path

# `bench` is not installed with the package; it is imported from the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.evidence import run  # noqa: E402
from bench.retrieval import corpus  # noqa: E402
from bench.retrieval.run import build_index  # noqa: E402

from knowledge_os.agents.mcp_server import INSTRUCTIONS  # noqa: E402
from knowledge_os.embedding import HashEmbedder  # noqa: E402
from knowledge_os.ingest.chunking import chunk_text  # noqa: E402


def test_the_cases_are_balanced_and_answerable():
    cases = run.load_cases()
    texts = {}
    for document in corpus.build()[0]:
        texts[document["group"]] = texts.get(document["group"], "") + document["text"]
    for questions in (cases["questions"], cases["conflicts"]):
        languages = [case["lang"] for case in questions]
        assert languages.count("it") == languages.count("en")
    without = 0
    for question in cases["questions"]:
        assert 2 <= len(question["parts"]) <= 3
        for part in question["parts"]:
            if part["target"]:
                assert part["answer"] in texts[part["target"]], part
            without += not part["target"]
    assert without == 8


def test_the_strategies_are_counted_on_the_product_search(tmp_path):
    embedder = HashEmbedder(dimensions=128)
    embedder.query_instruction = ""
    index = build_index(tmp_path, embedder, corpus.build()[0], chunk_text)
    cases = run.load_cases()
    results = run.compare(index, embedder, cases["questions"][:4])
    assert results["one search"]["searches"] == 4 and results["one search"]["chunks"] == 4 * run.HITS
    for row in results.values():
        assert row["questions"] == 4 and row["complete"] * 2 <= row["found"] <= row["parts"]
    assert results["one longer search"]["found"] >= results["one search"]["found"]
    assert (results["two searches per part (meaning, words)"]["found"] >= results["one search per part"]["found"]
            >= results["one search per part, same total"]["found"])
    seen = run.conflicts_seen(index, embedder, cases["conflicts"])
    assert set(seen) == {"question", "part"} and max(seen.values()) <= len(cases["conflicts"])
    pairs = index["db"].execute("SELECT COUNT(*) FROM proposals WHERE status = 'open'").fetchone()[0]
    assert pairs == len(cases["conflicts"]), "each pair is a conflict and nothing else is"
    index["db"].close()


# The instructions reach every session of every client, so they stay short.
def test_the_instructions_ask_for_steps_citations_and_gaps():
    for words in ("several parts", "contested", "cite", "not found", "cannot"):
        assert words in INSTRUCTIONS or words.capitalize() in INSTRUCTIONS
    assert len(INSTRUCTIONS) < 1700
