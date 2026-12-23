"""What settings each source type takes, for the dashboard forms and for
validating every source write (ADR 9.4).

A type is a label, a one-line help text and a list of fields. A field has a
name (the settings key the adapter reads), a label, a kind, whether it is
required, an optional default and a help text. Kinds:

- ``paths``: a list of folders or glob patterns;
- ``path``: one file or folder;
- ``text``: one line of text;
- ``list``: a list of short strings (extensions, patterns, field names);
- ``number``: a whole number, zero or more;
- ``flag``: yes or no;
- ``secret``: the path of a file holding a secret. The page never sees the
  secret itself; the dashboard writes the file (ADR 9.5);
- ``remote``: an rclone remote, ``name:`` or ``name:folder``. It is placed on
  rclone's command line, so it may never look like an option.

A field marked ``locked`` (extra rclone arguments) can hold any command-line
option, so the dashboard never sets it; only config.toml (imported once) can.

The adapters stay the authority on what a setting means; this module only
lists the keys they read and checks their shape, so a typo is caught when a
source is saved instead of in the middle of a nightly run.
"""

import re

from .sources import ADAPTERS, ARCHIVE_TYPES, SESSION_TYPES

KINDS = ("paths", "path", "text", "list", "number", "flag", "secret", "remote")
# An rclone remote name (letters, digits, "_", ".", "-", space; not starting
# with "-"), a colon, then an optional folder.
REMOTE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. -]*:[^\x00-\x1f]*$")


# One field description. `default` is omitted when the adapter has none that
# is worth showing.
def _field(name, label, kind, help_text, required=False, locked=False, **default):
    field = {"name": name, "label": label, "kind": kind, "required": required, "help": help_text,
             "locked": locked}
    if "default" in default:
        field["default"] = default["default"]
    return field


KEEP_MISSING = _field("keep_missing", "Keep documents whose original disappears", "flag",
                      "On for archives (chat exports, sessions), off for mirrors (folders, Drive, Notion).")
MAX_BYTES = _field("max_bytes", "Largest file to read (bytes)", "number",
                   "Bigger files are reported and skipped.", default=20 * 1024 * 1024)
MIN_MESSAGES = _field("min_messages", "Fewest messages in a session", "number",
                      "Shorter sessions are skipped.", default=2)

TYPES = {
    "files": {
        "label": "Folders and files",
        "help": "Every supported file under the chosen folders: notes, PDFs, office documents, code.",
        "fields": [
            _field("paths", "Folders or patterns", "paths", "Folders are walked recursively; ** works in patterns.",
                   required=True),
            _field("extensions", "Only these extensions", "list", "Empty means every supported format."),
            _field("exclude", "Skip these patterns", "list", "Matched against each path inside its folder."),
            MAX_BYTES, KEEP_MISSING,
        ],
    },
    "remote-folder": {
        "label": "Folder on another computer",
        "help": "A folder of the computer you are browsing from, sent by this page. After saving, choose it with "
                "Send folder.",
        "fields": [
            _field("computer", "Name of that computer", "text", "Shown with every result, such as macbook.",
                   required=True),
            _field("folder", "Folder name", "text", "Leave empty: the first folder you send sets it."),
            _field("extensions", "Only these extensions", "list", "Empty means every supported format."),
            _field("exclude", "Skip these patterns", "list", "Matched against each path inside the folder."),
            MAX_BYTES, KEEP_MISSING,
        ],
    },
    "gdrive": {
        "label": "Google Drive",
        "help": "A Drive folder mirrored with rclone (set the remote up once with `rclone config`).",
        "fields": [
            _field("remote", "rclone remote", "remote", "Remote and optional folder, such as gdrive: or gdrive:Work.",
                   required=True),
            _field("mirror", "Local mirror folder", "path", "Default: mirrors/<name> in the data folder."),
            _field("include", "Only these patterns", "list", "rclone include patterns."),
            _field("exclude", "Skip these patterns", "list", "rclone exclude patterns."),
            _field("extensions", "Only these extensions", "list", "Empty means every supported format."),
            MAX_BYTES,
            _field("max_delete", "Most deletions per sync", "number", "rclone stops above this.", default=200),
            _field("timeout", "Sync time limit (seconds)", "number", "", default=6 * 3600),
            _field("rclone_args", "Extra rclone arguments", "list",
                   "Passed to rclone as they are, so they are set in config.toml only.", locked=True),
            KEEP_MISSING,
        ],
    },
    "notion": {
        "label": "Notion",
        "help": "The pages shared with one Notion integration (read-only). Add one source per workspace.",
        "fields": [
            _field("token_file", "Integration token", "secret",
                   "Paste it once; it is stored in a private file and never shown again."),
            _field("token_env", "Or: environment variable with the token", "text", "Used instead of the file."),
            _field("include_pages", "Only these pages and databases", "list",
                   "Notion links; everything under them is included. Empty means all that is shared."),
            _field("exclude_pages", "Skip these pages and databases", "list",
                   "Notion links; everything under them is skipped too."),
            _field("include_archived", "Include archived database rows", "flag",
                   "Pages in the trash are never indexed.", default=False),
            _field("include_transcripts", "Include meeting transcripts", "flag", "", default=False),
            KEEP_MISSING,
        ],
    },
    "chatgpt-export": {
        "label": "ChatGPT export",
        "help": "The .zip (or conversations.json) from ChatGPT's data export. Uploading a newer one only adds.",
        "fields": [
            _field("path", "Export file", "path", "Upload it, or give a path on this machine.", required=True),
            KEEP_MISSING,
        ],
    },
    "claude-export": {
        "label": "Claude export",
        "help": "The .zip (or folder) from claude.ai's data export. Uploading a newer one only adds.",
        "fields": [
            _field("path", "Export file", "path", "Upload it, or give a path on this machine.", required=True),
            KEEP_MISSING,
        ],
    },
    "claude-code": {
        "label": "Claude Code sessions",
        "help": "Your Claude Code conversations, kept even after Claude Code prunes them.",
        "fields": [
            _field("paths", "Transcript patterns", "paths", "", default=["~/.claude/projects/*/*.jsonl"]),
            MIN_MESSAGES, KEEP_MISSING,
        ],
    },
    "codex": {
        "label": "Codex sessions",
        "help": "Your Codex threads.",
        "fields": [
            _field("paths", "Rollout patterns", "paths", "Compressed copies (.jsonl.zst) are included.",
                   default=["~/.codex/sessions/**/rollout-*.jsonl"]),
            MIN_MESSAGES, KEEP_MISSING,
        ],
    },
    "opencode": {
        "label": "OpenCode sessions",
        "help": "Your OpenCode sessions, read from its own database.",
        "fields": [
            _field("path", "OpenCode database", "path", "", default="~/.local/share/opencode/opencode.db"),
            MIN_MESSAGES, KEEP_MISSING,
        ],
    },
    "jsonl": {
        "label": "JSON Lines records",
        "help": "One document per line of a .jsonl file, with your own field mapping.",
        "fields": [
            _field("path", "File", "path", "", required=True),
            _field("id_field", "Id field", "text", "", default="id"),
            _field("title_fields", "Title fields", "list", "The first non-empty one becomes the title."),
            _field("text_fields", "Text fields", "list", "Rendered in order.", default=["text"]),
            _field("date_field", "Date field", "text", "ISO date or Unix time.", default="date"),
            _field("meta_fields", "Metadata fields", "list", ""),
            _field("kind", "Document kind", "text", "", default="record"),
            _field("min_chars", "Shortest text to keep", "number", "", default=1),
            KEEP_MISSING,
        ],
    },
}


class SettingsError(ValueError):
    """Settings refused; `errors` maps each bad field to a message."""

    def __init__(self, errors):
        super().__init__("; ".join(f"{name}: {message}" for name, message in errors.items()))
        self.errors = errors


# All types with their fields, for the dashboard. Each entry also says whether
# the type is a session source (refreshed by `kos capture`) or an archive.
def describe():
    result = []
    for name in sorted(TYPES):
        entry = dict(TYPES[name], type=name, session=name in SESSION_TYPES, archive=name in ARCHIVE_TYPES)
        result.append(entry)
    return result


# Names of the secret fields of a type.
def secret_fields(type_name):
    names = []
    for field in TYPES.get(type_name, {}).get("fields", []):
        if field["kind"] == "secret":
            names.append(field["name"])
    return names


# Check one value against its field kind. Returns the cleaned value, or raises
# ValueError with a message for the page.
def _clean(field, value):
    kind = field["kind"]
    if kind == "remote":
        if not isinstance(value, str) or not REMOTE.match(value.strip()):
            raise ValueError("must be an rclone remote such as gdrive: or gdrive:Folder")
        return value.strip()
    if kind in ("path", "text", "secret"):
        if not isinstance(value, str):
            raise ValueError("must be text")
        value = value.strip()
        if field["required"] and not value:
            raise ValueError("is required")
        return value
    if kind in ("paths", "list"):
        if not isinstance(value, list):
            raise ValueError("must be a list")
        cleaned = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("must be a list of non-empty text")
            cleaned.append(item.strip())
        if field["required"] and not cleaned:
            raise ValueError("needs at least one entry")
        return cleaned
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("must be a whole number, zero or more")
        return value
    if kind == "flag":
        if not isinstance(value, bool):
            raise ValueError("must be yes or no")
        return value
    raise ValueError(f"has an unknown kind {kind!r}")


# Validate the settings of a source of `type_name` (everything except name,
# type and enabled). Returns the cleaned settings; raises SettingsError with
# one message per bad field, so the page can show each next to its field.
def validate(type_name, settings):
    if type_name not in TYPES or type_name not in ADAPTERS:
        raise SettingsError({"type": f"unknown source type {type_name!r}"})
    if not isinstance(settings, dict):
        raise SettingsError({"settings": "must be an object"})
    fields = {}
    for field in TYPES[type_name]["fields"]:
        fields[field["name"]] = field
    errors = {}
    cleaned = {}
    for name, value in settings.items():
        field = fields.get(name)
        if field is None:
            errors[name] = "is not a setting of this source type"
            continue
        try:
            cleaned[name] = _clean(field, value)
        except ValueError as error:
            errors[name] = str(error)
    for name, field in fields.items():
        if field["required"] and name not in settings and name not in errors:
            errors[name] = "is required"
    if errors:
        raise SettingsError(errors)
    return cleaned
