"""Vector snapshot for fast exact nearest-neighbour search.

SQLite is the source of truth for vectors. Scoring a query needs them all in
one contiguous matrix, and reading tens of thousands of BLOBs per query would
make the CLI and the hooks slow. So the vectors are exported to a snapshot of
two ``.npy`` files that are memory-mapped: the first query after a change pays
for the export, every later query (in any process) maps the files in
microseconds and the page cache keeps them hot.

Layout under ``<data_dir>/index``:
- ``gen-<N>/ids.npy`` and ``gen-<N>/vectors.npy`` for generation N;
- ``CURRENT``: the name of the live generation directory.

A snapshot directory is fully written before ``CURRENT`` is atomically
replaced, so a reader always sees a matching ids/vectors pair. Superseded
directories are deleted afterwards; processes that still map them keep a valid
mapping until they move on (POSIX unlink semantics).
"""

import fcntl
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np

from ..shared_files import share
from .db import generation

# Per-process cache: data dir -> {"generation", "ids", "vectors"}.
_CACHE = {}


# Return the index directory path.
def _index_dir(data_dir):
    return Path(data_dir) / "index"


# Read the generation number of the published snapshot, or None.
def _published_generation(index_dir):
    current = index_dir / "CURRENT"
    try:
        name = current.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not name.startswith("gen-"):
        return None
    try:
        return int(name[4:])
    except ValueError:
        return None


# Generation number of the published snapshot of a data directory, or None.
# Cheap (reads one small file), so status views can tell whether the snapshot
# is stale without loading it.
def published_generation(data_dir):
    return _published_generation(_index_dir(data_dir))


# Export every chunk vector into a new generation directory and publish it.
# The export reads inside one read transaction, so ids and vectors come from a
# single consistent database state even while an ingest keeps writing.
def _export(db, index_dir, target_generation, dimensions):
    index_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="build-", dir=index_dir))
    try:
        share(work_dir)
        db.execute("BEGIN")
        try:
            count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            ids = np.zeros(count, dtype=np.int64)
            vectors = np.lib.format.open_memmap(
                work_dir / "vectors.npy", mode="w+", dtype=np.float32, shape=(count, dimensions)
            )
            row_index = 0
            for row in db.execute("SELECT id, vector FROM chunks ORDER BY id"):
                if row_index >= count:
                    break
                ids[row_index] = row[0]
                vectors[row_index] = np.frombuffer(row[1], dtype=np.float32, count=dimensions)
                row_index += 1
        finally:
            db.execute("COMMIT")
        vectors.flush()
        del vectors
        np.save(work_dir / "ids.npy", ids[:row_index])
        share(work_dir / "ids.npy")
        share(work_dir / "vectors.npy")
        final_dir = index_dir / f"gen-{target_generation}"
        if final_dir.exists():
            shutil.rmtree(final_dir)
        os.replace(work_dir, final_dir)
        handle, temp_name = tempfile.mkstemp(dir=index_dir, prefix="CURRENT.")
        with os.fdopen(handle, "w", encoding="utf-8") as current:
            current.write(final_dir.name + "\n")
        share(temp_name)
        os.replace(temp_name, index_dir / "CURRENT")
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    for entry in index_dir.iterdir():
        if entry.is_dir() and entry.name.startswith("gen-") and entry.name != final_dir.name:
            shutil.rmtree(entry, ignore_errors=True)


# Make sure the published snapshot matches the database generation. Rebuilds
# are serialized with an exclusive lock so concurrent processes do not export
# the same generation twice.
def refresh(db, data_dir, dimensions):
    index_dir = _index_dir(data_dir)
    target = generation(db)
    if _published_generation(index_dir) == target:
        return target
    index_dir.mkdir(parents=True, exist_ok=True)
    with open(index_dir / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            target = generation(db)
            if _published_generation(index_dir) != target:
                _export(db, index_dir, target, dimensions)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return target


# Return {"ids", "vectors"} for the current database state, memory-mapped.
def load(db, data_dir, dimensions):
    key = str(data_dir)
    current = generation(db)
    cached = _CACHE.get(key)
    if cached is not None and cached["generation"] == current:
        return cached
    # Another process may publish a newer snapshot and delete this one between
    # refresh() and the reads below; refreshing again finds the new one.
    try:
        published, ids, vectors = _read_snapshot(db, data_dir, dimensions)
    except FileNotFoundError:
        published, ids, vectors = _read_snapshot(db, data_dir, dimensions)
    snapshot_dir = _index_dir(data_dir) / f"gen-{published}"
    if vectors.shape[0] != ids.shape[0] or (vectors.shape[0] and vectors.shape[1] != dimensions):
        raise RuntimeError(f"vector snapshot {snapshot_dir} is inconsistent; delete {snapshot_dir.parent}")
    entry = {"generation": published, "ids": ids, "vectors": vectors}
    _CACHE[key] = entry
    return entry


# Refresh the snapshot and map its files. Returns (generation, ids, vectors).
def _read_snapshot(db, data_dir, dimensions):
    published = refresh(db, data_dir, dimensions)
    snapshot_dir = _index_dir(data_dir) / f"gen-{published}"
    ids = np.load(snapshot_dir / "ids.npy")
    if ids.shape[0] == 0:
        # An empty array cannot be memory-mapped; load the header-only file directly.
        vectors = np.load(snapshot_dir / "vectors.npy")
    else:
        vectors = np.load(snapshot_dir / "vectors.npy", mmap_mode="r")
    return published, ids, vectors


# Score all chunks against a normalized query vector and return the best
# (chunk_id, score) pairs, optionally restricted to an allowed id set.
def nearest(index, query_vector, limit, allowed=None):
    ids = index["ids"]
    if ids.shape[0] == 0 or limit <= 0:
        return []
    scores = index["vectors"] @ np.asarray(query_vector, dtype=np.float32)
    if allowed is not None:
        mask = np.isin(ids, np.fromiter(allowed, dtype=np.int64, count=len(allowed)))
        scores = np.where(mask, scores, -np.inf)
    limit = min(limit, ids.shape[0])
    top = np.argpartition(-scores, limit - 1)[:limit]
    order = top[np.argsort(-scores[top])]
    result = []
    for position in order:
        score = float(scores[position])
        if score == float("-inf"):
            break
        result.append((int(ids[position]), score))
    return result
