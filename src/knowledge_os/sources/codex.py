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

import json
import os
from pathlib import Path

from ..text import iso_from_epoch, preview
from .exports import render_conversation
from .files import scan_paths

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
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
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
    patterns = source.get("paths") or DEFAULT_PATHS
    settings = dict(source)
    settings["extensions"] = [".jsonl"]
    settings.setdefault("max_bytes", 200 * 1024 * 1024)
    refs = scan_paths(patterns, settings)
    for ref in refs:
        ref["uri"] = "codex:" + Path(ref["path"]).stem
    return refs


# Load one Codex thread.
def load(source, ref):
    messages, first, last, cwd = parse_rollout(ref["path"])
    if messages is None or len(messages) < int(source.get("min_messages", 2)):
        return None
    project = os.path.basename(cwd) if cwd else "codex"
    title = f"{project}: {preview(messages[0]['text'], 70)}"
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": "transcript",
        "text": render_conversation(title, messages),
        "created_at": first,
        "updated_at": last or iso_from_epoch(ref["mtime"]),
        "meta": {"cwd": cwd, "messages": len(messages), "client": "codex"},
    }
