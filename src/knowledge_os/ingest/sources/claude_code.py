"""Claude Code session transcripts (``~/.claude/projects/*/*.jsonl``).

Each transcript is a JSON Lines log of one session. Only the conversation is
indexed: user prompts and the assistant's text replies. Tool calls, tool
results, thinking blocks, sidechains (sub-agents) and meta lines are skipped:
they are bulky, mostly machine output, and already reflected in the replies.

Configuration keys:
- ``paths``: glob patterns of transcript files (default
  ``["~/.claude/projects/*/*.jsonl"]``);
- ``min_messages``: sessions with fewer visible messages are skipped
  (default 2).
"""

import os
from pathlib import Path

from .conversations import iter_json_lines, scan_transcripts, session_updated_at, transcript_document

DEFAULT_PATHS = ["~/.claude/projects/*/*.jsonl"]
_SYSTEM_PREFIXES = ("<command-", "<local-command", "<system-reminder", "Caveat:", "<bash-", "<task-notification")


# Visible text of one transcript line, or "" for anything that is not a
# human-readable prompt or reply.
def _text(entry):
    if entry.get("isSidechain") or entry.get("isMeta"):
        return ""
    message = entry.get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        text = content
    else:
        pieces = []
        for block in content or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                pieces.append(block["text"])
        text = "\n".join(pieces)
    text = text.strip()
    if text.startswith(_SYSTEM_PREFIXES):
        return ""
    return text


# Parse a transcript file into (messages, first_timestamp, last_timestamp, cwd).
def parse_transcript(path):
    messages = []
    first = None
    last = None
    cwd = None
    for _number, _line, entry in iter_json_lines(path):
        if not isinstance(entry, dict) or entry.get("type") not in ("user", "assistant"):
            continue
        stamp = entry.get("timestamp")
        if stamp:
            first = first or stamp
            last = stamp
        cwd = cwd or entry.get("cwd")
        text = _text(entry)
        if text:
            messages.append({"role": entry["type"], "text": text})
    return messages, first, last, cwd


# Scan Claude Code transcript files.
def scan(source, config):
    return scan_transcripts(source, DEFAULT_PATHS, "claude-code:")


# Load one Claude Code transcript.
def load(source, ref):
    messages, first, last, cwd = parse_transcript(ref["path"])
    if len(messages) < int(source.get("min_messages", 2)):
        return None
    project = os.path.basename(cwd) if cwd else Path(ref["path"]).parent.name
    return transcript_document(ref["uri"], project, messages[0]["text"], messages, first,
                               session_updated_at(last, ref), {"cwd": cwd, "messages": len(messages)})
