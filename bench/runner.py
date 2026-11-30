"""
M0b benchmark runner:
- Multi-model evaluation (Qwen3 full, Qwen3 MRL 512, Qwen3 MRL 256, BGE-M3, EmbeddingGemma-2)
- Pipeline variants:
    a. Baseline
    b. Contextual Header
    c. Structure-aware chunking
    d. Retrieval fusion (Dense, Weighted fusion, BM25 exact identifier, Query instruction prefix)
    e. Small-to-big context (neighbor chunks)
- Speed levers (batch size, throughput, peak RAM)
- Choice rule calculation S = Q - 0.01*(exp(t/2) - 1)
- Duplicate calibration
"""
import os, sys, json, time, math, sqlite3, urllib.request, re
import numpy as np
from rank_bm25 import BM25Okapi

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BENCH_DIR, "data")
RESULTS_DIR = os.path.join(BENCH_DIR, "results")
os.makedirs(RESULTS_DIR, exist_ok=True)

CHUNKS_FILE = os.path.join(DATA_DIR, "subcorpus_chunks.json")
QUERIES_FILE = os.path.join(DATA_DIR, "queries.jsonl")
TARGETS_FILE = os.path.join(DATA_DIR, "targets_summary.json")
OLLAMA_URL = "http://localhost:11434/api/embed"

from config import (
    compute_quality, compute_score, QWEN3_QUERY_INSTRUCTION,
    DEFAULT_SAME_CONTENT_THRESHOLD, DEFAULT_NEAR_DUPLICATE_THRESHOLD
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

def init_db(db_path):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS embeddings (
            chunk_id TEXT PRIMARY KEY,
            embedding BLOB
        )
    """)
    conn.commit()
    return conn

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

def get_or_create_embeddings(model_name, chunks, db_name, text_key="text", batch_size=8):
    db_path = os.path.join(DATA_DIR, db_name)
    conn = init_db(db_path)
    cur = conn.cursor()

    cur.execute("SELECT chunk_id FROM embeddings")
    cached_ids = set(row[0] for row in cur.fetchall())
    to_embed = [c for c in chunks if c["chunk_id"] not in cached_ids]

    if to_embed:
        print(f"[{model_name}] Calcolo {len(to_embed)} chunk per {db_name} (batch={batch_size})...")
        t0 = time.perf_counter()
        batch_texts, batch_ids = [], []
        for idx, c in enumerate(to_embed):
            batch_texts.append(c[text_key])
            batch_ids.append(c["chunk_id"])
            if len(batch_texts) >= batch_size or idx == len(to_embed) - 1:
                embs = embed_texts(model_name, batch_texts, batch_size=len(batch_texts))
                records = []
                for cid, emb in zip(batch_ids, embs):
                    records.append((cid, np.array(emb, dtype=np.float32).tobytes()))
                cur.executemany("INSERT OR REPLACE INTO embeddings (chunk_id, embedding) VALUES (?, ?)", records)
                conn.commit()
                batch_texts, batch_ids = [], []
                if (idx + 1) % 100 == 0 or idx == len(to_embed) - 1:
                    print(f"  Progresso: {idx+1}/{len(to_embed)}...")
        t1 = time.perf_counter()
        throughput = len(to_embed) / (t1 - t0)
        print(f"[{model_name}] Finito in {t1-t0:.2f}s ({throughput:.2f} ch/s)")

    chunk_id_to_idx = {c["chunk_id"]: idx for idx, c in enumerate(chunks)}
    cur.execute("SELECT chunk_id, embedding FROM embeddings")
    sample_blob = cur.fetchone()[1]
    dim = len(sample_blob) // 4
    cur.execute("SELECT chunk_id, embedding FROM embeddings")

    emb_matrix = np.zeros((len(chunks), dim), dtype=np.float32)
    for cid, blob in cur.fetchall():
        if cid in chunk_id_to_idx:
            emb_matrix[chunk_id_to_idx[cid]] = np.frombuffer(blob, dtype=np.float32)
    conn.close()

    # Normalize rows
    norms = np.linalg.norm(emb_matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    emb_matrix = emb_matrix / norms
    return emb_matrix, dim

def tokenize(text):
    return [w.lower() for w in text.split() if w.strip()]

def evaluate_retrieval(chunks, queries, emb_matrix, bm25, query_embeddings,
                       neighbor_window=0, weighted_dense_weight=1.0, bm25_weight=0.0,
                       exact_ident_boost=False):
    """
    Evaluates retrieval for a given configuration.
    Supports:
    - Pure dense / Pure BM25 / Weighted linear fusion / RRF
    - Neighbor window (small-to-big context expansion)
    - Exact identifier boost
    """
    chunk_conv_ids = [c["conversation_id"] for c in chunks]
    num_chunks = len(chunks)

    # Pre-parse exact tokens (alphanumeric codes, UUIDs, dates)
    exact_pattern = re.compile(r'\b[a-zA-Z0-9_-]{4,}\b')

    per_query_results = []

    for q_idx, q in enumerate(queries):
        target_cid = q["target_conversation_id"]
        q_text = q["query"]
        is_cross = q.get("is_cross_lingual", False)

        # Dense scores
        q_emb = query_embeddings[q_idx]
        dense_scores = np.dot(emb_matrix, q_emb)

        # BM25 scores
        q_tokens = tokenize(q_text)
        if bm25_weight > 0.0 or exact_ident_boost:
            bm25_scores = np.array(bm25.get_scores(q_tokens), dtype=np.float32)
            # Min-max normalize BM25
            max_b = np.max(bm25_scores)
            if max_b > 0:
                bm25_scores = bm25_scores / max_b
        else:
            bm25_scores = np.zeros(num_chunks, dtype=np.float32)

        # Combine
        if exact_ident_boost:
            # Boost only if query has exact code/id matching chunk text
            q_idents = set(exact_pattern.findall(q_text.lower()))
            boost = np.zeros(num_chunks, dtype=np.float32)
            if q_idents:
                for c_i, c in enumerate(chunks):
                    # Check overlap
                    if any(ident in c["text"].lower() for ident in q_idents if len(ident) >= 6):
                        boost[c_i] = 0.2
            combined_scores = dense_scores + boost
        elif bm25_weight > 0.0:
            combined_scores = weighted_dense_weight * dense_scores + bm25_weight * bm25_scores
        else:
            combined_scores = dense_scores

        # Top 10 indices
        top_indices = np.argsort(-combined_scores)[:10]

        # If neighbor window is enabled (small-to-big)
        top_conv_set = []
        for idx in top_indices:
            cid = chunk_conv_ids[idx]
            if cid not in top_conv_set:
                top_conv_set.append(cid)
            if neighbor_window > 0:
                for offset in range(-neighbor_window, neighbor_window + 1):
                    n_idx = idx + offset
                    if 0 <= n_idx < num_chunks:
                        n_cid = chunk_conv_ids[n_idx]
                        if n_cid not in top_conv_set:
                            top_conv_set.append(n_cid)

        r5 = 1.0 if target_cid in top_conv_set[:5] else 0.0
        r10 = 1.0 if target_cid in top_conv_set[:10] else 0.0

        mrr = 0.0
        for r_i, cid in enumerate(top_conv_set[:10]):
            if cid == target_cid:
                mrr = 1.0 / (r_i + 1)
                break

        per_query_results.append({
            "query_id": q["query_id"],
            "target_cid": target_cid,
            "is_cross": is_cross,
            "r5": r5,
            "r10": r10,
            "mrr": mrr
        })

    all_r5 = float(np.mean([x["r5"] for x in per_query_results]))
    all_r10 = float(np.mean([x["r10"] for x in per_query_results]))
    all_mrr = float(np.mean([x["mrr"] for x in per_query_results]))

    std_items = [x for x in per_query_results if not x["is_cross"]]
    cross_items = [x for x in per_query_results if x["is_cross"]]

    return {
        "all": {"recall@5": round(all_r5, 4), "recall@10": round(all_r10, 4), "mrr": round(all_mrr, 4)},
        "standard_30": {
            "recall@5": round(float(np.mean([x["r5"] for x in std_items])), 4),
            "recall@10": round(float(np.mean([x["r10"] for x in std_items])), 4),
            "mrr": round(float(np.mean([x["mrr"] for x in std_items])), 4)
        },
        "cross_lingual_10": {
            "recall@5": round(float(np.mean([x["r5"] for x in cross_items])), 4),
            "recall@10": round(float(np.mean([x["r10"] for x in cross_items])), 4),
            "mrr": round(float(np.mean([x["mrr"] for x in cross_items])), 4)
        },
        "per_query": per_query_results
    }
