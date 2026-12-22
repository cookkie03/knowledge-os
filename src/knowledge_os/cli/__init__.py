"""`kos` command-line interface: parse arguments, open the runtime and run one command."""

import sys

from .. import background, memory
from ..agents import integrations
from ..backups import BackupTargetError
from ..embedding import EmbeddingError
from ..ingest import pipeline
from ..jobrun import origin, tracked
from ..restore import RestoreError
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


# Long commands recorded in the jobs table (ADR 7), by the job kind they record.
JOB_COMMANDS = {commands.cmd_ingest: "ingest", commands.cmd_capture: "capture",
                commands.cmd_reindex: "reindex", commands.cmd_dream: "dream",
                commands.cmd_backup: "backup", commands.cmd_restore: "restore"}

# Job kinds that wait for room and rest between units of work (ADR 13).
BACKGROUND_KINDS = ("ingest", "capture", "reindex", "dream")
# A capture started by a session-end hook gives up after this many seconds:
# one starts per session, and many waiting processes would use up the very
# memory they wait for. The capture timer picks up what it leaves.
HOOK_MAX_WAIT = 600
# Exit status of postponed work (EX_TEMPFAIL: try again later).
POSTPONED_STATUS = 75


# Run one command. Every other command gets an open runtime, and its database
# connection is closed even when the command fails. A long command runs as a
# recorded job; `argv` (without the command name) is kept so it can be retried.
def _dispatch(args, argv):
    if args.func in STANDALONE:
        return args.func(args)
    runtime = open_runtime()
    try:
        kind = JOB_COMMANDS.get(args.func)
        if kind == "restore" and not args.yes:
            kind = None  # only a preview: nothing runs, so nothing to record
        if kind is None:
            return args.func(args, runtime)
        with tracked(runtime["db"], kind, argv[1:]) as job:
            args.job = job
            if kind in BACKGROUND_KINDS:
                _use_background(runtime, job)
            status = args.func(args, runtime)
            if status:
                raise JobFailed(f"kos {kind} ended with exit status {status}", status)
            return status
    except JobFailed as failure:
        return failure.status
    finally:
        if "background" in runtime:
            runtime["background"].close()
        runtime["db"].close()


# Make the heavy work of this command wait for room and show it in its job.
def _use_background(runtime, job):
    started_by = origin()
    if started_by != "cli":
        background.lower_priority()
    max_wait = HOOK_MAX_WAIT if started_by == "hook" else None
    runtime["background"] = background.Background(runtime["config"], report=job.waiting, max_wait=max_wait)
    runtime["embedder"].background = runtime["background"]


class JobFailed(Exception):
    """A job command returned a non-zero status; the job row ends as failed."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


# Run the CLI. Expected failures (bad configuration, unreachable Ollama, a
# refused mass deletion) print one clear line instead of a traceback.
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    try:
        return _dispatch(args, argv) or 0
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except background.Postponed as error:
        print(f"postponed: {error}", file=sys.stderr)
        return POSTPONED_STATUS
    except (pipeline.IngestError, EmbeddingError, StoreError, memory.FactError,
            integrations.IntegrationError, RestoreError, BackupTargetError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
