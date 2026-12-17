"""Wiring shared by every entry point (CLI, MCP server, hooks)."""

from .config import database_path, load_config
from .embedding import make_embedder
from .store import sources
from .store.db import StoreError, open_store, open_store_readonly


# Make the database the source of truth for sources (ADR 9): import the
# config.toml tables once, then replace config["sources"] with the stored rows,
# so every caller keeps reading config["sources"] as before.
def attach_sources(config, db):
    sources.import_once(db, config["sources"])
    config["sources"] = sources.load(db)
    return config


# The sources in effect, read through a read-only connection, for code that
# must not open the store for writing (the session-end hook runs at the end of
# every agent session and should stay cheap). Before the database exists the
# config.toml tables are all there is.
def stored_sources(config):
    try:
        db = open_store_readonly(database_path(config))
    except StoreError:
        return list(config["sources"])
    try:
        return sources.current(db, config["sources"])
    finally:
        db.close()


# Load the configuration, open the database and build the embedder.
# Returns {"config", "db", "embedder"}; the caller owns db and closes it.
def open_runtime(config_path=None):
    config = load_config(config_path)
    db = open_store(database_path(config))
    attach_sources(config, db)
    embedder = make_embedder(config)
    return {"config": config, "db": db, "embedder": embedder}
