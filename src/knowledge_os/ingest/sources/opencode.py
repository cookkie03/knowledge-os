"""OpenCode sessions, read from OpenCode's own SQLite database.

OpenCode 2.x keeps every session in ``~/.local/share/opencode/opencode.db``
(tables ``session_v2`` and ``session_message``). The database is opened
read-only, so a running OpenCode is never disturbed. Only top-level sessions
are indexed (sub-agent sessions have a parent), and only the conversation:
the user's prompts and the text parts of the assistant's replies, without
reasoning, tool calls or synthetic messages. Reply text lives in
``session_part`` (older rows inline it in the message's ``content``).

Configuration keys:
- ``path``: the database (default ``~/.local/share/opencode/opencode.db``);
- ``min_messages``: sessions with fewer visible messages are skipped
  (default 2).
"""

import json
import os
import sqlite3

from ...config import expand_path
from ...text import iso_from_epoch
from .conversations import transcript_document
from .errors import SourceAbsent

DEFAULT_PATH = "~/.local/share/opencode/opencode.db"


# Open the OpenCode database read-only; a missing file is an error, not an
# empty source, so a moved database cannot look like "every session deleted".
# A missing folder means OpenCode was never used by this account.
def _connect(source):
    path = expand_path(source.get("path") or DEFAULT_PATH)
    if not path.parent.exists():
        raise SourceAbsent(f"OpenCode is not installed here: {path.parent} does not exist")
    if not path.exists():
        raise FileNotFoundError(f"OpenCode database not found: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)


# List top-level sessions; the fingerprint is OpenCode's own update time.
def scan(source, config):
    db = _connect(source)
    try:
        rows = db.execute("SELECT id, time_updated FROM session_v2 WHERE parent_id IS NULL ORDER BY time_created").fetchall()
    finally:
        db.close()
    refs = []
    for session_id, updated in rows:
        refs.append({"uri": "opencode:" + session_id, "id": session_id, "fingerprint": str(updated)})
    return refs


# Visible text of one stored message, or "". `parts` are the text parts
# stored for it in session_part.
def _text(kind, data, parts):
    if kind == "user":
        return (data.get("text") or "").strip()
    pieces = list(parts)
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
            pieces.append(block["text"])
    return "\n".join(pieces).strip()


# Load one OpenCode session.
def load(source, ref):
    db = _connect(source)
    try:
        session = db.execute(
            "SELECT directory, title, time_created, time_updated FROM session_v2 WHERE id = ?", (ref["id"],)
        ).fetchone()
        if session is None:
            return None
        rows = db.execute(
            "SELECT id, type, data FROM session_message WHERE session_id = ? AND type IN ('user', 'assistant') ORDER BY seq",
            (ref["id"],),
        ).fetchall()
        part_rows = db.execute(
            "SELECT message_id, data FROM session_part WHERE session_id = ? AND type = 'text' ORDER BY message_id, ordinal",
            (ref["id"],),
        ).fetchall()
    finally:
        db.close()
    directory, stored_title, created, updated = session
    parts = {}
    for message_id, raw in part_rows:
        try:
            text = json.loads(raw).get("text")
        except json.JSONDecodeError:
            continue
        if text:
            parts.setdefault(message_id, []).append(text)
    messages = []
    for message_id, kind, raw in rows:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        text = _text(kind, data, parts.get(message_id, []))
        if text:
            messages.append({"role": kind, "text": text})
    if len(messages) < int(source.get("min_messages", 2)):
        return None
    project = os.path.basename(directory) if directory else "opencode"
    return transcript_document(ref["uri"], project, stored_title or messages[0]["text"], messages,
                               iso_from_epoch(created / 1000), iso_from_epoch(updated / 1000),
                               {"cwd": directory, "messages": len(messages), "client": "opencode"})
