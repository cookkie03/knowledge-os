"""`kos` command-line interface: parse arguments, open the runtime and run one command."""

import sys

from .. import memory
from ..agents import integrations
from ..embedding import EmbeddingError
from ..ingest import pipeline
from ..runtime import open_runtime
from ..store.db import StoreError
from . import commands
from .parser import build_parser
from .setup_commands import cmd_doctor, cmd_init

# Commands that manage their own setup instead of receiving the shared runtime:
# init and doctor must work before a configuration exists, the MCP server and
# hooks and the dashboard open their own, and install/uninstall never touch the database.
STANDALONE = {cmd_init, cmd_doctor, commands.cmd_mcp, commands.cmd_dashboard, commands.cmd_hook,
              commands.cmd_install, commands.cmd_uninstall}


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
    except (pipeline.IngestError, EmbeddingError, StoreError, memory.FactError,
            integrations.IntegrationError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
