"""Retrieval over the chunk store.

``search`` is the single entry point used by the CLI, the MCP server and the
hooks. Ranking is dense-first: the M0b benchmark (issue #2) showed plain
dense retrieval beating BM25 fusion on paraphrased and cross-lingual queries.
Keyword search is still used where it is strictly better, through the
*identifier boost*: when the query contains something that looks like an
identifier (a UUID, a path, an error code, an e-mail), chunks containing that
exact string get a bonus and are added to the candidates even if their dense
score is low. ``mode="keyword"`` exposes pure BM25 for exact lookups.

The embedded text of a chunk does not contain the title of its document, so a
note that names its subject only in the title would be hard to find. The
*title boost* raises candidates whose title shares words with the query
(measured in docs/research/retrieval-experiments.md).
"""

import datetime
import re
import time

import numpy as np

from .store import documents, vectors

# What counts as an identifier. Plain dictionary words never match: a token
# must be a UUID, a hex string mixing letters and digits, a path or dotted
# name, an e-mail, or a word that mixes letters with digits or "_".
_IDENTIFIER_PATTERNS = [
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    re.compile(r"(?:~|\.{1,2})?(?:/[\w.\-]+){2,}/?"),
    re.compile(r"\b[\w-]+\.(?:py|js|ts|tsx|md|json|toml|yaml|yml|sh|go|rs|java|sql|html|css)\b"),
    re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{4,}\b"),
    re.compile(r"\b[A-Za-z]+_[\w]+\b"),
]


# Return the distinct identifier-like substrings of a query.
def extract_identifiers(query):
    found = []
    for pattern in _IDENTIFIER_PATTERNS:
        for match in pattern.finditer(query):
            value = match.group(0).rstrip("/.,;:")
            if len(value) >= 4 and value not in found:
                found.append(value)
    return found


# Shorter words are mostly stop words, in Italian and in English.
_TITLE_MIN_WORD = 4


# The longer words of a text, in lower case.
def _long_words(text):
    words = set()
    for word in re.findall(r"\w+", text.lower()):
        if len(word) >= _TITLE_MIN_WORD:
            words.add(word)
    return words


# Share (0 to 1) of the query's longer words that appear in a title.
def title_overlap(query, title):
    wanted = _long_words(query)
    if not wanted:
        return 0.0
    return len(wanted & _long_words(title)) / len(wanted)


# Refuse a `since` filter that is not an ISO date or date-time. Dates are
# compared as strings in SQL, so any other text would filter silently wrong.
def check_since(since):
    if not since:
        return
    try:
        datetime.datetime.fromisoformat(since)
    except (TypeError, ValueError):
        raise ValueError(f"since must be an ISO date such as 2026-01-31, not {since!r}") from None


# Choose the date shown for a document: last update, else creation.
def _document_date(document):
    return document.get("updated_at") or document.get("created_at")


# Shape provenance entries for output (drop internal fields).
def _sources_for_output(entries):
    result = []
    for entry in entries:
        item = {
            "document_id": entry["id"],
            "source": entry["source"],
            "uri": entry["uri"],
            "title": entry["title"],
            "kind": entry["kind"],
            "date": _document_date(entry),
            "position": entry["position"],
        }
        # Where the item lives (a Notion workspace and database), when known.
        if entry["meta"].get("location"):
            item["location"] = entry["meta"]["location"]
        result.append(item)
    return result


# Turn ranked (chunk_id, score) pairs into hits with text, provenance and
# optional same-document context, applying the per-document cap. `origins` is
# the provenance of the ranked chunks, when the caller has read it already.
def _build_hits(db, ranked, k, max_per_document, context, origins=None):
    chunk_ids = []
    for chunk_id, _score in ranked:
        chunk_ids.append(chunk_id)
    texts = documents.chunk_texts(db, chunk_ids)
    if origins is None:
        origins = documents.provenance(db, chunk_ids)
    per_document = {}
    hits = []
    for chunk_id, score in ranked:
        entries = origins.get(chunk_id)
        if not entries or chunk_id not in texts:
            continue
        primary = entries[0]
        used = per_document.get(primary["id"], 0)
        if used >= max_per_document:
            continue
        per_document[primary["id"]] = used + 1
        hit = {
            "chunk_id": chunk_id,
            "score": round(score, 4),
            "text": texts[chunk_id],
            "sources": _sources_for_output(entries),
        }
        if context > 0:
            before = []
            after = []
            for neighbour in documents.neighbours(db, primary["id"], primary["position"], context):
                if neighbour["position"] < primary["position"]:
                    before.append(neighbour["text"])
                else:
                    after.append(neighbour["text"])
            hit["context_before"] = "\n\n".join(before)
            hit["context_after"] = "\n\n".join(after)
        hits.append(hit)
        if len(hits) >= k:
            break
    return hits


# Diagnostics of one search, filled only when the caller passes a `trace`
# dict: the time of each stage, how many chunks were searched, the
# identifiers found and, per chunk, its dense score and whether the
# identifier boost raised it. Nothing here is stored or logged; the dashboard
# shows it next to the hits of the same request (docs/specs/dashboard-v4.md).
class _Trace:
    def __init__(self, target):
        self.target = target
        self.last = time.perf_counter()
        if target is not None:
            target.update({"stages": [], "candidates": 0, "searched_chunks": None, "identifiers": [],
                           "dense_scores": {}, "boosted": []})

    # Close the stage that started at the previous mark.
    def stage(self, name):
        now = time.perf_counter()
        if self.target is not None:
            self.target["stages"].append({"name": name, "ms": round((now - self.last) * 1000, 2)})
        self.last = now

    # Record one diagnostic value.
    def set(self, key, value):
        if self.target is not None:
            self.target[key] = value


# Search the store.
#
# Arguments: `query` text; `k` hits wanted; optional filters `sources`,
# `kinds` (lists) and `since` (ISO date); `mode` "semantic" (default) or
# "keyword"; `context` = number of neighbouring chunks of the same document
# to attach to each hit; `trace`, an optional dict filled with diagnostics
# (see _Trace) without changing the hits.
# Returns a list of hits ordered by score, each with chunk text, score and the
# full provenance list (every document that contains the chunk).
def search(db, embedder, config, query, k=None, sources=None, kinds=None, since=None,
           mode="semantic", context=0, trace=None):
    settings = config["search"]
    k = int(k or settings["default_k"])
    query = (query or "").strip()
    if not query or k <= 0:
        return []
    check_since(since)
    tracer = _Trace(trace)
    allowed = documents.filtered_chunk_ids(db, sources=sources, kinds=kinds, since=since)
    tracer.stage("filter")
    if trace is not None:
        trace["searched_chunks"] = len(allowed) if allowed is not None else documents.chunk_count(db)
    if allowed is not None and not allowed:
        return []
    candidates = k * 4 + 10
    tracer.set("candidates", candidates)
    if mode == "keyword":
        ranked = []
        for row in documents.keyword_search(db, query, candidates, allowed):
            # BM25 ranks are negative (lower is better); expose a positive score.
            ranked.append((row["chunk_id"], -row["rank"]))
        tracer.stage("keyword match")
        hits = _build_hits(db, ranked, k, settings["max_per_document"], context)
        tracer.stage("build hits")
        return hits
    if mode != "semantic":
        raise ValueError("mode must be 'semantic' or 'keyword'")

    query_vector = embedder.embed_query(query)
    tracer.stage("embed query")
    index = vectors.load(db, config["data_dir"], embedder.dimensions)
    tracer.stage("load index")
    scores = {}
    for chunk_id, score in vectors.nearest(index, query_vector, candidates, allowed):
        scores[chunk_id] = score
    tracer.stage("nearest")

    boost = float(settings["identifier_boost"])
    identifiers = extract_identifiers(query)
    boosted = set()
    if identifiers and boost > 0:
        for identifier in identifiers:
            for chunk_id in documents.phrase_matches(db, identifier):
                if allowed is None or chunk_id in allowed:
                    boosted.add(chunk_id)
        missing = []
        for chunk_id in boosted:
            if chunk_id not in scores:
                missing.append(chunk_id)
        if missing:
            for chunk_id, score in _score_chunks(index, query_vector, missing):
                scores[chunk_id] = score
    if trace is not None:
        trace["identifiers"] = identifiers
        trace["dense_scores"] = dict(scores)
    for chunk_id in boosted:
        if chunk_id in scores:
            scores[chunk_id] += boost
    tracer.set("boosted", sorted(chunk_id for chunk_id in boosted if chunk_id in scores))
    tracer.stage("identifier boost")

    # Only candidates are raised, and by their first document, whose title is
    # the one shown with the hit.
    origins = documents.provenance(db, list(scores))
    title_boost = float(settings["title_boost"])
    if title_boost > 0:
        for chunk_id, entries in origins.items():
            scores[chunk_id] += title_boost * title_overlap(query, entries[0]["title"])
    tracer.stage("title boost")

    ranked = sorted(scores.items(), key=_by_score_desc)
    hits = _build_hits(db, ranked, k, settings["max_per_document"], context, origins)
    tracer.stage("build hits")
    return hits


# Sort key for (chunk_id, score) pairs: highest score first, then lowest id
# so equal scores keep a deterministic order.
def _by_score_desc(pair):
    return (-pair[1], pair[0])


# Dense scores for specific chunk ids (used for boosted keyword matches that
# fell outside the dense candidate list).
def _score_chunks(index, query_vector, chunk_ids):
    ids = index["ids"]
    positions = np.nonzero(np.isin(ids, np.asarray(chunk_ids, dtype=np.int64)))[0]
    result = []
    if positions.shape[0] == 0:
        return result
    scores = index["vectors"][positions] @ query_vector
    for offset in range(positions.shape[0]):
        result.append((int(ids[positions[offset]]), float(scores[offset])))
    return result
