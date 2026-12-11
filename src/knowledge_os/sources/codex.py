"""Codex session transcripts (``~/.codex/sessions/**/rollout-*.jsonl``).

Each rollout file is a JSON Lines log of one Codex thread. Only the
conversation is indexed: the user's prompts and the assistant's text replies.
Skipped: tool calls and outputs, reasoning, developer messages, and the
context Codex injects as user messages (``<environment_context>``, AGENTS.md
instructions, goal reminders), which all start with a tag or a fixed header.
Threads Codex starts for itself (guardian reviews and other sub-agents) are
skipped whole: they are machine-to-machine traffic, not the user's chats.

Configuration keys:
- ``paths``: glob patterns of rollout files (default
  ``["~/.codex/sessions/**/rollout-*.jsonl"]``);
- ``min_messages``: threads with fewer visible messages are skipped
  (default 2).
"""

import os

from .conversations import iter_json_lines, scan_transcripts, session_updated_at, transcript_document

DEFAULT_PATHS = ["~/.codex/sessions/**/rollout-*.jsonl"]
_INJECTED_PREFIXES = ("<", "# AGENTS.md instructions")


# Visible text of one `response_item` message, or "" for injected context.
def _text(payload):
    pieces = []
    for block in payload.get("content") or []:
        if isinstance(block, dict) and block.get("type") in ("input_text", "output_text") and block.get("text"):
            pieces.append(block["text"])
    text = "\n".join(pieces).strip()
    if payload.get("role") == "user" and text.startswith(_INJECTED_PREFIXES):
        return ""
    return text


# Whether a session_meta payload describes a thread Codex started itself.
def _is_subagent(meta):
    source = meta.get("source")
    if isinstance(source, dict) and "subagent" in source:
        return True
    return meta.get("thread_source") not in (None, "user")


# Parse a rollout into (messages, first_timestamp, last_timestamp, cwd);
# messages is None for a sub-agent thread.
def parse_rollout(path):
    messages = []
    first = None
    last = None
    cwd = None
    for _number, _line, entry in iter_json_lines(path):
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") or {}
        if entry.get("type") == "session_meta":
            if _is_subagent(payload):
                return None, None, None, None
            cwd = cwd or payload.get("cwd")
            continue
        if entry.get("type") != "response_item" or payload.get("type") != "message":
            continue
        if payload.get("role") not in ("user", "assistant"):
            continue
        stamp = entry.get("timestamp")
        if stamp:
            first = first or stamp
            last = stamp
        text = _text(payload)
        if text:
            messages.append({"role": payload["role"], "text": text})
    return messages, first, last, cwd


# Scan Codex rollout files.
def scan(source, config):
    return scan_transcripts(source, DEFAULT_PATHS, "codex:")


# Load one Codex thread.
def load(source, ref):
    messages, first, last, cwd = parse_rollout(ref["path"])
    if messages is None or len(messages) < int(source.get("min_messages", 2)):
        return None
    project = os.path.basename(cwd) if cwd else "codex"
    return transcript_document(ref["uri"], project, messages[0]["text"], messages, first,
                               session_updated_at(last, ref),
                               {"cwd": cwd, "messages": len(messages), "client": "codex"})
