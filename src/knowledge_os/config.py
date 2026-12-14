"""Configuration: defaults, the TOML file, validation of sources and the data directory.

The configuration is one TOML file (default ``~/.config/knowledge-os/config.toml``,
overridable with ``KOS_CONFIG``). It names the data directory, the embedding
model, retrieval knobs and the list of sources. Everything has a default, so an
empty file is a valid configuration with no sources.
"""

import copy
import os
import tomllib
from pathlib import Path

# Defaults mirror the frozen M0b benchmark decision (issue #2): qwen3-embedding
# 0.6b truncated to 512 Matryoshka dimensions, cosine similarity, and the query
# instruction prefix recommended by the model authors.
DEFAULTS = {
    "data_dir": "~/.local/share/knowledge-os",
    "embedding": {
        "provider": "ollama",
        "url": "http://127.0.0.1:11434",
        "model": "qwen3-embedding:0.6b",
        "dimensions": 512,
        "query_instruction": (
            "Instruct: Given a search query, retrieve relevant passages that answer the query\nQuery: "
        ),
        "batch_size": 8,
        "timeout": 300,
        "query_timeout": 30,
        "keep_alive": "30m",
    },
    "chunking": {
        "target_chars": 1600,
        "max_chars": 4000,
    },
    "search": {
        "default_k": 8,
        "max_per_document": 3,
        "identifier_boost": 0.15,
    },
    "memory": {
        "near_duplicate": 0.92,
        "promote_evidence": 2,
    },
    "hooks": {
        "prompt_context": True,
        "timeout": 8,
        "min_score": 0.6,
        "max_items": 3,
        "snippet_chars": 320,
    },
    "ingest": {
        "mass_delete_ratio": 0.5,
        "mass_delete_min_documents": 20,
    },
    "backup": {
        "keep": 7,
    },
    "mcp": {
        "allowed_hosts": [],
    },
    "sources": [],
}

SOURCE_NAME_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789-_"


class ConfigError(ValueError):
    """Raised when the configuration file is missing required values or is malformed."""


# Resolve the configuration file path. KOS_CONFIG wins so tests and multiple
# installations can point at their own file without touching the user's one.
def config_path():
    override = os.environ.get("KOS_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return (Path(base).expanduser() / "knowledge-os" / "config.toml").resolve()


# Expand "~" and environment variables, then resolve to an absolute path.
# Every filesystem path read from the configuration goes through here so later
# containment checks always compare canonical paths.
def expand_path(value):
    return Path(os.path.expandvars(str(value))).expanduser().resolve()


# Merge user values over defaults one level deep. Nested tables are merged key
# by key so a user can override a single knob without restating the table.
def _merge(defaults, user):
    merged = copy.deepcopy(defaults)
    for key, value in user.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


# Validate source entries early: a typo in a source name or a duplicate would
# otherwise surface as confusing behaviour deep inside an ingest run.
def _validate_sources(sources):
    seen = set()
    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            raise ConfigError(f"sources[{index}] must be a table")
        name = source.get("name")
        kind = source.get("type")
        if not name or not kind:
            raise ConfigError(f"sources[{index}] needs both 'name' and 'type'")
        for char in name:
            if char not in SOURCE_NAME_CHARS:
                raise ConfigError(f"source name {name!r} may only use a-z, 0-9, '-' and '_'")
        if name in seen:
            raise ConfigError(f"source name {name!r} is used twice")
        seen.add(name)


# Validate mcp.allowed_hosts: plain host names only. A scheme, path, port or
# wildcard would silently never match the Host header the server compares it to.
def _validate_allowed_hosts(hosts):
    if not isinstance(hosts, list):
        raise ConfigError("mcp.allowed_hosts must be a list of host names")
    for host in hosts:
        if not isinstance(host, str) or not host:
            raise ConfigError(f"mcp.allowed_hosts entry {host!r} must be a host name")
        for char in "/:*@ ":
            if char in host:
                raise ConfigError(f"mcp.allowed_hosts entry {host!r} must be a plain host name, "
                                  "without scheme, port or wildcard")


# Load and validate the configuration. A missing file yields the defaults so
# commands such as `kos doctor` and `kos init` work before setup is complete.
def load_config(path=None):
    path = Path(path).expanduser().resolve() if path else config_path()
    user = {}
    if path.exists():
        try:
            with open(path, "rb") as handle:
                user = tomllib.load(handle)
        except tomllib.TOMLDecodeError as error:
            raise ConfigError(f"{path}: {error}") from error
    config = _merge(DEFAULTS, user)
    _validate_sources(config["sources"])
    _validate_allowed_hosts(config["mcp"]["allowed_hosts"])
    data_dir = os.environ.get("KOS_DATA_DIR") or config["data_dir"]
    config["data_dir"] = str(expand_path(data_dir))
    config["config_path"] = str(path)
    return config



# Location of the SQLite database inside the data directory.
def database_path(config):
    return Path(config["data_dir"]) / "kos.db"
