"""Argument parser of the kos command: every subcommand, its options and its handler."""

import argparse

from .. import __version__
from ..review import CLI_RESOLUTIONS
from ..store import proposals
from . import commands
from .page_commands import cmd_pages
from .review_commands import cmd_review
from .setup_commands import cmd_doctor, cmd_init


# Build the argparse command parser.
def build_parser():
    parser = argparse.ArgumentParser(prog="kos", description="Knowledge OS: local memory and retrieval for agents.")
    parser.add_argument("--version", action="version", version=f"kos {__version__}")
    subcommands = parser.add_subparsers(dest="command", required=True)

    sub = subcommands.add_parser("init", help="write a configuration template and create the database")
    sub.add_argument("--force", action="store_true", help="overwrite an existing configuration")
    sub.set_defaults(func=cmd_init)

    sub = subcommands.add_parser("doctor", help="check configuration, Ollama, database, sources and hooks")
    sub.set_defaults(func=cmd_doctor)

    sub = subcommands.add_parser("ingest", help="index new and changed documents from the sources")
    sub.add_argument("sources", nargs="*", help="source names (default: all enabled sources)")
    sub.add_argument("--force", action="store_true", help="reload documents even if unchanged")
    sub.add_argument("--allow-mass-delete", action="store_true", help="accept deleting most of a source")
    sub.add_argument("--limit", type=int, help="load at most N documents per source (no deletions)")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_ingest)

    sub = subcommands.add_parser("capture", help="index new agent sessions (session-end hooks and the capture timer)")
    sub.add_argument("items", nargs="*", help="transcript paths or session URIs (default: every changed session)")
    sub.add_argument("--source", action="append", help="session source to capture from (repeatable)")
    sub.set_defaults(func=commands.cmd_capture)

    sub = subcommands.add_parser("status", help="show sources, counts and last runs")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_status)

    sub = subcommands.add_parser("search", help="search the knowledge base")
    sub.add_argument("query")
    sub.add_argument("-k", type=int, help="number of hits (default: search.default_k from the configuration)")
    sub.add_argument("--source", action="append", help="restrict to a source (repeatable)")
    sub.add_argument("--kind", action="append", help="restrict to a document kind (repeatable)")
    sub.add_argument("--since", help="only documents updated on or after this ISO date")
    sub.add_argument("--keyword", action="store_true", help="exact keyword search (BM25)")
    sub.add_argument("--context", type=int, default=0, help="attach N neighbouring chunks")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_search)

    sub = subcommands.add_parser("show", help="print a whole document")
    sub.add_argument("document_id", type=int)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_show)

    sub = subcommands.add_parser("remember", help="store a fact")
    sub.add_argument("text")
    sub.add_argument("--category", default="general")
    sub.add_argument("--scope", default="global", help="'global' or a project path")
    sub.add_argument("--candidate", action="store_true", help="store as unconfirmed")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_remember)

    sub = subcommands.add_parser("recall", help="find facts relevant to a query")
    sub.add_argument("query")
    sub.add_argument("-k", type=int, default=5)
    sub.add_argument("--scope")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_recall)

    sub = subcommands.add_parser("facts", help="list facts or change their status")
    sub.add_argument("action", choices=["list", "confirm", "retire", "supersede", "history"], nargs="?", default="list")
    sub.add_argument("fact_id", type=int, nargs="?")
    sub.add_argument("text", nargs="?", help="replacement text (supersede) or reason (retire)")
    sub.add_argument("--status", choices=["candidate", "active", "superseded", "retired"])
    sub.add_argument("--at", metavar="DATE", help="list: what was believed at the end of that day, YYYY-MM-DD")
    sub.add_argument("--category")
    sub.add_argument("--limit", type=int, default=100)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_facts)

    sub = subcommands.add_parser("pages", help="show what is known about you or a project, with its sources")
    sub.add_argument("scope", nargs="?", help="'global' or a project path (default: list the pages)")
    sub.add_argument("--at", metavar="DATE", help="as known at the end of that day, YYYY-MM-DD")
    sub.add_argument("--since", metavar="DATE", help="also list what changed after that day, YYYY-MM-DD")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_pages)

    sub = subcommands.add_parser("dream", help="consolidate memory: promote confirmed candidates, find conflicting facts")
    sub.set_defaults(func=commands.cmd_dream)

    sub = subcommands.add_parser("review", help="decide on proposed changes to memory (conflicts, duplicates)")
    sub.add_argument("action", choices=["list", "show", "accept", "reject"], nargs="?", default="list")
    sub.add_argument("proposal_id", type=int, nargs="?")
    sub.add_argument("--resolution", choices=CLI_RESOLUTIONS, help="accept: what to do (default: the suggestion)")
    sub.add_argument("--date", help="accept: the day the change happened, YYYY-MM-DD")
    sub.add_argument("--reason", default="", help="reject: why, kept in the history")
    sub.add_argument("--status", choices=list(proposals.STATUSES) + ["all"], default=proposals.OPEN,
                     help="list: which proposals (default: open)")
    sub.add_argument("--limit", type=int, default=50)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=cmd_review)

    sub = subcommands.add_parser("duplicates", help="report duplicated information across sources")
    sub.add_argument("--near", action="store_true", help="also report near-duplicate chunks (slow)")
    sub.add_argument("--threshold", type=float, default=0.95)
    sub.add_argument("--limit", type=int, default=50)
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(func=commands.cmd_duplicates)

    sub = subcommands.add_parser("backup", help="write a consistent copy of the database")
    sub.add_argument("--keep", type=int, help="number of backups to keep (0 keeps all; default: backup.keep)")
    sub.set_defaults(func=commands.cmd_backup)

    sub = subcommands.add_parser("restore", help="replace the database with a backup (a safety copy is taken first)")
    sub.add_argument("backup", help="file name inside <data_dir>/backups, as `kos backup` printed it")
    sub.add_argument("--yes", action="store_true", help="really restore (without it, only show what would happen)")
    sub.set_defaults(func=commands.cmd_restore)

    sub = subcommands.add_parser("reindex", help="re-embed everything after changing the embedding model")
    sub.set_defaults(func=commands.cmd_reindex)

    sub = subcommands.add_parser("mcp", help="run the MCP server")
    sub.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    sub.add_argument("--host", default="127.0.0.1")
    sub.add_argument("--port", type=int, default=8743)
    sub.add_argument("--path", default="/mcp")
    sub.set_defaults(func=commands.cmd_mcp)

    sub = subcommands.add_parser("dashboard", help="run the browser dashboard on a loopback address (ADR 4 and 5)")
    sub.add_argument("--host", default=None, help="loopback address to bind (default from [dashboard] host)")
    sub.add_argument("--port", type=int, default=None, help="port (default from [dashboard] port, 8744)")
    sub.set_defaults(func=commands.cmd_dashboard)

    sub = subcommands.add_parser("hook", help="handle a Claude Code or Codex hook event (reads JSON on stdin)")
    sub.add_argument("event", choices=["session-start", "prompt", "session-end"])
    sub.set_defaults(func=commands.cmd_hook)

    sub = subcommands.add_parser("install", help="register the MCP server (and hooks) with a client")
    sub.add_argument("client", choices=["claude-code", "codex"])
    sub.add_argument("--no-hooks", action="store_true", help="register the MCP server only")
    sub.add_argument("--context", action="store_true",
                     help="also inject knowledge into sessions (SessionStart and UserPromptSubmit hooks)")
    sub.add_argument("--dry-run", action="store_true")
    sub.set_defaults(func=commands.cmd_install)

    sub = subcommands.add_parser("uninstall", help="remove the MCP server (and hooks) from a client")
    sub.add_argument("client", choices=["claude-code", "codex"])
    sub.add_argument("--dry-run", action="store_true")
    sub.set_defaults(func=commands.cmd_uninstall)
    return parser
