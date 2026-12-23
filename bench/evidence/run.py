"""Measures whether searching in several steps finds more evidence than one search (issue #44).

Every question has two or three parts, split by hand, as a careful agent would.
The strategies use the product's own search on the corpus of bench/retrieval, and
no answer is written: only what the agent would have in front of it is counted.
Prints Markdown tables.
"""

import argparse
import json
import math
import tempfile
from pathlib import Path

import numpy as np

from bench.retrieval import corpus, scoring
from bench.retrieval.run import RESULTS, CachedEmbedder, build_index, product_config
from bench.small_models.machine import benchmark_lock
from knowledge_os import memory
from knowledge_os.ingest.chunking import chunk_text
from knowledge_os.search import search

CASES = Path(__file__).parent / "cases" / "questions.json"
# The default number of hits of the MCP `search` tool, and of facts it adds.
HITS = 8
FACTS = 3


# The questions and the conflicting facts.
def load_cases():
    return json.loads(CASES.read_text(encoding="utf-8"))


# What each strategy asks: a list of (query, number of hits, mode).
def strategies(question):
    whole = question["question"]
    parts = [part["question"] for part in question["parts"]]
    share = math.ceil(HITS / len(parts))
    return {
        "one search": [(whole, HITS, "semantic")],
        "one longer search": [(whole, HITS * len(parts), "semantic")],
        "one search per part, same total": [(part, share, "semantic") for part in parts],
        "one search per part": [(part, HITS, "semantic") for part in parts],
        "two searches per part (meaning, words)": [
            (part, HITS, mode) for part in parts for mode in ("semantic", "keyword")],
    }


# The distinct chunks found by a list of searches, as positions in the index.
def gather(index, embedder, searches):
    found = []
    for query, k, mode in searches:
        for hit in search(index["db"], embedder, product_config(index), query, k=k, mode=mode):
            position = index["position"][hit["chunk_id"]]
            if position not in found:
                found.append(position)
    return found


# True when one of the chunks answers a part of a question.
def answered(index, part, positions):
    query = {"targets": [part["target"]], "answer": part["answer"]}
    return any(scoring.matched(query, index["groups"][position], index["texts"][position]) for position in positions)


# For each strategy: parts found, questions with every part found, and the
# average number of chunks and characters the agent has to read.
def compare(index, embedder, questions):
    results = {}
    for question in questions:
        parts = [part for part in question["parts"] if part["target"]]
        for name, searches in strategies(question).items():
            positions = gather(index, embedder, searches)
            found = [answered(index, part, positions) for part in parts]
            row = results.setdefault(name, {"found": 0, "parts": 0, "complete": 0, "questions": 0, "searches": 0,
                                            "chunks": 0, "characters": 0})
            row["found"] += sum(found)
            row["parts"] += len(found)
            row["complete"] += all(found)
            row["questions"] += 1
            row["searches"] += len(searches)
            row["chunks"] += len(positions)
            row["characters"] += sum(len(index["texts"][position]) for position in positions)
    return results


# Best score of the parts that have an answer and of those that have none.
def best_scores(index, embedder, questions):
    scores = {True: [], False: []}
    for question in questions:
        for part in question["parts"]:
            [hit] = search(index["db"], embedder, product_config(index), part["question"], k=1)
            scores[bool(part["target"])].append(hit["score"])
    return scores[True], scores[False]


# How many conflicts show both sides, asking the whole question or its part.
# `recall` returns a contested fact with the one against it, so one is enough.
def conflicts_seen(index, embedder, cases):
    config = product_config(index)
    pairs = []
    for case in cases:
        pairs.append({memory.remember(index["db"], embedder, config, text)["fact"]["id"] for text in case["facts"]})
    seen = {"question": 0, "part": 0}
    for case, pair in zip(cases, pairs, strict=True):
        for key in seen:
            shown = set()
            for fact in memory.recall(index["db"], embedder, case[key], k=FACTS, min_score=config["hooks"]["min_score"]):
                shown.add(fact["id"])
                shown.update(conflict["fact"]["id"] for conflict in fact["conflicts"])
            seen[key] += pair <= shown
    return seen


# One table of strategies for the questions of a language, or for all.
def print_strategies(title, results):
    print(f"\n{title}\n\n| Strategy | parts found | questions complete | searches | chunks | characters |")
    print("|---|---|---|---|---|---|")
    for name, row in results.items():
        count = row["questions"]
        print(f"| {name} | {row['found']} of {row['parts']} | {row['complete']} of {count} | {row['searches'] / count:.1f} "
              f"| {row['chunks'] / count:.1f} | {row['characters'] // count} |")


# Embed what is missing, then print every table.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default=str(RESULTS / "retrieval_cache.sqlite"))
    arguments = parser.parse_args()
    Path(arguments.cache).parent.mkdir(parents=True, exist_ok=True)
    cases = load_cases()
    questions = cases["questions"]
    with benchmark_lock(), tempfile.TemporaryDirectory() as folder:
        embedder = CachedEmbedder(arguments.cache)
        index = build_index(folder, embedder, corpus.build()[0], chunk_text)
        print(f"Ollama {embedder.version}, {embedder.model}; {len(index['ids'])} chunks, {len(questions)} questions")
        print_strategies("All questions", compare(index, embedder, questions))
        for lang in ("it", "en"):
            chosen = [question for question in questions if question["lang"] == lang]
            print_strategies(f"Asked in {lang}", compare(index, embedder, chosen))
        with_answer, without = best_scores(index, embedder, questions)
        for name, scores in (("answer exists", with_answer), ("no answer", without)):
            low, middle, high = np.percentile(scores, [5, 50, 95])
            print(f"\nBest score, {name} (n={len(scores)}): 5/50/95% {low:.3f} / {middle:.3f} / {high:.3f}")
        print("\n| threshold | parts with an answer kept | parts without one that still show something |\n|---|---|---|")
        for row in scoring.threshold_table(with_answer, without, [0.4, 0.5, 0.55, 0.6, 0.65, 0.7]):
            print(f"| {row['threshold']:.2f} | {row['kept']:.0%} | {row['noise']:.0%} |")
        seen = conflicts_seen(index, embedder, cases["conflicts"])
        total = len(cases["conflicts"])
        print(f"\nConflicts with both sides shown: whole question {seen['question']} of {total}, "
              f"its part {seen['part']} of {total}")
        index["db"].close()


if __name__ == "__main__":
    main()
