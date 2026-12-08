"""Source adapters.

A source adapter turns one kind of origin (a chat export, a folder, a Notion
workspace) into *documents*. Every adapter module exposes:

- ``scan(source, config) -> list[ref]``: cheap listing. Each ref is a dict
  with at least ``uri`` (stable identity inside the source) and
  ``fingerprint`` (changes whenever the item changes). The ingest skips refs
  whose fingerprint is unchanged, so scans must not read full content when
  that can be avoided;
- ``load(source, ref) -> document | None``: full content of one ref as
  ``{"uri", "title", "kind", "text", "created_at", "updated_at", "meta"}``.
  ``None`` means "nothing indexable" (an empty file, an unsupported format);
- optionally ``prepare(source, config, log)``: work to do before scanning,
  such as mirroring a remote drive.

``source`` is the source's table from the configuration; ``config`` is the
whole configuration.
"""

from . import claude_code, files, gdrive, jsonl, notion
from .exports import chatgpt_adapter, claude_adapter


class SourceError(RuntimeError):
    """Raised when a source is misconfigured or unreachable."""


ADAPTERS = {
    "chatgpt-export": chatgpt_adapter,
    "claude-export": claude_adapter,
    "claude-code": claude_code,
    "files": files,
    "gdrive": gdrive,
    "jsonl": jsonl,
    "notion": notion,
}


# Archive sources hold history whose originals disappear on purpose: Claude
# Code prunes old transcripts, a fresh chat export lacks conversations deleted
# upstream. Their documents are kept when the original vanishes. Mirror sources
# (folders, Drive, Notion) follow deletions. `keep_missing` overrides per source.
ARCHIVE_TYPES = {"chatgpt-export", "claude-export", "claude-code"}


# Whether missing documents are kept.
def keeps_missing(source):
    return bool(source.get("keep_missing", source.get("type") in ARCHIVE_TYPES))


# Return the adapter module for a source table, or raise SourceError.
def adapter_for(source):
    adapter = ADAPTERS.get(source.get("type"))
    if adapter is None:
        known = ", ".join(sorted(ADAPTERS))
        raise SourceError(f"source {source.get('name')!r} has unknown type {source.get('type')!r} (known: {known})")
    return adapter
