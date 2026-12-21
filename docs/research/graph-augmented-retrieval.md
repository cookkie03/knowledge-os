# Graph-augmented retrieval: what the sources say, and what fits Knowledge OS

Status: research note, December 2026. Input for issues #37 (knowledge graph with
vector retrieval), #38 (temporal consolidation in the style of Graphiti), #12 and
#22 (Ingest 4: link graph). It does not change any decision; ADR 2 still holds.

How to read it: sections 1 to 8 report what the primary sources say, with a link
and a section, table or figure for each claim. Text marked **Analysis** is my own
reasoning and has not been measured. Section 9 maps all of this onto Knowledge OS.
Numbers are quoted as the sources print them. Most of them come from
LLM-generated questions, hosted LLMs and GPU machines, so none of them transfers
directly to a 6-core CPU with no GPU.

## 1. How the main systems work, end to end

**Microsoft GraphRAG** ([Edge et al. 2024, §3.1](https://arxiv.org/abs/2404.16130)).
1. Split documents into chunks (600 tokens with 100 overlap in the experiments, §4.1.1).
2. An LLM extracts entities, relationships and, optionally, claims from each chunk, each with a short description (§3.1.2).
3. Instances are merged by exact name match into a graph. The LLM summarises descriptions per node and edge, and duplicate count becomes the edge weight (§3.1.3).
4. Hierarchical Leiden community detection (§3.1.4).
5. The LLM writes a report for every community at every level (§3.1.5).
6. Query time:
   - *Global search* maps the question over shuffled community reports in parallel LLM calls, scores each partial answer 0-100, then reduces the best ones into one answer (§3.1.6).
   - *Local search* embeds the query, matches it to entity descriptions and gathers the linked text units, relationships, neighbouring entities and community reports into one context window ([docs: Local Search](https://microsoft.github.io/graphrag/query/local_search/)).

**LightRAG** ([Guo et al. 2024, §3](https://arxiv.org/abs/2410.05779)).
- Index: an LLM extracts entities and relations per chunk, then "profiles" each node and edge into a key-value pair (key = name or keywords, value = summary paragraph). Identical entities and relations are deduplicated (§3.1).
- Query: an LLM extracts *low-level* keywords (matched to entities) and *high-level* keywords (matched to relations). Retrieval happens in a vector store, then expands to one-hop neighbours of the hit nodes and edges (§3.2).
- There are no community reports and no map-reduce.
- New documents are indexed the same way and their nodes and edges are unioned into the graph (§3.1, "Fast Adaptation").

**LazyGraphRAG** ([Microsoft Research blog, 25 Nov 2024](https://www.microsoft.com/en-us/research/blog/lazygraphrag-setting-a-new-standard-for-quality-and-cost/)).
- No LLM at index time: "NLP noun phrase extraction" finds concepts and their co-occurrences, and graph statistics build a hierarchy of communities.
- All LLM work is deferred to query time:
  1. Split the query into 3-5 subqueries.
  2. Rank chunks by embedding similarity, then rank communities by their best chunks.
  3. An LLM sentence-level relevance test runs on chunks, within a "relevance test budget".
  4. It recurses into sub-communities and ends with a map-reduce over the claims it extracted.

  There is no paper. The blog is the first-party source.

**HippoRAG** ([Gutiérrez et al. 2024, §2](https://arxiv.org/abs/2405.14831)).
- Index: an LLM runs NER and then OpenIE on each passage, producing schemaless triples whose subjects and objects are noun phrases. "Synonymy" edges join phrase nodes whose embedding cosine is at least τ = 0.8 (§2.2, §3.4).
- Query:
  1. The LLM extracts named entities from the question.
  2. They are linked to graph nodes by embedding.
  3. Personalized PageRank (PPR) runs from those seeds (damping 0.5). Seed weights are multiplied by *node specificity* 1/|passages containing the node|, a local stand-in for IDF.
  4. Passages are ranked by the PPR mass of their nodes (§2.2).

**HippoRAG 2** ([Gutiérrez et al. 2025, §3](https://arxiv.org/abs/2502.14802)).
- Adds *passage nodes*, joined to their phrases by "contains" edges (§3.2).
- Links the query to *triples* by embedding instead of to entities (§3.3).
- Adds an LLM "recognition memory" filter over the top-5 triples (§3.4).
- Seeds PPR with phrase nodes and with all passage nodes. Passage nodes are weighted by dense similarity times a factor of 0.05 (Appendix G.1, Table 5).
- If no triple survives the filter, it returns plain dense retrieval (Appendix G.1).

**RAPTOR** ([Sarthi et al. 2024, §3](https://arxiv.org/abs/2401.18059)).
- Embed chunks, reduce them with UMAP and soft-cluster them with Gaussian mixtures. An LLM (gpt-3.5-turbo) summarises each cluster, and this repeats up the tree.
- The "collapsed tree" query does a plain top-k search over all nodes on all levels, about 2,000 tokens (§3, Fig. 3).
- No entities and no graph traversal: it is a hierarchy of summaries.

**nano-graphrag** ([README](https://github.com/gusye1234/nano-graphrag)) is a small re-implementation of GraphRAG. It uses a JSON KV store, nano-vectordb and networkx by default, with optional hnswlib, faiss and Neo4j, and GraphML export ("Components" table).

**Graphiti / Zep** is covered in section 7.

## 2. Entity and relation extraction

### 2.1 What the LLM-based systems assume

| System | Extractor in the paper | LLM calls at index time | Gleaning / reflection |
|---|---|---|---|
| GraphRAG | gpt-4-turbo ([§4.1.3](https://arxiv.org/abs/2404.16130)) | 1 extraction per chunk + gleaning rounds + 1 summary per merged node/edge + 1 report per community per level ([docs: Indexing Methods](https://microsoft.github.io/graphrag/index/methods/)) | Yes, "self-reflection": a forced yes/no "were entities missed?" check, then "MANY entities were missed" continuation, up to a maximum count (Appendix A.2) |
| LightRAG | GPT-4o-mini, chunk 1200 tokens ([§4.1](https://arxiv.org/abs/2410.05779)) | total_tokens / chunk_size extraction calls, plus profiling and merge summaries (§3.4) | Gleaning fixed at 1 in the experiments (§4.1) |
| HippoRAG | gpt-3.5-turbo-1106 ([§3.4](https://arxiv.org/abs/2405.14831)) | 2 per passage (NER, then OpenIE) (§2.2) | No |
| HippoRAG 2 | Llama-3.3-70B-Instruct ([§4.4](https://arxiv.org/abs/2502.14802)) | Same as HippoRAG at index time, **plus 1 LLM call per query** for triple filtering | No |
| RAPTOR | gpt-3.5-turbo summariser ([§3](https://arxiv.org/abs/2401.18059)) | 1 per cluster per level (linear in corpus size, §3) | No |

Extraction quality depends on the model, and small or old extractors lose recall:

- GraphRAG: GPT-4 extracted almost twice as many entity references from 600-token chunks as from 2,400-token chunks, and gleaning recovers part of the loss ([Appendix A.2, Fig. 3](https://arxiv.org/abs/2404.16130)).
- HippoRAG, Table 5:
  - Replacing GPT-3.5 OpenIE with REBEL (a seq2seq OpenIE model) drops average R@5 from 72.9 to 58.4.
  - Llama-3.1-8B reaches 67.8, falling mainly on 2Wiki (89.1 to 77.5).
  - Llama-3.1-70B reaches 72.5 ([§5.1, Table 5](https://arxiv.org/abs/2405.14831)).
- RAG vs GraphRAG, Table 5: on MultiHop-RAG with a Llama-3.1-70B reader, a graph built with GPT-4o-mini scores 71.17 overall and one built with GPT-4o scores 75.08. No graph (plain RAG) scores 65.77 ([§4.7, Table 5](https://arxiv.org/abs/2502.11371)). The same paper finds only about 65.8% (HotpotQA) and 65.5% (NQ) of answer entities present in the extracted KG (§4.2, point 4).
- The current LightRAG README names **Qwen3-30B-A3B-Instruct as "a reasonable minimum"** for local extraction ([README, "Recommended models by role"](https://github.com/HKUDS/LightRAG), read December 2026). It also warns that local Qwen models "occasionally fall into an endless-output loop" and that models under about 50 tokens/s time out on dense chunks ("Resolving LLM Timeouts").
- The Graphiti README warns that ingestion works best with providers that support Structured Output and that wrong schemas are "particularly problematic when using smaller models" ([README, Installation](https://github.com/getzep/graphiti)).

### 2.2 What works without an LLM, and its trade-offs

- **Noun phrases + co-occurrence.**
  - GraphRAG's `--method fast` ("FastGraphRAG") takes noun phrases from NLTK + regex (default, "primarily suitable for English") or from spaCy. Relationships are "text unit co-occurrence between entity pairs" with no description, and chunks shrink to 50-100 tokens "for a better co-occurrence graph". The docs say graph extraction is "roughly 75% of indexing cost" and that the fast graph is "quite a bit noisier" and "less directly relevant for use outside of GraphRAG". It is recommended mainly for global summary questions. Community reports still need an LLM ([docs: Indexing Methods](https://microsoft.github.io/graphrag/index/methods/)).
  - LazyGraphRAG uses the same idea with no LLM at index time (blog above).
- **Bag of keywords.** KET-RAG's "Keyword-RAG" builds a bipartite text-keyword graph by tokenising chunks into words minus stop words, with no NER ([§4, Algorithm 3](https://arxiv.org/abs/2502.09304)). Keyword nodes are matched to the query by embedding, and their neighbouring sub-chunks are retrieved (§4.2).
- **GLiNER** is a 50M-300M parameter bidirectional-encoder NER model that takes arbitrary entity types.
  - Zero-shot average F1 on the out-of-domain benchmark: 60.9 for GLiNER-L vs 47.5 for ChatGPT ([Zaratiana et al. 2023, Table 1](https://arxiv.org/abs/2311.08526)).
  - The multilingual variant beat ChatGPT "in most languages" but stayed well below supervised models (§4.2, Table 3).
  - It is NER only, not relations, and it would be a new dependency (a transformer runtime).
  - The current Graphiti source ships an optional `gliner2` client (`graphiti_core/llm_client/gliner2_client.py`, commit d34b01a).
- **REBEL** shows the risk of small extractors: it gives about half the triples of GPT-3.5 and much lower retrieval (HippoRAG Table 5 above).
- **Regex identifiers** (paths, hashes, issue keys, URLs, emails) and **explicit links** (wikilinks, Notion relations, same-session membership) are not evaluated as graph-RAG extractors in any source I found. They are precise by construction but cover only what is written explicitly.

## 3. Graph storage

What the projects use (sourced):
- GraphRAG writes Parquet tables (`documents`, `text_units`, `entities`, `relationships`, `communities`, `community_reports`, `covariates`) plus a vector store, LanceDB by default ([docs: Outputs](https://microsoft.github.io/graphrag/index/outputs/), [Configuration](https://microsoft.github.io/graphrag/config/yaml/)).
- LightRAG keeps four stores (KV, vector, graph, doc status). The defaults are in-memory JSON, NanoVectorDB and NetworkX persisted to files, and PostgreSQL is recommended for production ([README, storage section](https://github.com/HKUDS/LightRAG)).
- HippoRAG stores embeddings in local Parquet by default ([README](https://github.com/OSU-NLP-Group/HippoRAG)) and uses python-igraph for PPR ([paper Appendix H](https://arxiv.org/abs/2405.14831)).
- nano-graphrag uses networkx or Neo4j (above).
- Graphiti needs a graph database: Neo4j, FalkorDB, Neptune, or the embedded "Relate" ([README](https://github.com/getzep/graphiti)).
- GAR stores a fixed-k kNN corpus graph as a flat array of 32-bit doc ids, 283 MB for MS MARCO at k = 8 ([MacAvaney et al. 2022, §5](https://arxiv.org/abs/2208.08942)).

**Analysis: mapping a graph onto the existing SQLite store.** The current schema already *is* a graph: `documents` and `chunks` are nodes, and `document_chunks(document_id, position, chunk_id)` is a typed, ordered edge set. A plain-table design that keeps provenance and the WAL-plus-transaction rules could add:

- `entities(id, kind, canonical_name, normalized_key UNIQUE(kind, normalized_key), created_at)` and `entity_aliases(entity_id, alias, source_document_id)`. Source-specific names are kept as aliases and never overwritten (#37 entity resolution).
- `mentions(entity_id, chunk_id, document_id, extractor, extractor_version, confidence, span_start, span_end)`. Each mention ties an entity to evidence. Deleting a document cascades its mentions. An entity with no mentions and no fact link is an orphan, collected in the same transaction.
- `edges(id, src_kind, src_id, dst_kind, dst_id, relation, weight, extractor, confidence, valid_from, valid_to, recorded_at, expired_at)` with `edge_evidence(edge_id, chunk_id | fact_id)`. An edge is only alive while it has at least one evidence row. This is the mechanism for "no stale edges" (#37) and mirrors the content-addressed chunk rule (provenance is never lost, and the last evidence going removes the edge).
- Indexes on `(src_kind, src_id)` and `(dst_kind, dst_id)`. A bounded traversal is either a recursive CTE with a depth counter or, faster for PPR, an adjacency snapshot in CSR form (`numpy` arrays published atomically next to the `.npy` vector snapshot for the same generation).
- `graph_runs(generation, extractor_version, started_at, finished_at, status)` so the graph generation is tied to the store generation and rebuilds can resume.

None of this needs a graph database at a scale of about 40k chunks. Whether it needs more than an indexed table scan per hop is a benchmark question.

## 4. Query time: how graphs are used and fused with dense retrieval

- **Local, entity-anchored** (GraphRAG local search, LightRAG low-level): the query is embedded and matched to entity descriptions. The linked text units, relations and reports are then ranked to fit a token budget ([docs: Local Search](https://microsoft.github.io/graphrag/query/local_search/); [LightRAG §3.2](https://arxiv.org/abs/2410.05779)).
- **Global** (GraphRAG): map-reduce over community reports. An LLM is mandatory, and the number of calls is the number of report batches ([§3.1.6](https://arxiv.org/abs/2404.16130)).
- **Community detection**:
  - GraphRAG uses hierarchical Leiden through graspologic (§4.1.3).
  - Zep uses label propagation because it extends incrementally: a new node joins its neighbours' plurality community, with periodic full refreshes ([Rasmussen et al. 2025, §2.3](https://arxiv.org/abs/2501.13956)).
  - LazyGraphRAG builds communities from co-occurrence statistics.
- **Dual-level keywords** (LightRAG): an LLM call per query produces both keyword sets, and removing either level hurts the LLM-judged win rates ([§4.3, Table 2](https://arxiv.org/abs/2410.05779)).
- **PPR** (HippoRAG): spreading activation from the query seeds. In HippoRAG Table 5, PPR beats both "seed nodes only" (avg R@5 56.2) and "seed nodes + one-hop neighbours" (59.2) against 72.9 with full PPR ([§5.1, Table 5](https://arxiv.org/abs/2405.14831)). Naive one-hop expansion did *worse* than no expansion on R@2.
- **One-hop / BFS**: LightRAG adds one-hop neighbours (§3.2). Graphiti adds an n-hop BFS from search hits or from recent episodes (Zep §3.1).
- **Fusion with dense retrieval**:
  - HippoRAG 2 puts dense similarity *inside* the graph walk as passage-node reset probabilities, and falls back to pure dense retrieval when no seed survives (Appendix G.1). Removing passage nodes drops average R@5 from 87.1 to 81.0 (Table 4).
  - Zep fuses its three channels (cosine, BM25, BFS) with RRF, MMR, an episode-mentions reranker, a node-distance reranker or a cross-encoder (§3.2).
  - The RAG vs GraphRAG study concatenates the RAG and GraphRAG contexts ("Integration"). This beat the best single method by up to 6.4% on MultiHop-RAG with Llama-3.1-70B, at the cost of running both ([§4.5](https://arxiv.org/abs/2502.11371)).
  - GAR inserts kNN-graph neighbours of the best-scored documents into a *re-ranking* loop ([§3](https://arxiv.org/abs/2208.08942)).
- **LLM in the query path.** GraphRAG global, LightRAG keywords, LazyGraphRAG, HippoRAG NER and HippoRAG 2 filtering all call an LLM per query. Dropping the HippoRAG 2 filter costs little: average R@5 goes from 87.1 to 86.4 ([Table 4](https://arxiv.org/abs/2502.14802)). That is evidence that the PPR + dense part carries most of the gain.

## 5. Measured gains, and where graphs did not help

**Two kinds of evaluation, which are not comparable.**
- GraphRAG, LightRAG and LazyGraphRAG report LLM-judged head-to-head *win rates* on comprehensiveness, diversity and empowerment, for corpus-level "sensemaking" questions generated by an LLM. There is no ground truth.
- HippoRAG, HippoRAG 2, KET-RAG and GraphRAG-Bench report recall@k, EM/F1 or accuracy against gold answers or passages.

**Win-rate results (QFS, sensemaking).**
- GraphRAG beat vector RAG on comprehensiveness (72-83% Podcast, 72-80% News) and diversity (75-82%, 62-71%). Vector RAG won on directness in every comparison ([§5.1, Fig. 2](https://arxiv.org/abs/2404.16130)). In the claim-based check, global methods beat vector RAG, but there was "no statistically significant difference" between graph-based global search and graph-free map-reduce summarisation (§5.2).
- LightRAG vs NaiveRAG, overall: 67.6% (Agriculture), 61.2% (CS), 84.8% (Legal), 60.0% (Mix). Against GraphRAG it is close to even (52.0-54.8%, and 49.6% on Mix) ([Table 1](https://arxiv.org/abs/2410.05779)).
- LazyGraphRAG reports wins over all conditions on 100 synthetic queries (50 local, 50 global) over 5,590 news articles. The cheapest setting does not beat GraphRAG global search on global queries (blog, "Results"). No confidence intervals are given.
- **Independent check**: with GPT-4o as judge, reversing the order of the two answers "leads to substantially different, and in some cases opposite, judgments". On reference-based metrics (ROUGE, BERTScore) RAG generally matches or beats community GraphRAG on query-based summarisation ([RAG vs GraphRAG §5.2-5.3](https://arxiv.org/abs/2502.11371)).

**Gold-answer results.**
- HippoRAG, single step, avg R@5 72.9 vs ColBERTv2 65.6. The gain is concentrated in 2Wiki (89.1 vs 68.2) and MuSiQue. On HotpotQA, ColBERTv2 is better (79.3 vs 77.7) ([Table 2](https://arxiv.org/abs/2405.14831)).
- HippoRAG 2, passage R@5 ([Table 3](https://arxiv.org/abs/2502.14802)):
  - average 78.2 vs 73.4 for NV-Embed-v2 (7B embedder);
  - MuSiQue 74.7 vs 69.7, 2Wiki 90.4 vs 76.5;
  - but PopQA (simple QA) 51.7 vs 51.0, and NQ 78.0 vs 75.4.
- In the same paper's QA F1 table, with the same 70B extractor and the same retriever ([Table 2](https://arxiv.org/abs/2502.14802)):
  - **GraphRAG (49.6 avg), RAPTOR (48.8) and LightRAG (6.6) all score below plain NV-Embed-v2 (57.0)**;
  - GraphRAG drops to 46.9 on NQ vs 61.9 for dense, and RAPTOR to 50.7;
  - the original HippoRAG scored 44.4 R@5 on NQ against 75.4 for dense (Table 3).
- RAG vs GraphRAG, with a Llama-3.1-8B reader ([Table 1, §4.2](https://arxiv.org/abs/2502.11371)):
  - plain RAG has the best NQ F1 (64.78), ahead of HippoRAG 2 (61.03) and community-local GraphRAG (63.01);
  - KG-only retrieval collapses (34.28);
  - on HotpotQA, HippoRAG 2 leads (63.01 vs 60.04);
  - on LoCoMo (multi-session conversational memory), HippoRAG 2 vs RAG overall is 0.5248 vs 0.5114, with gains on single-session, multi-session and temporal questions ([Table 8](https://arxiv.org/abs/2502.11371)). This is the closest public analogue to a conversation archive, and the gain is small.
- GraphRAG-Bench ([Xiang et al. 2025, §4](https://arxiv.org/abs/2506.05690)):
  - "basic RAG is comparable to or outperforms GraphRAG in simple fact retrieval" (Obs. 1). On the novel set, RAG with rerank has 60.92 fact-retrieval accuracy vs 49.29 for MS-GraphRAG and 60.14 for HippoRAG 2 (Table 2);
  - graphs help on complex reasoning and contextual summarisation (Obs. 2, Obs. 5);
  - RAG reaches 83.2% evidence recall on simple questions (Obs. 4).
- Unified-framework study ([Zhou et al. 2025, §7](https://arxiv.org/abs/2503.04338)):
  - methods that return only subgraphs, without the original chunks, "perform poorly on most datasets" (Exp. 1, point 2);
  - RAPTOR is often best, and K-means instead of GMM barely matters (points 4-5).
- KET-RAG ([§6, Tables 2-3](https://arxiv.org/abs/2502.09304)): coverage similar to or better than MS GraphRAG at more than ten times lower indexing cost. Its LLM-free Keyword-RAG beats its Text-RAG baseline by up to +92% relative coverage on MuSiQue in the low-cost setting. The baseline is text-embedding-3-small over fixed chunks, and these are multi-hop QA sets.
- GAR: up to +8% nDCG on MS MARCO with a monoT5 *re-ranker* over a BM25 pool ([abstract, §6](https://arxiv.org/abs/2208.08942)). The graph supplies candidates. The gain depends on an expensive scorer, which Knowledge OS does not have.

**Summary of the evidence (sourced).** Graphs help on multi-hop questions whose evidence is spread over passages linked by shared entities, and on corpus-wide sensemaking judged by LLMs. On single-hop, detail-oriented lookups, which is what "find the conversation where I did X" is, strong dense retrieval is equal or better, and several graph systems are clearly worse.

## 6. Costs

| Measure | Source |
|---|---|
| GraphRAG indexing of about 1M tokens: 281 min on gpt-4-turbo at 2M TPM | [Edge §4.1.3](https://arxiv.org/abs/2404.16130) |
| MuSiQue corpus (11,656 passages), indexing input/output tokens: GraphRAG 115.5M/36.1M, LightRAG 68.5M/18.3M, HippoRAG 2 9.2M/3.0M, RAPTOR 1.7M/0.2M; NV-Embed-v2 none | [HippoRAG 2 Table 12](https://arxiv.org/abs/2502.14802) |
| Same corpus, indexing time: 277 / 235 / 99.5 / 100.5 min vs 12.1 min for dense only; QA time per query 10.7 s (GraphRAG), 13.3 s (LightRAG), 1.2 s (HippoRAG 2), 0.3 s (dense) | same, Table 12 |
| HippoRAG offline indexing of 10k passages: 60 min with GPT-3.5, 120 min with Llama-3.1-8B, 250 min with Llama-3.1-70B on vLLM (4 H100 for 70B); ColBERTv2 7 min | [HippoRAG Table 18, Appendix G](https://arxiv.org/abs/2405.14831) |
| MultiHop-RAG: construction 135 s (RAG), 7,702 s (KG-GraphRAG), 5,560 s (community GraphRAG); storage 127 / 117 / 165 MB | [RAG vs GraphRAG Table 4](https://arxiv.org/abs/2502.11371) |
| LoCoMo end to end: RAG 4.94M tokens, HippoRAG 2 17.42M (11.3M of them LLM calls at retrieval) | same, Table 9 |
| Average prompt tokens per query: vanilla RAG 879, HippoRAG 2 1,008, MS GraphRAG local 38,707, global 331,375, LightRAG 100,832 | [GraphRAG-Bench Fig. 8-9](https://arxiv.org/abs/2506.05690) |
| LazyGraphRAG indexing "identical to vector RAG and 0.1% of the costs of full GraphRAG" | blog |
| KET-RAG: processing a 3.2 MB HotpotQA sample with GPT-4o-mini KG extraction costs $21 | [KET-RAG §1](https://arxiv.org/abs/2502.09304) |

**Incremental updates.**
- LightRAG unions new nodes and edges and avoids GraphRAG's community rebuild. The paper estimates GraphRAG would need about 1,399 × 2 × 5,000 tokens to regenerate community reports after doubling the Legal corpus ([§4.5](https://arxiv.org/abs/2410.05779)). LightRAG has since added document deletion that rebuilds the affected entities and relations from its LLM cache ([README](https://github.com/HKUDS/LightRAG)).
- GraphRAG now has `graphrag update` with `standard-update` and `fast-update` methods and a separate `update_output_storage` ([CLI docs](https://microsoft.github.io/graphrag/cli/), [config](https://microsoft.github.io/graphrag/config/yaml/)). The docs do not quantify its cost.
- The unified-framework study lists dynamic corpora as an open problem for all graph-RAG methods ([Zhou et al. O1](https://arxiv.org/abs/2503.04338)).

## 7. Graphiti / Zep: temporal knowledge graph for agent memory

Sources: [Rasmussen et al. 2025, "Zep: A Temporal Knowledge Graph Architecture for Agent Memory"](https://arxiv.org/abs/2501.13956); [getzep/graphiti](https://github.com/getzep/graphiti) README and source at commit d34b01a (December 2026).

- **Three subgraphs** (§2):
  - *episodes*: raw messages, text or JSON, kept non-lossy, with bidirectional links to everything derived from them (§2.1);
  - *entities and facts*: facts are edges with a predicate, and the same fact can link several entity pairs as a hyper-edge (§2.2);
  - *communities*.
- **Bi-temporal model** (§2.1, §2.2.3): timeline T for when things held in the world, and timeline T′ for ingestion order. Each fact edge stores `t'created`, `t'expired` (T′) and `t_valid`, `t_invalid` (T). Relative dates ("two weeks ago") are resolved against the message's reference timestamp.
- **Contradiction and invalidation** (§2.2.3): an LLM compares a new edge with semantically related existing edges. If they contradict and overlap in time, the old edge gets `t_invalid` = the new edge's `t_valid`. "Graphiti consistently prioritizes new information", and invalidated facts are kept, not deleted ([README, "Bi-Temporal"](https://github.com/getzep/graphiti)).
- **Entity resolution** (§2.2.1):
  - entity names are embedded (1024-d) and also searched with full text;
  - candidates and the episode go to an LLM resolution prompt;
  - edge deduplication only searches edges between the same entity pair (§2.2.2).

  The current source runs a deterministic pass first: exact normalised names, then MinHash/Jaccard ≥ 0.9, with an entropy gate for short names. Only unresolved names go to the LLM (`utils/maintenance/dedup_helpers.py`, `node_operations.py`).
- **LLM calls per episode.** The paper's appendix lists prompts for entity extraction, entity resolution, fact extraction, fact resolution and temporal extraction (§6.1), plus a reflection step for extraction (§2.2.1). Community summaries and names are extra calls (§2.3). The current source merges node and edge extraction into one call (`combined_extraction.py`). Resolution, invalidation and attribute/summary calls still run per episode, conditionally. The paper does not report tokens or time per episode. Ingestion defaults to `max_coroutines = 20` concurrent calls to avoid provider rate limits (README).
- **Search** (§3.1-3.2): cosine + BM25 (Lucene in Neo4j) + BFS over n hops, seeded by hits or by recent episodes. Rerankers: RRF, MMR, episode-mentions frequency, node distance from a centroid node, or a cross-encoder (BGE-m3 in the experiments, §4.1). The README claims "typically sub-second" query latency. No LLM is in the search path unless the cross-encoder is counted.
- **Results**:
  - DMR (500 short conversations of about 60 messages): 98.2% with gpt-4o-mini vs 98.0% for the full conversation in context. With gpt-4-turbo: 94.8% vs 94.4% full context and 93.4% for MemGPT ([Table 1](https://arxiv.org/abs/2501.13956)). The authors call DMR inadequate because full context already solves it.
  - LongMemEval_s (about 115k tokens): 63.8% vs 55.4% full context with gpt-4o-mini, 71.2% vs 60.2% with gpt-4o. Latency 3.2 s vs 31.3 s, context 1.6k vs 115k tokens (Table 2). Single-session-assistant got worse (81.8% to 75.0%, Table 3).
  - The baselines are full context and summaries, **not a dense-retrieval baseline**, so these numbers do not show a gain over vector search.
- **Fit (Analysis).** The temporal fields, the "invalidate, never delete" rule and the deterministic-first entity resolution map directly onto `facts`, `fact_events` and the edge table sketched in section 3. Issue #38 asks for exactly those. The ingestion path is not a fit: several LLM calls per episode with structured output, run concurrently, on a graph database. Graphiti's "newest wins" rule is also stricter than #38, which forbids recency as an absolute criterion and wants ambiguous cases queued for review.

## 8. Cheap variants for one SQLite file, no LLM, no new dependency

| Variant | Graph | Published evidence |
|---|---|---|
| Same-document neighbours (already shipped as `context`) | positional edges in `document_chunks` | Indirect: Zhou et al. find original chunks essential and chunk quality critical ([L2](https://arxiv.org/abs/2503.04338)). No graph-RAG paper evaluates neighbour chunks as such. |
| Provenance / document-link graph (chunk shared by several documents, same session or conversation, wikilinks, Notion relations: #22 Ingest 4) | explicit, exact edges | **None found** for retrieval ranking in the graph-RAG literature. It is precise and free, but untested here. |
| Chunk kNN graph from the existing vectors | k nearest chunks per chunk | GAR: +nDCG, but *with a cross-encoder re-ranker* ([MacAvaney 2022](https://arxiv.org/abs/2208.08942)). KET-RAG describes KNN-graph RAG as low cost but says it "fails to capture entity relationships" (§1-2) and uses it only to pick core chunks by PageRank (§4). Without a re-ranker, neighbours of dense hits are by definition close to the query too. **Analysis**: little new recall is expected for single-target queries. |
| Keyword / identifier co-occurrence (FTS5 vocabulary, regex identifiers, noun-phrase-like n-grams) | bipartite term-chunk, or term-term co-occurrence | KET-RAG Keyword-RAG (bipartite, LLM-free) beat Text-RAG on multi-hop QA ([Tables 2-3](https://arxiv.org/abs/2502.09304)). FastGraphRAG and LazyGraphRAG use co-occurrence graphs, but their evaluation includes an LLM at query time. NLTK-based noun phrases are "primarily suitable for English" (GraphRAG docs), a concern for Italian. |
| PPR over any of the above, seeded by dense + identifier hits, with dense scores as passage reset weights | any of the above | HippoRAG and HippoRAG 2 show PPR beating seeds-only and seeds+1-hop (Table 5 / Table 4), but over LLM-extracted triples. **PPR over LLM-free graphs is untested** in these sources. |
| Label-propagation communities over the above for "topic" grouping or diversity | | Zep uses label propagation for incremental communities (§2.3). Benefit for single-target recall is untested. |

**Analysis: cost on the target machine.** All of these are SQL inserts at ingest time plus, at most, sparse power iteration in `numpy` at query time.
- A kNN graph with k = 10 over 40k chunks is 400k edges. Building it brute force from the existing 40k × 512 snapshot is a blocked matrix product, so minutes of CPU, not hours.
- PPR over a graph with fewer than a million edges is a few dozen sparse mat-vec iterations, plausibly milliseconds to tens of milliseconds in numpy without scipy, using CSR arrays and `np.add.at`. This should be measured.
- Leiden would need a new dependency (graspologic or igraph). Label propagation does not.

## 9. Implications for Knowledge OS

### 9.1 Infeasible on the target machine (sourced facts plus arithmetic)

- **Per-chunk LLM extraction (GraphRAG, LightRAG, HippoRAG, Graphiti as published).** ADR 2 measured tens of seconds per chunk with a local 4B model. At 30 s per call, 40k chunks is 40,000 × 30 s ≈ 333 h ≈ 14 days of one CPU stream for a *single* call per chunk. Gleaning, NER + OpenIE, resolution and summaries multiply that. The sources themselves set the bar higher than a 4B model:
  - LightRAG names a 30B-A3B model as the local minimum;
  - HippoRAG lost about 5 points of R@5 going from GPT-3.5 to an 8B model;
  - Graphiti warns about small models and structured output.
  Hosted LLMs are excluded for private data (ADR 2, #1).
- **Anything with an LLM in the query path** (GraphRAG global, LightRAG keywords, LazyGraphRAG relevance tests, HippoRAG NER, HippoRAG 2 filter). This is ruled out by #1 and #37. HippoRAG 2 Table 4 suggests the filter is the least important part anyway.
- **Community reports.** They need an LLM per community, and graph-free map-reduce was not significantly worse in GraphRAG's own claim-based test (§5.2).

### 9.2 Plausible

1. **Explicit link graph** (#22 Ingest 4): provenance (shared chunks), same session or conversation, wikilinks, Notion relations, and fact ↔ source document. It is exact, explainable as a path, cheap, and needs only deletion-safe edge evidence. There is no published retrieval evidence, so it must earn its place on the benchmark.
2. **Identifier / keyword co-occurrence graph** from regex identifiers and FTS5 terms, as a KET-RAG-style bipartite chunk-term graph. This has the closest published LLM-free evidence (KET-RAG Keyword-RAG), but on English multi-hop QA. Italian/English tokenisation matters.
3. **PPR (HippoRAG 2 style) over 1 + 2**, seeded by the current dense + identifier hits, with dense scores as reset weights and a pure-dense fallback when no graph seed exists. This is the only fusion method in the sources with an ablation showing it beats seeds-only and one-hop expansion. One-hop expansion alone did worse than no expansion in HippoRAG Table 5, so expansion should be scored, not appended.
4. **Nightly 4B model, async only** (#1, #12, #38). **Analysis**: at 30-60 s per call, a 6-hour night gives about 360-720 calls. That suffices for:
   - one JSON-constrained call per *new or changed* conversation (delta only, keyed by content hash), not per chunk;
   - classifying near-duplicate fact pairs for #12 and #38 (contradiction / update / duplicate), which are few per night;
   - doc2query-style questions per conversation (#22 Ingest 5).

   A one-time backfill of the archive would take weeks unless limited to a sample or to the conversations already hit by queries. Every output must be schema-validated, keep its evidence chunk ids, enter as `candidate`, and fall back to the deterministic result. Per-conversation prompts are long, and CPU prompt processing time grows with input length, so the "tens of seconds" figure from ADR 2 must be re-measured for conversation-sized inputs before planning on it.
5. **Graphiti-style temporal fields and invalidation** on facts and edges (`valid_from/valid_to/recorded_at/expired_at`, invalidate and never delete), plus deterministic-first entity resolution (exact, then MinHash, then a review queue). This is a schema and policy change, not an LLM change.

### 9.3 Issue #37 requirements mapped to approaches

| #37 requirement | Best-supported approach | Note |
|---|---|---|
| Graph in indexed SQLite tables first | Tables in section 3, CSR snapshot per generation | No source needs a graph DB at 40k chunks (analysis) |
| Deterministic extraction + optional local model, async | Regex identifiers, explicit links, FTS terms; nightly 4B per conversation delta | FastGraphRAG and KET-RAG show LLM-free graphs are usable but noisier |
| Entity resolution without unsafe merges | Graphiti's exact → MinHash → LLM/review cascade; aliases kept | Do not merge on embedding similarity alone (#38) |
| Updates, contradictions, temporal validity | Zep bi-temporal fields; `fact_events` history | Recency must not be absolute (#38), unlike Graphiti |
| No stale edges or orphans on source change | Edge lives only while an `edge_evidence` row exists; cascade from `document_chunks` | Mirrors the content-addressed chunk provenance rule |
| Graph-assisted expansion, bounded multi-hop | PPR from dense + identifier seeds with dense reset weights (HippoRAG 2), depth and candidate caps | One-hop append is worse than PPR (HippoRAG Table 5) |
| Explainable paths | Store the edge ids used. PPR gives mass, not paths, so report the top contributing seed → edge → chunk chains | Zep returns facts with validity ranges as context (§3) |
| Clean fallback | HippoRAG 2 already falls back to dense when no seed exists | Feature flag off means the current path is unchanged |
| No LLM online | Every option in 9.2 | |

### 9.4 What a fair benchmark must measure

The current benchmark (40 queries, one target conversation each, conversation-level MRR and Recall@10) measures single-target lookup. That is exactly the setting where the sources find graphs neutral or harmful (GraphRAG-Bench Obs. 1, RAG vs GraphRAG §4.2, HippoRAG 2 on NQ). Therefore:

- **Keep it as a no-regression gate**, including the exact-identifier queries. With 40 queries, one query moves Recall@10 by 2.5 points, so report per-query wins and losses and a paired test (sign test or bootstrap), not only means.
- **Add the query classes #37 names**, in Italian and English: relationship and multi-hop questions whose answer needs two linked conversations or notes, and temporal and update questions ("what did I decide *after* X"). Use synthetic fixtures for anything committed (AGENTS.md). Report per class: the sources only show gains on multi-hop, and an average would hide them.
- **Compare the four arms #37 lists** (baseline, graph-only, dense + expansion, combined with depth and candidate limits) on the same queries and corpus.
- **Report costs with quality**: build time and throughput, DB and snapshot size, RSS, query p50/p95 per stage, and the cost of incremental update and delete (including stale-edge checks).
- **Avoid LLM-judged win rates.** They show position bias ([RAG vs GraphRAG §5.3](https://arxiv.org/abs/2502.11371)), and Knowledge OS returns chunks, not answers (#1 decision 4), so retrieval metrics are the right ones.

## References

- Edge et al. *From Local to Global: A GraphRAG Approach to Query-Focused Summarization.* arXiv:2404.16130. https://arxiv.org/abs/2404.16130
- Microsoft GraphRAG documentation: Indexing Methods, Outputs, Local Search, Configuration, CLI. https://microsoft.github.io/graphrag/
- Edge, Trinh, Larson. *LazyGraphRAG: Setting a new standard for quality and cost.* Microsoft Research Blog, 25 Nov 2024. https://www.microsoft.com/en-us/research/blog/lazygraphrag-setting-a-new-standard-for-quality-and-cost/
- Guo et al. *LightRAG: Simple and Fast Retrieval-Augmented Generation.* arXiv:2410.05779. https://arxiv.org/abs/2410.05779 ; README https://github.com/HKUDS/LightRAG (read Dec 2026)
- Gutiérrez et al. *HippoRAG: Neurobiologically Inspired Long-Term Memory for Large Language Models.* arXiv:2405.14831. https://arxiv.org/abs/2405.14831
- Gutiérrez et al. *From RAG to Memory: Non-Parametric Continual Learning for Large Language Models* (HippoRAG 2). arXiv:2502.14802. https://arxiv.org/abs/2502.14802 ; README https://github.com/OSU-NLP-Group/HippoRAG
- Sarthi et al. *RAPTOR: Recursive Abstractive Processing for Tree-Organized Retrieval.* arXiv:2401.18059. https://arxiv.org/abs/2401.18059
- nano-graphrag README. https://github.com/gusye1234/nano-graphrag
- Han et al. *RAG vs. GraphRAG: A Systematic Evaluation and Key Insights.* arXiv:2502.11371 (current version). https://arxiv.org/abs/2502.11371
- Xiang et al. *When to use Graphs in RAG: A Comprehensive Analysis for Graph Retrieval-Augmented Generation* (GraphRAG-Bench). arXiv:2506.05690. https://arxiv.org/abs/2506.05690
- Zhou et al. *In-depth Analysis of Graph-based RAG in a Unified Framework.* arXiv:2503.04338. https://arxiv.org/abs/2503.04338
- Huang et al. *KET-RAG: A Cost-Efficient Multi-Granular Indexing Framework for Graph-RAG.* arXiv:2502.09304. https://arxiv.org/abs/2502.09304
- MacAvaney, Tonellotto, Macdonald. *Adaptive Re-Ranking with a Corpus Graph* (GAR). arXiv:2208.08942. https://arxiv.org/abs/2208.08942
- Zaratiana et al. *GLiNER: Generalist Model for Named Entity Recognition using Bidirectional Transformer.* arXiv:2311.08526. https://arxiv.org/abs/2311.08526
- Rasmussen et al. *Zep: A Temporal Knowledge Graph Architecture for Agent Memory.* arXiv:2501.13956. https://arxiv.org/abs/2501.13956 ; Graphiti repository https://github.com/getzep/graphiti (commit d34b01a)
- Knowledge OS: ADR 2 (`docs/adr/0002-rebuild-on-a-single-sqlite-store.md`); issues #1, #12, #22, #37, #38.
