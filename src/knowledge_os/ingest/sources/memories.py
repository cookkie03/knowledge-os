"""What the services wrote down about the user: memory and instructions.

Each entry becomes its own document of kind ``memory`` (or ``instructions``)
that names the service it came from. These kinds are never read by the fact
extraction, which only reads session transcripts: nothing here turns into a
fact by itself.

Claude's export holds the memory. ChatGPT's export holds only the fragments that
an answer cited. For what an export lacks or holds only in part, the user may
paste the text into the files named in ``PASTED_FILES``, next to the export.
"""

import hashlib
import json

from ...text import iso_from_epoch

# Memory files in a folder with this name describe other people, not the user.
# The owner chose not to index them.
PEOPLE_FOLDER = "people"

# The files the user may fill by hand next to an export, per service:
# file name: (uri, document kind, title). The names differ, so both exports may
# share one folder.
PASTED_FILES = {
    "claude": {
        "claude-memory.md": ("claude-memory:pasted", "memory", "Claude memory (copied by hand, full version)"),
        "claude-preferences.md": (
            "claude-instructions:pasted", "instructions", "Claude personal instructions (copied by hand)",
        ),
        "claude-style.md": ("claude-style:pasted", "instructions", "Claude writing style (copied by hand)"),
    },
    "chatgpt": {
        "chatgpt-memory.md": ("chatgpt-memory:pasted", "memory", "ChatGPT memory (copied by hand, full version)"),
        "chatgpt-instructions.md": (
            "chatgpt-instructions:pasted", "instructions",
            "ChatGPT custom instructions (copied by hand, full version)",
        ),
        "chatgpt-projects.md": (
            "chatgpt-projects:pasted", "instructions", "ChatGPT project instructions (copied by hand)",
        ),
        "chatgpt-gpts.md": (
            "chatgpt-gpts:pasted", "instructions", "ChatGPT custom GPT instructions (copied by hand)",
        ),
    },
}
MAX_PASTED_BYTES = 1024 * 1024

# The citation types of a ChatGPT answer that quote what ChatGPT holds about the
# user: (uri prefix, document kind, title). Every other type, such as the
# excerpts of past chats, repeats text that is already indexed.
CITATION_TYPES = {
    "general_memory": ("chatgpt-memory:cited", "memory", "ChatGPT memory"),
    "user_instructions": ("chatgpt-instructions:cited", "instructions", "ChatGPT custom instructions"),
}
CITATION_NOTE = (
    "Fragment quoted by ChatGPT in one of its answers. It is not the complete list and may be out of date. "
    "The text copied by hand, when present, is the complete version."
)


# One ref that already carries its whole document. The fingerprint covers
# everything shown, so a changed entry updates only its own document.
def _ref(uri, kind, title, content, updated_at, meta):
    shown = json.dumps([title, content, updated_at], ensure_ascii=False)
    return {
        "uri": uri,
        "fingerprint": hashlib.sha256(shown.encode("utf-8")).hexdigest()[:32],
        "item": "memory",
        "document": {
            "uri": uri, "title": title, "kind": kind, "text": f"# {title}\n\n{content}",
            "created_at": None, "updated_at": updated_at, "meta": meta,
        },
    }


# True when a memory file path lies in a folder about other people.
def _is_about_people(path):
    folders = path.lower().split("/")[:-1]
    return PEOPLE_FOLDER in folders


# The path of a memory file for its title, with the project id (in
# "/projects/<id>/...") replaced by the project name when it is known.
def _readable_path(path, project_names):
    parts = path.strip("/").split("/")
    if len(parts) > 2 and parts[0] == "projects":
        parts = [project_names.get(parts[1], parts[1])] + parts[2:]
    return "/".join(parts)


# Refs for one memory object of a Claude export: the general summary, one per
# project summary and one per memory file. The general summary keeps the uri of
# the single document that used to hold all of the memory, so that document is
# replaced instead of staying behind as a duplicate.
def claude_memory_refs(memory, project_names):
    base = f"claude-memory:{memory.get('account_uuid') or 'account'}"
    refs = []
    if memory.get("conversations_memory"):
        refs.append(_ref(base, "memory", "Claude memory: general summary", memory["conversations_memory"],
                         None, {"service": "claude"}))
    for project_id, summary in sorted((memory.get("project_memories") or {}).items()):
        if summary:
            name = project_names.get(project_id, project_id)
            refs.append(_ref(f"{base}:project:{project_id}", "memory", f"Claude memory: project {name}", summary,
                             None, {"service": "claude", "project": name}))
    for memory_file in memory.get("memory_files") or []:
        path = memory_file.get("path") or ""
        content = memory_file.get("content")
        if not path or not content or _is_about_people(path):
            continue
        title = "Claude memory: " + _readable_path(path, project_names)
        refs.append(_ref(f"{base}:file:{path}", "memory", title, content, memory_file.get("updated_at"),
                         {"service": "claude", "path": path}))
    return refs


# The (citation type, text) pairs one ChatGPT message cites. Citations marked as
# deleted and damaged entries are ignored.
def _cited_texts(message):
    entries = (message.get("metadata") or {}).get("conversation_context_citation_metadata")
    if not isinstance(entries, list):
        return []
    found = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("deleted"):
            continue
        citation = entry.get("citation")
        if not isinstance(citation, dict):
            continue
        cited_type = citation.get("conversation_context_type")
        snippet = citation.get("snippet")
        if cited_type in CITATION_TYPES and isinstance(snippet, str) and snippet.strip():
            found.append((cited_type, snippet.strip()))
    return found


# Refs for the memory and instruction fragments quoted in ChatGPT answers, on any
# branch of a conversation. One document per distinct text, identified by the
# text itself and dated by the newest answer that quotes it.
def cited_memory_refs(conversations):
    newest = {}
    for conversation in conversations:
        for node in (conversation.get("mapping") or {}).values():
            message = node.get("message") or {}
            for key in _cited_texts(message):
                when = message.get("create_time") or conversation.get("update_time") or 0
                newest[key] = max(newest.get(key, 0), when)
    refs = []
    for (cited_type, text), when in sorted(newest.items()):
        prefix, kind, name = CITATION_TYPES[cited_type]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        date = iso_from_epoch(when or None)
        # The title never holds the text: titles show up in lists and messages.
        title = f"{name}: cited fragment {digest[:6]}"
        refs.append(_ref(f"{prefix}:{digest}", kind, title, f"{CITATION_NOTE}\n\n{text}", date,
                         {"service": "chatgpt", "origin": "citation"}))
    return refs


# Refs for the texts the user pasted next to the export of one service
# ("claude" or "chatgpt"). A missing or blank file yields nothing; a symlink is
# never followed. The date is the one of the file: when the text was collected.
def pasted_refs(export_path, service):
    refs = []
    for filename, (uri, kind, title) in PASTED_FILES[service].items():
        path = export_path.parent / filename
        if path.is_symlink() or not path.is_file():
            continue
        try:
            info = path.stat()
            if info.st_size > MAX_PASTED_BYTES:
                refs.append({"uri": uri, "problem": f"{filename} is larger than {MAX_PASTED_BYTES} bytes"})
                continue
            content = path.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError as error:
            refs.append({"uri": uri, "problem": f"cannot read {filename}: {error.strerror}"})
            continue
        if content:
            refs.append(_ref(uri, kind, title, content, iso_from_epoch(info.st_mtime), {"service": service}))
    return refs
