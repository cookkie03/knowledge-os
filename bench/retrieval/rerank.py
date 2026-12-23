"""Trial of a small cross-encoder over the hits of the product's search (issue #6).

``onnxruntime`` and ``tokenizers`` are not dependencies of the project: run this
from a separate environment, with the ONNX weights and ``tokenizer.json`` in a
folder (tokenizers 0.x: version 1.0 has another interface). Quality is measured
on the synthetic corpus, time on passages of the length the product stores.
"""

import argparse
import tempfile
import time
from pathlib import Path

import numpy as np
import onnxruntime
from tokenizers import Tokenizer

from bench.retrieval import corpus, scoring
from bench.retrieval.run import (
    MINIMUM_MB,
    RESULTS,
    CachedEmbedder,
    build_index,
    evaluate_product,
    kind_table,
    product_config,
    table_row,
)
from bench.small_models.machine import available_mb, benchmark_lock, process_mb
from knowledge_os.ingest.chunking import chunk_text
from knowledge_os.search import search

DEPTHS = (5, 8, 20)


# Stop rather than take memory the rest of the machine needs.
def check_memory():
    if available_mb() < MINIMUM_MB:
        raise SystemExit(f"less than {MINIMUM_MB} MB of memory available; run it again later")


class CrossEncoder:
    """Scores question and passage pairs with a local ONNX model."""

    # Load the weights; `threads` limits the processor cores used.
    def __init__(self, folder, threads):
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = threads
        weights = next(Path(folder).glob("*.onnx"))
        self.session = onnxruntime.InferenceSession(str(weights), options, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(Path(folder) / "tokenizer.json"))
        self.tokenizer.enable_truncation(512, strategy="only_second")
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")

    # One relevance score per passage, computed in one batch.
    def scores(self, question, passages):
        encoded = self.tokenizer.encode_batch([(question, passage) for passage in passages])
        inputs = {"input_ids": np.array([entry.ids for entry in encoded], dtype=np.int64),
                  "attention_mask": np.array([entry.attention_mask for entry in encoded], dtype=np.int64)}
        return self.session.run(None, inputs)[0][:, 0]


# Rerank the first `depth` hits of every question. `weight` None replaces the
# order; a number adds that share of the model's probability to the hit's score.
def evaluate(index, embedder, encoder, queries, depth, with_title, weight):
    rows = []
    for query in queries:
        check_memory()
        hits = search(index["db"], embedder, product_config(index), query["query"], k=20)
        head = hits[:depth]
        passages = []
        for hit in head:
            title = hit["sources"][0]["title"] + "\n" if with_title else ""
            passages.append(title + hit["text"])
        values = encoder.scores(query["query"], passages)
        if weight is not None:
            values = weight / (1 + np.exp(-values)) + np.array([hit["score"] for hit in head])
        order = [head[position] for position in np.argsort(-values, kind="stable")] + hits[depth:]
        found = []
        for hit in order[:10]:
            position = index["position"][hit["chunk_id"]]
            found.append(scoring.matched(query, index["groups"][position], index["texts"][position]))
        rows.append(scoring.measure(found, len(query["targets"])))
    return rows


# Time and memory of one question with `depth` passages of about 1,600 characters.
def print_times(folder, repeats):
    note = corpus.HANDBOOK["it"][0]
    print("\n| Threads | Passages | p50 / p95 |\n|---|---|---|")
    for threads in (2, 6):
        encoder = CrossEncoder(folder, threads)
        for depth in DEPTHS:
            check_memory()
            passages = [(note.format(s=f"Orione {number}", port=7000 + number, mem=256, n=2) * 2)[:1600]
                        for number in range(depth)]
            encoder.scores("warm up", passages[:1])
            times = []
            for number in range(repeats):
                started = time.perf_counter()
                encoder.scores(f"Quale porta usa il servizio Orione {number}?", passages)
                times.append((time.perf_counter() - started) * 1000)
            print(f"| {threads} | {depth} | {np.median(times):.0f} / {np.percentile(times, 95):.0f} ms |")


# Compare the product's order with the reranked ones, then print the times.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="folder with the ONNX weights and tokenizer.json")
    parser.add_argument("--repeats", type=int, default=20)
    arguments = parser.parse_args()
    documents, queries = corpus.build()
    queries = [query for query in queries if query["targets"]]
    with benchmark_lock(), tempfile.TemporaryDirectory() as folder:
        check_memory()
        embedder = CachedEmbedder(str(RESULTS / "retrieval_cache.sqlite"))
        index = build_index(folder, embedder, documents, chunk_text)
        before = process_mb("self")
        started = time.perf_counter()
        encoder = CrossEncoder(arguments.model, 6)
        load_ms = (time.perf_counter() - started) * 1000
        results = {"product search": evaluate_product(index, embedder, queries)}
        for depth in DEPTHS:
            results[f"reranked {depth}"] = evaluate(index, embedder, encoder, queries, depth, False, None)
            results[f"reranked {depth}, title included"] = evaluate(index, embedder, encoder, queries, depth, True, None)
        for weight in (0.05, 0.1, 0.2):
            results[f"score + {weight} x reranker of 8, title included"] = evaluate(
                index, embedder, encoder, queries, 8, True, weight)
        print(f"Ollama {embedder.version}, onnxruntime {onnxruntime.__version__}")
        print("\n| Variant | MRR | R@1 | R@5 | R@10 | MRR IT | MRR EN | MRR cross | better / worse |")
        print("|---|---|---|---|---|---|---|---|---|")
        for name, rows in results.items():
            print(table_row(name, rows, results["product search"], queries))
        kind_table(results, queries)
        print(f"\nLoading {load_ms:.0f} ms, memory of the process +{process_mb('self') - before} MB")
        print_times(arguments.model, arguments.repeats)
        index["db"].close()


if __name__ == "__main__":
    main()
