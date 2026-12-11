"""Output helpers shared by the kos commands: JSON on stdout, timestamped log lines on stderr."""

import json
import sys

from ..text import now_iso


# Print a value as pretty JSON.
def print_json(value):
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


# Log lines for long-running commands go to stderr with a timestamp, so
# stdout stays clean for --json output and journald gets readable lines.
def log(message):
    print(f"{now_iso()} {message}", file=sys.stderr, flush=True)
