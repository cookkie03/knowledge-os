# Glossary

**Source**: a configured origin of documents (a chat export, a folder, a Notion
workspace, a Drive mirror), named in the configuration and handled by one source
adapter.

**Source adapter**: the module that turns one kind of source into documents.
It exposes `scan` (cheap list of refs with fingerprints) and `load` (full
content of one ref), and optionally `prepare` (e.g. mirror a remote drive).

**Ref**: one item reported by a scan: a stable `uri` inside the source and a
`fingerprint` that changes whenever the item changes.

**Document**: one indexed item of one source (a conversation, a file, a page),
identified by `(source, uri)`.

**Chunk**: a piece of document text, identified by the SHA-256 of its normalized
content. Identical text is one chunk, embedded once.

**Provenance**: the ordered links from documents to their chunks. A chunk can
belong to many documents; every link is kept.

**Embedding identity**: the model name and vector dimensions the whole index was
built with. Mixing identities is refused; `kos reindex` changes it.

**Generation**: a counter increased by every committed change to chunks.
Derived data (the vector snapshot) is valid for exactly one generation.

**Vector snapshot**: the memory-mapped copy of all chunk vectors used for search,
rebuilt when its generation is stale and published atomically.

**Identifier boost**: a score bonus for chunks that contain, verbatim, an
identifier found in the query (UUID, path, file name, error code, e-mail).

**Fact**: a short durable statement for agents (a preference, a decision), with a
status: `candidate`, `active`, `superseded` or `retired`, an evidence count and a
full event history.

**Dreaming**: the nightly, deterministic consolidation of facts: promote
candidates with enough independent evidence and report similar facts for
review. Nothing is merged on similarity.

**Session source**: a source holding agent sessions (Claude Code, Codex,
OpenCode). `kos capture` refreshes these.

**Capture**: a *targeted* ingest run over session sources, started by the
session-end hook or the capture timer. It takes no lock, deletes nothing and
collects no garbage, so it can run next to a full ingest.

**Data directory**: the folder holding the database, the vector snapshot, the
ingest lock, mirrors, backups and logs (default `~/.local/share/knowledge-os`).

**Archive source**: a source whose originals disappear on purpose (pruned
transcripts, chat exports). Its documents are kept when the original vanishes;
mirror sources (folders, Drive, Notion) follow deletions.

**Problem entry**: an item a scan found but could not read, reported as
`{"problem": reason}` plus its `uri` when known. The ingest logs it, keeps
its document, and deletes nothing in a run with a problem of unknown identity.

**Mass-deletion guard**: the rule that refuses a run which would delete more than
a configured share of a source's documents.

**Dashboard**: the optional browser UI started by `kos dashboard`. It shows the
state of sources, runs, facts, duplicates, logs and system health, and offers a
few confirmed actions. Everything keeps working when it is stopped.

**Embedding status**: the outcome of the latest query embeddings (when one last
worked, when one last failed and why), recorded by every process that embeds a
query in `embedding_status.json` in the data directory. It is a hint for
people, shown by the dashboard; it never changes ranking.

**Dashboard action**: a change started from the dashboard (a fact transition or
starting a job), always confirmed by the user and carried out by the same code
the CLI and MCP use.

**Job**: one run of a long command (ingest, capture, reindex, dream, backup,
restore, purge), recorded in the `jobs` table with its arguments, origin,
progress and outcome (ADR 7). Its *origin* says who started it: `cli`,
`systemd`, `dashboard` or `hook`.

**Lost job**: a job recorded as running whose process no longer exists (it was
killed or the machine stopped). It can be retried.

**Source type description**: the list of settings a source type accepts, with
their kinds and defaults (`ingest/source_types.py`). The dashboard builds its
forms from it, and every source write is validated against it.

**Purge**: deleting every document of a removed source, as a job, keeping the
chunks other documents still use.

**Safety backup**: the copy `pre-restore-<time>.db` written just before a
restore replaces the live database.

**Search diagnostics**: the stage times, search size and per-hit scores of one
dashboard search, returned with its hits and never stored. Not a query log.

**Accepted host**: a host name the dashboard answers to: `localhost`,
`127.0.0.1` or one listed in `[dashboard] allowed_hosts`. Requests for any other
`Host` are refused, against DNS rebinding.
