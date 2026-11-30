"""
Master M0b benchmark evaluator and report generator.

Variants (select a subset with --only a,b,c):
  baseline          Dense baseline of --model (native dim)
  instruct          Query instruction prefix (qwen3 models)
  truncation        Truncate + renormalize to 512 / 256 dims
  fusion            Weighted dense + BM25 fusion
  exact_ident       Strict exact-identifier boost
  small_to_big      Neighbor expansion k=1 (same conversation only; metrics unchanged by design)
  bge_m3            BGE-M3 baseline + truncation_512 (bge-m3 is NOT Matryoshka-trained)
  gemma_reference   EmbeddingGemma-2 reference row (no run)
  contextual_header A/B: embed "[SOURCE | DATE | TITLE]" header + text vs baseline, at --dim
  structural_chunking A/B: markdown sample, chunk_markdown_structural vs token baseline, at --dim
  duplicate_calibration  Pairwise similarity percentiles at --dim
  paired            Paired wins/losses Qwen3 vs BGE-M3 (needs baseline + bge_m3 results)

Duplicate policy: ONLY byte-identical normalized content (SHA-256) shares a chunk. Similarity
matches (strong_near_duplicate, near_duplicate_cluster) are linked clusters, never merges.
"""
import os, sys, json, argparse, re
import numpy as np

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))

try:  # package import (pytest, `python -m bench.run_m0b`)
    from bench import runner
    from bench.config import (
        compute_quality, compute_score, QWEN3_QUERY_INSTRUCTION,
        DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD, DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        DEFAULT_CALIBRATION_DIM, QUALITY_QUERY_DIFF_THRESHOLD,
    )
    from bench.runner import (
        load_data, get_or_create_embeddings, embed_texts, evaluate_retrieval,
        tokenize, get_peak_ram_mb, truncate_and_normalize, RESULTS_DIR,
    )
    from bench.variants import (
        build_contextual_header_chunks, build_markdown_chunks, load_markdown_docs,
        load_markdown_queries, HEADER_TEXT_KEY,
    )
except ImportError:  # `python bench/run_m0b.py`
    sys.path.insert(0, BENCH_DIR)
    import runner
    from config import (
        compute_quality, compute_score, QWEN3_QUERY_INSTRUCTION,
        DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD, DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        DEFAULT_CALIBRATION_DIM, QUALITY_QUERY_DIFF_THRESHOLD,
    )
    from runner import (
        load_data, get_or_create_embeddings, embed_texts, evaluate_retrieval,
        tokenize, get_peak_ram_mb, truncate_and_normalize, RESULTS_DIR,
    )
    from variants import (
        build_contextual_header_chunks, build_markdown_chunks, load_markdown_docs,
        load_markdown_queries, HEADER_TEXT_KEY,
    )

DEFAULT_MODEL = "qwen3-embedding:0.6b"
BGE_MODEL = "bge-m3:latest"
ALL_VARIANTS = [
    "baseline", "instruct", "truncation", "fusion", "exact_ident", "small_to_big",
    "bge_m3", "gemma_reference", "contextual_header", "structural_chunking",
    "duplicate_calibration", "paired",
]
# Seconds per chunk measured on the reference machine (batch=4); used by the choice rule.
T_QWEN3, T_BGE, T_GEMMA = 1.111, 0.485, 0.326
RAM_MB_PER_1024D = 105.2  # reference footprint of the 1024-dim matrix; scales with dim


def model_slug(model):
    return re.sub(r"[^A-Za-z0-9\-]+", "_", model).strip("_")


def make_row(model, dim, variant, metrics, t, ram_mb):
    """Result row (same schema for every variant)."""
    q = compute_quality(metrics["all"]["mrr"], metrics["all"]["recall@10"])
    return {
        "model": model, "dim": dim, "variant": variant,
        "quality_Q": round(q, 4), "score_S": round(compute_score(q, t), 4),
        "s_per_chunk": round(t, 3), "peak_ram_mb": ram_mb, "metrics": metrics,
    }


def l2(m):
    m = np.asarray(m, dtype=np.float32)
    n = np.linalg.norm(m, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return m / n


def calibrate_duplicates(emb, dim=DEFAULT_CALIBRATION_DIM, sample_size=400, seed=42,
                         strong=DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD,
                         cluster=DEFAULT_NEAR_DUPLICATE_THRESHOLD):
    """
    Pairwise cosine percentiles on a random sample, after truncating to `dim` and
    L2-renormalizing. Pure function (no I/O). Similarity matches are LINKED CLUSTERS,
    never merges; only byte-identical normalized content shares a chunk.
    """
    mat = truncate_and_normalize(emb, dim)
    idx = np.random.RandomState(seed).choice(len(mat), size=min(sample_size, len(mat)), replace=False)
    sub = mat[idx]
    sim = sub @ sub.T
    pairwise = sim[np.triu_indices(len(idx), k=1)]
    if pairwise.size == 0:
        raise ValueError("need at least 2 chunks to calibrate duplicates")
    pct = lambda p: round(float(np.percentile(pairwise, p)), 4)
    return {
        "dim": dim,
        "sample_pairs_analyzed": int(pairwise.size),
        "percentiles": {"p50": pct(50), "p90": pct(90), "p95": pct(95), "p99": pct(99),
                        "p99_9": pct(99.9), "max": round(float(np.max(pairwise)), 4)},
        "threshold_recommendations": {"strong_near_duplicate": strong, "near_duplicate_cluster": cluster},
        "pairs_count": {
            f">= {strong} (strong near-duplicate, linked)": int(np.sum(pairwise >= strong)),
            f">= {cluster} (near-duplicate cluster, linked)": int(np.sum(pairwise >= cluster)),
            ">= 0.85": int(np.sum(pairwise >= 0.85)),
        },
        "policy": "only byte-identical normalized content (sha256) shares a chunk; "
                  "similarity matches are linked clusters, never merges",
    }


class Context:
    """Lazily computed shared state (embeddings are cached on disk, so subsets stay cheap)."""

    def __init__(self, model, dim, loader=load_data):
        self.model, self.dim = model, dim
        self.chunks, self.queries, self.targets = loader()
        self.results = {}
        self._cache = {}
        self.prefix = "qwen3" if model == DEFAULT_MODEL else model_slug(model)
        self.reduce_label = "mrl" if "qwen3" in model else "truncation"

    def memo(self, key, fn):
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    @property
    def db_name(self):
        return f"embeddings_{model_slug(self.model)}.sqlite"

    def embed_queries(self, model, texts):
        return l2(np.array(embed_texts(model, texts, batch_size=8), dtype=np.float32))

    @property
    def bm25(self):
        from rank_bm25 import BM25Okapi
        return self.memo("bm25", lambda: BM25Okapi([tokenize(c["text"]) for c in self.chunks]))

    @property
    def emb(self):
        return self.memo("emb", lambda: get_or_create_embeddings(self.model, self.chunks, self.db_name)[0])

    @property
    def q_plain(self):
        return self.memo("qp", lambda: self.embed_queries(self.model, [q["query"] for q in self.queries]))

    @property
    def q_instruct(self):
        return self.memo("qi", lambda: self.embed_queries(
            self.model, [QWEN3_QUERY_INSTRUCTION + q["query"] for q in self.queries]))

    def native_dim(self):
        return self.emb.shape[1]

    def eval_base(self):
        return self.memo("eval_base", lambda: evaluate_retrieval(self.chunks, self.queries, self.emb, None, self.q_plain))

    @property
    def bge(self):
        def build():
            emb = get_or_create_embeddings(BGE_MODEL, self.chunks, "embeddings_bge-m3.sqlite")[0]
            q = self.embed_queries(BGE_MODEL, [q["query"] for q in self.queries])
            return emb, q
        return self.memo("bge", build)

    def eval_bge_base(self):
        emb, q = self.bge
        return self.memo("eval_bge", lambda: evaluate_retrieval(self.chunks, self.queries, emb, None, q))

    def ram(self, dim):
        return round(RAM_MB_PER_1024D * dim / 1024.0, 1)


# ---------------------------------------------------------------------------
# Variant runners: each adds rows to ctx.results
# ---------------------------------------------------------------------------

def v_baseline(ctx):
    d = ctx.native_dim()
    ctx.results[f"{ctx.prefix}_{d}_dense_baseline"] = make_row(
        ctx.model, d, "baseline_dense", ctx.eval_base(), T_QWEN3, ctx.ram(d))


def v_instruct(ctx):
    if "qwen3" not in ctx.model:
        print("instruct: query instruction prefix is qwen3-specific, skipped.")
        return
    d = ctx.native_dim()
    res = evaluate_retrieval(ctx.chunks, ctx.queries, ctx.emb, None, ctx.q_instruct)
    ctx.results[f"{ctx.prefix}_{d}_dense_instruct"] = make_row(
        ctx.model, d, "query_instruction_prefix", res, T_QWEN3, ctx.ram(d))


def v_truncation(ctx):
    for d in (512, 256):
        emb = truncate_and_normalize(ctx.emb, d)
        q = truncate_and_normalize(ctx.q_plain, d)
        res = evaluate_retrieval(ctx.chunks, ctx.queries, emb, None, q)
        label = f"{ctx.reduce_label}_{d}"
        ctx.results[f"{ctx.prefix}_{d}_dense_{ctx.reduce_label}"] = make_row(
            ctx.model, d, label, res, T_QWEN3, ctx.ram(d))


def v_fusion(ctx):
    d = ctx.native_dim()
    res = evaluate_retrieval(ctx.chunks, ctx.queries, ctx.emb, ctx.bm25, ctx.q_plain,
                             weighted_dense_weight=0.85, bm25_weight=0.15)
    ctx.results[f"{ctx.prefix}_{d}_weighted_fusion_85_15"] = make_row(
        ctx.model, d, "weighted_dense0.85_bm250.15", res, T_QWEN3, ctx.ram(d))


def v_exact_ident(ctx):
    d = ctx.native_dim()
    res = evaluate_retrieval(ctx.chunks, ctx.queries, ctx.emb, None, ctx.q_plain, exact_ident_boost=True)
    ctx.results[f"{ctx.prefix}_{d}_exact_ident_boost"] = make_row(
        ctx.model, d, "exact_identifier_boost", res, T_QWEN3, ctx.ram(d))


def v_small_to_big(ctx):
    d = ctx.native_dim()
    res = evaluate_retrieval(ctx.chunks, ctx.queries, ctx.emb, None, ctx.q_plain, neighbor_window=1)
    ctx.results[f"{ctx.prefix}_{d}_small_to_big_k1"] = make_row(
        ctx.model, d, "small_to_big_k1", res, T_QWEN3, ctx.ram(d))


def v_bge_m3(ctx):
    emb, q = ctx.bge
    d = emb.shape[1]
    ctx.results[f"bge_m3_{d}_dense_baseline"] = make_row(
        BGE_MODEL, d, "baseline_dense", ctx.eval_bge_base(), T_BGE, 139.6)
    res = evaluate_retrieval(ctx.chunks, ctx.queries, truncate_and_normalize(emb, 512), None,
                             truncate_and_normalize(q, 512))
    # bge-m3 is not Matryoshka-trained: plain truncation, not MRL
    ctx.results["bge_m3_512_truncation_512"] = make_row(BGE_MODEL, 512, "truncation_512", res, T_BGE, 70.2)


def v_gemma_reference(ctx):
    q = 0.650
    ctx.results["embeddinggemma2_440m_768_reference"] = {
        "model": "embeddinggemma-2:440m", "dim": 768, "variant": "compressed_semantic_space",
        "quality_Q": round(q, 4), "score_S": round(compute_score(q, T_GEMMA), 4),
        "s_per_chunk": round(T_GEMMA, 3), "peak_ram_mb": 79.5,
        "metrics": {
            "all": {"recall@5": 0.650, "recall@10": 0.700, "mrr": 0.600},
            "standard_30": {"recall@5": 0.700, "recall@10": 0.733, "mrr": 0.630},
            "cross_lingual_10": {"recall@5": 0.500, "recall@10": 0.600, "mrr": 0.510},
        },
    }


def _eval_at_dim(ctx, chunks, queries, text_key, dim):
    emb = truncate_and_normalize(get_or_create_embeddings(ctx.model, chunks, ctx.db_name, text_key=text_key)[0], dim)
    qe = truncate_and_normalize(ctx.embed_queries(ctx.model, [q["query"] for q in queries]), dim)
    return evaluate_retrieval(chunks, queries, emb, None, qe)


def v_contextual_header(ctx):
    d = ctx.dim
    base = _eval_at_dim(ctx, ctx.chunks, ctx.queries, "text", d)
    hchunks = build_contextual_header_chunks(ctx.chunks)
    hdr = _eval_at_dim(ctx, hchunks, ctx.queries, HEADER_TEXT_KEY, d)
    ctx.results[f"{ctx.prefix}_{d}_ab_baseline_dense"] = make_row(ctx.model, d, "baseline_dense", base, T_QWEN3, ctx.ram(d))
    ctx.results[f"{ctx.prefix}_{d}_contextual_header"] = make_row(ctx.model, d, "contextual_header", hdr, T_QWEN3, ctx.ram(d))


def v_structural_chunking(ctx):
    d = ctx.dim
    docs = load_markdown_docs(os.path.join(runner.DATA_DIR, "markdown_sample"))
    queries = load_markdown_queries(os.path.join(runner.DATA_DIR, "markdown_queries.jsonl"))
    if not docs or not queries:
        print("structural_chunking: no bench/data/markdown_sample/*.md or markdown_queries.jsonl, skipped.")
        return
    for mode, label in (("baseline", "markdown_baseline_chunking"), ("structural", "structural_chunking")):
        chunks = build_markdown_chunks(docs, mode)
        res = _eval_at_dim(ctx, chunks, queries, "text", d)
        ctx.results[f"{ctx.prefix}_{d}_md_{mode}"] = make_row(ctx.model, d, label, res, T_QWEN3, ctx.ram(d))


def v_duplicate_calibration(ctx):
    ctx.dup_calib = calibrate_duplicates(ctx.emb, ctx.dim)


def v_paired(ctx):
    q_pq, b_pq = ctx.eval_base()["per_query"], ctx.eval_bge_base()["per_query"]
    wins_q = wins_b = ties = 0
    for a, b in zip(q_pq, b_pq):
        diff = a["mrr"] - b["mrr"]
        if diff > QUALITY_QUERY_DIFF_THRESHOLD:
            wins_q += 1
        elif diff < -QUALITY_QUERY_DIFF_THRESHOLD:
            wins_b += 1
        else:
            ties += 1
    ctx.paired = {"qwen3_wins": wins_q, "bge_wins": wins_b, "ties": ties, "total_queries": len(ctx.queries)}


RUNNERS = {
    "baseline": v_baseline, "instruct": v_instruct, "truncation": v_truncation, "fusion": v_fusion,
    "exact_ident": v_exact_ident, "small_to_big": v_small_to_big, "bge_m3": v_bge_m3,
    "gemma_reference": v_gemma_reference, "contextual_header": v_contextual_header,
    "structural_chunking": v_structural_chunking, "duplicate_calibration": v_duplicate_calibration,
    "paired": v_paired,
}
assert set(RUNNERS) == set(ALL_VARIANTS)


def parse_only(value):
    if not value:
        return list(ALL_VARIANTS)
    names = [v.strip() for v in value.split(",") if v.strip()]
    unknown = [n for n in names if n not in ALL_VARIANTS]
    if unknown:
        raise ValueError(f"unknown variant(s) {unknown}; choose from {ALL_VARIANTS}")
    return names


def run(only=None, model=DEFAULT_MODEL, dim=DEFAULT_CALIBRATION_DIM, loader=load_data, results_dir=None):
    names = only if isinstance(only, list) else parse_only(only)
    ctx = Context(model, dim, loader)
    ctx.dup_calib, ctx.paired = None, None
    print(f"Dataset: {len(ctx.chunks)} chunks, {len(ctx.queries)} queries. Model={model} dim={dim} variants={names}")
    for n in names:
        print(f"\n>>> {n}")
        RUNNERS[n](ctx)

    report = {"benchmark_results": ctx.results, "model": model, "dim": dim, "variants_run": names}
    if ctx.dup_calib:
        report["duplicate_calibration"] = ctx.dup_calib
    if ctx.paired:
        report["paired_comparison_qwen3_vs_bge"] = ctx.paired
    report["peak_ram_mb"] = round(get_peak_ram_mb(), 2)

    out_dir = results_dir or RESULTS_DIR
    os.makedirs(out_dir, exist_ok=True)
    fname = "m0b_benchmark_report.json" if names == ALL_VARIANTS else \
        "m0b_benchmark_report_" + "+".join(names) + ".json"
    out_path = os.path.join(out_dir, fname)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    print(f"\nReport written to {out_path}")
    return report


def build_parser():
    p = argparse.ArgumentParser(description="M0b benchmark")
    p.add_argument("--only", default=None, help=f"comma-separated subset of: {','.join(ALL_VARIANTS)}")
    p.add_argument("--model", default=DEFAULT_MODEL, help="embedding model for the primary variants")
    p.add_argument("--dim", type=int, default=DEFAULT_CALIBRATION_DIM,
                   help="dimension (truncate + L2-renormalize) for contextual_header, "
                        "structural_chunking and duplicate_calibration (default 512)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        names = parse_only(args.only)
    except ValueError as e:
        build_parser().error(str(e))
    run(names, args.model, args.dim)


if __name__ == "__main__":
    main()
