# Dashboard v3: specification

Status: Draft, on branch claude/dashboard-next-f4598f. Issue #36. Decisions:
ADR 7 (jobs table), ADR 8 (restore), ADR 9 (sources in the database), on top of
ADR 4-6 and the [v1](dashboard-v1.md) and [v2](dashboard-v2.md) specs.

## 1. Goal

From the dashboard the owner can watch every long-running job with its stage
and progress, cancel and retry it, reindex, restore a backup, and manage every
source (add, edit, enable, disable, remove) through forms instead of
`config.toml`.

Done when the owner's check in section 10 passes.

## 2. Decisions taken with the owner (2026-12-17)

1. One version for jobs, reindex, restore and sources (not split).
2. A `jobs` table records every long command, from any origin (ADR 7).
3. A new `kos restore` command, used by the dashboard too (ADR 8).
4. Sources move to one place, the database; `config.toml` sources are imported
   once (ADR 9).
5. Secrets can be entered in the page but are never shown again (ADR 9.5).
6. Chat exports are uploaded from the browser; imports only add (ADR 9.6).

## 3. Code

| File | Responsibility |
|---|---|
| `store/db.py` | Schema version 2: `jobs` and `sources` tables; one-time source import hook |
| `store/jobs.py` (new) | Start, progress, finish, list, lost detection, retention |
| `store/sources.py` (new) | Read, insert, update, delete source rows; import from `config.toml` |
| `ingest/source_types.py` (new) | Settings description of every source type; validation |
| `jobrun.py` (new, top level) | `tracked(db, kind, args)`: a context manager that records the job, turns SIGTERM into an interruption and closes the row; a `progress(stage, done, total)` callback |
| `ingest/pipeline.py`, `maintenance.py` | Accept an optional `progress` callback (ingest, reindex); no behaviour change without it |
| `restore.py`, `purge.py` (new, top level) | `restore(db, config, name)` (ADR 8); `purge_source(db, config, name)`, run as `python -m knowledge_os.purge NAME` so the frozen CLI gains only `restore` |
| `runtime.py` | `open_runtime` fills `config["sources"]` from the table |
| `cli/` | `kos restore BACKUP [--yes]`; long commands run inside `tracked` |
| `agents/hooks.py` | Reads session sources from the table (read-only) |
| `dashboard/jobs.py` | Rewritten: starts `kos <kind>` subprocesses with `KOS_JOB_ORIGIN=dashboard`; cancel; retry |
| `dashboard/sources.py` (new) | Source actions, secret files, uploads, folder browser |
| `dashboard/routes.py` (new) | API paths to views and actions (split from `server.py`) |
| `dashboard/static/jobs.js`, `sources.js` (new) | Jobs and Sources sections |
| `deploy/systemd/*.service` | `Environment=KOS_JOB_ORIGIN=systemd` |

## 4. Jobs (ADR 7)

- Kinds: `ingest`, `capture`, `reindex`, `dream`, `backup`, `restore`, `purge`.
- Progress:
  - ingest: stage `"<source>: scanning"`, then `"<source>: indexing"` with done/total documents to load;
  - reindex: chunks done/total;
  - other kinds: stage only.
- Updates are throttled to one per second per job.
- The dashboard starts every kind as `kos <kind> ...` in its own process group
  with `KOS_JOB_ORIGIN=dashboard`. Ingest and capture keep starting through
  their units when those are installed, as in v1, so the nightly timer and a
  manual run share one lock and one log.
- At most one job of a kind runs at a time; a second start answers 409.
  Ingest, reindex, restore and purge also share the ingest lock.
- Cancel: unit → `systemctl --user stop <unit>`; dashboard subprocess →
  `SIGTERM` to its process group. Allowed only for `running` jobs.
- Retry: allowed for `failed`, `cancelled` and `lost` jobs; same kind and args.

## 5. Reindex and restore

- **Reindex**: the confirmation shows the current embedding identity, the
  configured one, the number of chunks and facts, and says that search
  quality drops until it finishes and that the ingest lock is held.
- **Restore**: the Backups card lists `<data_dir>/backups/*.db` with time,
  size and, on request, the backup's totals (read-only open). Restore asks the
  owner to type `restore`, shows the safety backup it will take, then runs
  the `restore` job.

## 6. Sources (ADR 9)

- The Sources section lists every source with its type, enabled state, last
  run and counts, and has "Add source", "Edit", "Enable"/"Disable", "Run now"
  and "Remove".
- "Add source" first shows the types as cards with a one-line explanation,
  then a form built from `GET /api/source-types`:
  - **Folders and files** (`files`): folders chosen with the folder browser,
    optional extensions, exclude patterns, size limit;
  - **Notion** (`notion`): token (secret), "Test connection";
  - **Google Drive** (`gdrive`): remote from `rclone listremotes`, optional
    folder;
  - **ChatGPT export**, **Claude export**: upload of the `.zip` or `.json`;
  - **Claude Code**, **Codex**, **OpenCode** sessions: defaults prefilled;
  - **JSON Lines** (`jsonl`): file plus field mapping.
- Names: 1 to 40 characters of `a-z 0-9 - _`, unique.
- Every write is validated by `source_types.validate`; errors come back per
  field and are shown next to the field.
- Uploads: `PUT /api/uploads/<source>` with `Content-Type:
  application/octet-stream`, the CSRF header and Origin check, at most
  `dashboard.max_upload_mb` (default 2048). The file is streamed to a
  temporary file in `<data_dir>/imports/` and renamed to `<source>.zip` or
  `<source>.jsonl`; a bare `.json` export becomes
  `<source>/conversations.json`, because the export adapters read a folder or
  a `.zip`.
- Folder browser: `GET /api/folders?path=` lists child directories (names
  only) under the allowed roots (`dashboard.browse_roots`, default `["~"]`).
- Every path a dashboard write sets follows the same rule (ADR 9.7,
  `dashboard/locations.py`); `rclone_args` is read-only on the page.
- A new source with an export to upload is created disabled, pointing into
  the uploads folder, and enabled once the upload has arrived.

## 7. HTTP API additions

| Method and path | Effect |
|---|---|
| `GET /api/jobs?status=&kind=&limit=` | Jobs, newest first (limit at most 200) |
| `POST /api/jobs/<kind>` | Start; body `{"sources": [...]}` for ingest; `{"backup": name}` for restore |
| `POST /api/jobs/<id>/cancel`, `/retry` | Cancel or retry |
| `GET /api/backups`, `GET /api/backups/<name>` | List backups; totals of one |
| `GET /api/source-types` | Type descriptions for the forms |
| `GET /api/sources` | Sources with settings (secret fields as `{"present": bool}`) and run summary |
| `POST /api/sources` | Create |
| `POST /api/sources/<name>` | Update settings or `enabled` |
| `POST /api/sources/<name>/remove` | Body `{"confirm": "<name>", "purge": bool}` |
| `POST /api/sources/<name>/secret` | Body `{"field": ..., "value": ...}`; never echoed |
| `POST /api/sources/<name>/test` | Connection test (Notion: one API call) |
| `PUT /api/uploads/<name>` | Upload an export for that source |
| `GET /api/folders?path=` | Folder browser |
| `GET /api/rclone-remotes` | Configured rclone remote names |

All POST and PUT requests pass the v1 checks (Origin, CSRF). The body limit
stays 16 KiB except for uploads.

## 8. Tests (offline, synthetic data)

- Store: schema 1 → 2 upgrade keeps data; jobs start/progress/finish/lost/
  retention; sources CRUD; one-time import from `config.toml`.
- Source types: every type validates its defaults; unknown keys, bad names,
  wrong kinds refused.
- Jobs: ingest records progress and ends `ok`; SIGTERM ends `cancelled` with
  committed documents kept; origin from the environment.
- Restore: refuses a busy lock, a corrupt file, a path outside `backups/`, a
  different embedding identity; restores facts and documents; keeps the live
  `jobs` rows; takes a safety backup; bumps the generation.
- Dashboard: job list, start, cancel, retry (fake processes); sources create,
  edit, enable, remove with and without purge; secret written with mode 0600
  and never returned; upload size limit and CSRF; folder browser refuses
  paths outside the roots and symlinks out of a root.
- Runtime and hooks read sources from the table.

`ruff check src tests` and `pytest` pass.

## 9. Not in v3

Knowledge graph and the consolidation review queue (#37, #38); search quality
diagnostics.

## 10. Owner check at the end of v3

1. After the upgrade, the Sources section shows the sources that were in
   `config.toml`; `kos doctor` asks to remove them from the file.
2. Add a folder source with the folder browser, run it, see its progress and
   result in Jobs.
3. Upload a chat export, run it; upload it again: nothing is duplicated.
4. Start an ingest, cancel it, retry it.
5. Take a backup, then restore it from the Backups card.
6. Disable a source: the next ingest skips it.
