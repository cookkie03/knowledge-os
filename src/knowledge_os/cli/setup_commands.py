"""Setup commands: `kos init` writes the configuration, `kos doctor` checks the installation."""

import shutil
import urllib.error
import urllib.request
from pathlib import Path

from .. import backups, restore
from ..agents import integrations
from ..config import config_path, database_path, load_config
from ..embedding import EmbeddingError, make_embedder
from ..ingest import index_format
from ..ingest.sources import adapter_for, notion
from ..runtime import attach_sources, open_runtime
from ..store import runs
from ..store.db import get_meta, open_store

CONFIG_TEMPLATE = """\
# Knowledge OS configuration. Every key is optional; see README.md.
# data_dir = "~/.local/share/knowledge-os"

[embedding]
# Frozen by the M0b benchmark: qwen3-embedding 0.6b, 512 Matryoshka dimensions.
url = "http://127.0.0.1:11434"
model = "qwen3-embedding:0.6b"
dimensions = 512

# Indexing waits for free memory and rests between passages.
# [background]
# min_available_mb = 1000
# max_memory_pressure = 20
# rest = 0.5

# Propose facts from what you write to your agents; nothing is stored until you
# accept it with `kos review`.
# [memory]
# learn_from_sessions = true

# A second copy of every backup, on another disk (a mounted NAS share).
# [backup]
# target = "/mnt/nas/knowledge-os"

# One [[sources]] table per source. Types: chatgpt-export, claude-export,
# claude-code, codex, opencode, files, gdrive, jsonl, notion.

# [[sources]]
# name = "chatgpt"
# type = "chatgpt-export"
# path = "~/Downloads/chatgpt-export"        # folder or .zip

# [[sources]]
# name = "agent-memory"
# type = "files"
# paths = ["~/.claude/CLAUDE.md", "~/.claude/projects/*/memory/*.md", "~/.codex/memories/**/*.md"]

# Agent sessions, kept even after the client deletes them.
[[sources]]
name = "claude-code"
type = "claude-code"

# [[sources]]
# name = "codex"
# type = "codex"                              # ~/.codex/sessions

# [[sources]]
# name = "opencode"
# type = "opencode"                           # ~/.local/share/opencode/opencode.db
"""


# Create the configuration file and database.
def cmd_init(args):
    path = config_path()
    if path.exists() and not args.force:
        print(f"configuration already exists: {path}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        print(f"wrote {path}")
    runtime = open_runtime()
    print(f"database: {database_path(runtime['config'])}")
    runtime["db"].close()
    return 0


# Check every dependency and report problems with a fix. Exit status 1 when a
# check fails, so the command can gate scripts and CI.
def cmd_doctor(args):
    problems = 0
    checks = []
    try:
        config = load_config()
        checks.append(("ok", f"configuration {config['config_path']}" + ("" if Path(config["config_path"]).exists() else " (missing: using defaults; run `kos init`)")))
    except Exception as error:
        print(f"FAIL configuration: {error}")
        return 1
    embedder = make_embedder(config)
    if hasattr(embedder, "available_models"):
        try:
            models = embedder.available_models()
            wanted = config["embedding"]["model"]
            if wanted in models or wanted + ":latest" in models:
                checks.append(("ok", f"Ollama reachable, model {wanted} installed"))
            else:
                checks.append(("FAIL", f"model {wanted} missing: run `ollama pull {wanted}`"))
        except EmbeddingError as error:
            checks.append(("FAIL", str(error)))
    file_sources = list(config["sources"])
    totals = None
    try:
        db = open_store(database_path(config))
        attach_sources(config, db)
        if file_sources:
            checks.append(("warn", f"config.toml still lists {len(file_sources)} sources; they now live in the "
                                   "database (ADR 9): delete the [[sources]] tables from the file"))
        totals = runs.totals(db)
        model = get_meta(db, "embedding_model")
        if model and (model != embedder.model or int(get_meta(db, "embedding_dimensions")) != embedder.dimensions):
            checks.append(("FAIL", f"index built with {model}; run `kos reindex`"))
        else:
            checks.append(("ok", f"database {database_path(config)}: {totals['documents']} documents, {totals['chunks']} chunks, {totals['live_facts']} facts"))
        changed = index_format.difference(db, config)
        if changed:
            checks.append(("warn", changed))
        if get_meta(db, "reindex_in_progress"):
            checks.append(("FAIL", "an interrupted reindex was detected: run `kos reindex` again"))
        db.close()
    except Exception as error:
        checks.append(("FAIL", f"database: {error}"))
    checks.extend(_check_backups(config, totals))
    for source in config["sources"]:
        try:
            adapter_for(source)
            status, detail = _check_source(source)
        except Exception as error:
            status, detail = "FAIL", str(error)
        checks.append((status, f"source {source['name']} ({source['type']}): {detail}"))
    installed = integrations.claude_hooks_installed()
    if installed is not None:
        checks.append(("ok" if installed else "warn", "Claude Code hooks " + ("installed" if installed else "not installed: run `kos install claude-code`")))
    installed = integrations.codex_hooks_installed()
    if installed is not None:
        checks.append(("ok" if installed else "warn", "Codex hooks " + ("installed" if installed else "not installed: run `kos install codex`")))
    checks.append(_check_dashboard(config))
    for status, message in checks:
        if status == "FAIL":
            problems += 1
        print(f"{status:4} {message}")
    return 1 if problems else 0


# Whether the newest local backup, and the newest one on `backup.target`, could
# be restored. `live` holds the totals of the live database, None when it
# cannot be read: that is when the backups matter most.
def _check_backups(config, live):
    status, message = backups.check_newest(restore.backups_folder(config), live)
    checks = [(status, f"backup: {message}")]
    try:
        folder = backups.target_folder(config)
    except backups.BackupTargetError as error:
        checks.append(("FAIL", str(error)))
        return checks
    if folder is not None:
        status, message = backups.check_newest(folder, live)
        checks.append((status, f"backup target: {message}"))
    return checks


# Whether the dashboard answers on its configured address. A dashboard that
# is not running is information, not a failure: it is optional (ADR 4).
def _check_dashboard(config):
    host = config["dashboard"]["host"]
    port = config["dashboard"]["port"]
    shown = f"[{host}]" if ":" in host else host
    url = f"http://{shown}:{port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            if response.status == 200:
                return "ok", f"dashboard answers on {url[:-len('/healthz')]}"
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        pass
    return "info", "dashboard not running (optional: systemctl --user enable --now kos-dashboard.service)"


# Lightweight per-source checks (paths exist, tools present, token readable).
def _check_source(source):
    kind = source["type"]
    if kind in ("chatgpt-export", "claude-export", "jsonl"):
        path = Path(source.get("path", "")).expanduser()
        return ("ok", str(path)) if path.exists() else ("FAIL", f"{path} does not exist")
    if kind == "gdrive":
        if shutil.which("rclone") is None:
            return "FAIL", "rclone is not installed"
        return "ok", f"remote {source.get('remote')}"
    if kind == "notion":
        try:
            notion.check_selection(source)
        except notion.NotionError as error:
            return "FAIL", str(error)
        token_file = Path(source.get("token_file") or notion.DEFAULT_TOKEN_FILE).expanduser()
        if source.get("token_env") or token_file.exists():
            return "ok", "token available"
        return "FAIL", f"token file {token_file} missing"
    return "ok", "configured"
