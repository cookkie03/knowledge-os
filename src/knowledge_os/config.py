"""Configuration: defaults, the TOML file, validation of sources and the data directory.

The configuration is one TOML file (default ``~/.config/knowledge-os/config.toml``,
overridable with ``KOS_CONFIG``). It names the data directory, the embedding
model, retrieval knobs and the list of sources. Everything has a default, so an
empty file is a valid configuration with no sources.
"""

import copy
import ipaddress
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
        "title_boost": 0.10,
    },
    "memory": {
        "near_duplicate": 0.92,
        "promote_evidence": 2,
        # Propose facts from new agent sessions, with rules and no model (ADR 20).
        "learn_from_sessions": False,
    },
    # Optional local model for nightly jobs (ADR 12). Everything is off by
    # default; a task needs both `enabled` and its own switch.
    "llm": {
        "enabled": False,
        "conflicts": False,
        "facts": False,
        "graph": False,
        "url": "http://127.0.0.1:11434",
        "model": "",
        "think": False,
        "options": {},
        "keep_alive": "5m",
        "timeout": 300,
        "budget_minutes": 60,
        "conflict_similarity": 0.70,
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
    "background": {
        "min_available_mb": 1000,
        "max_memory_pressure": 20,
        "rest": 0.5,
    },
    "backup": {
        "keep": 7,
        # Folder on another disk, such as a mounted NAS share; "" for none.
        "target": "",
    },
    "dashboard": {
        "host": "127.0.0.1",
        "port": 8744,
        "allowed_hosts": [],
        "allowed_logins": [],
        "watch_seconds": 3,
        "max_upload_mb": 2048,
        "browse_roots": ["~"],
    },
    "mcp": {
        "allowed_hosts": [],
    },
    # Public access to the HTTP MCP server, with a login (ADR 19). Off by default.
    "public": {
        "enabled": False,
        "url": "",
        "password_hash": "",
        "redirect_uris": [],
        "access_token_minutes": 15,
        "refresh_token_days": 30,
    },
    # Optional query history (ADR 14): off unless the owner switches it on.
    "history": {
        "enabled": False,
        "days": 30,
        "max_mb": 5,
        "low_score": 0.5,
        "slow_ms": 2000,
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


# True for addresses only this machine can reach. Used by `kos mcp` and
# `kos dashboard`, which must never listen on a LAN or public interface.
def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# Validate the [dashboard] table (ADR 5): a loopback host, a valid port, lists
# of strings for the allowlists and a sensible watch interval.
def _validate_dashboard(section):
    if not isinstance(section, dict):
        raise ConfigError("[dashboard] must be a table")
    host = section.get("host")
    if not isinstance(host, str) or not is_loopback(host):
        raise ConfigError(f"dashboard.host {host!r} must be a loopback address such as 127.0.0.1 (see ADR 5)")
    port = section.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"dashboard.port {port!r} must be an integer between 1 and 65535")
    for key in ("allowed_hosts", "allowed_logins", "browse_roots"):
        value = section.get(key)
        if not isinstance(value, list):
            raise ConfigError(f"dashboard.{key} must be a list of strings")
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"dashboard.{key} must be a list of non-empty strings")
    seconds = section.get("watch_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= 60:
        raise ConfigError(f"dashboard.watch_seconds {seconds!r} must be a number between 1 and 60")
    upload = section.get("max_upload_mb")
    if isinstance(upload, bool) or not isinstance(upload, int) or upload < 1:
        raise ConfigError(f"dashboard.max_upload_mb {upload!r} must be a whole number of megabytes, 1 or more")


# Validate the [memory] switch: a text such as "no" would count as true.
def _validate_memory(section):
    if not isinstance(section, dict):
        raise ConfigError("[memory] must be a table")
    if not isinstance(section.get("learn_from_sessions"), bool):
        raise ConfigError("memory.learn_from_sessions must be true or false")


# Validate the [llm] table (ADR 12). A mistake here would only show at night,
# in a report nobody reads, so it is refused when the file is loaded.
def _validate_llm(section):
    if not isinstance(section, dict):
        raise ConfigError("[llm] must be a table")
    for key in ("enabled", "conflicts", "facts", "graph", "think"):
        if not isinstance(section.get(key), bool):
            raise ConfigError(f"llm.{key} must be true or false")
    for key in ("url", "model", "keep_alive"):
        if not isinstance(section.get(key), str):
            raise ConfigError(f"llm.{key} must be a string")
    if not isinstance(section.get("options"), dict):
        raise ConfigError("llm.options must be a table")
    for key in ("timeout", "budget_minutes"):
        value = section.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"llm.{key} {value!r} must be a number above 0")
    similarity = section.get("conflict_similarity")
    if isinstance(similarity, bool) or not isinstance(similarity, (int, float)) or not 0 <= similarity <= 1:
        raise ConfigError(f"llm.conflict_similarity {similarity!r} must be between 0 and 1")
    if section["enabled"] and not section["model"].strip():
        raise ConfigError("llm.enabled needs llm.model, the name of an installed Ollama model")


# Validate the [background] table (ADR 13): three numbers, none negative. A
# text value would otherwise fail in the middle of a nightly job.
def _validate_background(section):
    if not isinstance(section, dict):
        raise ConfigError("[background] must be a table")
    for key in ("min_available_mb", "max_memory_pressure", "rest"):
        value = section.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
            raise ConfigError(f"background.{key} {value!r} must be a number, 0 or more")


# Validate the [backup] table. The target is not resolved or looked at here:
# every command loads the configuration, and none but the backup should wait
# for a network share that does not answer.
def _validate_backup(section):
    if not isinstance(section, dict):
        raise ConfigError("[backup] must be a table")
    target = section.get("target")
    if not isinstance(target, str):
        raise ConfigError("backup.target must be a folder path")
    if target and not os.path.isabs(os.path.expanduser(os.path.expandvars(target))):
        raise ConfigError(f"backup.target {target!r} must be an absolute path")


# Validate the [history] table (ADR 14); returns an error message or "".
def _history_error(section):
    if not isinstance(section, dict):
        return "[history] must be a table"
    if not isinstance(section.get("enabled"), bool):
        return "history.enabled must be true or false"
    days = section.get("days")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
        return f"history.days {days!r} must be a whole number of days between 1 and 3650"
    size = section.get("max_mb")
    if isinstance(size, bool) or not isinstance(size, (int, float)) or not 0 < size <= 1024:
        return f"history.max_mb {size!r} must be a number of megabytes above 0 and at most 1024"
    low = section.get("low_score")
    if isinstance(low, bool) or not isinstance(low, (int, float)) or not 0 <= low <= 1:
        return f"history.low_score {low!r} must be a number between 0 and 1"
    slow = section.get("slow_ms")
    if isinstance(slow, bool) or not isinstance(slow, (int, float)) or slow <= 0:
        return f"history.slow_ms {slow!r} must be a positive number of milliseconds"
    return ""


# Validate the types of the [public] table (ADR 19). The HTTP server checks
# the rest when it starts, so a half-finished setup stops no other command.
def _validate_public(section):
    if not isinstance(section, dict):
        raise ConfigError("[public] must be a table")
    if not isinstance(section.get("enabled"), bool):
        raise ConfigError("public.enabled must be true or false")
    for key in ("url", "password_hash"):
        if not isinstance(section.get(key), str):
            raise ConfigError(f"public.{key} must be a string")
    uris = section.get("redirect_uris")
    if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
        raise ConfigError("public.redirect_uris must be a list of addresses")
    for key, highest in (("access_token_minutes", 60), ("refresh_token_days", 90)):
        value = section.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= highest:
            raise ConfigError(f"public.{key} {value!r} must be a whole number between 1 and {highest}")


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
    _validate_dashboard(config["dashboard"])
    _validate_memory(config["memory"])
    _validate_llm(config["llm"])
    _validate_background(config["background"])
    _validate_backup(config["backup"])
    _validate_allowed_hosts(config["mcp"]["allowed_hosts"])
    _validate_public(config["public"])
    problem = _history_error(config["history"])
    if problem:
        raise ConfigError(problem)
    data_dir = os.environ.get("KOS_DATA_DIR") or config["data_dir"]
    config["data_dir"] = str(expand_path(data_dir))
    config["config_path"] = str(path)
    return config



# Location of the SQLite database inside the data directory.
def database_path(config):
    return Path(config["data_dir"]) / "kos.db"
