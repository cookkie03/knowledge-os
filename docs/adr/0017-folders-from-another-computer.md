# 17. Folders from another computer are sent by the browser

Date: 2026-12-22
Status: Accepted. The owner chose the dashboard as the only way (issue #16).

## Context

Knowledge OS runs on one machine. The owner wants a folder of another computer
(a Mac on the tailnet, without Knowledge OS installed) in the index, and kept
up to date. This replaces the Syncthing/rsync idea of issue #16: nothing is
installed on the other computer, and this machine never reaches into it.

A first draft had two ways: a one-off drop in the dashboard, and an MCP tool
that gave a coding agent an upload address. The owner decided for one: point
the dashboard at the folder once, then let a background job take the whole
folder through the browser, which already has access to it.

## Decision

1. **A new source type, `remote-folder`**, with the computer's name and the
   folder in its settings. It needs no schema change (ADR 9). The normal
   ingest reads it like any other source, so it waits for memory like the
   others (ADR 13).
2. **The browser reads, the server receives.** The page
   (`static/remote.js`) sends a *listing* (relative path, size, date, SHA-256)
   and the server (`ingest/remote.py`) answers which contents it lacks; the
   page sends only those, then sends the same listing again to *commit*.
3. **Contents are stored by hash, never by name**, in
   `<data_dir>/remotes/<source>/objects/<sha256><extension>`. `manifest.json`
   maps the paths to them. A path sent by the page is therefore only a label:
   it is never joined to a folder, so it cannot escape one. Absolute paths and
   `..` are refused all the same.
4. **The commit is the replacement of `manifest.json`** (`mkstemp`,
   `os.replace`, under `flock`), and it is refused while any content is
   missing. An interrupted sync therefore changes nothing: no document is
   deleted, and the contents that did arrive are not sent again. Unused
   contents are deleted after a day.
5. **Deletions follow the folder**, as for every mirror source, but only from a
   committed, complete listing. Further guards:
   - an empty listing is refused;
   - a file the browser could not read, or that is too large, is listed as a
     problem and keeps its document;
   - the ingest's mass-deletion guard applies: the page asks the owner, and an
     automatic sync stops and waits for the answer;
   - `keep_missing` turns the source into an archive;
   - a source without a manifest (a restored database) deletes nothing.
6. **Repeats are cheap.** The fingerprint is the content hash: an unchanged
   file is neither sent nor read, a changed one re-embeds only its new chunks.
7. **Provenance** is in the document's address, `<computer>:<folder>/<path>`,
   which every search result shows, and in its metadata.
8. **What is taken**: supported extensions, no hidden files or folders, the
   source's `exclude` and `max_bytes`, at most 10,000 files and
   `dashboard.max_upload_mb` in total. The server applies these rules whatever
   the page does. Secrets are scrubbed by the pipeline, as for every source.

9. **The folder is remembered in the browser**, not here: a handle in
   IndexedDB, together with the hashes of unchanged files. "Sync now" uses it
   at any time, and an option repeats the sync every 15 minutes while the page
   is open.
10. **A sync is a job** of kind `folder-sync`, with progress and Cancel in the
    Jobs section. `jobs.kind` is free text, so the schema does not change. The
    job runs in the dashboard's process; if the page goes silent for two
    minutes the job is closed as failed. Its outcome cannot be retried from
    here, because only the page can read the folder.
11. **The requests pass the dashboard's existing checks** (ADR 5: Host, Funnel
    refusal, login, Origin, CSRF). No new address, token or MCP tool.

### What browsers allow

Checked on 2026-12-22 in MDN, the Chrome documentation, the Chromium source and
Chromium 156 on Linux.

| Limit | Consequence |
|---|---|
| Only Chrome, Edge and other Chromium browsers can remember a folder (`showDirectoryPicker`); Firefox and Safari cannot | there, "Send once" asks for the folder each time; still only changes are sent |
| A page never learns the absolute path, only the folder's name | the document address starts with that name |
| Reading stops when the page closes | the sync continues from there next time; nothing runs in the background without a page |
| HTTPS or localhost is required | the card says so on a plain HTTP address |
| A few seconds after a reload the browser withdraws the permission. At the next click it offers "Allow on every visit" | with that answer automatic syncs work on every visit; without it, one click per visit |
| System folders are refused, dropped or chosen. On macOS that is all of `~/Library` except iCloud, `CloudStorage` and `Containers` | "Send once" uses the older file input, which has no such check |

### OpenWhispr

OpenWhispr keeps dictations and notes in SQLite: `transcriptions.db` in
`~/Library/Application Support/open-whispr/` on macOS, in WAL mode, so the
latest rows can be in `transcriptions.db-wal`. The same database holds calendar
tokens and contacts, and the folder holds credentials. So when a listing has
`transcriptions.db` at its top, only those two files are taken. At commit the
server copies the finished dictations (one document per day) and the notes
(one each) into a records file and deletes the received database.
The browser refuses to remember that folder, because it is below `~/Library`.
Two routes remain:

- **"Send once"** on the data folder: dictations and notes, by hand each time.
  On Linux it works for a folder the browser protects; it has not been tried
  on a Mac.
- **OpenWhispr's "Save notes as files"** into a folder below Documents, synced
  automatically like any folder of Markdown files. The dictation history is
  not in it.

## Consequences

- A folder is as fresh as the last time the dashboard was open on that
  computer. A sync without a browser would need a program there, which the
  owner did not want.
- The received files are a second copy on this machine, readable only by the
  owner's account. Backups do not include them: after a restore on a new
  machine, sync again.
- Another browser or profile does not know the folder: choose it there again;
  contents already received are not sent twice.
- Removing the source deletes the received files. Its documents follow the
  usual choice of ADR 9.
