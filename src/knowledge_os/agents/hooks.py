"""Claude Code and Codex hook handlers (both accept the same JSON on stdin and stdout).

The hooks exist first of all to save sessions: ``session-end`` indexes the
finished transcript. The two context hooks are optional (``kos install
<client> --context``). Three events are handled (``kos hook <event>``, JSON on
stdin):

- ``session-start``: injects a short note that the knowledge base exists and
  lists the active facts that apply to the session's project. No embedding
  call, so it adds no noticeable latency;
- ``prompt`` (UserPromptSubmit): embeds the prompt and injects the few facts
  and passages that clear a similarity threshold. Irrelevant context is worse
  than none, so the threshold is deliberately strict;
- ``session-end``: starts a detached ``kos capture <transcript>`` that
  indexes the session transcript, then returns immediately (Codex allows a
  session-end hook three seconds at most).

Hooks must never break the agent: every handler fails open. Errors are
appended to ``<data_dir>/hooks.log`` and the hook exits 0 with no output.
"""

import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .. import memory
from ..config import DEFAULTS, expand_path, load_config
from ..embedding import EmbeddingError
from ..ingest.sources import SESSION_TYPES
from ..logfiles import rotate
from ..runtime import open_runtime, stored_sources
from ..search import extract_identifiers, search
from ..text import now_iso, preview

# Prompts shorter than this ("ok", "go on") carry too little meaning to search for.
MIN_PROMPT_CHARS = 15


# Append a line to the hooks log.
def _log(config, message):
    try:
        path = Path(config["data_dir"]) / "hooks.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate(path)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{now_iso()} {message}\n")
    except OSError as error:
        # The log is the only record of a hook failure; when it cannot be
        # written, say so on stderr (shown by the client, never blocking).
        sys.stderr.write(f"knowledge-os: cannot write hooks.log ({error}): {message.splitlines()[0]}\n")


# Write hook context to stdout.
def _emit(event_name, context):
    if not context:
        return
    payload = {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": context}}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))


# Facts visible from the session's working directory: global facts plus the
# ones scoped to that directory or one of its parents.
def _session_facts(db, cwd, limit=12):
    facts = memory.list_facts(db, status="active", limit=200)
    selected = []
    for fact in facts:
        # A fact whose dates say it is over, or not yet true, is not presented
        # as current; `recall` still returns it with its dates.
        if fact["applies_now"] and memory.scope_applies(fact["scope"], cwd):
            selected.append(fact)
        if len(selected) >= limit:
            break
    return selected


# What follows a contested fact: the facts against it, so that an agent never
# reads one side of a conflict as certain (ADR 11).
def _conflict_suffix(fact):
    note = memory.conflict_note(fact)
    return f" [{preview(note, 400)}; do not treat as certain]" if note else ""


# Build the session-start context string.
def session_start(runtime, payload):
    db = runtime["db"]
    lines = [
        "Knowledge OS (MCP server `knowledge-os`) holds the user's past conversations, notes, documents "
        "and durable facts. Use its `search` tool before answering questions about the user's past work, "
        "projects or preferences; use `remember` for new durable facts.",
    ]
    facts = _session_facts(db, payload.get("cwd"))
    if facts:
        lines.append("Active facts:")
        for fact in facts:
            lines.append(f"- [{fact['category']}] {preview(fact['text'], 240)}{_conflict_suffix(fact)}")
    return "\n".join(lines)


# Context for one prompt. Returns "" when nothing clears the threshold.
def prompt_context(runtime, payload):
    config = runtime["config"]
    settings = config["hooks"]
    prompt = (payload.get("prompt") or "").strip()
    if not settings.get("prompt_context", True) or len(prompt) < MIN_PROMPT_CHARS or prompt.startswith("/"):
        return ""
    db = runtime["db"]
    embedder = runtime["embedder"]
    # Stay well inside the hook timeout Claude Code enforces; on timeout the
    # hook falls back to a keyword search (see below).
    embedder.query_timeout = float(settings["timeout"])
    min_score = float(settings["min_score"])
    limit = int(settings["max_items"])
    snippet = int(settings["snippet_chars"])
    query = prompt[:2000]
    try:
        facts = memory.recall(db, embedder, query, k=limit, scope=payload.get("cwd"), min_score=min_score)
        hits = []
        for hit in search(db, embedder, config, query, k=limit * 2):
            if hit["score"] >= min_score:
                hits.append(hit)
            if len(hits) >= limit:
                break
        heading = "Possibly relevant items from the user's knowledge base (verify before relying on them):"
    except EmbeddingError as error:
        # Ollama did not answer in time, usually because an ingest keeps it
        # busy. Fall back to a BM25 keyword search over the prompt's words.
        # A benchmark with no query embedding measured it at Recall@10 0.376
        # (ADR 10), while matching only identifiers (paths, file names) found
        # nothing.
        # Facts need embeddings, so they are skipped this time.
        _log(config, f"hook prompt: embedder unavailable ({error}); used keyword fallback")
        facts = []
        hits = _keyword_fallback(db, config, query, limit)
        heading = ("Keyword matches from the user's knowledge base (the embedder was busy, so these come from "
                   "a keyword search only; verify before relying on them):")
    if not facts and not hits:
        return ""
    lines = ["<knowledge-os>", heading]
    for fact in facts:
        status = "" if fact["status"] == "active" else " (unconfirmed)"
        if not fact["applies_now"]:
            status += f" (valid from {fact['valid_from'] or 'unknown'} to {fact['valid_to'] or 'open'}, not today)"
        lines.append(f"- fact{status}: {preview(fact['text'], snippet)}{_conflict_suffix(fact)}")
    for hit in hits:
        origin = hit["sources"][0]
        date = (origin.get("date") or "")[:10]
        label = f"{origin['source']}: {origin['title']}" + (f", {date}" if date else "")
        lines.append(f"- [{label}] (document {origin['document_id']}) {preview(hit['text'], snippet)}")
    lines.append("Use the knowledge-os `search` or `get_document` tools for more.")
    lines.append("</knowledge-os>")
    return "\n".join(lines)


# Words shorter than this are skipped by the keyword fallback: they are
# mostly stop words ("the", "and", "che", "per") that match everything.
FALLBACK_MIN_WORD = 4
# At most this many words go into the keyword query, to keep it fast.
FALLBACK_MAX_WORDS = 16


# BM25 matches for the words of a prompt (used when the embedder is
# unavailable). Identifiers come first so that paths and file names survive
# the word limit. Returns [] when no word is long enough.
def _keyword_fallback(db, config, query, limit):
    words = []
    for identifier in extract_identifiers(query):
        if identifier.lower() not in words:
            words.append(identifier.lower())
    for word in re.findall(r"\w+", query.lower()):
        if len(word) >= FALLBACK_MIN_WORD and word not in words:
            words.append(word)
    if not words:
        return []
    return search(db, None, config, " ".join(words[:FALLBACK_MAX_WORDS]), k=limit, mode="keyword")


# Whether any session source is configured (captures need one).
def _has_session_source(config):
    for source in config["sources"]:
        if source["type"] in SESSION_TYPES:
            return True
    return False


# Start `kos capture <transcript>` fully detached (new session, no inherited
# stdio) so the session can end without waiting for the embedding work.
def session_end(config, payload):
    transcript = payload.get("transcript_path")
    if not transcript or not _has_session_source(config):
        return
    log_path = Path(config["data_dir"]) / "capture.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotate(log_path)
    with open(log_path, "a", encoding="utf-8") as log_file:
        subprocess.Popen(
            [sys.executable, "-m", "knowledge_os", "capture", str(transcript)],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            close_fds=True,
            env=dict(os.environ, KOS_JOB_ORIGIN="hook"),
        )


# Entry point: `kos hook <event>`. Always returns exit status 0.
def run_hook(event, stdin=None):
    started = time.monotonic()
    config = None
    runtime = None
    try:
        raw = (stdin or sys.stdin).read()
        # Load the configuration first, so every later problem (including a
        # malformed payload) is logged in the configured data directory.
        config = load_config()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            # Never log the payload itself: it may hold a private prompt.
            _log(config, f"hook {event}: input is not a JSON object ({len(raw)} characters); ignored")
            return 0
        if event == "session-end":
            config["sources"] = stored_sources(config)
            session_end(config, payload)
            return 0
        runtime = open_runtime()
        if event == "session-start":
            _emit("SessionStart", session_start(runtime, payload))
        elif event == "prompt":
            _emit("UserPromptSubmit", prompt_context(runtime, payload))
        else:
            _log(config, f"unknown hook event {event!r}")
    except Exception:
        message = f"hook {event} failed after {time.monotonic() - started:.1f}s:\n{traceback.format_exc()}"
        if config is None:
            # The configuration itself failed to load, so its data directory
            # is unknown: log to the default one and say so on stderr, which
            # the client shows in its hook output without blocking the agent.
            fallback = expand_path(os.environ.get("KOS_DATA_DIR") or DEFAULTS["data_dir"])
            _log({"data_dir": str(fallback)}, message)
            sys.stderr.write(f"knowledge-os: hook {event} failed; see {fallback / 'hooks.log'}\n")
        else:
            _log(config, message)
    finally:
        if runtime is not None:
            runtime["db"].close()
    return 0
