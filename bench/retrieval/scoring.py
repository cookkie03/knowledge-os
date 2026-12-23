"""Ranking variants and metrics of the retrieval benchmark. Pure functions: no model, no network."""

import datetime

import numpy as np

CUTOFFS = (1, 3, 5, 10)


# Order chunk positions by score, keeping at most `per_document` chunks of one
# document, as the product's search does. Returns the first `limit` positions.
def ranked(scores, documents, per_document=3, limit=50):
    used = {}
    result = []
    for position in np.argsort(-scores, kind="stable"):
        document = documents[position]
        if used.get(document, 0) >= per_document:
            continue
        used[document] = used.get(document, 0) + 1
        result.append(int(position))
        if len(result) >= limit:
            break
    return result


# Dense scores mixed with BM25 scores scaled to 0-1; `weight` is the share of BM25.
def weighted_fusion(dense, keyword, weight):
    top = keyword.max()
    scaled = keyword / top if top > 0 else keyword
    return (1 - weight) * dense + weight * scaled


# Reciprocal rank fusion of the two rankings (the usual constant is 60). Chunks
# without any query word do not take part in the keyword ranking.
def reciprocal_rank_fusion(dense, keyword, constant=60):
    result = np.zeros(len(dense))
    for scores, allowed in ((dense, np.ones(len(dense), dtype=bool)), (keyword, keyword > 0)):
        for rank, position in enumerate(np.argsort(-scores, kind="stable")):
            if allowed[position]:
                result[position] += 1 / (constant + rank + 1)
    return result


# A bonus that halves every `half_life` days before the newest document.
def recency_bonus(dates, weight, half_life):
    days = []
    for date in dates:
        days.append(datetime.date.fromisoformat(date).toordinal())
    ages = max(days) - np.array(days)
    return weight * 0.5 ** (ages / half_life)


# Drop every chunk that is nearly the same (cosine >= threshold) as a better one.
def collapse(order, vectors, threshold):
    kept = []
    for position in order:
        if not kept or float((vectors[kept] @ vectors[position]).max()) < threshold:
            kept.append(position)
    return kept


# Maximal marginal relevance: `balance` weighs relevance against similarity to
# what was already chosen.
def diversify(order, scores, vectors, balance, limit=10):
    remaining = list(order)
    chosen = []
    while remaining and len(chosen) < limit:
        best = None
        best_value = -np.inf
        for position in remaining:
            similar = float((vectors[chosen] @ vectors[position]).max()) if chosen else 0.0
            value = balance * scores[position] - (1 - balance) * similar
            if value > best_value:
                best, best_value = position, value
        chosen.append(best)
        remaining.remove(best)
    return chosen


# What a perfect reranker of the first `depth` hits would return: the relevant
# ones first. It is the ceiling of any real reranker.
def perfect_rerank(order, relevant, depth):
    head = order[:depth]
    return [p for p in head if relevant[p]] + [p for p in head if not relevant[p]] + order[depth:]


# Groups of the query's targets that one chunk answers. `groups` are the groups
# of the documents holding the chunk.
def matched(query, groups, text):
    if query["answer"] and query["answer"] not in text:
        return set()
    return set(query["targets"]) & set(groups)


# Metrics of one ranked list. `found` holds, per hit, the target groups it answers.
def measure(found, target_count):
    result = {"mrr": 0.0}
    for rank, groups in enumerate(found[:10]):
        if groups:
            result["mrr"] = 1 / (rank + 1)
            break
    for cutoff in CUTOFFS:
        seen = set()
        for groups in found[:cutoff]:
            seen |= groups
        result[f"r{cutoff}"] = len(seen) / target_count
    return result


# Average of the per-query metrics.
def average(rows):
    result = {}
    for name in rows[0]:
        result[name] = float(np.mean([row[name] for row in rows]))
    return result


# Queries that a variant improves and worsens against the baseline, by MRR.
def wins_and_losses(baseline, variant):
    wins = 0
    losses = 0
    for before, after in zip(baseline, variant, strict=True):
        wins += after["mrr"] > before["mrr"] + 1e-9
        losses += after["mrr"] < before["mrr"] - 1e-9
    return wins, losses


# How a similarity threshold separates questions with an answer from questions
# without: share of right best hits shown, and of unanswerable queries that
# would still show something.
def threshold_table(answered, unanswered, thresholds):
    rows = []
    for threshold in thresholds:
        kept = float(np.mean([score >= threshold for score in answered]))
        noise = float(np.mean([score >= threshold for score in unanswered]))
        rows.append({"threshold": threshold, "kept": kept, "noise": noise})
    return rows
