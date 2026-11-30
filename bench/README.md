# Knowledge OS - Benchmark Harness (M0b)

Modular harness comparing multilingual embedding models, chunking strategies and retrieval variants.

## Principles

1. **LLM-free retrieval**: no LLM tokens in the query path.
2. **Robustness over speed**: no crash > no data loss > speed. Keep batches small (Ollama context is 4,096 tokens on CPU); run with `nice -n 10`.
3. **Privacy (the repo is public)**: no chat text, titles, real queries, personal data or tokens are versioned. Real corpora and embedding DBs live only in `bench/data/` (git-ignored); results go to `bench/results/` (git-ignored). Tests use only synthetic data (`bench/synthetic_fixtures.py` and inline strings).

## Modules

- `config.py`: choice-rule parameters, duplicate thresholds, candidate models.
- `chunker.py`: token chunker (~500 tokens, ~50 overlap), contextual header (`[SOURCE | DATE | TITLE]`), structure-aware Markdown chunker, content-addressed hashing. `chunk_text_tokens` raises `ValueError` unless `target_tokens > 0` and `0 <= overlap_tokens < target_tokens`.
- `runner.py`: embedding cache, dense / weighted-fusion / exact-identifier retrieval, small-to-big expansion, `truncate_and_normalize(matrix, dim)`.
- `variants.py`: pure builders for the A/B variants (`build_contextual_header_chunks`, `build_markdown_chunks`).
- `speed_bench.py`: throughput levers (batch size, chunk size, peak RSS).
- `run_m0b.py`: orchestrator.

## Choice rule

```
Q = 0.5 * MRR + 0.5 * recall@10
S = Q - 0.01 * (exp(t / 2) - 1)      # t = seconds per chunk
```

Ties: scores within 0.01 pick the faster config; quality differences below one query (1/40 = 0.025) are ties.

## Retrieval details

- **Embedding cache**: SQLite table `embeddings_v2`, key `(model, dim, sha256 of the exact embedded text)`. Changed text (or header) is re-embedded. The legacy `embeddings` table (keyed by `chunk_id`) is left untouched and ignored; no manual migration is needed.
- **Small-to-big** (`neighbor_window`): neighbors are added only from the *same conversation* as the ranked chunk and are returned separately as `context_chunks` per query. Metrics (recall@5/10, MRR) use the ranked chunks only, so **conversation-level metrics are identical with or without expansion**.
- **Exact identifier boost** (+0.2 on chunks containing the identifier): triggers only on UUIDs, hex strings >= 8 chars, e-mail addresses, file paths (path-like `/` or known extension) and codes of >= 4 chars with a digit plus letters or `_ - .`. Plain words, years and short/numeric-only tokens do not trigger.
- **Structural chunking**: a fenced code block or table larger than `target_tokens` stays in one chunk up to `hard_max_tokens` (default 3000, below the 4096 context). Above that it is split at line boundaries only (a single over-long line is kept whole), each code part re-wrapped in its own fence with the same language tag, each table part repeating the header row.

## Duplicates

Only **byte-identical normalized content** (SHA-256 of the normalized text) shares a chunk. Similarity is never a merge; matches are linked clusters and no source is dropped:

- `strong_near_duplicate` (cosine >= 0.95, formerly `same_content_merge`): linked, flagged for review.
- `near_duplicate_cluster` (cosine >= 0.88): grouped in display.

Thresholds depend on dimension; recalibrate with `--dim` (default 512: truncate + L2-renormalize).

## Running

Tests (synthetic, no Ollama):
```bash
pytest tests/test_benchmark_harness.py tests/test_benchmark_chunker.py \
       tests/test_benchmark_runner.py tests/test_benchmark_speed.py tests/test_benchmark_variants.py
```

Benchmark (needs Ollama with the candidate models and data in `bench/data/`):
```bash
python3 bench/run_m0b.py [--only a,b,c] [--model qwen3-embedding:0.6b] [--dim 512]
python3 bench/speed_bench.py
```

`--only` variants: `baseline, instruct, truncation, fusion, exact_ident, small_to_big, bge_m3, gemma_reference, contextual_header, structural_chunking, duplicate_calibration, paired`. A subset run writes `m0b_benchmark_report_<variants>.json`; the full run writes `m0b_benchmark_report.json`. `--model` is the primary model; `--dim` applies to `contextual_header`, `structural_chunking` and `duplicate_calibration`. All rows share one schema (`model, dim, variant, quality_Q, score_S, s_per_chunk, peak_ram_mb, metrics`).

- `contextual_header`: embeds `[SOURCE | DATE | TITLE]` + text and compares it with the baseline at the same dim (title falls back to the conversation id).
- `structural_chunking`: reads `bench/data/markdown_sample/*.md` and `bench/data/markdown_queries.jsonl` (same schema as `queries.jsonl`, `target_conversation_id` = file stem); compares `chunk_markdown_structural` with plain token chunking. Skipped if the files are absent.
- Labels: Qwen3 reductions to 512/256 are `mrl_*` (Matryoshka-trained); BGE-M3 is not, so its 512-dim row is `truncation_512`.

Speed bench: one untimed warm-up, batch sizes up to 32 chunks (corpus sample cycled if small), 3 repeats each, reporting median/min/max s/chunk. 250/500/1000-token cases are built with the chunker's tiktoken encoder and the actual token count is recorded. The recommended batch size and its reason are computed from the measured medians (smallest batch within 5% of the best).
