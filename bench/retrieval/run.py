"""Compares retrieval and ingest variants on the synthetic corpus (issue #22).

The baseline is the dense search with the identifier boost, checked against the
product; every variant changes one thing. "product search" is the search as shipped. Vectors are
cached under ``bench/results/`` by model, Ollama version and exact text, so a new
version of Ollama is measured from scratch. Prints Markdown tables.
"""

import argparse
import hashlib
import json
import sqlite3
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np

from bench.retrieval import corpus, scoring
from bench.small_models.machine import available_mb, benchmark_lock
from knowledge_os.config import DEFAULTS
from knowledge_os.embedding import OllamaEmbedder
from knowledge_os.ingest.chunking import chunk_text
from knowledge_os.search import extract_identifiers, search, title_overlap
from knowledge_os.store import documents as store_documents
from knowledge_os.store.db import open_store
from knowledge_os.text import content_hash

RESULTS = Path(__file__).resolve().parents[1] / "results"
MINIMUM_MB = 1500
QWEN_WEB = "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"


class CachedEmbedder:
    """Embeds through the product's Ollama adapter and remembers each text."""

    # Open the cache; its key includes the Ollama version.
    def __init__(self, path):
        settings = DEFAULTS["embedding"]
        self.inner = OllamaEmbedder(settings["url"], settings["model"], settings["dimensions"])
        self.model = self.inner.model
        self.dimensions = self.inner.dimensions
        self.query_instruction = settings["query_instruction"]
        with urllib.request.urlopen(settings["url"] + "/api/version", timeout=10) as response:
            self.version = json.load(response)["version"]
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, vector BLOB NOT NULL)")

    # Vectors of texts, in order. Stops rather than exhaust the machine's memory.
    def embed_documents(self, texts):
        result = []
        for text in texts:
            key = hashlib.sha256(f"{self.version}\n{self.model}\n{text}".encode()).hexdigest()
            row = self.db.execute("SELECT vector FROM cache WHERE key = ?", (key,)).fetchone()
            if row is None:
                if available_mb() < MINIMUM_MB:
                    raise RuntimeError(f"less than {MINIMUM_MB} MB of memory available; run it again later")
                vector = self.inner.embed_documents([text])[0]
                self.db.execute("INSERT INTO cache VALUES (?, ?)", (key, vector.tobytes()))
                self.db.commit()
            else:
                vector = np.frombuffer(row[0], dtype=np.float32)
            result.append(vector)
        return np.array(result, dtype=np.float32)

    # Vector of one query, with the product's instruction.
    def embed_query(self, text):
        return self.embed_documents([self.query_instruction + text])[0]


# Cut text every `size` characters, blind to its structure (for comparison).
def fixed_chunks(text, size=1600):
    return [text[start:start + size] for start in range(0, len(text), size)]


# Write the corpus to a new store and return it as arrays. `chunker` cuts a
# text; `header` gives the line embedded in front of a chunk (not stored).
def build_index(folder, embedder, corpus_documents, chunker, header=None):
    db = open_store(Path(folder) / "kos.db")
    for number, document in enumerate(corpus_documents):
        pieces = chunker(document["text"])
        prefix = header(document) + "\n" if header else ""
        matrix = embedder.embed_documents([prefix + piece for piece in pieces])
        chunks = []
        vectors = {}
        for row, piece in enumerate(pieces):
            # With a header the same text has one vector per document.
            digest = content_hash(prefix + piece)
            chunks.append({"hash": digest, "text": piece})
            vectors[digest] = matrix[row].tobytes()
        entry = {"uri": f"synthetic:{number}", "title": document["title"], "kind": "note",
                 "created_at": document["date"], "updated_at": document["date"]}
        store_documents.write_document(db, "bench", entry, "1", "1", chunks, vectors)
    index = {"db": db, "folder": folder, "ids": [], "texts": [], "document": [], "groups": [], "dates": [],
             "titles": [], "vectors": []}
    query = """SELECT c.id, c.text, c.vector, MIN(d.id) AS first, GROUP_CONCAT(d.id) AS holders
               FROM chunks c JOIN document_chunks dc ON dc.chunk_id = c.id JOIN documents d ON d.id = dc.document_id
               GROUP BY c.id ORDER BY c.id"""
    for row in db.execute(query):
        first = corpus_documents[row["first"] - 1]
        index["ids"].append(row["id"])
        index["texts"].append(row["text"])
        index["document"].append(row["first"])
        index["groups"].append([corpus_documents[int(value) - 1]["group"] for value in row["holders"].split(",")])
        index["dates"].append(first["date"])
        index["titles"].append(first["title"])
        index["vectors"].append(np.frombuffer(row["vector"], dtype=np.float32))
    index["vectors"] = np.array(index["vectors"])
    index["position"] = {chunk_id: position for position, chunk_id in enumerate(index["ids"])}
    return index


# BM25 scores of all chunks for a query (0 where no word matches).
def keyword_scores(index, query):
    scores = np.zeros(len(index["ids"]))
    for row in store_documents.keyword_search(index["db"], query, len(index["ids"])):
        scores[index["position"][row["chunk_id"]]] = -row["rank"]
    return scores


# The product's identifier boost, as an array.
def identifier_scores(index, query, boost):
    scores = np.zeros(len(index["ids"]))
    for identifier in extract_identifiers(query):
        for chunk_id in store_documents.phrase_matches(index["db"], identifier):
            scores[index["position"][chunk_id]] = boost
    return scores


# Rank every answerable query with `score(query, dense, index)` and an optional
# `rearrange(order, scores, index, relevant)`. Returns the metrics per query.
def evaluate(index, embedder, queries, instruction=None, boost=0.15, score=None, rearrange=None, dimensions=None):
    rows = []
    vectors = index["vectors"]
    if dimensions:
        vectors = vectors[:, :dimensions]
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    prefix = embedder.query_instruction if instruction is None else instruction
    for query in queries:
        vector = embedder.embed_documents([prefix + query["query"]])[0]
        if dimensions:
            vector = vector[:dimensions] / np.linalg.norm(vector[:dimensions])
        scores = vectors @ vector
        if score:
            scores = score(query, scores, index)
        scores = scores + identifier_scores(index, query["query"], boost)
        found = [scoring.matched(query, index["groups"][p], index["texts"][p]) for p in range(len(scores))]
        order = scoring.ranked(scores, index["document"])
        if rearrange:
            order = rearrange(order, scores, index, found)
        rows.append(scoring.measure([found[p] for p in order], len(query["targets"])))
    return rows


# The product's configuration, reading the store of an index.
def product_config(index):
    config = json.loads(json.dumps(DEFAULTS))
    config["data_dir"] = str(index["folder"])
    return config


# The ranking of the benchmark must be the one of the product (without the title
# boost), or its results say nothing about it. Compares both on every query.
def check_against_product(index, embedder, queries):
    config = product_config(index)
    config["search"]["title_boost"] = 0
    for query in queries:
        scores = index["vectors"] @ embedder.embed_query(query["query"])
        scores = scores + identifier_scores(index, query["query"], config["search"]["identifier_boost"])
        expected = [round(float(scores[p]), 3) for p in scoring.ranked(scores, index["document"], limit=5)]
        hits = search(index["db"], embedder, config, query["query"], k=5)
        assert np.allclose([hit["score"] for hit in hits], expected, atol=0.002), query["id"]


# Metrics of the product's own search, as an agent gets its hits.
def evaluate_product(index, embedder, queries):
    rows = []
    for query in queries:
        found = []
        for hit in search(index["db"], embedder, product_config(index), query["query"], k=10):
            position = index["position"][hit["chunk_id"]]
            found.append(scoring.matched(query, index["groups"][position], index["texts"][position]))
        rows.append(scoring.measure(found, len(query["targets"])))
    return rows


# One table row: averages over all queries, then MRR by language and kind.
def table_row(name, rows, baseline, queries):
    total = scoring.average(rows)
    wins, losses = scoring.wins_and_losses(baseline, rows)
    cells = [name] + [f"{total[key]:.3f}" for key in ("mrr", "r1", "r5", "r10")]
    for lang in ("it", "en"):
        cells.append(f"{scoring.average([r for r, q in zip(rows, queries, strict=True) if q['lang'] == lang])['mrr']:.3f}")
    crossed = [r for r, q in zip(rows, queries, strict=True) if q["cross"]]
    cells.append(f"{scoring.average(crossed)['mrr']:.3f}")
    cells.append(f"{wins} / {losses}")
    return "| " + " | ".join(cells) + " |"


# MRR and recall at 5 for each kind of question.
def kind_table(results, queries):
    kinds = list(dict.fromkeys(query["kind"] for query in queries))
    print("\n| Variant | " + " | ".join(kinds) + " |\n|---" + "|---" * len(kinds) + "|")
    for name, rows in results.items():
        cells = []
        for kind in kinds:
            part = scoring.average([r for r, q in zip(rows, queries, strict=True) if q["kind"] == kind])
            cells.append(f"{part['mrr']:.2f} / {part['r5']:.2f}")
        print(f"| {name} | " + " | ".join(cells) + " |")


# Scores of the product's best hit, for questions with and without an answer.
def print_thresholds(index, embedder, queries, title_boost):
    config = product_config(index)
    config["search"]["title_boost"] = title_boost
    answered = []
    unanswered = []
    for query in queries:
        hit = search(index["db"], embedder, config, query["query"], k=1)[0]
        best = index["position"][hit["chunk_id"]]
        if query["kind"] == "none":
            unanswered.append(hit["score"])
        elif scoring.matched(query, index["groups"][best], index["texts"][best]):
            answered.append(hit["score"])
    print(f"\nTitle boost {title_boost}. Best score, right hit (n={len(answered)}): 5/50/95% "
          + " / ".join(f"{value:.3f}" for value in np.percentile(answered, [5, 50, 95])))
    print(f"Best score, no answer exists (n={len(unanswered)}): 5/50/95% "
          + " / ".join(f"{value:.3f}" for value in np.percentile(unanswered, [5, 50, 95])))
    print("\n| min_score | right hits shown | unanswerable queries that show something |\n|---|---|---|")
    for row in scoring.threshold_table(answered, unanswered, [0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7]):
        print(f"| {row['threshold']:.2f} | {row['kept']:.0%} | {row['noise']:.0%} |")


# How often the first hit, alone or with its neighbours, contains the answer.
def print_context(index, embedder, queries):
    config = product_config(index)
    sections = [query for query in queries if query["kind"] == "section"]
    print("\n| Context | answer inside the first hit | characters returned |\n|---|---|---|")
    for context in (0, 1, 2):
        inside = 0
        size = 0
        for query in sections:
            hit = search(index["db"], embedder, config, query["query"], k=1, context=context)[0]
            text = "\n\n".join([hit.get("context_before", ""), hit["text"], hit.get("context_after", "")])
            inside += query["answer"] in text
            size += len(text)
        print(f"| {context} | {inside} of {len(sections)} | {size // len(sections)} |")


# Embed what is missing, then print every table.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default=str(RESULTS / "retrieval_cache.sqlite"))
    arguments = parser.parse_args()
    Path(arguments.cache).parent.mkdir(parents=True, exist_ok=True)
    corpus_documents, all_queries = corpus.build()
    queries = [query for query in all_queries if query["targets"]]
    with benchmark_lock(), tempfile.TemporaryDirectory() as folder:
        started = time.monotonic()
        embedder = CachedEmbedder(arguments.cache)
        indexes = {}

        # Build one index per ingest variant in its own folder.
        def index_for(name, chunker, header=None):
            path = Path(folder) / name
            path.mkdir()
            indexes[name] = build_index(path, embedder, corpus_documents, chunker, header)
            return indexes[name]

        base = index_for("base", chunk_text)
        check_against_product(base, embedder, queries)
        title_vectors = embedder.embed_documents(base["titles"])

        # Mix the similarity of the document's title into the score.
        def with_title(weight):
            return lambda query, dense, index: (
                (1 - weight) * dense + weight * (title_vectors @ embedder.embed_query(query["query"])))

        # Add a bonus for the share of query words found in the title.
        def with_title_words(weight):
            return lambda query, dense, index: dense + weight * np.array(
                [title_overlap(query["query"], title) for title in index["titles"]])

        # Mix BM25 into the score with a given share.
        def with_keywords(weight):
            return lambda query, dense, index: scoring.weighted_fusion(
                dense, keyword_scores(index, query["query"]), weight)

        # Add a bonus for recent documents.
        def with_recency(weight, half_life):
            return lambda query, dense, index: dense + scoring.recency_bonus(index["dates"], weight, half_life)

        # Drop near-duplicates of better hits.
        def with_collapse(threshold):
            return lambda order, scores, index, found: scoring.collapse(order, index["vectors"], threshold)

        # Diversify the first hits.
        def with_diversity(balance):
            return lambda order, scores, index, found: scoring.diversify(order, scores, index["vectors"], balance)

        # The ceiling of a reranker over the first hits.
        def with_perfect(depth):
            return lambda order, scores, index, found: scoring.perfect_rerank(order, found, depth)

        results = {"baseline": evaluate(base, embedder, queries)}
        results["product search"] = evaluate_product(base, embedder, queries)
        results["no query instruction"] = evaluate(base, embedder, queries, instruction="")
        results["instruction of the model card"] = evaluate(base, embedder, queries, instruction=QWEN_WEB)
        results["256 dimensions"] = evaluate(base, embedder, queries, dimensions=256)
        results["no identifier boost"] = evaluate(base, embedder, queries, boost=0)
        results["identifier boost 0.30"] = evaluate(base, embedder, queries, boost=0.30)
        for weight in (0.05, 0.10, 0.20, 0.30):
            results[f"BM25 share {weight:.2f}"] = evaluate(base, embedder, queries, score=with_keywords(weight))
        results["rank fusion (RRF)"] = evaluate(
            base, embedder, queries,
            score=lambda query, dense, index: scoring.reciprocal_rank_fusion(dense, keyword_scores(index, query["query"])))
        for weight in (0.02, 0.05):
            results[f"recency bonus {weight:.2f}, half-life 180 d"] = evaluate(
                base, embedder, queries, score=with_recency(weight, 180))
        for threshold in (0.98, 0.95, 0.90):
            results[f"collapse near-duplicates {threshold:.2f}"] = evaluate(
                base, embedder, queries, rearrange=with_collapse(threshold))
        for balance in (0.9, 0.7):
            results[f"MMR {balance:.1f}"] = evaluate(base, embedder, queries, rearrange=with_diversity(balance))
        for weight in (0.1, 0.2, 0.3):
            results[f"title vector {weight:.1f}"] = evaluate(base, embedder, queries, score=with_title(weight))
        for weight in (0.05, 0.10, 0.15, 0.20, 0.30):
            results[f"title words {weight:.2f}"] = evaluate(base, embedder, queries, score=with_title_words(weight))
        for name, header in (("title header", lambda d: d["title"]),
                             ("title and date header", lambda d: f"{d['title']} | {d['date']}")):
            results[name] = evaluate(index_for(name, chunk_text, header), embedder, queries)
        results["fixed cuts at 1600"] = evaluate(index_for("fixed", fixed_chunks), embedder, queries)
        for target in (800, 2400):
            chunker = lambda text, target=target: chunk_text(text, target, 4000)  # noqa: E731
            results[f"chunks of {target}"] = evaluate(index_for(f"target {target}", chunker), embedder, queries)
        for depth in (5, 8, 20):
            results[f"perfect reranker of {depth}"] = evaluate(base, embedder, queries, rearrange=with_perfect(depth))

        print(f"Ollama {embedder.version}, {embedder.model}, {embedder.dimensions} dimensions; "
              f"{len(corpus_documents)} documents, {len(base['ids'])} chunks, {len(queries)} answerable queries")
        print("\n| Variant | MRR | R@1 | R@5 | R@10 | MRR IT | MRR EN | MRR cross | better / worse |")
        print("|---|---|---|---|---|---|---|---|---|")
        for name, rows in results.items():
            print(table_row(name, rows, results["baseline"], queries))
        kind_table(results, queries)
        print_context(base, embedder, queries)
        for title_boost in (0, DEFAULTS["search"]["title_boost"]):
            print_thresholds(base, embedder, all_queries, title_boost)
        print(f"\n{time.monotonic() - started:.0f} s, {available_mb()} MB available at the end")
        for index in indexes.values():
            index["db"].close()


if __name__ == "__main__":
    main()
