"""What the services wrote down about the user: memory and instructions.

Each entry becomes its own document of kind ``memory`` (or ``instructions``)
that names the service it came from. These kinds are never read by the fact
extraction, which only reads session transcripts: nothing here turns into a
fact by itself.

Claude's export holds the memory. ChatGPT's export does not, so the user may
paste it into the files named in ``PASTED_FILES``, next to the export.
"""

import hashlib
import json

from ...text import iso_from_epoch

# Memory files in a folder with this name describe other people, not the user.
# The owner chose not to index them.
PEOPLE_FOLDER = "people"

# File next to a ChatGPT export: (uri, document kind, title).
PASTED_FILES = {
    "chatgpt-memory.md": ("chatgpt-memory:pasted", "memory", "ChatGPT memory (copied by hand)"),
    "chatgpt-instructions.md": (
        "chatgpt-instructions:pasted", "instructions", "ChatGPT custom instructions (copied by hand)",
    ),
}
MAX_PASTED_BYTES = 1024 * 1024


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


# Refs for the texts the user pasted next to a ChatGPT export. A missing or
# blank file yields nothing; a symlink is never followed. The date is the one
# of the file: when the text was collected.
def pasted_refs(export_path):
    refs = []
    for filename, (uri, kind, title) in PASTED_FILES.items():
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
            refs.append(_ref(uri, kind, title, content, iso_from_epoch(info.st_mtime), {"service": "chatgpt"}))
    return refs
