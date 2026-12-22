# Architecture

Knowledge OS is one Python package (`src/knowledge_os`) around one SQLite file.
Terms are defined in [docs/GLOSSARY.md](docs/GLOSSARY.md); decisions are in
[docs/adr](docs/adr).

## Module map

| Module | Purpose |
|---|---|
| `cli/` | The `kos` command: `parser.py` (subcommands), `commands.py` (runtime commands), `setup_commands.py` (`init`, `doctor`), `output.py`, `__init__.py` (`main`, dispatch) |
| `agents/` | What agent clients talk to: `mcp_server.py` (MCP tools), `hooks.py` (session-start, prompt and session-end hooks), `integrations.py` (register the server and hooks with Claude Code and Codex) |
| `dashboard/` | The optional browser dashboard (`kos dashboard`, ADR 4-6): `server.py` (HTTP server, routing), `security.py` (request checks), `views.py` (read model), `browse.py` (search with its diagnostics, document browsing), `routes.py` (API paths), `actions.py` (fact actions), `jobs.py` (start, cancel, retry jobs; audit log), `sources.py` (source management, secrets, uploads), `locations.py` (folder browser and the folders a source may use), `events.py` (live updates), `system.py` (`systemctl`/`journalctl`, running MCP processes), `static/` (the page) |
| `ingest/` | Sources to indexed documents: `pipeline.py` (scan, load, scrub, chunk, embed, write, deletion guard, lock), `chunking.py`, `convert.py` (files to text), `source_types.py` (settings of each source type) |
| `ingest/sources/` | One adapter per source type (`scan`, `load`, optional `prepare`); `conversations.py` holds rendering, JSON Lines reading and session scanning shared by the conversation sources; the Notion adapter is `notion.py` (scan, load) over `notion_workspace.py` (discovery, chosen areas), `notion_api.py` (requests) and `notion_text.py` (rendering) |
| `search.py` | Dense retrieval over the vector snapshot, identifier boost, same-document context |
| `memory.py` | Facts: lifecycle, history, recall and nightly consolidation |
| `maintenance.py` | Duplicate reports, backups, re-indexing |
| `restore.py`, `purge.py` | `kos restore` (ADR 8); deleting a removed source's documents (`python -m knowledge_os.purge`, ADR 9) |
| `jobrun.py` | Runs a long command as a recorded job: progress, SIGTERM as cancel (ADR 7) |
| `store/` | Persistent state: `db.py` (schema, connection, transactions, generation, embedding identity), `documents.py` (documents, chunks, provenance, lexical search), `runs.py` (run status, counts), `vectors.py` (memory-mapped vector snapshot), `jobs.py` (jobs table), `sources.py` (sources table) |
| `embedding.py` | Ollama embedder and the deterministic offline embedder |
| `scrub.py` | Secret scrubber applied before anything is stored or embedded |
| `config.py`, `runtime.py`, `text.py` | Configuration, wiring of config + database + embedder, text hashing and timestamps |
| `logfiles.py` | Rotation and tail reading of the plain-text logs in the data directory |

## Dependency direction

Imports point from the outside in, never back:

```text
cli, purge  ->  agents, dashboard  ->  search, memory, maintenance, restore, jobrun, ingest  ->  store  ->  text, config
                                         \-> embedding, scrub
```

`store` knows nothing about source types, search or agents: it stores source rows as plain settings. There are no import
cycles; check with any import-graph tool before adding an import that goes
outward.

## Main flows

**Ingest** (`kos ingest`, sync timer). `ingest/pipeline.run` takes the ingest
lock, then for each source: `prepare` (Drive mirror), `scan` refs, skip refs
whose fingerprint is unchanged, `load` the rest, scrub secrets, chunk, embed only
chunks whose hash is new, and write each document with its new vectors in one
transaction. Items a scan found but could not read (an unparsable record, a
file over `max_bytes`) come back as *problem entries*: they are logged and
counted, their documents are kept, and a problem of unknown identity skips
deletions for that run. Mirror sources then delete vanished documents behind
the mass-deletion guard, orphan chunks are collected, and the vector snapshot
is refreshed. An archive document is never replaced by an empty one. An adapter
whose listing can be incomplete (Notion, ADR 16) gets the indexed uris and
confirms each absence itself; one whose whole origin is out of reach aborts
its source.

**Capture** (session-end hook, capture timer). The hook spawns a detached
`python -m knowledge_os capture <transcript>`; the timer runs `kos capture`.
Both are *targeted* runs of the same pipeline over session sources: no lock,
no deletions, no garbage collection, so they can run next to a full ingest.

**Search** (`kos search`, MCP `search`, prompt hook). Embed the query, score
every chunk in the memory-mapped snapshot, add chunks that contain an
identifier from the query, then attach provenance (every document holding the
chunk) and optional neighbouring chunks of the same document.

**Memory** (`kos remember`, MCP `remember` / `update_fact`, `kos dream`).
Facts are embedded and stored with a status; every transition is appended to
`fact_events`. Dreaming promotes candidates with enough independent evidence
and only reports similar facts.

## Invariants

- Every chunk has a vector of the recorded embedding identity; a document and
  the vectors of its new chunks commit together.
- No source of a piece of content is ever lost: identical text is one chunk
  linked to every document that contains it.
- Secrets are scrubbed before chunking, so they never reach the database, the
  embedder or an agent.
- Database writes use `BEGIN IMMEDIATE`; other files are written to a temporary
  file and renamed into place.
