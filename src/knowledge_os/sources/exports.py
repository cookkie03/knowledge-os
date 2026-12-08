"""ChatGPT and Claude (claude.ai) data-export adapters.

Both exports are JSON lists of conversations. The adapters accept either the
unzipped export folder or the original ``.zip``; only the conversation JSON
members are read, with a size cap, so a hostile archive cannot exhaust memory.

ChatGPT stores each conversation as a tree of messages (edits and
regenerations create branches). Only the branch that ends at
``current_node`` is rendered: it is the conversation as the user last saw it.
"""

import hashlib
import json
import re
import zipfile
from pathlib import Path

from ..config import expand_path
from ..text import iso_from_epoch

MAX_MEMBER_BYTES = 512 * 1024 * 1024

_CHATGPT_FILE = re.compile(r"(^|/)conversations(-\d+)?\.json$")
_CLAUDE_FILE = re.compile(r"(^|/)conversations\.json$")


class ExportError(RuntimeError):
    """Raised when an export path does not contain the expected files."""


# Load every JSON list whose member name matches `pattern`, from a folder or
# a zip. Members are read in sorted order so results are deterministic.
def _load_json_lists(path, pattern):
    path = expand_path(path)
    items = []
    if path.is_file() and path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = []
            for info in archive.infolist():
                if pattern.search(info.filename) and not info.is_dir():
                    if info.file_size > MAX_MEMBER_BYTES:
                        raise ExportError(f"{info.filename} in {path} is larger than {MAX_MEMBER_BYTES} bytes")
                    names.append(info.filename)
            for name in sorted(names):
                with archive.open(name) as handle:
                    items.extend(json.load(handle))
    elif path.is_dir():
        found = []
        for candidate in path.rglob("*.json"):
            relative = candidate.relative_to(path).as_posix()
            if pattern.search(relative):
                found.append(candidate)
        for candidate in sorted(found):
            if candidate.stat().st_size > MAX_MEMBER_BYTES:
                raise ExportError(f"{candidate} is larger than {MAX_MEMBER_BYTES} bytes")
            with open(candidate, encoding="utf-8") as handle:
                items.extend(json.load(handle))
    else:
        raise ExportError(f"{path} is neither an export folder nor a .zip file")
    return items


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


# Stable fingerprint of a JSON-serializable value.
def _fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


# ---------------------------------------------------------------- ChatGPT


# Text of one ChatGPT message, or "" for content that is not prose (images,
# tool calls, hidden system scaffolding).
def _chatgpt_text(message):
    metadata = message.get("metadata") or {}
    if metadata.get("is_visually_hidden_from_conversation"):
        return ""
    content = message.get("content") or {}
    content_type = content.get("content_type")
    if content_type not in ("text", "multimodal_text"):
        return ""
    pieces = []
    for part in content.get("parts") or []:
        if isinstance(part, str):
            pieces.append(part)
    return "\n".join(pieces)


# Walk from current_node up to the root and return the visible messages of
# that branch in chronological order. Visited nodes are remembered so a
# corrupt export with a parent cycle cannot loop or repeat messages.
def chatgpt_messages(conversation):
    mapping = conversation.get("mapping") or {}
    node_id = conversation.get("current_node")
    chain = []
    visited = set()
    while node_id and node_id in mapping and node_id not in visited:
        visited.add(node_id)
        chain.append(mapping[node_id])
        node_id = mapping[node_id].get("parent")
    chain.reverse()
    messages = []
    for node in chain:
        message = node.get("message")
        if not message:
            continue
        role = (message.get("author") or {}).get("role")
        if role not in ("user", "assistant"):
            continue
        text = _chatgpt_text(message)
        if text.strip():
            messages.append({"role": role, "text": text})
    return messages


# Scan a ChatGPT export.
def _chatgpt_scan(source, config):
    refs = []
    for conversation in _load_json_lists(source["path"], _CHATGPT_FILE):
        conversation_id = conversation.get("conversation_id") or conversation.get("id")
        if not conversation_id:
            continue
        refs.append({
            "uri": f"chatgpt:{conversation_id}",
            "fingerprint": _fingerprint([conversation.get("update_time"), conversation.get("current_node")]),
            "conversation": conversation,
        })
    return refs


# Load one ChatGPT conversation.
def _chatgpt_load(source, ref):
    conversation = ref["conversation"]
    messages = chatgpt_messages(conversation)
    if not messages:
        return None
    title = conversation.get("title") or "Untitled conversation"
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": "conversation",
        "text": render_conversation(title, messages),
        "created_at": iso_from_epoch(conversation.get("create_time")),
        "updated_at": iso_from_epoch(conversation.get("update_time")),
        "meta": {"messages": len(messages), "model": conversation.get("default_model_slug")},
    }


# ----------------------------------------------------------------- Claude

_CLAUDE_PROJECT_FILE = re.compile(r"(^|/)projects/[^/]+\.json$")
_CLAUDE_MEMORY_FILE = re.compile(r"(^|/)memories/[^/]+\.json$")
_CLAUDE_DESIGN_FILE = re.compile(r"(^|/)design_chats/[^/]+\.json$")


# Text of one claude.ai message. Newer exports carry a list of typed content
# blocks; older ones only a flat "text" field; design chats nest a dict.
def _claude_text(message):
    content = message.get("content")
    if isinstance(content, dict):
        content = content.get("content")
    if isinstance(content, str):
        return content
    pieces = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
            pieces.append(block["text"])
    if pieces:
        return "\n".join(pieces)
    return message.get("text") or ""


# Normalize claude.ai message lists ("chat_messages" with sender, or design
# chat "messages" with role) into [{"role", "text"}].
def claude_messages(messages):
    result = []
    for message in messages or []:
        sender = message.get("sender") or message.get("role")
        role = None
        if sender in ("human", "user"):
            role = "user"
        elif sender == "assistant":
            role = "assistant"
        if role is None:
            continue
        text = _claude_text(message)
        if text.strip():
            result.append({"role": role, "text": text})
    return result


# Render a project (custom instructions plus uploaded knowledge documents).
def _render_project(project):
    parts = ["# Project: " + (project.get("name") or "Untitled")]
    if project.get("description"):
        parts.append(project["description"])
    if project.get("prompt_template"):
        parts.append("## Instructions\n\n" + project["prompt_template"])
    for document in project.get("docs") or []:
        if document.get("content"):
            parts.append("## " + (document.get("filename") or "Document") + "\n\n" + document["content"])
    return "\n\n".join(parts)


# Render the account memory: the global summary, per-project summaries
# (titled with the project name when known) and the memory files.
def _render_memory(memory, project_names):
    parts = ["# Claude memory"]
    if memory.get("conversations_memory"):
        parts.append(memory["conversations_memory"])
    for project_id, summary in sorted((memory.get("project_memories") or {}).items()):
        if summary:
            name = project_names.get(project_id, project_id)
            parts.append(f"## Project memory: {name}\n\n{summary}")
    for memory_file in memory.get("memory_files") or []:
        if memory_file.get("content"):
            parts.append(f"## Memory file {memory_file.get('path', '')}\n\n{memory_file['content']}")
    return "\n\n".join(parts)


# Load single-object JSON members (projects, memories, design chats).
def _load_json_objects(path, pattern):
    path = expand_path(path)
    objects = []
    if path.is_file() and path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            for info in sorted(archive.infolist(), key=_zip_name):
                if pattern.search(info.filename) and not info.is_dir() and info.file_size <= MAX_MEMBER_BYTES:
                    with archive.open(info) as handle:
                        objects.append(json.load(handle))
    elif path.is_dir():
        for candidate in sorted(path.rglob("*.json")):
            if pattern.search(candidate.relative_to(path).as_posix()):
                if candidate.stat().st_size <= MAX_MEMBER_BYTES:
                    with open(candidate, encoding="utf-8") as handle:
                        objects.append(json.load(handle))
    return objects


# Return a zip member's filename.
def _zip_name(info):
    return info.filename


# Scan a Claude export.
def _claude_scan(source, config):
    refs = []
    for conversation in _load_json_lists(source["path"], _CLAUDE_FILE):
        conversation_id = conversation.get("uuid")
        if not conversation_id:
            continue
        refs.append({
            "uri": f"claude:{conversation_id}",
            "fingerprint": _fingerprint([conversation.get("updated_at"), len(conversation.get("chat_messages") or [])]),
            "item": "conversation",
            "data": conversation,
        })
    project_names = {}
    for project in _load_json_objects(source["path"], _CLAUDE_PROJECT_FILE):
        if not project.get("uuid"):
            continue
        project_names[project["uuid"]] = project.get("name") or project["uuid"]
        if project.get("is_starter_project"):
            continue
        refs.append({
            "uri": f"claude-project:{project['uuid']}",
            "fingerprint": _fingerprint(project),
            "item": "project",
            "data": project,
        })
    for chat in _load_json_objects(source["path"], _CLAUDE_DESIGN_FILE):
        if chat.get("uuid"):
            refs.append({
                "uri": f"claude-design:{chat['uuid']}",
                "fingerprint": _fingerprint([chat.get("updated_at"), len(chat.get("messages") or [])]),
                "item": "design",
                "data": chat,
            })
    for memory in _load_json_objects(source["path"], _CLAUDE_MEMORY_FILE):
        account = memory.get("account_uuid") or "account"
        refs.append({
            "uri": f"claude-memory:{account}",
            "fingerprint": _fingerprint(memory),
            "item": "memory",
            "data": memory,
            "project_names": project_names,
        })
    return refs


# Load one Claude export item.
def _claude_load(source, ref):
    data = ref["data"]
    item = ref["item"]
    if item == "project":
        return {
            "uri": ref["uri"], "title": "Project: " + (data.get("name") or "Untitled"), "kind": "instructions",
            "text": _render_project(data), "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"), "meta": {"documents": len(data.get("docs") or [])},
        }
    if item == "memory":
        return {
            "uri": ref["uri"], "title": "Claude memory", "kind": "memory",
            "text": _render_memory(data, ref.get("project_names") or {}), "created_at": None,
            "updated_at": None, "meta": {},
        }
    raw_messages = data.get("chat_messages") if item == "conversation" else data.get("messages")
    messages = claude_messages(raw_messages)
    if not messages:
        return None
    title = data.get("name") or data.get("title") or "Untitled conversation"
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": "conversation",
        "text": render_conversation(title, messages),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "meta": {"messages": len(messages)},
    }


# Adapter objects for the registry. The registry expects objects with `scan`
# and `load` attributes (like adapter modules); this tiny holder lets the two
# export formats share one module.
class _Adapter:
    # Bind scan and load functions.
    def __init__(self, scan, load):
        self.scan = scan
        self.load = load


chatgpt_adapter = _Adapter(_chatgpt_scan, _chatgpt_load)
claude_adapter = _Adapter(_claude_scan, _claude_load)


# Path helper used by `kos doctor`.
def export_exists(source):
    return Path(expand_path(source["path"])).exists()
