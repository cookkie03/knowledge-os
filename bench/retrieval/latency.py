"""Search latency on a synthetic store of the size of a full corpus, and the cost a reranker would have.

The store holds random vectors and random words, so only times mean something
here. No cross-encoder is installed: its time is estimated from the embedding
model, which has the size and the kind of work (one pass over the text) of the
candidates of issue #6.
"""

import argparse
import json
import random
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np

from bench.retrieval import corpus
from bench.small_models.machine import available_mb, benchmark_lock
from knowledge_os.config import DEFAULTS
from knowledge_os.search import search
from knowledge_os.store import documents, vectors
from knowledge_os.store.db import open_store, run_in_transaction

MINIMUM_MB = 1500


class RandomEmbedder:
    """Answers each query with a random unit vector, at no cost."""

    dimensions = DEFAULTS["embedding"]["dimensions"]

    # Start from a fixed seed, so that runs compare.
    def __init__(self):
        self.random = np.random.default_rng(7)

    # A new direction for every call.
    def embed_query(self, text):
        vector = self.random.standard_normal(self.dimensions).astype(np.float32)
        return vector / np.linalg.norm(vector)


# Text of about 900 characters from a small invented vocabulary.
def _random_text(words):
    return " ".join(words.choices(["porta", "ledger", "nuvola", "garden", "treno", "signal", "carta", "river"], k=135))


# Fill a store with documents of eight chunks each.
def fill(db, count, embedder):
    words = random.Random(7)

    # Insert everything in one transaction, because only the result matters.
    def insert(db):
        for number in range(count // 8):
            document = db.execute(
                "INSERT INTO documents (source, uri, title, kind, updated_at, fingerprint, content_hash, ingested_at) "
                "VALUES (?, ?, 'x', 'note', ?, '1', '1', '2026-01-01')",
                (f"source-{number % 5}", str(number), f"20{20 + number % 7}-01-01"))
            for position in range(8):
                chunk = db.execute("INSERT INTO chunks (hash, text, vector) VALUES (?, ?, ?)",
                                   (f"{number}-{position}", _random_text(words), embedder.embed_query("").tobytes()))
                db.execute("INSERT INTO document_chunks VALUES (?, ?, ?)",
                           (document.lastrowid, position, chunk.lastrowid))

    run_in_transaction(db, insert)


# Median and 95th percentile of a list of times, as text.
def _spread(times):
    return f"{np.median(times):.0f} / {np.percentile(times, 95):.0f} ms"


# Time the stages of a search, and the first search after a document changed.
def measure_search(db, config, embedder, repeats):
    cases = {"no filter": {}, "one source": {"sources": ["source-1"]}, "since a date": {"since": "2025-01-01"},
             "with an identifier": {"query": "cosa dice ERR-4471"}}
    search(db, embedder, config, "warm up")
    print("\n| Search | total p50 / p95 | slowest stage (p50) |\n|---|---|---|")
    for name, options in cases.items():
        totals = []
        stages = {}
        for _ in range(repeats):
            trace = {}
            started = time.perf_counter()
            search(db, embedder, config, options.get("query", "nuvola"), sources=options.get("sources"),
                   since=options.get("since"), trace=trace)
            totals.append((time.perf_counter() - started) * 1000)
            for stage in trace["stages"]:
                stages.setdefault(stage["name"], []).append(stage["ms"])
        slowest = max(stages, key=lambda stage: np.median(stages[stage]))
        print(f"| {name} | {_spread(totals)} | {slowest}: {np.median(stages[slowest]):.0f} ms |")
    after_write = []
    for number in range(5):
        vector = embedder.embed_query("")
        documents.write_document(db, "source-1", {"uri": f"new-{number}"}, "1", "1",
                                 [{"hash": f"new-{number}", "text": "nuovo"}], {f"new-{number}": vector.tobytes()})
        started = time.perf_counter()
        vectors.load(db, config["data_dir"], embedder.dimensions)
        after_write.append((time.perf_counter() - started) * 1000)
    print(f"| snapshot rebuilt by the first search after a write | {_spread(after_write)} | |")


# Time one pass of the embedding model over question + passage pairs of the
# length the product stores, one at a time.
def measure_model(repeats):
    settings = DEFAULTS["embedding"]
    note = corpus.HANDBOOK["it"][0]
    times = []
    tokens = []
    for number in range(repeats + 1):
        text = f"{number} Quale porta usa il servizio?\n" + (
            note.format(s=f"Orione {number}", port=7000 + number, mem=256, n=2) * 2)[:1600]
        body = json.dumps({"model": settings["model"], "input": [text]}).encode()
        request = urllib.request.Request(settings["url"] + "/api/embed", data=body,
                                         headers={"Content-Type": "application/json"})
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=300) as response:
            reply = json.load(response)
        # The first request may load the model.
        if number:
            times.append((time.perf_counter() - started) * 1000)
            tokens.append(reply["prompt_eval_count"])
    with urllib.request.urlopen(settings["url"] + "/api/version", timeout=10) as response:
        version = json.load(response)["version"]
    print(f"\nOllama {version}, {settings['model']}: one pair of {np.median(tokens):.0f} tokens {_spread(times)}")
    print("\n| Pairs scored one after the other | estimated time (p50) |\n|---|---|")
    for depth in (5, 8, 20):
        print(f"| {depth} | {np.median(times) * depth / 1000:.1f} s |")


# Run both measurements under the machine-wide lock.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, default=116_000)
    parser.add_argument("--repeats", type=int, default=30)
    arguments = parser.parse_args()
    with benchmark_lock(), tempfile.TemporaryDirectory() as folder:
        if available_mb() < MINIMUM_MB:
            raise SystemExit(f"less than {MINIMUM_MB} MB of memory available")
        embedder = RandomEmbedder()
        db = open_store(Path(folder) / "kos.db")
        fill(db, arguments.chunks, embedder)
        config = json.loads(json.dumps(DEFAULTS))
        config["data_dir"] = folder
        print(f"{arguments.chunks} chunks, {embedder.dimensions} dimensions")
        measure_search(db, config, embedder, arguments.repeats)
        db.close()
        measure_model(arguments.repeats)


if __name__ == "__main__":
    main()
