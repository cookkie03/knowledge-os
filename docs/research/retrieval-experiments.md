# Retrieval and ingest experiments

Date: 2026-12-23. Issues #22 (experiments), #6 (reranker), #24 (threshold of the prompt hook).
Harness: [bench/retrieval](../../bench/retrieval/README.md).

**Result.** One change is worth keeping: a bonus for candidates whose title shares words with the question
(`search.title_boost`, 0.10). MRR goes from 0.733 to 0.851, with 36 questions better and 1 worse. Fusion, recency,
near-duplicate collapse, MMR and other chunk sizes are not adopted.

## Method

- Ollama 0.40.12, `qwen3-embedding:0.6b`, 512 dimensions, for the main tables. The cache of the
  harness is separate for each version of Ollama, so an upgrade is measured again.
- **After the upgrade to Ollama 0.40.25** the whole run was repeated: baseline 0.738, title boost 0.847 (35 better, 1
  worse), R@5 0.916 and 0.953. No decision changes. The tables below are from 0.40.12 unless they say otherwise.
- 140 invented documents (152 chunks) and 160 questions with an answer, half in Italian and half in English; 38 ask in
  another language than the document. 24 more questions have no answer in the corpus.
- The baseline is the search before this change. The harness checks that it ranks like the product on every question.
- **Limits.** The corpus is small and has cases made on purpose for each variant, so the averages depend on that mix:
  read the table by kind. It can reject a variant or show how one works; it does not predict the gain on a real corpus.
  The threshold section below has the only numbers on real data.
  Weights were chosen on the same questions they are reported on.

## Retrieval variants

| Variant | MRR | R@1 | R@5 | R@10 | MRR IT | MRR EN | MRR cross | better / worse | Decision |
|---|---|---|---|---|---|---|---|---|---|
| baseline | 0.733 | 0.569 | 0.922 | 0.966 | 0.733 | 0.733 | 0.849 | | |
| no query instruction | 0.740 | 0.597 | 0.922 | 0.972 | 0.760 | 0.720 | 0.861 | 21 / 22 | keep the instruction: no clear difference |
| instruction of the model card | 0.751 | 0.606 | 0.912 | 0.966 | 0.756 | 0.746 | 0.875 | 13 / 7 | no clear difference |
| 256 dimensions | 0.744 | 0.594 | 0.897 | 0.959 | 0.744 | 0.745 | 0.797 | 22 / 16 | no: loses recall |
| no identifier boost | 0.733 | 0.569 | 0.922 | 0.966 | 0.733 | 0.733 | 0.849 | 0 / 0 | no effect here |
| BM25 share 0.05 | 0.758 | 0.606 | 0.938 | 0.966 | 0.741 | 0.776 | 0.827 | 12 / 2 | no: loses across languages |
| BM25 share 0.10 | 0.756 | 0.606 | 0.931 | 0.959 | 0.741 | 0.771 | 0.795 | 15 / 4 | no |
| BM25 share 0.20 | 0.646 | 0.472 | 0.853 | 0.931 | 0.596 | 0.695 | 0.508 | 15 / 39 | no |
| rank fusion (RRF) | 0.514 | 0.366 | 0.672 | 0.759 | 0.479 | 0.550 | 0.168 | 25 / 58 | no |
| recency bonus 0.02, half-life 180 d | 0.737 | 0.575 | 0.922 | 0.959 | 0.733 | 0.740 | 0.849 | 3 / 3 | no |
| recency bonus 0.05, half-life 180 d | 0.737 | 0.575 | 0.916 | 0.959 | 0.735 | 0.740 | 0.849 | 6 / 6 | no: hurts questions about the past |
| collapse near-duplicates 0.98 | 0.684 | 0.569 | 0.784 | 0.791 | 0.675 | 0.693 | 0.849 | 5 / 30 | no: hides distinct notes |
| MMR 0.9 | 0.720 | 0.569 | 0.906 | 0.959 | 0.724 | 0.716 | 0.849 | 4 / 23 | no |
| MMR 0.7 | 0.648 | 0.569 | 0.716 | 0.784 | 0.641 | 0.654 | 0.835 | 4 / 47 | no |
| title words 0.05 | 0.811 | 0.662 | 0.947 | 0.966 | 0.808 | 0.815 | 0.849 | 31 / 0 | weaker |
| title words 0.10 | 0.851 | 0.728 | 0.953 | 0.966 | 0.858 | 0.843 | 0.849 | 36 / 1 | **adopted** |
| title words 0.20 | 0.872 | 0.766 | 0.953 | 0.966 | 0.865 | 0.879 | 0.849 | 36 / 1 | more, but moves copies up |
| title vector 0.2 | 0.882 | 0.775 | 0.959 | 0.978 | 0.874 | 0.890 | 0.882 | 40 / 1 | needs a schema change |
| title header | 0.894 | 0.812 | 0.938 | 0.969 | 0.832 | 0.956 | 0.806 | 49 / 7 | no: loses across languages |
| title and date header | 0.893 | 0.812 | 0.938 | 0.963 | 0.844 | 0.942 | 0.817 | 47 / 6 | no |
| fixed cuts at 1600 | 0.700 | 0.544 | 0.878 | 0.947 | 0.684 | 0.717 | 0.849 | 5 / 16 | no: current chunking is better |
| chunks of 800 | 0.732 | 0.569 | 0.922 | 0.966 | 0.741 | 0.722 | 0.849 | 11 / 7 | no |
| chunks of 2400 | 0.727 | 0.569 | 0.916 | 0.966 | 0.733 | 0.722 | 0.849 | 2 / 6 | no |

MRR by kind of question, where the kinds differ:

| Variant | same language | cross-language | several copies (R@5) | subject only in the title | "now" | "in 2024" | section of a manual |
|---|---|---|---|---|---|---|---|
| baseline | 0.85 | 0.82 | 0.69 | 0.36 | 0.56 | 0.56 | 0.64 |
| title words 0.10 | 0.85 | 0.82 | 0.69 | 0.87 | 0.56 | 0.56 | 0.86 |
| title vector 0.2 | 0.90 | 0.86 | 0.69 | 1.00 | 0.56 | 0.61 | 0.80 |
| title header | 0.91 | 0.77 | 0.62 | 1.00 | 0.72 | 0.69 | 0.90 |
| BM25 share 0.05 | 0.90 | 0.79 | 0.75 | 0.43 | 0.56 | 0.56 | 0.69 |
| recency 0.05 | 0.86 | 0.82 | 0.69 | 0.35 | 0.83 | 0.39 | 0.64 |
| collapse 0.98 | 0.86 | 0.82 | 0.94 | 0.20 | 0.56 | 0.59 | 0.50 |

- **Title words.** The text of a chunk does not include its title, so a note that names its subject only there was found
  by luck. The bonus is 0.10 times the share of the question's words of four letters or more found in the title. It
  only reorders the candidates of the dense search, needs no model, no new vectors and no schema change. Eight questions
  whose words are in the title of the *wrong* note did not get worse. It does nothing across languages.
- **Title vector and header** find more, but a header gives the same passage a different vector in each document, which
  ends the sharing of identical chunks, and a separate title vector needs a new column: the owner's decision.
- **Near-duplicates.** Notes that differ by one number are as similar as copies, so no threshold separates them.
  Identical text is already one chunk, and `max_per_document` limits one document.
- **Context.** For 32 questions about a manual, the first hit contains the answer 23 times alone, 27 with one neighbour
  on each side and 28 with two, for 1,218, 2,842 and 4,054 characters. `context` stays 0 by default and agents may ask.

## Latency

116,000 random chunks, 512 dimensions, on a busy machine (load 8 to 9 on 12 threads); embedding the question is not included.

| Search | p50 / p95 |
|---|---|
| no filter | 11 / 15 ms |
| one source | 59 / 61 ms |
| since a date | 98 / 131 ms |
| with an identifier | 10 / 22 ms |
| rebuild of the vector snapshot, paid by the first search after any write | 2,854 / 3,788 ms |

The title boost reads nothing new: the titles were already fetched to build the hits. **The rebuild is the largest cost
left.** During an ingest every document makes the snapshot stale, so most searches pay it. Rebuilding only what changed
needs chunk hashes in the snapshot, whose layout is a frozen contract, because ids can be reused.

## Reranker (#6)

**Result: not adopted.** One small cross-encoder was tried, `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` (118M parameters, 113 MB
as int8 ONNX, Apache-2.0), with onnxruntime 1.32.0 in a separate environment, on the synthetic corpus with Ollama
0.40.25 ([rerank.py](../../bench/retrieval/rerank.py)). Every row starts from the hits of the product, title boost included.

| Variant | MRR | R@1 | R@5 | R@10 | MRR IT | MRR EN | MRR cross | better / worse |
|---|---|---|---|---|---|---|---|---|
| product search | 0.847 | 0.728 | 0.953 | 0.966 | 0.856 | 0.839 | 0.849 |   |
| reranked 5 | 0.719 | 0.556 | 0.953 | 0.966 | 0.696 | 0.743 | 0.896 | 16 / 50 |
| reranked 5, title included | 0.895 | 0.825 | 0.953 | 0.966 | 0.873 | 0.918 | 0.882 | 30 / 15 |
| reranked 8 | 0.677 | 0.522 | 0.856 | 0.966 | 0.652 | 0.702 | 0.878 | 15 / 60 |
| reranked 8, title included | 0.872 | 0.794 | 0.912 | 0.966 | 0.864 | 0.880 | 0.877 | 29 / 17 |
| reranked 20 | 0.629 | 0.487 | 0.809 | 0.916 | 0.637 | 0.620 | 0.819 | 11 / 65 |
| reranked 20, title included | 0.817 | 0.747 | 0.869 | 0.916 | 0.828 | 0.806 | 0.840 | 28 / 27 |
| score + 0.05 x reranker of 8, title included | 0.887 | 0.791 | 0.953 | 0.966 | 0.877 | 0.898 | 0.868 | 12 / 0 |
| score + 0.1 x reranker of 8, title included | 0.894 | 0.803 | 0.953 | 0.966 | 0.877 | 0.910 | 0.882 | 13 / 0 |
| score + 0.2 x reranker of 8, title included | 0.900 | 0.816 | 0.953 | 0.966 | 0.890 | 0.910 | 0.882 | 15 / 1 |

- **Its order alone is worse than the present one** without the title, and with it the gain shrinks as it sees more
  hits: 0.895 for 5, 0.817 for 20. On plain same-language questions it lowers MRR from 0.85 to 0.73 with 5 hits.
- **Added to the score with a low weight it helps**: at 0.10, 13 questions better and none worse, in both languages.
  Nearly all of that is again in notes named only by their title and in manuals. Recall at 5 and 10 does not change.
- **The cost is high for that gain.** Eight passages of 1,600 characters take 1.4 to 1.6 s (p95 1.8 to 2.9 s) on the
  busy machine, against about 11 ms for the search without the embedding. The process grows by about 740 MB (batches of up to 20), where
  4 GB are usually free, and loading takes 1.5 s, which the prompt hook would pay every time, as each call is a new process.

It would also add `onnxruntime` and `tokenizers` as direct dependencies. The larger candidates were not downloaded. A 0.6B
model needs about 17 s for 8 hits, estimated from the embedding model (2.1 s for a pair of 401 tokens), so
`BAAI/bge-reranker-v2-m3` and `Qwen/Qwen3-Reranker-0.6B` are out; `Alibaba-NLP/gte-multilingual-reranker-base` lies
between them and the one tried. `jinaai/jina-reranker-v2-base-multilingual` has a non-commercial licence. Worth another
look on a machine with a GPU or with more free memory.

## Threshold of the prompt hook (#24)

**Result: `hooks.min_score` stays at 0.60.** Measured on a real store of 117,448 chunks, opened read-only, with Ollama
0.40.25 ([threshold.py](../../bench/retrieval/threshold.py), which prints aggregate numbers only). 56 private questions
have a known answer; 24 synthetic ones should have none. The hook shows at most three passages.

| `min_score` | right answer shown | same, without the title boost | right share of what is shown | no answer: shows something | no answer: items |
|---|---|---|---|---|---|
| 0.50 | 80% | 79% | 47% | 88% | 2.2 |
| 0.55 | 77% | 71% | 49% | 62% | 1.5 |
| **0.60** | **68%** | 66% | 52% | 38% | 0.9 |
| 0.65 | 50% | 48% | 50% | 21% | 0.5 |
| 0.70 | 27% | 21% | 50% | 8% | 0.1 |

- 0.60 has the widest gap between the two sides (68% against 38%). At 0.55 the hook finds 9 points more and adds noise
  to 24 points more of the questions without an answer; at 0.65 it loses 18 points to save 17.
- **The title boost helps on real data too**, by a small amount: 68% against 66% at 0.60, mostly on questions with several
  answers (75% against 69%). It does not add noise there (38% in both cases).
- On the small synthetic corpus 0.50 looked better. With many more chunks unrelated passages score higher (median best
  score 0.578 against 0.371), so this value must not be set on a small corpus.
- **Limits.** 56 questions, so one is almost 2 points. Some "no answer" questions may have something related in the store,
  which makes the noise look higher. A right passage that nobody judged counts as wrong.

## Items of issue #22

| Item | State |
|---|---|
| Query instruction | in the product (`embedding.query_instruction`); no clear difference with or without |
| Weighted fusion, BM25 for identifiers | identifier boost in the product; fusion rejected |
| Metadata filters | source, kind and start date in MCP `search`; an end date and a status need new arguments (frozen contract) |
| Status and recency | superseded facts are never recalled (`facts.live_rows`); recency for documents rejected |
| Small-to-big | in the product (`context`, title and date of each hit), measured above |
| MMR, near-duplicate collapse | rejected |
| Reranker | one tried, not adopted (above) |
| Contextual header | rejected as embedded text; replaced by the title boost |
| Structure-aware chunking | in the product; better than fixed cuts (MRR 0.733 against 0.700) |
| Near-duplicate detection | in the product (`find_duplicates`, `near=true`), by vector similarity instead of MinHash |
| Link graph | links are stored; the graph did not pass its gate (ADR 10) |
| Hypothetical questions with a 4B model | not measured: needs about 5 GB of free memory (ADR 18) and one answer per chunk |
| PDF and image parsing with Docling | deferred by the issue; PDF text goes through MarkItDown |
