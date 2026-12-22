"""Maintenance operations: duplicate reports, backups and re-indexing."""

import datetime
import json
import sqlite3
from pathlib import Path

import numpy as np

from .backups import remove_stale_partials
from .ingest.pipeline import IngestLock
from .store import documents, vectors
from .store.db import bump_generation, generation, get_meta, run_in_transaction, set_embedding_identity, set_meta
from .text import content_hash


# Report duplicated information across sources (issue #25, read-only).
#
# Exact duplicates: documents with identical (scrubbed) text, and chunks that
# are shared by documents from more than one source or uri. Because chunks are
# content-addressed, an exact duplicate is just a chunk with several
# provenance links: no comparison is needed.
#
# Near duplicates (`near=True`): pairs of chunks from different documents
# whose cosine similarity is at least `threshold`. They are reported as linked
# pairs only; nothing is ever merged on similarity (issue #23).
def duplicates(db, config, dimensions, near=False, threshold=0.95, limit=50):
    report = {"identical_documents": [], "shared_chunks": [], "near_duplicates": []}
    groups = db.execute(
        """
        SELECT content_hash, COUNT(*) AS copies FROM documents
        WHERE content_hash != ? GROUP BY content_hash HAVING copies > 1 ORDER BY copies DESC LIMIT ?
        """,
        (_EMPTY_HASH, limit),
    ).fetchall()
    for group in groups:
        members = []
        for row in db.execute(
            "SELECT id, source, uri, title FROM documents WHERE content_hash = ? ORDER BY source, uri",
            (group["content_hash"],),
        ):
            members.append({"document_id": row["id"], "source": row["source"], "uri": row["uri"], "title": row["title"]})
        report["identical_documents"].append({"copies": group["copies"], "documents": members})

    shared = db.execute(
        """
        SELECT dc.chunk_id, COUNT(DISTINCT dc.document_id) AS documents FROM document_chunks dc
        GROUP BY dc.chunk_id HAVING documents > 1 ORDER BY documents DESC, dc.chunk_id LIMIT ?
        """,
        (limit,),
    ).fetchall()
    chunk_ids = []
    for row in shared:
        chunk_ids.append(row["chunk_id"])
    origins = documents.provenance(db, chunk_ids)
    texts = documents.chunk_texts(db, chunk_ids)
    for row in shared:
        linked = []
        for entry in origins.get(row["chunk_id"], []):
            linked.append({"document_id": entry["id"], "source": entry["source"], "title": entry["title"]})
        report["shared_chunks"].append({
            "chunk_id": row["chunk_id"],
            "documents": linked,
            "text": texts.get(row["chunk_id"], "")[:300],
        })

    if near:
        report["near_duplicates"] = _near_pairs(db, config, dimensions, threshold, limit)
    return report


# Content hash of the empty string: empty placeholder documents share it and
# must not be reported as duplicates of each other.
_EMPTY_HASH = content_hash("")


# Blocked all-pairs similarity over the vector snapshot. Memory stays bounded
# by the block size; pairs inside the same document are ignored because
# consecutive chunks of one text are naturally similar.
def _near_pairs(db, config, dimensions, threshold, limit, block=256):
    index = vectors.load(db, config["data_dir"], dimensions)
    ids = index["ids"]
    matrix = index["vectors"]
    count = ids.shape[0]
    candidates = []
    for start in range(0, count, block):
        rows = np.asarray(matrix[start:start + block])
        scores = rows @ np.asarray(matrix).T
        for offset in range(rows.shape[0]):
            position = start + offset
            row_scores = scores[offset]
            hits = np.nonzero(row_scores[position + 1:] >= threshold)[0]
            for hit in hits:
                other = position + 1 + int(hit)
                candidates.append((float(row_scores[other]), int(ids[position]), int(ids[other])))
        # Keep memory bounded on corpora with many templated near-identical chunks.
        if len(candidates) > limit * 1000:
            candidates.sort(reverse=True)
            del candidates[limit * 100:]
    candidates.sort(reverse=True)
    pairs = []
    chunk_ids = []
    # Provenance is loaded for a bounded prefix; same-document pairs are
    # skipped, so the prefix is several times the number of pairs wanted.
    shortlist = candidates[: limit * 5]
    for _score, first, second in shortlist:
        chunk_ids.extend([first, second])
    origins = documents.provenance(db, chunk_ids)
    for score, first, second in shortlist:
        first_docs = set()
        for entry in origins.get(first, []):
            first_docs.add(entry["id"])
        second_docs = set()
        for entry in origins.get(second, []):
            second_docs.add(entry["id"])
        if first_docs & second_docs:
            continue
        pairs.append({
            "score": round(score, 4),
            "chunks": [first, second],
            "documents": [_titles(origins.get(first, [])), _titles(origins.get(second, []))],
        })
        if len(pairs) >= limit:
            break
    return pairs


# Format document entries as title strings.
def _titles(entries):
    result = []
    for entry in entries:
        result.append(f"{entry['source']}: {entry['title']}")
    return result


# Online backup with SQLite's backup API (consistent even while an ingest is
# writing), then keep only the newest `keep` backups (0 keeps them all).
# Returns the new path. Names sort by time, so when a backup of the same second
# exists the stamp moves to the next free second instead of overwriting it.
def backup(db, config, keep=None):
    keep = int(config["backup"]["keep"] if keep is None else keep)
    folder = Path(config["data_dir"]) / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    remove_stale_partials(folder)
    moment = datetime.datetime.now()
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    while (folder / f"kos-{stamp}.db").exists():
        moment = moment + datetime.timedelta(seconds=1)
        stamp = moment.strftime("%Y%m%d-%H%M%S")
    target_path = folder / f"kos-{stamp}.db"
    partial_path = folder / f".kos-{stamp}.db.partial"
    target = sqlite3.connect(str(partial_path))
    try:
        db.backup(target)
        # The copy inherits WAL mode from the live database; a standalone file
        # needs none, and without it readers leave no -wal/-shm files behind.
        target.execute("PRAGMA journal_mode = DELETE")
    finally:
        target.close()
    partial_path.replace(target_path)
    existing = sorted(folder.glob("kos-*.db"))
    if keep > 0:
        for old in existing[:-keep]:
            old.unlink()
    return target_path


# Re-embed every chunk and fact with the configured embedder, then record the
# new embedding identity. Used after changing model or dimensions. Work is
# done in batches, each in its own transaction; the identity is switched only
# at the end, so an interrupted reindex is detected, and running it again
# continues after the last batch written.
def reindex(db, embedder, config, log=print, progress=None):
    # Exclusive like a full ingest: a timer run mixing old-model vectors into
    # a half re-embedded index would corrupt the snapshot.
    lock = IngestLock(config["data_dir"])
    lock.acquire()
    try:
        return _reindex(db, embedder, log, progress)
    finally:
        lock.release()


# What a reindex checkpoint is valid for: the same target model and an index
# no other command has changed since (chunk ids can be reused after deletions).
def _reindex_target(db, embedder):
    return [embedder.model, embedder.dimensions, generation(db)]


# Record the last chunk re-embedded (inside the transaction that wrote it).
def _save_reindex_checkpoint(db, embedder, last_id):
    set_meta(db, "reindex_checkpoint", json.dumps([_reindex_target(db, embedder), last_id]))


# Chunk id to continue after: 0 starts from the beginning.
def _reindex_checkpoint(db, embedder):
    stored = get_meta(db, "reindex_checkpoint")
    if not stored:
        return 0
    target, last_id = json.loads(stored)
    return last_id if target == _reindex_target(db, embedder) else 0


# Body of `reindex`, run under the ingest lock.
# `progress(stage, done, total)`, when given, hears about every batch (ADR 7).
def _reindex(db, embedder, log, progress=None):
    run_in_transaction(db, set_meta, "reindex_in_progress", "1")
    total = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    batch = 64
    last_id = _reindex_checkpoint(db, embedder)
    done = db.execute("SELECT COUNT(*) FROM chunks WHERE id <= ?", (last_id,)).fetchone()[0]
    if done:
        log(f"continuing an interrupted reindex after {done} chunks")
    if progress is not None:
        progress("re-embedding chunks", done, total)
    while True:
        rows = db.execute("SELECT id, text FROM chunks WHERE id > ? ORDER BY id LIMIT ?", (last_id, batch)).fetchall()
        if not rows:
            break
        texts = []
        for row in rows:
            texts.append(row["text"])
        matrix = embedder.embed_documents(texts)

        # Write re-embedded chunk vectors and the checkpoint together.
        def write(db, rows=rows, matrix=matrix):
            _save_reindex_checkpoint(db, embedder, rows[-1]["id"])
            for index, row in enumerate(rows):
                db.execute("UPDATE chunks SET vector = ? WHERE id = ?", (matrix[index].tobytes(), row["id"]))

        run_in_transaction(db, write)
        last_id = rows[-1]["id"]
        done += len(rows)
        if progress is not None:
            progress("re-embedding chunks", done, total)
        if done % 1024 < batch:
            log(f"re-embedded {done} chunks")
    facts = db.execute("SELECT id, text FROM facts").fetchall()
    if facts:
        texts = []
        for row in facts:
            texts.append(row["text"])
        matrix = embedder.embed_documents(texts)

        # Write re-embedded fact vectors.
        def write_facts(db):
            for index, row in enumerate(facts):
                db.execute("UPDATE facts SET vector = ? WHERE id = ?", (matrix[index].tobytes(), row["id"]))

        run_in_transaction(db, write_facts)

    # Finalize reindex and bump generation.
    def finish(db):
        set_embedding_identity(db, embedder.model, embedder.dimensions)
        db.execute("DELETE FROM meta WHERE key IN ('reindex_in_progress', 'reindex_checkpoint')")
        bump_generation(db)

    run_in_transaction(db, finish)
    return {"chunks": done, "facts": len(facts)}
