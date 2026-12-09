"""`kos` command-line interface."""

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__, hooks, ingest, integrations, maintenance, memory, store
from .config import config_path, database_path, load_config
from .embedding import EmbeddingError, make_embedder
from .runtime import open_runtime
from .search import search
from .sources import SESSION_TYPES, adapter_for
from .text import now_iso, preview

CONFIG_TEMPLATE = """\
# Knowledge OS configuration. Every key is optional; see README.md.
# data_dir = "~/.local/share/knowledge-os"

[embedding]
# Frozen by the M0b benchmark: qwen3-embedding 0.6b, 512 Matryoshka dimensions.
url = "http://127.0.0.1:11434"
model = "qwen3-embedding:0.6b"
dimensions = 512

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


# Print a value as pretty JSON.
def _print_json(value):
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


# Log lines for long-running commands go to stderr with a timestamp, so
# stdout stays clean for --json output and journald gets readable lines.
def _log(message):
    print(f"{now_iso()} {message}", file=sys.stderr, flush=True)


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
    try:
        db = store.open_store(database_path(config))
        model = store.get_meta(db, "embedding_model")
        if model and (model != embedder.model or int(store.get_meta(db, "embedding_dimensions")) != embedder.dimensions):
            checks.append(("FAIL", f"index built with {model}; run `kos reindex`"))
        else:
            totals = store.totals(db)
            checks.append(("ok", f"database {database_path(config)}: {totals['documents']} documents, {totals['chunks']} chunks, {totals['live_facts']} facts"))
        if store.get_meta(db, "reindex_in_progress"):
            checks.append(("FAIL", "an interrupted reindex was detected: run `kos reindex` again"))
        db.close()
    except Exception as error:
        checks.append(("FAIL", f"database: {error}"))
    for source in config["sources"]:
        try:
            adapter_for(source)
            status, detail = _check_source(source)
        except Exception as error:
            status, detail = "FAIL", str(error)
        checks.append((status, f"source {source['name']} ({source['type']}): {detail}"))
    settings = integrations.claude_settings_path()
    if settings.exists():
        text = settings.read_text(encoding="utf-8")
        installed = " hook session-end" in text and "kos" in text
        checks.append(("ok" if installed else "warn", "Claude Code hooks " + ("installed" if installed else "not installed: run `kos install claude-code`")))
    codex = integrations.codex_config_path()
    if codex.exists():
        installed = integrations.CODEX_BEGIN in codex.read_text(encoding="utf-8")
        checks.append(("ok" if installed else "warn", "Codex hooks " + ("installed" if installed else "not installed: run `kos install codex`")))
    for status, message in checks:
        if status == "FAIL":
            problems += 1
        print(f"{status:4} {message}")
    return 1 if problems else 0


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
        token_file = Path(source.get("token_file") or "~/.config/notion/api_key").expanduser()
        if source.get("token_env") or token_file.exists():
            return "ok", "token available"
        return "FAIL", f"token file {token_file} missing"
    return "ok", "configured"


# Run an ingest pass over the configured sources.
def cmd_ingest(args, runtime):
    results = ingest.run(
        runtime["db"], runtime["embedder"], runtime["config"], names=args.sources or None, log=_log,
        force=args.force, allow_mass_delete=args.allow_mass_delete, limit=args.limit,
    )
    if args.json:
        _print_json(results)
    for stats in results.values():
        if "error" in stats:
            return 1
    return 0


# Index agent sessions without taking the ingest lock. With items: just those
# transcript paths or session URIs; without: every new or changed session of
# every session source (what the capture timer runs).
def cmd_capture(args, runtime):
    config = runtime["config"]
    names = list(args.source or [])
    if not names:
        for source in config["sources"]:
            if source["type"] in SESSION_TYPES and source.get("enabled", True):
                names.append(source["name"])
    if not names:
        _log("capture: no session sources configured")
        return 0
    results = ingest.run(runtime["db"], runtime["embedder"], config, names=names, log=_log,
                         targeted=True, only=args.items or None)
    _log(f"capture {' '.join(args.items) or 'all sessions'}: {results}")
    return 0


# Print database and source status.
def cmd_status(args, runtime):
    summary = store.source_summary(runtime["db"])
    totals = store.totals(runtime["db"])
    if args.json:
        _print_json({"totals": totals, "sources": summary})
        return 0
    print(f"{totals['documents']} documents, {totals['chunks']} chunks ({totals['chunk_links']} links), {totals['live_facts']} live facts")
    configured = []
    for source in runtime["config"]["sources"]:
        configured.append(source["name"])
    names = sorted(set(configured) | set(summary))
    for name in names:
        entry = summary.get(name, {"documents": 0, "chunks": 0, "last_run": None})
        run = entry.get("last_run") or {}
        # Session sources may only ever be filled by captures, which leave
        # the run status alone: documents without a full run read "captured".
        state = run.get("status") or ("captured" if entry["documents"] else "never run")
        when = (run.get("finished_at") or run.get("started_at") or "")[:19]
        error = f"  error: {run['error']}" if run.get("error") else ""
        marker = "" if name in configured else "  (not in config)"
        print(f"  {name:18} {entry['documents']:7} docs {entry['chunks']:8} chunks  {state} {when}{error}{marker}")
    return 0


# Print search hits in ranked order.
def _print_hits(hits):
    for rank, hit in enumerate(hits, start=1):
        origin = hit["sources"][0]
        date = (origin.get("date") or "")[:10]
        more = f" (+{len(hit['sources']) - 1} more sources)" if len(hit["sources"]) > 1 else ""
        print(f"{rank}. [{hit['score']:.3f}] {origin['source']}: {origin['title']} {date} (doc {origin['document_id']}){more}")
        print("   " + preview(hit["text"], 300))


# Search the knowledge base.
def cmd_search(args, runtime):
    hits = search(runtime["db"], runtime["embedder"], runtime["config"], args.query, k=args.k,
                  sources=args.source, kinds=args.kind, since=args.since,
                  mode="keyword" if args.keyword else "semantic", context=args.context)
    facts = [] if args.keyword else memory.recall(runtime["db"], runtime["embedder"], args.query, k=3,
                                                   min_score=runtime["config"]["hooks"]["min_score"])
    if args.json:
        _print_json({"facts": facts, "hits": hits})
        return 0
    for fact in facts:
        print(f"* fact #{fact['id']} [{fact['status']}] {preview(fact['text'], 200)}")
    if not hits:
        print("no results")
    _print_hits(hits)
    return 0


# Print one document by id.
def cmd_show(args, runtime):
    document = store.get_document(runtime["db"], args.document_id)
    if document is None:
        print(f"document {args.document_id} does not exist", file=sys.stderr)
        return 1
    if args.json:
        _print_json(document)
        return 0
    print(f"# {document['title']}\n{document['source']} | {document['uri']} | {document['kind']} | {document['updated_at'] or ''}\n")
    print(document["text"])
    return 0


# Store a durable fact.
def cmd_remember(args, runtime):
    result = memory.remember(runtime["db"], runtime["embedder"], runtime["config"], args.text,
                             category=args.category, scope=args.scope, origin="user",
                             status="candidate" if args.candidate else "active")
    if args.json:
        _print_json(result)
        return 0
    fact = result["fact"]
    print(f"{result['action']} fact #{fact['id']} [{fact['status']}]")
    for similar in result["similar"]:
        print(f"  similar: #{similar['id']} ({similar['score']}) {preview(similar['text'], 120)}")
    return 0


# Recall facts matching a query.
def cmd_recall(args, runtime):
    facts = memory.recall(runtime["db"], runtime["embedder"], args.query, k=args.k, scope=args.scope)
    if args.json:
        _print_json(facts)
        return 0
    for fact in facts:
        print(f"#{fact['id']} [{fact['status']}] ({fact['score']}) {fact['text']}")
    return 0


# List or modify stored facts.
def cmd_facts(args, runtime):
    db = runtime["db"]
    if args.action == "list":
        facts = memory.list_facts(db, status=args.status, category=args.category, limit=args.limit)
        if args.json:
            _print_json(facts)
        else:
            for fact in facts:
                print(f"#{fact['id']} [{fact['status']}] {fact['category']} ({fact['scope']}) {preview(fact['text'], 160)}")
        return 0
    if args.fact_id is None:
        print("this action needs a fact id", file=sys.stderr)
        return 2
    if args.action == "confirm":
        result = memory.confirm(db, args.fact_id)
    elif args.action == "retire":
        result = memory.retire(db, args.fact_id, reason=args.text or "")
    elif args.action == "supersede":
        if not args.text:
            print("supersede needs the replacement text", file=sys.stderr)
            return 2
        result = memory.supersede(db, runtime["embedder"], runtime["config"], args.fact_id, args.text)
    else:
        result = memory.history(db, args.fact_id)
    _print_json(result)
    return 0


# Promote and review candidate facts.
def cmd_dream(args, runtime):
    report = memory.dream(runtime["db"], runtime["config"], runtime["embedder"].dimensions)
    _print_json(report)
    return 0


# Report duplicate documents and chunks.
def cmd_duplicates(args, runtime):
    report = maintenance.duplicates(runtime["db"], runtime["config"], runtime["embedder"].dimensions,
                                    near=args.near, threshold=args.threshold, limit=args.limit)
    if args.json:
        _print_json(report)
        return 0
    print(f"identical documents: {len(report['identical_documents'])} groups")
    for group in report["identical_documents"]:
        names = []
        for document in group["documents"]:
            names.append(f"{document['source']}: {document['title']}")
        print("  - " + " | ".join(names))
    print(f"chunks shared by several documents: {len(report['shared_chunks'])} (showing top)")
    for shared in report["shared_chunks"][:10]:
        print(f"  - {len(shared['documents'])} documents: {preview(shared['text'], 100)}")
    if args.near:
        print(f"near-duplicate chunk pairs (>= {args.threshold}): {len(report['near_duplicates'])}")
        for pair in report["near_duplicates"][:20]:
            print(f"  - {pair['score']}: {pair['documents'][0][:1]} ~ {pair['documents'][1][:1]}")
    return 0


# Create a database backup.
def cmd_backup(args, runtime):
    path = maintenance.backup(runtime["db"], runtime["config"], keep=args.keep)
    print(path)
    return 0


# Re-embed all chunks and facts.
def cmd_reindex(args, runtime):
    result = maintenance.reindex(runtime["db"], runtime["embedder"], runtime["config"], log=_log)
    _print_json(result)
    return 0


# Start the MCP server.
def cmd_mcp(args):
    from .mcp_server import serve

    serve(transport=args.transport, host=args.host, port=args.port, path=args.path)
    return 0


# Run a lifecycle hook event.
def cmd_hook(args):
    return hooks.run_hook(args.event)


# Install client integration and hooks.
def cmd_install(args):
    result = integrations.install(args.client, dry_run=args.dry_run, hooks=not args.no_hooks, context=args.context)
    _print_json(result)
    return 0


# Remove client integration and hooks.
def cmd_uninstall(args):
    _print_json(integrations.uninstall(args.client, dry_run=args.dry_run))
    return 0


# Build the argparse command parser.
def build_parser():
    parser = argparse.ArgumentParser(prog="kos", description="Knowledge OS: local memory and retrieval for agents.")
    parser.add_argument("--version", action="version", version=f"kos {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("init", help="write a configuration template and create the database")
    sub.add_argument("--force", action="store_true", help="overwrite an existing configuration")
    sub.set_defaults(func=cmd_init)

    sub = commands.add_parser("doctor", help="check configuration, Ollama, database, sources and hooks")
    sub.set_defaults(func=cmd_doctor)

    sub = commands.add_parser("ingest", help="index new and changed documents from the sources")
    sub.add_argument("sources", nargs="*", help="source names (default: all enabled sources)")
    sub.add_argument("--force", action="store_true", help="reload documents even if unchanged")
    sub.add_argument("--allow-mass-delete", action="store_true", help="accept deleting most of a source")
    sub.add_argument("--limit", type=int, help="load at most N documents per source (no deletions)")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_ingest)

    sub = commands.add_parser("capture", help="index new agent sessions (session-end hooks and the capture timer)")
    sub.add_argument("items", nargs="*", help="transcript paths or session URIs (default: every changed session)")
    sub.add_argument("--source", action="append", help="session source to capture from (repeatable)")
    sub.set_defaults(func=cmd_capture)

    sub = commands.add_parser("status", help="show sources, counts and last runs")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_status)

    sub = commands.add_parser("search", help="search the knowledge base")
    sub.add_argument("query")
    sub.add_argument("-k", type=int, default=8)
    sub.add_argument("--source", action="append", help="restrict to a source (repeatable)")
    sub.add_argument("--kind", action="append", help="restrict to a document kind (repeatable)")
    sub.add_argument("--since", help="only documents updated on or after this ISO date")
    sub.add_argument("--keyword", action="store_true", help="exact keyword search (BM25)")
    sub.add_argument("--context", type=int, default=0, help="attach N neighbouring chunks")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_search)

    sub = commands.add_parser("show", help="print a whole document")
    sub.add_argument("document_id", type=int)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_show)

    sub = commands.add_parser("remember", help="store a fact")
    sub.add_argument("text")
    sub.add_argument("--category", default="general")
    sub.add_argument("--scope", default="global", help="'global' or a project path")
    sub.add_argument("--candidate", action="store_true", help="store as unconfirmed")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_remember)

    sub = commands.add_parser("recall", help="find facts relevant to a query")
    sub.add_argument("query")
    sub.add_argument("-k", type=int, default=5)
    sub.add_argument("--scope")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_recall)

    sub = commands.add_parser("facts", help="list facts or change their status")
    sub.add_argument("action", choices=["list", "confirm", "retire", "supersede", "history"], nargs="?", default="list")
    sub.add_argument("fact_id", type=int, nargs="?")
    sub.add_argument("text", nargs="?", help="replacement text (supersede) or reason (retire)")
    sub.add_argument("--status", choices=["candidate", "active", "superseded", "retired"])
    sub.add_argument("--category")
    sub.add_argument("--limit", type=int, default=100)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_facts)

    sub = commands.add_parser("dream", help="consolidate memory: promote confirmed candidates, report similar facts")
    sub.set_defaults(func=cmd_dream)

    sub = commands.add_parser("duplicates", help="report duplicated information across sources")
    sub.add_argument("--near", action="store_true", help="also report near-duplicate chunks (slow)")
    sub.add_argument("--threshold", type=float, default=0.95)
    sub.add_argument("--limit", type=int, default=50)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_duplicates)

    sub = commands.add_parser("backup", help="write a consistent copy of the database")
    sub.add_argument("--keep", type=int, help="number of backups to keep")
    sub.set_defaults(func=cmd_backup)

    sub = commands.add_parser("reindex", help="re-embed everything after changing the embedding model")
    sub.set_defaults(func=cmd_reindex)

    sub = commands.add_parser("mcp", help="run the MCP server")
    sub.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    sub.add_argument("--host", default="127.0.0.1")
    sub.add_argument("--port", type=int, default=8743)
    sub.add_argument("--path", default="/mcp")
    sub.set_defaults(func=cmd_mcp)

    sub = commands.add_parser("hook", help="handle a Claude Code or Codex hook event (reads JSON on stdin)")
    sub.add_argument("event", choices=["session-start", "prompt", "session-end"])
    sub.set_defaults(func=cmd_hook)

    sub = commands.add_parser("install", help="register the MCP server (and hooks) with a client")
    sub.add_argument("client", choices=["claude-code", "codex"])
    sub.add_argument("--no-hooks", action="store_true", help="register the MCP server only")
    sub.add_argument("--context", action="store_true",
                     help="also inject knowledge into sessions (SessionStart and UserPromptSubmit hooks)")
    sub.add_argument("--dry-run", action="store_true")
    sub.set_defaults(func=cmd_install)

    sub = commands.add_parser("uninstall", help="remove the MCP server (and hooks) from a client")
    sub.add_argument("client", choices=["claude-code", "codex"])
    sub.add_argument("--dry-run", action="store_true")
    sub.set_defaults(func=cmd_uninstall)
    return parser


# Commands that manage their own setup instead of receiving the shared runtime:
# init and doctor must work before a configuration exists, the MCP server and
# hooks open their own, and install/uninstall never touch the database.
STANDALONE = {cmd_init, cmd_doctor, cmd_mcp, cmd_hook, cmd_install, cmd_uninstall}


# Run one command. Every other command gets an open runtime, and its database
# connection is closed even when the command fails.
def _dispatch(args):
    if args.func in STANDALONE:
        return args.func(args)
    runtime = open_runtime()
    try:
        return args.func(args, runtime)
    finally:
        runtime["db"].close()


# Run the CLI. Expected failures (bad configuration, unreachable Ollama, a
# refused mass deletion) print one clear line instead of a traceback.
def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return _dispatch(args) or 0
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except (ingest.IngestError, EmbeddingError, store.StoreError, memory.FactError,
            integrations.IntegrationError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
