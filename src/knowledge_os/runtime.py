"""Wiring shared by every entry point (CLI, MCP server, hooks)."""

from .config import database_path, load_config
from .embedding import make_embedder
from .store.db import open_store


# Load the configuration, open the database and build the embedder.
# Returns {"config", "db", "embedder"}; the caller owns db and closes it.
def open_runtime(config_path=None):
    config = load_config(config_path)
    db = open_store(database_path(config))
    embedder = make_embedder(config)
    return {"config": config, "db": db, "embedder": embedder}
