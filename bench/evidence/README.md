# Benchmark of evidence gathering

Does splitting a question and searching each part find more evidence than one search (issue #44, ADR 22)?

```bash
PYTHONPATH=src python -m bench.evidence.run
```

- It uses the product's search on the invented corpus of [bench/retrieval](../retrieval/README.md), and its rules: Ollama
  with the embedding model only, the benchmark lock, cached vectors, no real data.
- `cases/questions.json` has 24 questions in two or three parts, half in Italian and half in English, and 6 pairs of
  conflicting facts. Eight parts have no answer in the corpus on purpose.
- The parts are written by hand, so the result is what a careful agent can reach, not what every agent does.
- It counts the evidence found. It does not judge a written answer.
