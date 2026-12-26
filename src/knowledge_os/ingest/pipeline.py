"""Ingestion: sources -> scrubbed, chunked, embedded, stored documents.

For each configured source:

1. ``prepare`` (if the adapter has one, e.g. mirror a drive);
2. ``scan`` for refs and compare their fingerprints with the stored ones;
3. for new or changed refs: load, scrub secrets, chunk, embed only chunks
   whose content hash is not stored yet, write the document in one
   transaction;
4. delete documents that disappeared from the source, behind a mass-deletion
   guard, then drop chunks no document references any more.

Properties:
- *incremental*: unchanged documents are skipped by fingerprint, and
  unchanged text inside a changed document is never re-embedded (content
  addressing), so renames and moves cost zero embedding calls;
- *resumable*: every document commits on its own, and a long one saves the
  chunks embedded so far; an interrupted run simply continues where it
  stopped next time;
- *patient*: with a ``Background`` it waits for memory instead of failing, and
  gives way to searches (ADR 13);
- *exclusive*: an advisory lock file allows one ingest at a time;
- *fail-soft per document*: a file that cannot be converted is logged and
  counted, and the run goes on. Embedding failures (Ollama down) and an
  unreachable origin abort the source, because every following document would
  fail the same way.
"""

import fcntl
import os
import time
from pathlib import Path

from ..background import Postponed
from ..embedding import EmbeddingError
from ..scrub import scrub
from ..store import documents, runs, vectors
from ..store.db import MissingVectorError, check_embedding_identity
from ..text import content_hash
from . import chunking, index_format
from .links import extract_links
from .sources import adapter_for, keeps_missing
from .sources.errors import SourceAbsent, SourceUnavailable

# A document needing at least this many new embeddings is announced in the
# log before the work starts: on a CPU it can take hours, and the periodic
# progress line only comes every 25 documents.
LARGE_DOCUMENT_CHUNKS = 200

# New chunks of one document embedded between two checkpoints: at most this
# much embedding is lost when a run is killed.
CHECKPOINT_CHUNKS = 32


class IngestError(RuntimeError):
    """Raised when an ingest cannot start or a source must be aborted."""


class IngestLock:
    """Exclusive advisory lock held for the duration of an ingest run."""

    # Initialize the ingest lock file handle.
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "ingest.lock"
        self.handle = None

    # Take the lock without waiting: a second concurrent ingest would only
    # compete for the embedder and the database write lock.
    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.handle.close()
            self.handle = None
            raise IngestError("another ingest is already running") from error
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(str(os.getpid()))
        self.handle.flush()

    # Release the ingest lock.
    def release(self):
        if self.handle is not None:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None


# Scrub and chunk a document's text. Returns (content_hash, chunks) where
# chunks is a list of {"hash", "text"} in reading order.
def prepare_chunks(text, config):
    clean = scrub(text)
    settings = config["chunking"]
    pieces = chunking.chunk_text(clean, settings["target_chars"], settings["max_chars"])
    chunks = []
    for piece in pieces:
        chunks.append({"hash": content_hash(piece), "text": piece})
    return content_hash(clean), chunks


# Embed the chunks that are not in the store yet and write the document.
# Returns the number of newly embedded chunks.
#
# A targeted run (a capture) works next to a full run, whose garbage
# collection can delete a chunk between our "already stored?" check and our
# write. The write then refuses the document; checking again and embedding
# what is now missing makes the second attempt succeed.
def index_document(db, embedder, config, source_name, doc, fingerprint, log=None):
    digest, chunks = prepare_chunks(doc["text"], config)
    try:
        return _embed_and_write(db, embedder, source_name, doc, fingerprint, digest, chunks, log)
    except MissingVectorError:
        return _embed_and_write(db, embedder, source_name, doc, fingerprint, digest, chunks, log)


# One attempt of index_document: embed the chunks not stored yet, then write.
# The announcement names only the source and the count: titles and paths can
# be private and journald keeps the line.
def _embed_and_write(db, embedder, source_name, doc, fingerprint, digest, chunks, log):
    known = documents.existing_chunk_hashes(db, [chunk["hash"] for chunk in chunks])
    pending = {}
    for chunk in chunks:
        if chunk["hash"] not in known and chunk["hash"] not in pending:
            pending[chunk["hash"]] = chunk["text"]
    new_vectors = {}
    if log is not None and len(pending) >= LARGE_DOCUMENT_CHUNKS:
        log(f"{source_name}: embedding {len(pending)} new chunks for one document; this may take a while")
    if pending:
        hashes = list(pending)
        for start in range(0, len(hashes), CHECKPOINT_CHUNKS):
            part = hashes[start:start + CHECKPOINT_CHUNKS]
            matrix = embedder.embed_documents([pending[value] for value in part])
            saved = []
            for row, value in enumerate(part):
                new_vectors[value] = matrix[row].tobytes()
                saved.append({"hash": value, "text": pending[value]})
            # The last part commits together with the document.
            if start + CHECKPOINT_CHUNKS < len(hashes):
                documents.store_chunks(db, saved, new_vectors)
    documents.write_document(db, source_name, doc, fingerprint, digest, chunks, new_vectors)
    return len(new_vectors)


# Split a scan result into readable refs and problem entries (see the
# contract in ingest/sources/__init__.py).
def split_problems(scanned):
    refs = []
    problems = []
    for entry in scanned:
        if "problem" in entry:
            problems.append(entry)
        else:
            refs.append(entry)
    return refs, problems


# True when an entry is one of the items a targeted run asked for, by uri or
# by file path.
def _is_wanted(entry, wanted):
    if entry.get("uri") in wanted:
        return True
    return bool(entry.get("path")) and str(Path(entry["path"]).resolve()) in wanted


# Refuse to delete a large share of a source in one run. An unmounted drive,
# an expired token or a moved export folder looks exactly like "everything was
# deleted"; dropping the index for that would be silent data loss.
def check_mass_delete(source_name, existing_count, delete_count, config, allow):
    settings = config["ingest"]
    if allow or delete_count == 0 or existing_count < int(settings["mass_delete_min_documents"]):
        return
    ratio = delete_count / existing_count
    if ratio > float(settings["mass_delete_ratio"]):
        raise IngestError(
            f"source {source_name!r} would delete {delete_count} of {existing_count} documents "
            f"({ratio:.0%}); check that the source is reachable, or re-run with --allow-mass-delete"
        )


# Progress callback used when the caller wants none.
def _no_progress(stage, done=0, total=0):
    return None


# Ingest one source. Returns a stats dict. A `targeted` run (a session
# capture) loads new and changed items but skips the source's prepare step,
# deletions, garbage collection and the run status; `only`, when given, also
# limits it to the items with those file paths or URIs. `limit` caps how many
# documents are loaded. All three make the run deliberately partial.
# `progress(stage, done, total)`, when given, is told what the run is doing
# (ADR 7); it is called between transactions, never inside one. `background`,
# when given, makes each load wait for free memory (ADR 13).
def ingest_source(db, embedder, config, source, log, force=False, allow_mass_delete=False,
                  targeted=False, only=None, limit=None, progress=None, background=None):
    name = source["name"]
    adapter = adapter_for(source)
    stats = {"scanned": 0, "added": 0, "updated": 0, "unchanged": 0, "deleted": 0, "empty": 0,
             "failed": 0, "unreadable": 0, "kept": 0, "incomplete": 0, "embedded_chunks": 0, "seconds": 0.0}
    started = time.monotonic()
    # Only full runs report in source_runs: a targeted capture runs alongside a
    # full ingest and would otherwise mark that still-running source as done.
    full_run = not targeted and only is None
    if full_run:
        runs.record_source_run(db, name, "running")
    if progress is None:
        progress = _no_progress
    try:
        if hasattr(adapter, "prepare") and full_run:
            progress(f"{name}: preparing")
            adapter.prepare(source, config, log)
        progress(f"{name}: scanning")
        existing = documents.document_fingerprints(db, name)
        if hasattr(adapter, "scan_indexed"):
            check_missing = full_run and limit is None and not keeps_missing(source)
            scanned = adapter.scan_indexed(source, config, existing, check_missing, allow_mass_delete)
        else:
            scanned = adapter.scan(source, config)
        refs, problems = split_problems(scanned)
        if only is not None:
            wanted = set()
            for item in only:
                wanted.add(item)
                wanted.add(str(Path(item).resolve()))
            selected = []
            for ref in refs:
                if _is_wanted(ref, wanted):
                    selected.append(ref)
            refs = selected
            selected = []
            for problem in problems:
                if _is_wanted(problem, wanted):
                    selected.append(problem)
            problems = selected
        stats["scanned"] = len(refs)
        stats["unreadable"] = len(problems)
        for problem in problems:
            log(f"{name}: cannot read {problem.get('uri') or 'an item'}: {problem['problem']}")
        log(f"{name}: {len(refs)} items found, {len(existing)} already indexed")

        to_load = 0
        for ref in refs:
            if force or existing.get(ref["uri"]) != ref["fingerprint"]:
                to_load += 1
        if limit is not None:
            to_load = min(to_load, limit)
        progress(f"{name}: indexing", 0, to_load)
        processed = 0
        for ref in refs:
            uri = ref["uri"]
            previous = existing.get(uri)
            if previous == ref["fingerprint"] and not force:
                stats["unchanged"] += 1
                continue
            if limit is not None and processed >= limit:
                break
            processed += 1
            if background is not None:
                background.wait_for_room()
            try:
                doc = adapter.load(source, ref)
            except (EmbeddingError, SourceUnavailable):
                raise
            except Exception as error:  # adapters wrap many third-party parsers
                stats["failed"] += 1
                log(f"{name}: skipped {uri}: {error}")
                continue
            if doc is None or not doc.get("text", "").strip():
                # An archive keeps history whose original may be gone or
                # damaged: never replace an indexed copy with nothing. The
                # fingerprint is left as it was, so a repaired original is
                # picked up again by a later run.
                if previous is not None and keeps_missing(source) and documents.has_text(db, name, uri):
                    stats["kept"] += 1
                    log(f"{name}: {uri} now loads as empty; kept the indexed copy")
                    continue
                # Store an empty document so the item is not re-loaded on
                # every run; it has no chunks and never appears in results.
                doc = {"uri": uri, "title": (doc or {}).get("title", ""), "kind": (doc or {}).get("kind", "empty"),
                       "text": "", "meta": {"empty": True}}
                stats["empty"] += 1
            missing = (doc.get("meta") or {}).get("not_imported")
            if isinstance(missing, dict) and missing:
                stats["incomplete"] += 1
                parts = ", ".join(f"{count} {kind}" for kind, count in missing.items())
                log(f"{name}: {uri} indexed without: {parts}")
            # Links come from scrubbed text, like the chunks: a secret in a
            # link target must never reach the store.
            doc["links"] = extract_links(source.get("type"), dict(doc, text=scrub(doc.get("text") or "")))
            embedded = index_document(db, embedder, config, name, doc, ref["fingerprint"], log=log)
            stats["embedded_chunks"] += embedded
            if previous is None:
                stats["added"] += 1
            else:
                stats["updated"] += 1
            progress(f"{name}: indexing", processed, to_load)
            if processed % 25 == 0:
                log(f"{name}: {processed} documents written ({stats['embedded_chunks']} chunks embedded)")

        unknown_problem = False
        for problem in problems:
            if not problem.get("uri"):
                unknown_problem = True
        if full_run and limit is None and not keeps_missing(source) and unknown_problem:
            log(f"{name}: deletions skipped: the scan could not read every item")
        elif full_run and limit is None and not keeps_missing(source):
            present = set()
            for entry in refs + problems:
                present.add(entry["uri"])
            gone = []
            for uri in existing:
                if uri not in present:
                    gone.append(uri)
            check_mass_delete(name, len(existing), len(gone), config, allow_mass_delete)
            stats["deleted"] = documents.delete_documents(db, name, gone)
        stats["seconds"] = round(time.monotonic() - started, 1)
        if full_run:
            runs.record_source_run(db, name, "ok", stats)
        return stats
    except BaseException as error:
        stats["seconds"] = round(time.monotonic() - started, 1)
        reason = "interrupted" if isinstance(error, KeyboardInterrupt) else str(error)
        if full_run:
            runs.record_source_run(db, name, "failed", stats, reason)
        raise


# True when a forced run has cut every document of the index again: each source
# that has documents was in the run, and none of them kept an older copy.
def _read_everything(db, results):
    for row in db.execute("SELECT source, COUNT(*) AS documents FROM documents GROUP BY source"):
        stats = results.get(row["source"], {"error": "not in this run"})
        if "error" in stats or stats["added"] + stats["updated"] != row["documents"]:
            return False
    return True


# Ingest the selected sources (all enabled ones by default). A failing source
# is reported and the next one still runs; the call returns
# {source name: stats or {"error": message}}.
def run(db, embedder, config, names=None, log=print, force=False, allow_mass_delete=False,
        targeted=False, only=None, limit=None, progress=None, background=None):
    check_embedding_identity(db, embedder.model, embedder.dimensions)
    index_format.check(db, config, log)
    selected = []
    for source in config["sources"]:
        if names:
            if source["name"] in names:
                selected.append(source)
        elif source.get("enabled", True):
            selected.append(source)
    if names:
        found = set()
        for source in selected:
            found.add(source["name"])
        for name in names:
            if name not in found:
                raise IngestError(f"no source named {name!r} in {config['config_path']}")
    # Full runs are exclusive. A targeted run (a session capture) writes
    # documents in their own transactions and deletes nothing, so it runs
    # alongside a long full ingest instead of being refused.
    targeted = targeted or only is not None
    lock = IngestLock(config["data_dir"])
    if not targeted:
        lock.acquire()
    results = {}
    unfinished = False
    try:
        for source in selected:
            try:
                results[source["name"]] = ingest_source(
                    db, embedder, config, source, log, force=force, allow_mass_delete=allow_mass_delete,
                    targeted=targeted, only=only, limit=limit, progress=progress,
                    background=background,
                )
                log(f"{source['name']}: done {results[source['name']]}")
            except (KeyboardInterrupt, Postponed):
                raise
            except Exception as error:
                if targeted and isinstance(error, SourceAbsent):
                    results[source["name"]] = {"skipped": str(error)}
                    log(f"{source['name']}: skipped: {error}")
                    continue
                unfinished = unfinished or isinstance(error, EmbeddingError)
                results[source["name"]] = {"error": str(error)}
                log(f"{source['name']}: FAILED: {error}")
        if not targeted and not unfinished:
            # Only full runs collect orphaned chunks (an updated document
            # leaves its old ones behind): a targeted run may race a full run
            # that is about to reuse them. It is done once, after every
            # source, and not when the embedder gave out: orphans can also be
            # the checkpoint of a long document, which the next run reuses.
            documents.collect_garbage(db)
        if force and not targeted and limit is None and _read_everything(db, results):
            index_format.record(db, config)
        vectors.refresh(db, config["data_dir"], embedder.dimensions)
    finally:
        lock.release()
    return results
