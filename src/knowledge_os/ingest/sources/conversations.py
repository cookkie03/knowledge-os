"""Shared helpers for sources that hold conversations: rendering, JSON Lines reading and session scanning."""

import json
from pathlib import Path

from ...text import iso_from_epoch, preview
from .files import scan_paths

# Session transcripts are append-only logs that can grow large; files above
# this size are skipped unless a source sets its own `max_bytes`.
SESSION_MAX_BYTES = 200 * 1024 * 1024


# Render a conversation as Markdown: a title heading, then one paragraph
# group per message prefixed with the speaker. Messages are separated by blank
# lines, which the chunker uses as cut points.
def render_conversation(title, messages):
    parts = []
    if title:
        parts.append("# " + title)
    for message in messages:
        text = message["text"].strip()
        if not text:
            continue
        speaker = "User" if message["role"] == "user" else "Assistant"
        parts.append(f"**{speaker}:** {text}")
    return "\n\n".join(parts)


# Yield (line_number, line, value) for every non-blank line of a JSON Lines
# file that parses as JSON. Lines are read one at a time so a large transcript
# never sits in memory whole; invalid UTF-8 is replaced and unparsable lines
# (such as a half-written last line) are skipped. When `bad_lines` is a list,
# the numbers of the skipped lines are appended to it.
def iter_json_lines(path, bad_lines=None):
    with open(path, encoding="utf-8", errors="replace") as handle:
        yield from parse_json_lines(handle, bad_lines)


# The same for lines that are already open as text, such as the output of a
# decompressor.
def parse_json_lines(lines, bad_lines=None):
    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            if bad_lines is not None:
                bad_lines.append(number)
            continue
        yield number, line, value


# Scan session transcript files (one .jsonl per session) matching the
# source's `paths` or `default_paths`. The uri is `uri_prefix` plus the file
# stem, which is the client's session id, so a moved file keeps its identity.
def scan_transcripts(source, default_paths, uri_prefix):
    settings = dict(source)
    settings["extensions"] = [".jsonl"]
    settings.setdefault("max_bytes", SESSION_MAX_BYTES)
    refs = scan_paths(source.get("paths") or default_paths, settings)
    for ref in refs:
        ref["uri"] = uri_prefix + Path(ref["path"]).stem
    return refs


# Build the document of one agent session. The title is the project name
# followed by the start of `opening` (the session title or first prompt).
def transcript_document(uri, project, opening, messages, created_at, updated_at, meta):
    title = f"{project}: {preview(opening, 70)}"
    return {
        "uri": uri,
        "title": title,
        "kind": "transcript",
        "text": render_conversation(title, messages),
        "created_at": created_at,
        "updated_at": updated_at,
        "meta": meta,
    }


# Last-update date of a session: its last message timestamp, else the file
# modification time.
def session_updated_at(last_timestamp, ref):
    return last_timestamp or iso_from_epoch(ref["mtime"])
