"""
M0b benchmark runner (retrieval engine and helpers):
- Embedding cache keyed by (model, dim, sha256 of the exact embedded text)
- Dense / weighted-fusion / exact-identifier-boost retrieval
- Small-to-big neighbor expansion (context only, never alters the ranking)
- Pure helpers: truncate_and_normalize, extract_identifiers
"""
import os, json, time, sqlite3, hashlib, re, urllib.request
import numpy as np

try:  # package import (pytest, `python -m`) with fallback for `python bench/<script>.py`
    from bench.config import (
        compute_quality, compute_score, QWEN3_QUERY_INSTRUCTION,
        DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD, DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    )
except ImportError:  # pragma: no cover
    from config import (
        compute_quality, compute_score, QWEN3_QUERY_INSTRUCTION,
        DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD, DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    )

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BENCH_DIR, "data")
RESULTS_DIR = os.path.join(BENCH_DIR, "results")

CHUNKS_FILE = os.path.join(DATA_DIR, "subcorpus_chunks.json")
QUERIES_FILE = os.path.join(DATA_DIR, "queries.jsonl")
TARGETS_FILE = os.path.join(DATA_DIR, "targets_summary.json")
OLLAMA_URL = "http://localhost:11434/api/embed"


def get_peak_ram_mb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return float(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def load_data():
    with open(CHUNKS_FILE, "r", encoding="utf-8") as f:
        chunks = json.load(f)
    queries = []
    with open(QUERIES_FILE, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                queries.append(json.loads(line))
    with open(TARGETS_FILE, "r", encoding="utf-8") as f:
        targets = json.load(f)
    return chunks, queries, targets


# ---------------------------------------------------------------------------
# Embedding cache
# ---------------------------------------------------------------------------

def init_db(db_path):
    """
    Opens the cache DB and ensures the v2 table exists.

    Migration: the legacy `embeddings` table (keyed by chunk_id only) is left untouched but
    never read - a chunk_id does not identify the embedded text, so legacy rows cannot be
    trusted. Everything is re-embedded into `embeddings_v2` on first use.
    """
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS embeddings_v2 (
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            text_sha256 TEXT NOT NULL,
            embedding BLOB NOT NULL,
            PRIMARY KEY (model, dim, text_sha256)
        )
    """)
    conn.commit()
    return conn


def text_sha256(text):
    """sha256 of the exact (un-normalized) text that is sent to the embedder."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embed_texts(model, texts, batch_size=8):
    all_embeddings = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i+batch_size]
        payload = json.dumps({"model": model, "input": batch}).encode("utf-8")
        req = urllib.request.Request(OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            all_embeddings.extend(data["embeddings"])
    return all_embeddings


def get_or_create_embeddings(model_name, chunks, db_name, text_key="text", batch_size=8, dim=None):
    """
    Returns (L2-normalized matrix aligned with `chunks`, dim).
    Cache key = (model, dim, sha256 of chunks[i][text_key]); changed text => re-embedded.
    `dim` is the native embedding size; when None it is taken from the cached rows (or from
    the first fresh embedding).
    """
    db_path = os.path.join(DATA_DIR, db_name)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = init_db(db_path)
    cur = conn.cursor()

    hashes = [text_sha256(c[text_key]) for c in chunks]
    unique_hashes = list(dict.fromkeys(hashes))

    def lookup():
        found = {}
        for i in range(0, len(unique_hashes), 500):
            part = unique_hashes[i:i+500]
            marks = ",".join("?" * len(part))
            sql = f"SELECT text_sha256, dim, embedding FROM embeddings_v2 WHERE model=? AND text_sha256 IN ({marks})"
            args = [model_name, *part]
            if dim is not None:
                sql += " AND dim=?"
                args.append(dim)
            sql += " ORDER BY dim ASC"  # later (larger) dims overwrite when dim is unspecified
            for h, d, blob in cur.execute(sql, args):
                found[h] = (d, blob)
        return found

    cached = lookup()
    text_by_hash = {}
    for c, h in zip(chunks, hashes):
        text_by_hash.setdefault(h, c[text_key])
    missing = [h for h in unique_hashes if h not in cached]

    if missing:
        print(f"[{model_name}] Embedding {len(missing)} texts for {db_name} (batch={batch_size})...")
        t0 = time.perf_counter()
        for i in range(0, len(missing), batch_size):
            part = missing[i:i+batch_size]
            embs = embed_texts(model_name, [text_by_hash[h] for h in part], batch_size=len(part))
            records = []
            for h, emb in zip(part, embs):
                arr = np.array(emb, dtype=np.float32)
                records.append((model_name, int(arr.shape[0]), h, arr.tobytes()))
                cached[h] = (int(arr.shape[0]), arr.tobytes())
            cur.executemany(
                "INSERT OR REPLACE INTO embeddings_v2 (model, dim, text_sha256, embedding) VALUES (?, ?, ?, ?)",
                records)
            conn.commit()
        t1 = time.perf_counter()
        print(f"[{model_name}] Done in {t1-t0:.2f}s ({len(missing)/max(t1-t0, 1e-9):.2f} texts/s)")
    conn.close()

    if not cached:
        raise ValueError("no embeddings available (empty chunk list?)")
    dim_out = dim if dim is not None else max(d for d, _ in cached.values())
    emb_matrix = np.zeros((len(chunks), dim_out), dtype=np.float32)
    for i, h in enumerate(hashes):
        d, blob = cached[h]
        if d == dim_out:
            emb_matrix[i] = np.frombuffer(blob, dtype=np.float32)

    norms = np.linalg.norm(emb_matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return emb_matrix / norms, dim_out


def truncate_and_normalize(matrix, dim):
    """Keeps the first `dim` columns and L2-renormalizes each row (zero rows stay zero)."""
    m = np.asarray(matrix, dtype=np.float32)
    if m.ndim == 1:
        m = m[None, :]
    if dim <= 0 or dim > m.shape[1]:
        raise ValueError(f"dim must be in 1..{m.shape[1]} (got {dim})")
    out = m[:, :dim].copy()
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return out / norms


def tokenize(text):
    return [w.lower() for w in text.split() if w.strip()]


# ---------------------------------------------------------------------------
# Exact identifier detection
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b')
_EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
_HEX_RE = re.compile(r'^[0-9a-fA-F]{8,}$')
_CODE_RE = re.compile(r'^[A-Za-z0-9_.\-]+$')
_NUMERIC_ONLY_RE = re.compile(r'^[0-9_.\-]+$')  # years, dates, versions, short numbers
_KNOWN_EXTENSIONS = (
    ".py", ".md", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".txt", ".sh", ".js", ".ts",
    ".csv", ".sqlite", ".db", ".log", ".ini", ".cfg", ".env", ".pdf", ".docx", ".html", ".sql",
)
_TRIM = ".,;:!?()[]{}\"'<>`"


def _is_path_token(tok):
    low = tok.lower()
    if any(low.endswith(e) and len(low) > len(e) for e in _KNOWN_EXTENSIONS):
        return True
    if "/" not in tok:
        return False
    if tok.startswith(("/", "./", "../", "~")) and len(tok) > 1:
        return True
    segments = [s for s in tok.split("/") if s]
    if len(segments) < 2:
        return False
    # "and/or", "he/she": need 3+ segments, an extension, or a segment with digit/_/-/.
    return len(segments) >= 3 or any(re.search(r'[0-9_.\-]', s) for s in segments)


def extract_identifiers(query):
    """
    Strict exact-identifier detector. Returns the lowercase set of identifiers found:
    UUIDs, hex strings >= 8 chars, e-mail addresses, file paths (contain a path-like '/'
    or end with a known extension) and codes (>= 4 chars) containing a digit together with
    letters or '_' '-' '.'. Plain words, years and short/numeric-only tokens never match.
    """
    found = set()
    for m in _UUID_RE.finditer(query):
        found.add(m.group(0).lower())
    for m in _EMAIL_RE.finditer(query):
        found.add(m.group(0).lower())
    for raw in query.split():
        tok = raw.strip(_TRIM)
        if not tok or "@" in tok:
            continue
        low = tok.lower()
        if _HEX_RE.match(tok):
            found.add(low)
        elif _is_path_token(tok):
            found.add(low)
        elif (len(tok) >= 4 and _CODE_RE.match(tok) and any(ch.isdigit() for ch in tok)
              and not _NUMERIC_ONLY_RE.match(tok)):
            found.add(low)
    return found


# ---------------------------------------------------------------------------
# Retrieval evaluation
# ---------------------------------------------------------------------------

def expand_context(top_indices, chunk_conv_ids, neighbor_window):
    """
    Small-to-big expansion: for each ranked chunk, add neighbors within +-neighbor_window
    ONLY if they belong to the same conversation as the ranked chunk. Returns chunk indices
    in reading order of the ranking (ranked chunk first, then its neighbors), de-duplicated.
    """
    n = len(chunk_conv_ids)
    context, seen = [], set()
    for idx in top_indices:
        idx = int(idx)
        order = [idx] + [idx + o for k in range(1, neighbor_window + 1) for o in (-k, k)]
        for j in order:
            if 0 <= j < n and chunk_conv_ids[j] == chunk_conv_ids[idx] and j not in seen:
                seen.add(j)
                context.append(j)
    return context


def evaluate_retrieval(chunks, queries, emb_matrix, bm25, query_embeddings,
                       neighbor_window=0, weighted_dense_weight=1.0, bm25_weight=0.0,
                       exact_ident_boost=False):
    """
    Evaluates retrieval for a given configuration.
    Supports pure dense, weighted dense+BM25 fusion, exact identifier boost, and
    small-to-big neighbor expansion.

    Metrics (recall@5, recall@10, MRR) are computed ONLY from the conversation ids of the
    ranked chunks (top-10 chunks, de-duplicated per conversation, in rank order).
    Neighbor expansion never changes the ranking: it only fills `context_chunks` (chunk ids
    handed to the reader), restricted to the same conversation as each ranked chunk.
    Hence conversation-level metrics are identical with or without expansion.
    """
    chunk_conv_ids = [c["conversation_id"] for c in chunks]
    num_chunks = len(chunks)
    chunk_texts_lower = [c["text"].lower() for c in chunks] if exact_ident_boost else None

    per_query_results = []

    for q_idx, q in enumerate(queries):
        target_cid = q["target_conversation_id"]
        q_text = q["query"]
        is_cross = q.get("is_cross_lingual", False)

        dense_scores = np.dot(emb_matrix, query_embeddings[q_idx])

        if bm25_weight > 0.0:
            bm25_scores = np.array(bm25.get_scores(tokenize(q_text)), dtype=np.float32)
            max_b = np.max(bm25_scores)
            if max_b > 0:
                bm25_scores = bm25_scores / max_b
            combined_scores = weighted_dense_weight * dense_scores + bm25_weight * bm25_scores
        else:
            combined_scores = dense_scores

        if exact_ident_boost:
            q_idents = extract_identifiers(q_text)
            if q_idents:
                boost = np.zeros(num_chunks, dtype=np.float32)
                for c_i, t in enumerate(chunk_texts_lower):
                    if any(ident in t for ident in q_idents):
                        boost[c_i] = 0.2
                combined_scores = combined_scores + boost

        top_indices = np.argsort(-combined_scores)[:10]

        # Ranking-only conversation list (drives all metrics)
        ranked_convs = []
        for idx in top_indices:
            cid = chunk_conv_ids[idx]
            if cid not in ranked_convs:
                ranked_convs.append(cid)

        r5 = 1.0 if target_cid in ranked_convs[:5] else 0.0
        r10 = 1.0 if target_cid in ranked_convs[:10] else 0.0
        mrr = 0.0
        for r_i, cid in enumerate(ranked_convs[:10]):
            if cid == target_cid:
                mrr = 1.0 / (r_i + 1)
                break

        context_idx = expand_context(top_indices, chunk_conv_ids, neighbor_window)

        per_query_results.append({
            "query_id": q["query_id"],
            "target_cid": target_cid,
            "is_cross": is_cross,
            "r5": r5,
            "r10": r10,
            "mrr": mrr,
            "ranked_chunk_ids": [chunks[int(i)].get("chunk_id") for i in top_indices],
            "context_chunks": [chunks[i].get("chunk_id") for i in context_idx],
        })

    def agg(items):
        if not items:
            return {"recall@5": 0.0, "recall@10": 0.0, "mrr": 0.0}
        return {
            "recall@5": round(float(np.mean([x["r5"] for x in items])), 4),
            "recall@10": round(float(np.mean([x["r10"] for x in items])), 4),
            "mrr": round(float(np.mean([x["mrr"] for x in items])), 4),
        }

    std_items = [x for x in per_query_results if not x["is_cross"]]
    cross_items = [x for x in per_query_results if x["is_cross"]]

    return {
        "all": agg(per_query_results),
        "standard_30": agg(std_items),
        "cross_lingual_10": agg(cross_items),
        "per_query": per_query_results,
    }
