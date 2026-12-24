# 23. A vector snapshot that is updated, not rebuilt

Date: 2026-12-23
Status: Proposed. Changes the snapshot layout, a frozen contract: no code before the owner's approval.

## Context

Search reads all vectors from a memory-mapped snapshot (`store/vectors.py`). Any committed change to a document raises
the generation, and the next search exports every vector again. With 116,000 synthetic chunks on a busy machine this took
2.9 s (p50), against 11 ms for the search itself. During an ingest most searches pay it.

The snapshot cannot be updated today, because it holds only ids and vectors. SQLite can give the id of a deleted chunk to
a new one, so an id alone does not prove that its vector is still right.

## Decision

1. **Layout.** `gen-<N>/` keeps `ids.npy` and `vectors.npy` as the *base* and gains `hashes.npy` (32 bytes per chunk, the
   SHA-256 already stored in `chunks.hash`). An update writes a small `delta-<M>/` with the ids, hashes and vectors
   added since the base, and the base rows that are no longer valid.
2. **Update.** Read `(hash, id)` of all chunks from the existing unique index on `hash`, without touching texts or
   vectors, and compare with base and delta. Read vectors only for new pairs. A pair that disappeared is marked invalid.
3. **Publishing.** `CURRENT` names the base and the delta together and is still replaced atomically, under the same lock.
4. **Search.** Score base and delta, hide the invalid rows, then rank. The result must equal that of a full rebuild.
5. **Full rebuild** when the delta passes 5% of the base, when there is no usable snapshot or its layout is older, and
   after a `reindex`, which changes vectors but not hashes: the snapshot records a counter kept in `meta`.
6. **Migration.** None: the snapshot is derived data. The first search after the upgrade rebuilds it once. An older
   version that finds the new `CURRENT` rebuilds its own.

## Alternatives

- **Search the old snapshot during an ingest:** no format change, but new content stays invisible for a while.
- **Rebuild in the background after each write:** moves the cost, and writes about 230 MB each time.
- **`AUTOINCREMENT` ids:** ids would never be reused, but it changes the SQLite schema and does not cover `reindex`.

## Consequences

- About 4 MB more on disk for 116,000 chunks. The SQLite schema does not change.
- More code in the most delicate read path. Tests must compare it with a full rebuild after additions, deletions, reused
  ids, a reindex, and two processes updating together.
- **Not measured.** The target is under 200 ms for the first search after a write at 116,000 chunks. A prototype must
  show it on synthetic data; if it does not, this decision is dropped.
