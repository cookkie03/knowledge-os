"""Codex session transcripts (``~/.codex/sessions/**/rollout-*.jsonl``).

Each rollout file is a JSON Lines log of one Codex thread. Only the
conversation is indexed: the user's prompts and the assistant's text replies.
Skipped: tool calls and outputs, reasoning, developer messages, and the
context Codex injects as user messages (``<environment_context>``, AGENTS.md
instructions, goal reminders), which all start with a tag or a fixed header.
Threads Codex starts for itself (guardian reviews and other sub-agents) are
skipped whole: they are machine-to-machine traffic, not the user's chats.

Codex compresses older rollouts in place, to ``rollout-*.jsonl.zst``. They are
read through the ``zstd`` program and keep the uri of the original file, so a
thread is the same document before and after.

Configuration keys:
- ``paths``: glob patterns of rollout files (default
  ``["~/.codex/sessions/**/rollout-*.jsonl"]``); the compressed files next to
  the matching ones are included;
- ``min_messages``: threads with fewer visible messages are skipped
  (default 2).
"""

import io
import os
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

from .conversations import (
    SESSION_MAX_BYTES,
    iter_json_lines,
    parse_json_lines,
    scan_transcripts,
    session_updated_at,
    transcript_document,
)
from .files import scan_paths

DEFAULT_PATHS = ["~/.codex/sessions/**/rollout-*.jsonl"]
COMPRESSED = ".jsonl.zst"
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


# Yield the JSON lines of a compressed rollout, decompressed as they are read.
# Raises ValueError when the file is damaged, so a truncated thread never
# replaces a complete one. When the reader stops early, zstd is stopped too.
def _iter_compressed(path):
    process = subprocess.Popen(["zstd", "-dcq", "--", str(path)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        yield from parse_json_lines(io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace"))
        if process.wait() != 0:
            raise ValueError("the compressed rollout is damaged or unreadable")
    finally:
        process.kill()  # does nothing when it has already ended
        process.stdout.close()
        process.wait()


# Yield (line_number, line, value) of a rollout, compressed or not.
def _iter_rollout(path):
    if str(path).endswith(COMPRESSED):
        return _iter_compressed(path)
    return iter_json_lines(path)


# Parse a rollout into (messages, first_timestamp, last_timestamp, cwd);
# messages is None for a sub-agent thread.
def parse_rollout(path):
    messages = []
    first = None
    last = None
    cwd = None
    with closing(_iter_rollout(path)) as lines:
        for _number, _line, entry in lines:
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


# Scan Codex rollout files. When a thread exists both plain and compressed
# (Codex is compressing it now), the plain file is used. Without the zstd
# program the compressed ones are reported as one problem, not one each.
def scan(source, config):
    refs = scan_transcripts(source, DEFAULT_PATHS, "codex:")
    seen = set()
    for ref in refs:
        seen.add(ref["uri"])
    compressed = []
    for ref in _scan_compressed(source):
        if ref["uri"] not in seen:
            compressed.append(ref)
    if compressed and shutil.which("zstd") is None:
        return refs + [{"problem": f"{len(compressed)} compressed rollouts need the zstd program: install it"}]
    return refs + compressed


# The compressed rollouts beside the files the source's patterns select.
def _scan_compressed(source):
    paths = []
    for pattern in source.get("paths") or DEFAULT_PATHS:
        pattern = str(pattern)
        paths.append(pattern + ".zst" if pattern.endswith(".jsonl") else pattern)
    settings = dict(source)
    settings["extensions"] = [".zst"]
    settings.setdefault("max_bytes", SESSION_MAX_BYTES)
    refs = []
    for ref in scan_paths(paths, settings):
        name = Path(ref["path"]).name
        if name.endswith(COMPRESSED):
            ref["uri"] = "codex:" + name[:-len(COMPRESSED)]
            refs.append(ref)
    return refs


# Load one Codex thread.
def load(source, ref):
    messages, first, last, cwd = parse_rollout(ref["path"])
    if messages is None or len(messages) < int(source.get("min_messages", 2)):
        return None
    project = os.path.basename(cwd) if cwd else "codex"
    return transcript_document(ref["uri"], project, messages[0]["text"], messages, first,
                               session_updated_at(last, ref),
                               {"cwd": cwd, "messages": len(messages), "client": "codex"})
