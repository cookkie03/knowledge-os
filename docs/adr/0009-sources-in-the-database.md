# 9. Sources live in the database and are managed from the dashboard

Date: 2026-12-17
Status: Accepted by the owner (one place for sources, schema change approved 2026-12-17). Dashboard v3, issue #36.

## Context

Sources are `[[sources]]` tables in `config.toml`. The owner wants to add and
change every kind of source (folders, Notion, Google Drive, chat exports,
agent sessions, JSON Lines) from a friendly page, with one single place for
new and old setups and no duplicate store with the same purpose. The standard
library can read TOML but not write it, and rewriting the file would lose its
comments.

## Decision

1. **The `sources` table is the only place sources live** (schema version 2,
   together with ADR 7):

   ```sql
   CREATE TABLE sources (
       name TEXT PRIMARY KEY,
       type TEXT NOT NULL,
       enabled INTEGER NOT NULL DEFAULT 1,
       settings TEXT NOT NULL DEFAULT '{}',   -- JSON: every other key of the old table
       created_at TEXT NOT NULL,
       updated_at TEXT NOT NULL
   );
   ```

   It is in the one database file (ADR 2), so backups and restores carry it.
2. **One-time import.** The first time a version 2 database is opened for
   writing, every `[[sources]]` table of `config.toml` whose name is not yet in
   `sources` is inserted, in one transaction, and `meta.sources_imported` is set.
   From then on `config.toml` sources are ignored; `kos doctor` warns while the
   file still lists any, and tells the user to delete them. New installs can
   still start from a `config.toml` template: it is imported the same way.
3. **Every reader goes through `store/sources.py`.** `open_runtime` fills
   `config["sources"]` from the table, so the CLI, MCP server, ingest and hooks
   keep their code paths. The hook and the dashboard, which do not open a
   write runtime, read the table through a read-only connection.
4. **Each source type describes its settings** (`ingest/source_types.py`):
   field name, label, kind (path list, folder, file, text, number, yes/no,
   secret, choice), default and help. The dashboard builds its forms from this
   description, and the same description validates every write, whoever makes
   it. Unknown keys are refused.
5. **Secrets are written, never read back.** A secret field (the Notion token)
   is sent once to the dashboard, which writes it to a file with mode `0600`
   under `~/.config/knowledge-os/secrets/<source>/<field>` (`tempfile.mkstemp` and
   `os.replace`) and stores only that path in the settings. The page shows
   "present" or "missing" and offers a connection test; the value never
   leaves the server again and is never logged. Google Drive keeps using
   `rclone config` in a terminal; the page lists the configured remotes.
6. **Imports are uploaded.** A chat export (`.zip` or `.json`) is uploaded from
   the browser to `<data_dir>/imports/`, streamed to a temporary file and
   renamed into place, with a size limit. Re-uploading a newer export to the
   same source replaces its file; archive sources keep documents that the new
   export lacks, so an import only ever adds (existing behaviour,
   `keep_missing`).
7. **Folders are picked on the server.** A folder browser lists directories
   under allowed roots (the home folder by default), resolves every path and
   never follows a symbolic link out of its root. The same rule checks every
   path a dashboard write sets: resolved, inside an allowed root, with no
   hidden folder below the root, except the type's own default (agent
   session folders), a value the source already had, and the uploads folder.
   A Drive mirror must stay inside `<data_dir>/mirrors`. Extra rclone
   arguments can carry any rclone option, so they are set in `config.toml`
   only, and a remote may never start like an option.
8. **Removing a source** is confirmed by typing its name. Its documents are
   kept unless the owner also chooses "delete its documents", which runs a
   purge job (ADR 7) under the ingest lock and collects orphan chunks.

## Consequences

- `config.toml` keeps the general settings (embedding, chunking, search,
  hooks, dashboard). The `[[sources]]` format stays readable for the import.
- Changing a source no longer needs a file edit or a restart: every run reads
  the table.
- `kos init` keeps writing its template; `kos status` and `list_sources` are
  unchanged.
