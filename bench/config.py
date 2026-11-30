"""
Configuration parameters for M0b benchmark and model choice rule.
Repo: https://github.com/cookkie03/knowledge-os
"""
import math

# Choice Rule Parameters (Issue #2, settled for M0b)
# Q = 0.5 * MRR + 0.5 * recall@10
# S = Q - 0.01 * (exp(t / 2) - 1), where t = seconds per chunk
WEIGHT_MRR = 0.5
WEIGHT_RECALL10 = 0.5
SPEED_PENALTY_COEFF = 0.01
SPEED_EXP_FACTOR = 0.5

# Tie-breaking thresholds
SCORE_TIE_EPSILON = 0.01  # Within 0.01, pick faster
QUALITY_QUERY_DIFF_THRESHOLD = 0.025  # Differences below 1 query (1/40 = 0.025) are ties

def compute_quality(mrr: float, recall10: float) -> float:
    """Computes quality metric Q."""
    return WEIGHT_MRR * mrr + WEIGHT_RECALL10 * recall10

def compute_score(quality: float, seconds_per_chunk: float) -> float:
    """Computes overall selection score S combining quality and speed."""
    penalty = SPEED_PENALTY_COEFF * (math.exp(seconds_per_chunk * SPEED_EXP_FACTOR) - 1.0)
    return quality - penalty

# Duplicate detection thresholds (cosine similarity; initial heuristics, recalibrate per dim).
# IMPORTANT: ONLY byte-identical normalized content (SHA-256 of the normalized text, see
# chunker.compute_chunk_hash) shares a chunk. Any similarity-based match below is a
# LINKED CLUSTER for display/review - never a merge, and no source is ever dropped.
DEFAULT_STRONG_NEAR_DUPLICATE_THRESHOLD = 0.95  # formerly "same_content_merge"
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 0.88
DEFAULT_CALIBRATION_DIM = 512

# Models to evaluate
CANDIDATE_MODELS = [
    {"name": "qwen3-embedding:0.6b", "dim": 1024, "type": "qwen3"},
    {"name": "qwen3-embedding:0.6b", "dim": 512, "type": "qwen3_mrl512"},
    {"name": "qwen3-embedding:0.6b", "dim": 256, "type": "qwen3_mrl256"},
    {"name": "bge-m3:latest", "dim": 1024, "type": "bge_m3"},
    {"name": "embeddinggemma-2:440m", "dim": 768, "type": "gemma2_440m"},
    {"name": "embeddinggemma-2:440m", "dim": 512, "type": "gemma2_mrl512"},
]

# Query instruction prefix for Qwen3 embedding
QWEN3_QUERY_INSTRUCTION = "Instruct: Given a search query, retrieve relevant passages that answer the query\nQuery: "
