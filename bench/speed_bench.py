"""
Speed levers benchmark:
- Batch-size scaling on /api/embed (up to 32 chunks, 3 repeats per size, 1 untimed warm-up)
- Chunk-size scaling with EXACT token counts (tiktoken, same encoder as the chunker)
- Peak RAM tracking
Statistics and the recommendation text live in pure functions (no Ollama needed to test them).
"""
import os, json, time, statistics, urllib.request

try:
    from bench.chunker import enc, count_tokens
except ImportError:  # pragma: no cover - `python bench/speed_bench.py`
    from chunker import enc, count_tokens

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BENCH_DIR, "data")
RESULTS_DIR = os.path.join(BENCH_DIR, "results")
OLLAMA_URL = "http://localhost:11434/api/embed"

BATCH_SIZES = [1, 2, 4, 8, 16, 32]
SAMPLE_SIZE = 32
REPEATS = 3
TOKEN_SIZES = {"short_250": 250, "standard_500": 500, "long_1000": 1000}
GAIN_TOLERANCE = 0.05  # batch sizes within 5% of the best median count as equivalent (smaller wins)

_FALLBACK_TEXT = (
    "Synthetic filler paragraph used only when the corpus sample is empty: "
    "distributed systems, retrieval pipelines and embedding models are discussed at length. "
)


def get_peak_ram_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return float(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def post_embed(model, texts):
    """Single HTTP call to Ollama /api/embed (the only network touchpoint)."""
    payload = json.dumps({"model": model, "input": texts}).encode("utf-8")
    req = urllib.request.Request(OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def cycle_sample(texts, n):
    """Returns exactly n texts, cycling over `texts`. Falls back to synthetic filler if empty."""
    texts = [t for t in texts if t and t.strip()]
    if not texts:
        texts = [_FALLBACK_TEXT * 8]
    return [texts[i % len(texts)] for i in range(n)]


def build_text_with_tokens(source_texts, n_tokens):
    """
    Builds a text of EXACTLY n_tokens under the chunker's tiktoken encoder, cycling through
    source_texts if they are too short. Returns (text, actual_token_count).
    decode(encode()) is not always count-preserving, so the cut point is searched around n.
    """
    pool = [t for t in source_texts if t and t.strip()] or [_FALLBACK_TEXT * 8]
    tokens = []
    i = 0
    while len(tokens) < n_tokens + 16:
        tokens.extend(enc.encode(pool[i % len(pool)] + "\n\n", disallowed_special=()))
        i += 1
    best = None
    for delta in [0, -1, 1, -2, 2, -3, 3, -4, 4]:
        text = enc.decode(tokens[:n_tokens + delta])
        actual = count_tokens(text)
        if actual == n_tokens:
            return text, actual
        if best is None or abs(actual - n_tokens) < abs(best[1] - n_tokens):
            best = (text, actual)
    return best


def summarize_runs(per_repeat_s_per_chunk):
    """Median / min / max s per chunk over repeats, plus throughput from the median."""
    vals = list(per_repeat_s_per_chunk)
    med = statistics.median(vals)
    return {
        "repeats": len(vals),
        "median_s_per_chunk": round(med, 4),
        "min_s_per_chunk": round(min(vals), 4),
        "max_s_per_chunk": round(max(vals), 4),
        "throughput_chunks_sec": round(1.0 / med, 2) if med > 0 else None,
    }


def build_recommendation(batch_results, tolerance=GAIN_TOLERANCE):
    """
    Picks the recommended batch size from MEASURED medians and writes the reason from the
    same numbers (no hard-coded claims). Returns (batch_size, reason_text).
    batch_results: {"batch_<n>": {"batch_size": n, "median_s_per_chunk": x, ...}, ...}
    """
    rows = sorted(batch_results.values(), key=lambda r: r["batch_size"])
    if not rows:
        raise ValueError("no batch results")
    best = min(r["median_s_per_chunk"] for r in rows)
    rec = next(r for r in rows if r["median_s_per_chunk"] <= best * (1.0 + tolerance))
    base = rows[0]
    rec_med = rec["median_s_per_chunk"]
    speedup = base["median_s_per_chunk"] / rec_med if rec_med > 0 else float("inf")
    if rec["batch_size"] == base["batch_size"]:
        reason = (f"Batch {rec['batch_size']} is recommended: no larger batch beat its median "
                  f"{rec_med:.3f} s/chunk by more than {tolerance:.0%} "
                  f"(best measured median {best:.3f} s/chunk).")
    else:
        reason = (f"Batch {rec['batch_size']} is recommended: median {rec_med:.3f} s/chunk vs "
                  f"{base['median_s_per_chunk']:.3f} s/chunk at batch {base['batch_size']} "
                  f"({speedup:.2f}x), within {tolerance:.0%} of the best measured median "
                  f"{best:.3f} s/chunk; smallest such batch chosen.")
    return rec["batch_size"], reason


# ---------------------------------------------------------------------------
# Benchmark
# ---------------------------------------------------------------------------

def load_corpus_texts():
    path = os.path.join(DATA_DIR, "subcorpus_chunks.json")
    if not os.path.exists(path):
        print(f"WARNING: {path} not found, using synthetic filler text.")
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [c["text"] for c in json.load(f)]


def run_speed_bench(embed_fn=post_embed, corpus_texts=None, model="qwen3-embedding:0.6b",
                    results_dir=None, timer=time.perf_counter, batch_sizes=None):
    """
    embed_fn(model, list_of_texts) is injectable so tests can stub the HTTP call.
    """
    results_dir = results_dir or RESULTS_DIR
    batch_sizes = batch_sizes or BATCH_SIZES
    if corpus_texts is None:
        corpus_texts = load_corpus_texts()

    sample = cycle_sample(corpus_texts, SAMPLE_SIZE)

    # 1. Batch scaling: one untimed warm-up, then REPEATS timed passes per batch size.
    embed_fn(model, sample[:1])
    batch_results = {}
    for b_sz in batch_sizes:
        per_repeat = []
        for _ in range(REPEATS):
            t0 = timer()
            for i in range(0, len(sample), b_sz):
                embed_fn(model, sample[i:i + b_sz])
            per_repeat.append((timer() - t0) / len(sample))
        row = {"batch_size": b_sz, "chunks_per_pass": len(sample), **summarize_runs(per_repeat),
               "peak_ram_mb": round(get_peak_ram_mb(), 2)}
        batch_results[f"batch_{b_sz}"] = row
        print(f"Batch {b_sz}: median {row['median_s_per_chunk']:.3f} s/chunk "
              f"(min {row['min_s_per_chunk']:.3f}, max {row['max_s_per_chunk']:.3f})")

    # 2. Chunk size scaling with exact token counts.
    chunk_size_results = {}
    for label, n_tok in TOKEN_SIZES.items():
        text, actual = build_text_with_tokens(corpus_texts, n_tok)
        assert actual == n_tok, f"{label}: built {actual} tokens, wanted {n_tok}"
        embed_fn(model, [text])  # untimed warm-up for this length
        times = []
        for _ in range(REPEATS):
            t0 = timer()
            embed_fn(model, [text])
            times.append(timer() - t0)
        med = statistics.median(times)
        chunk_size_results[label] = {
            "target_tokens": n_tok,
            "actual_tokens": actual,
            "median_seconds": round(med, 4),
            "min_seconds": round(min(times), 4),
            "max_seconds": round(max(times), 4),
            "throughput": round(1.0 / med, 2) if med > 0 else None,
        }
        print(f"Chunk size {label} ({actual} tokens): median {med:.3f} s")

    rec_batch, reason = build_recommendation(batch_results)
    speed_report = {
        "model": model,
        "batch_scaling": batch_results,
        "chunk_size_scaling": chunk_size_results,
        "recommended_batch_size": rec_batch,
        "recommendation_reason": reason,
    }
    save_report(speed_report, results_dir)
    return speed_report


def save_report(report, results_dir):
    os.makedirs(results_dir, exist_ok=True)
    path = os.path.join(results_dir, "speed_levers_report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"Speed levers report saved to {path}")
    return path


if __name__ == "__main__":
    run_speed_bench()
