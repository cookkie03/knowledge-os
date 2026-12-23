"""Audit log of the public server (ADR 19): who connected and which tool wrote.

Two files in the data directory, one JSON object per line, mode 0600:

- `public-audit.log`: approvals, revocations and every write. Only approved
  clients can add lines, and it is never rotated, so a client cannot push out
  the trace of what it did.
- `public-login.log`: refused logins. Strangers can add lines, so it is
  rotated like the other logs.

Never recorded: tokens, passwords, tool arguments, fact text, error messages.
"""

import datetime
import json
import os
from pathlib import Path

from mcp.server.auth.middleware.auth_context import get_access_token

from ...logfiles import rotate

AUDIT_NAME = "public-audit.log"
LOGIN_NAME = "public-login.log"


class Audit:
    """Appends to the two files."""

    def __init__(self, data_dir):
        self.folder = Path(data_dir)

    # Append one line. JSON escaping keeps a client's chosen name on its line.
    def _append(self, name, event, fields):
        self.folder.mkdir(parents=True, exist_ok=True)
        entry = {"at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"), "event": event, **fields}
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        descriptor = os.open(self.folder / name, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, (json.dumps(entry) + "\n").encode("utf-8"))
        finally:
            os.close(descriptor)

    def record(self, event, **fields):
        self._append(AUDIT_NAME, event, fields)

    def refused_login(self, reason, address):
        rotate(self.folder / LOGIN_NAME)
        self._append(LOGIN_NAME, "login_refused", {"reason": reason, "address": address})

    # Run a write tool between two lines. The first is written before anything
    # changes and its failure stops the tool: no write without a trace.
    def write(self, tool, action, work):
        token = get_access_token()
        fields = {"tool": tool, "action": action, "client_id": token.client_id if token else None}
        self.record("write_started", **fields)
        try:
            result = work()
        except Exception as error:
            self.record("write_failed", error=type(error).__name__, **fields)
            raise
        # `remember` and `supersede` nest the fact; `confirm` and `retire` return it.
        fact = result.get("fact") or result
        try:
            self.record("write_done", fact_id=fact.get("id"), **fields)
        except OSError:
            pass  # the write happened and "write_started" says so; reporting a failure would cause a retry
        return result
