"""Delete every document of a removed source (ADR 9.8).

Removing a source in the dashboard keeps its documents unless the owner also
asks to delete them; then the dashboard starts this module as a separate
process (`python -m knowledge_os.purge NAME`), recorded as a `purge` job. It
is a module entry rather than a `kos` command so the frozen CLI stays as it
is. The purge holds the ingest lock, so it never races an ingest, and only
removes chunks no other document still uses (provenance is kept).
"""

import sys

from .ingest.pipeline import IngestError, IngestLock
from .jobrun import tracked
from .runtime import open_runtime
from .store import documents
from .store.db import run_in_transaction
from .store.sources import SourceStoreError, check_name


class PurgeError(RuntimeError):
    """A purge refused before anything changed."""


# Delete the documents and run history of source `name`, then the chunks no
# document uses any more. Returns counts.
def purge_source(db, config, name):
    lock = IngestLock(config["data_dir"])
    try:
        lock.acquire()
    except IngestError as error:
        raise PurgeError(f"an ingest, reindex or restore is running; try again when it ends ({error})") from error
    try:
        uris = []
        for row in db.execute("SELECT uri FROM documents WHERE source = ?", (name,)):
            uris.append(row["uri"])
        removed = documents.delete_documents(db, name, uris)
        chunks = documents.collect_garbage(db)
        run_in_transaction(db, _forget_runs, name)
        return {"source": name, "documents": removed, "chunks": chunks}
    finally:
        lock.release()


# Forget the run history of the source (its row in source_runs).
def _forget_runs(db, name):
    db.execute("DELETE FROM source_runs WHERE source = ?", (name,))


# Entry point: purge one source as a recorded job. Returns the exit status.
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: python -m knowledge_os.purge SOURCE", file=sys.stderr)
        return 2
    name = argv[0]
    try:
        check_name(name)
    except SourceStoreError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    runtime = open_runtime()
    try:
        with tracked(runtime["db"], "purge", [name]) as job:
            result = purge_source(runtime["db"], runtime["config"], name)
            job.summary = f"deleted {result['documents']} documents of {name}"
            print(result)
        return 0
    except (PurgeError, KeyboardInterrupt) as error:
        print(f"error: {error or 'interrupted'}", file=sys.stderr)
        return 1
    finally:
        runtime["db"].close()


if __name__ == "__main__":
    sys.exit(main())
