# 10. A deterministic graph layer, opt-in behind a benchmark gate

Date: 2026-12-14
Status: Accepted. Implements the direction of issue #37. Graph-assisted
search stays opt-in until it passes the gate in point 6.

## Context

ADR 2 dropped the LightRAG engine because extracting entities with an LLM
for every chunk would take weeks on the target machine. Issue #37 asks for a
graph again, to retrieve connected context and multi-hop evidence, with no
LLM in the query path and explainable paths.

The research note [graph-augmented-retrieval.md](../research/graph-augmented-retrieval.md)
found that published graph methods gain on multi-hop questions and on
corpus-wide summaries. On single-target lookups, dense retrieval is as good
or better, and the large reported win rates are judged by an LLM. It also
found that Personalized PageRank (PPR) seeded from the query's hits beats
simple neighbour expansion. Graphs built without an LLM exist and are noisier,
and no published result covers the edge types we already have.

The current benchmark (40 queries, one target conversation each) is close to
its ceiling for dense retrieval, so it cannot show a graph's benefit. The
live index already holds about 95k chunks and 15k documents. About 15k chunks
belong to more than one document, and agent sessions record their project
directory.

For the owner, "performance" means answer quality. Latency is a hard
constraint because the prompt hook searches on every message. The graph is
an improvement to try, not a requirement.

## Decision

1. **Phase 1 is deterministic.** It needs no LLM, neither at ingest nor at
   query time. The nodes are chunks and documents. The edges are:
   - provenance: two documents that share a chunk;
   - same project or session: the same `cwd` for agent sessions, the same
     folder for files;
   - identifier co-occurrence: chunks that contain the same path, file name,
     UUID, error code or rare term, using the existing identifier rules and
     FTS5;
   - semantic kNN: links between very similar chunks, taken from the existing
     vectors.
   Explicit links (wikilinks, markdown links, Notion relations) need a change
   to ingest and come later, tracked in their own issue (#39).
2. **Phase 2 is optional**: entities and relations extracted by the local
   model, under the policy of ADR 12. It starts only if phase 1 shows the
   graph is worth having.
3. **Query-time use.** The dense and identifier hits are the seeds. PPR runs
   over a bounded neighbourhood of the seeds and its score is blended into
   the dense score with a low weight. The top dense results (3 by default,
   tuned on the benchmark) cannot be displaced, so single-target lookups
   cannot regress by construction. With no seeds in the graph, or with the
   graph disabled or missing, search is exactly the current dense search.
4. **Explainability.** Each result may carry an optional `via` field that
   names the edge and the hit it came from, for example "same project as
   result 1" or "shares `path/file.py` with result 2". MCP tool names and
   arguments and CLI flags do not change; the graph is switched on in the
   configuration.
5. **Storage.** The prototype derives the graph on the fly, outside the
   schema. If the gate passes, the graph moves into new, additive SQLite
   tables in the same database (nodes, edges, and evidence rows linking each
   edge to its chunks or documents). Existing tables are untouched, and the
   owner has approved this addition. Deterministic edges are derived data:
   they are rebuilt for each database generation, like the vector snapshot,
   and an edge disappears when its last evidence row goes. No separate graph
   database. `scipy` is approved as a new dependency for sparse PPR, to be
   added only if the bounded `numpy` version is too slow or too narrow.
6. **The benchmark gate.** Graph-assisted search becomes the default only if
   all of these hold:
   - none of the existing 40 queries goes from found to missed at Recall@10,
     and MRR drops by at most 0.01;
   - on a new set of multi-target entity and multi-hop queries (Italian and
     English, kept locally in `bench/data/` and never committed), Recall@10
     or nDCG@10 improves by at least 0.05, checked query by query;
   - p95 search latency grows by at most 50 ms;
   - rebuilding the graph costs at most about 10% of an incremental ingest.
   Otherwise the graph stays opt-in and this ADR records the trade-off.
7. **Embedding-free fallback.** This was added at the owner's request after
   the prompt hook timed out while an ingest kept Ollama busy. When the
   embedder is unavailable, search still answers without it:
   - the seeds are FTS5 keyword hits on the query's words, plus the
     identifier matches;
   - projects named in the query (the last part of a project's directory
     name) are added as seeds too;
   - PPR over the document and project edges then gathers the related
     documents;
   - facts whose scope is a named project are returned with them.
   This path is enabled whenever the graph exists, because the alternative
   is returning nothing. It replaces the identifier-only keyword fallback of
   the prompt hook.

## Consequences

- No ingest cost from an LLM. The graph build is a derived step like the
  vector snapshot.
- Facts remain the single source of truth (ADR 11): the graph never asserts
  anything that is not grounded in a document or a fact.
- The new query set is private data. Only code, synthetic fixtures and
  aggregate metrics enter the repository.
- Explicit-link edges and phase 2 are deferred, not dropped.
- First measurements (a throwaway prototype on the local branch `prototype/graph-expansion`, not published; only aggregate numbers are recorded here):
  - document and project edges gain on the multi-target draft set, and
    identifier and kNN edges lose there, so phase 1 starts with document and
    project edges only;
  - with no embeddings, identifier matches alone found nothing on that set.
    Keyword hits plus the graph and named projects recover about 56% of the
    dense Recall@10.
- Reviewed measurements (2026-12-17; judgments checked on document text,
  latency on an idle machine): doc + project edges gain only +0.026
  Recall@10 and +0.018 nDCG@10 (7 queries better, 4 worse), so **the gate is
  not passed** and graph-assisted search stays off. Latency (+35 ms at p95)
  would have been acceptable. The graph is to be measured again once
  explicit-link edges (#39) exist.
- With no embeddings, BM25 over the prompt's words alone reaches Recall@10
  0.376 (identifiers alone: 0.000); the graph adds nothing to recall there
  and named projects add 0.021. The fallback of point 7 therefore starts as
  BM25 over the prompt's words, which needs no graph.
- Explicit links measured (2026-12-22, issue #39; same 16 reviewed
  multi-target queries and the same gate as above). The links were rebuilt
  read-only from the stored text with the ingest code, and resolved in
  memory: about 5,200 links stored, 1,308 resolved, 1,156 linked document
  pairs. Notion relation properties are not in the stored text, so only
  mentions and page links count for Notion. Recall@10 / nDCG@10, queries
  better / worse than dense search (baseline 0.697 / 0.720):
  - links alone: 0.665 / 0.690 (2 / 5);
  - doc edges: 0.690 / 0.714 (2 / 2);
  - doc + project: 0.717 / 0.732 (6 / 5), the best variant, +0.020 Recall@10;
  - doc + project + links: 0.691 / 0.710 (6 / 7);
  - all edges + links: 0.650 / 0.685 (5 / 8).
  Explicit links make every combination worse, so **the gate is still not
  passed** (+0.05 Recall@10 needed) and graph-assisted search stays off.
  Latency was measured on a loaded machine and does not count; the graph
  with links costs no more than the graph without them, since the 1,156
  pairs add about one edge in a hundred. Without embeddings, links add
  nothing to keyword search either (Recall@10 0.356 with and without links;
  document and project edges 0.366; with named projects 0.387). Only 1,308
  of 5,200 links resolve and the stored text has no Notion relations, so
  the corpus is probably too sparsely linked to help; this is a measured
  result, not proof that links never help. The graph layer is not built.
