# Benchmark of retrieval and ingest variants

Compares one change at a time against the search of Knowledge OS, on an invented corpus in Italian and English.
Results and decisions: [docs/research/retrieval-experiments.md](../../docs/research/retrieval-experiments.md).

```bash
PYTHONPATH=src python -m bench.retrieval.run       # quality of every variant
PYTHONPATH=src python -m bench.retrieval.latency   # search times on 116,000 random chunks, cost of a reranker
```

- Both need Ollama with the configured embedding model. Nothing is downloaded and no real data is read.
- Vectors are cached in `bench/results/` (not committed) by Ollama version, so an upgrade is measured again.
- They take the machine-wide benchmark lock, and do not start or embed with less than 1.5 GB of memory available.
- `/tmp` may be in memory: set `TMPDIR` to a folder on disk for `latency`.
- The corpus is in `corpus.py` and `cases/topics.json`. It contains cases on purpose for each variant, so averages
  depend on the mix: read the table by kind of question.
