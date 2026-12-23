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
  such as mirroring a remote drive;
- optionally ``scan_indexed(source, config, existing, check_missing,
  allow_mass_delete)``, used instead of ``scan`` when present: a scan that
  also gets the indexed uris (``{uri: fingerprint}``), for an origin whose
  listing can be incomplete or whose addresses change. When
  ``check_missing`` is true the ingest deletes every indexed uri absent from
  the result, so the adapter must be sure those items are gone.

``load`` raises ``errors.SourceUnavailable`` to abort the source when the
whole origin is out of reach; any other error counts as one failed document.
A document whose ``meta`` has ``not_imported`` (``{what: count}``) is indexed,
logged and counted as incomplete. ``meta["location"]``, one line saying where
the item lives, is shown with search results.

A scan may also return *problem* entries, ``{"problem": reason}`` plus the
``uri`` when the item's identity is known, for items it found but could not
read. The ingest logs and counts them, never deletes a document whose uri is
in a problem, and deletes nothing at all in a run with a problem that has no
uri, because any document might be the unreadable one.

``source`` is the source's table from the configuration; ``config`` is the
whole configuration.
"""

from . import claude_code, codex, files, gdrive, jsonl, notion, opencode, remote_folder
from .exports import chatgpt_adapter, claude_adapter


class SourceError(RuntimeError):
    """Raised when a source is misconfigured or unreachable."""


ADAPTERS = {
    "chatgpt-export": chatgpt_adapter,
    "claude-export": claude_adapter,
    "claude-code": claude_code,
    "codex": codex,
    "files": files,
    "gdrive": gdrive,
    "jsonl": jsonl,
    "notion": notion,
    "opencode": opencode,
    "remote-folder": remote_folder,
}


# Archive sources hold history whose originals disappear on purpose: Claude
# Code prunes old transcripts, OpenCode and Codex sessions get deleted, a fresh chat export lacks conversations deleted
# upstream. Their documents are kept when the original vanishes. Mirror sources
# (folders, Drive, Notion) follow deletions. `keep_missing` overrides per source.
ARCHIVE_TYPES = {"chatgpt-export", "claude-export", "claude-code", "codex", "opencode"}
# Sources holding agent sessions: `kos capture` refreshes these.
SESSION_TYPES = {"claude-code", "codex", "opencode"}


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
