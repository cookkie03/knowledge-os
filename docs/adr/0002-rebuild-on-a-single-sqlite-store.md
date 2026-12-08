# 2. Rebuild the engine on a single SQLite store

Date: 2026-12-08
Status: Accepted. Supersedes the LightRAG engine and the "no SQLite" rule of ADR 1.

## Context

The previous engine wrapped LightRAG: one HTTP server per knowledge base, an LLM
call per chunk to extract a graph, and JSON manifests for state. On the target
machine (6-core CPU, no GPU, 13 GiB RAM shared with other services) a local 4B
model needs tens of seconds per chunk, so a full ingest of the real corpus
(about 40k chunks) would take weeks. Sending private content to a hosted LLM is
not acceptable. The roadmap (issues #1, #4, #5) had already chosen a single
SQLite file with dense and keyword search.

The M0b benchmark (issue #2) fixed the retrieval choices: qwen3-embedding 0.6b,
512 Matryoshka dimensions, cosine, dense-first ranking.

## Decision

1. One SQLite database (WAL mode) holds documents, chunks, provenance links,
   facts and their history. It is embedded in the process: no server to run.
2. Chunks are content-addressed (SHA-256 of normalized text) and linked
   many-to-many to documents, so duplicates are embedded once and provenance is
   never lost (issue #23).
3. Vectors are float32 BLOBs in SQLite. For search they are exported to a
   memory-mapped `.npy` snapshot, published atomically per database generation.
   Exact brute-force search over this snapshot replaces the planned
   `sqlite-vec` extension: the corpus fits comfortably (40k x 512 floats is
   80 MB), filtering stays plain SQL, results are exact, and nothing depends on
   the Python build allowing SQLite extension loading.
4. Keyword search uses FTS5, applied as an identifier boost on top of dense
   ranking, plus an explicit keyword mode.
5. No LLM is needed anywhere in the pipeline. Memory consolidation is
   deterministic (evidence counts and similarity thresholds).
6. The previous implementation was removed from the tree; it stays in git history (last present in commit 31f6b69).

## Consequences

- A full ingest becomes an embedding-only job: hours instead of weeks, and
  later runs are deltas.
- The knowledge graph (entities and relations) of LightRAG is gone. Provenance
  links and same-document context cover the retrieval needs measured so far; a
  graph layer can be added on top of the store later if a benchmark shows value.
- SQLite is now allowed as the single embedded store; the atomic-write and
  path-validation rules of AGENTS.md still apply to every other file.
