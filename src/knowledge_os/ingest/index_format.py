"""How the documents of the index were cut into chunks, recorded in the index.

The embedding identity (store/db.py) must match exactly, because vectors of two
models cannot be compared. Chunks are different: those cut with other settings
stay valid and searchable, so a change is reported and never refused.

The record says what the whole index was built with. It is written on the first
ingest, and replaced only by a complete ``kos ingest --force``, which cuts every
document again. An index older than the record gets the settings in use then.
"""

import json

from ..store.db import get_meta, set_meta
from .chunking import CHUNKING_VERSION

META_KEY = "chunking"


# The format the configuration asks for, as stored: JSON with sorted keys, so
# that two equal formats are equal strings.
def wanted(config):
    settings = config["chunking"]
    return json.dumps({
        "version": CHUNKING_VERSION,
        "target_chars": int(settings["target_chars"]),
        "max_chars": int(settings["max_chars"]),
        # Chunks are embedded as they are, without a title or date before them.
        "header": "none",
    }, sort_keys=True)


# Record the format the whole index now has.
def record(db, config):
    set_meta(db, META_KEY, wanted(config))


# Compare the index with the configuration. Returns a sentence for the owner,
# or "" when they agree or nothing is recorded yet.
def difference(db, config):
    stored = get_meta(db, META_KEY)
    if stored is None or stored == wanted(config):
        return ""
    return (f"the index was cut into chunks with {stored} but the settings now ask for {wanted(config)}; "
            "documents already indexed keep their chunks until they change or `kos ingest --force` reads them again")


# Called at the start of an ingest: record the format when the index has none or
# holds no document yet, or report that the settings have changed.
def check(db, config, log):
    empty = db.execute("SELECT 1 FROM documents LIMIT 1").fetchone() is None
    if empty or get_meta(db, META_KEY) is None:
        record(db, config)
        return
    message = difference(db, config)
    if message:
        log(message)
