# Architecture

Knowledge OS is one Python package (`src/knowledge_os`) around one SQLite file.
Terms are defined in [docs/GLOSSARY.md](docs/GLOSSARY.md); decisions are in
[docs/adr](docs/adr).

## Module map

| Module | Purpose |
|---|---|
| `cli/` | The `kos` command: `parser.py` (subcommands), `commands.py` (runtime commands), `review_commands.py` (`review`), `page_commands.py` (`pages`), `setup_commands.py` (`init`, `doctor`), `output.py`, `__init__.py` (`main`, dispatch) |
| `agents/` | What agent clients talk to: `mcp_server.py` (MCP tools), `hooks.py` (session-start, prompt and session-end hooks), `integrations.py` (register the server and hooks with Claude Code and Codex) |
| `agents/public/` | Public mode of the HTTP MCP server (ADR 19), loaded only when `[public] enabled` is true: `settings.py` (start-up checks, password), `provider.py` (clients, codes and tokens behind the MCP library's OAuth), `store.py` (the private token file), `login.py` (login page), `limits.py` (request limits), `audit.py` (audit log), `server.py` (puts them together) |
| `dashboard/` | The optional browser dashboard (`kos dashboard`, ADR 4-6): `server.py` (HTTP server, routing), `security.py` (request checks), `views.py` (read model), `browse.py` (search with its diagnostics, document browsing), `routes.py` (API paths), `actions.py` (fact actions), `jobs.py` (start, cancel, retry jobs; audit log), `sources.py` (source management, secrets, uploads), `remote_folders.py` (folder syncs driven by the page, ADR 17), `locations.py` (folder browser and the folders a source may use), `events.py` (live updates), `review_api.py` (review queue and decisions through `review.py`), `schema.py` (database needs its upgrade), `system.py` (`systemctl`/`journalctl`, running MCP processes), `static/` (the page) |
| `ingest/` | Sources to indexed documents: `pipeline.py` (scan, load, scrub, chunk, embed, write, deletion guard, lock), `chunking.py`, `index_format.py` (the chunk settings recorded in the index), `convert.py` (files to text), `source_types.py` (settings of each source type), `remote.py` (receives a folder of another computer: plan, contents, commit), `openwhispr.py` (reads OpenWhispr's database) |
| `ingest/links.py` | Outgoing explicit links of a loaded document: wikilinks, relative Markdown links, Notion relations and page links (issue #39) |
| `ingest/sources/` | One adapter per source type (`scan`, `load`, optional `prepare`); `conversations.py` holds rendering, JSON Lines reading and session scanning shared by the conversation sources; the Notion adapter is `notion.py` (scan, load) over `notion_workspace.py` (discovery, chosen areas), `notion_api.py` (requests) and `notion_text.py` (rendering) |
| `search.py` | Dense retrieval over the vector snapshot, identifier boost, title boost, same-document context |
| `query_history.py` | Optional, expiring query history in its own 0600 file (ADR 14); off by default |
| `memory.py` | Facts: lifecycle, history and recall |
| `validity.py`, `statements.py`, `conflicts.py` | Pure rules: dates of validity, what one statement says of its subject, and whether two facts conflict and how (ADR 11, 15) |
| `resolution.py` | Finds the conflicts of one fact, opens proposals, applies the automatic rule |
| `dreaming.py` | The nightly cycle: promotion, comparison of changed facts, checkpoint, report |
| `review.py` | Decisions on proposals (`kos review`) |
| `pages.py` | Knowledge pages (ADR 22): the facts of one scope with conflicts, sources and changes, computed on each read; stores nothing |
| `llm.py`, `nightshift.py` | The optional local model (ADR 12): provider and answer checking; the limits of a night (time budget; the resource check is `background.py`) |
| `classifier.py` | Conflict classification with that model, called by `dreaming.py` when `[llm] conflicts` is on |
| `cues.py`, `retain.py` | Learning from sessions (ADR 20): the sentences of the user that announce something durable, and the one place that records proposed facts |
| `extraction.py` | Proposals of new facts from new transcripts with that model, called by `dreaming.py` when `[llm] facts` is on |
| `maintenance.py` | Duplicate reports, backups, re-indexing |
| `backups.py` | The copy of a backup on `[backup] target`, and the check of the newest backup for `kos doctor` |
| `restore.py`, `purge.py` | `kos restore` (ADR 8); deleting a removed source's documents (`python -m knowledge_os.purge`, ADR 9) |
| `jobrun.py` | Runs a long command as a recorded job: progress, SIGTERM as cancel (ADR 7) |
| `background.py` | Room for background work (ADR 13): wait for memory, give way to searches, one heavy model at a time, unload it before its prompt cache grows, stop a question when memory runs short, rest |
| `store/` | Persistent state: `db.py` (schema, connection, transactions, generation, embedding identity), `documents.py` (documents, chunks, provenance, lexical search), `facts.py` (facts, events, what was known at a past moment), `proposals.py` (proposals table, contested facts), `fact_sources.py` (the passages each fact comes from, ADR 21), `runs.py` (run status, counts), `vectors.py` (memory-mapped vector snapshot), `jobs.py` (jobs table), `sources.py` (sources table), `links.py` (explicit links between documents and their resolution) |
| `embedding.py` | Ollama embedder and the deterministic offline embedder |
| `scrub.py` | Secret scrubber applied before anything is stored or embedded |
| `language.py` | Tells Italian from English by common words, to notice a translated statement |
| `funnel.py` | Recognises requests from Tailscale Funnel, for the two servers without a login (ADR 5, 19) |
| `config.py`, `runtime.py`, `text.py` | Configuration, wiring of config + database + embedder, text hashing, timestamps and link keys |
| `logfiles.py` | Rotation and tail reading of the plain-text logs in the data directory |

## Dependency direction

Imports point from the outside in, never back:

```text
cli, purge  ->  agents, dashboard  ->  query_history -> search, dreaming, review, pages, memory, maintenance, restore, jobrun, ingest  ->  store  ->  text, config, validity, funnel
                                         \-> embedding, scrub, background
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
the mass-deletion guard. At the end of the run orphan chunks are collected and the
vector snapshot is refreshed. An archive document is never replaced by an empty one. An adapter
whose listing can be incomplete (Notion, ADR 16) gets the indexed uris and
confirms each absence itself; one whose whole origin is out of reach aborts
its source.

**Capture** (session-end hook, capture timer). The hook spawns a detached
`python -m knowledge_os capture <transcript>`; the timer runs `kos capture`.
Both are *targeted* runs of the same pipeline over session sources: no lock,
no deletions, no garbage collection, so they can run next to a full ingest.

**Background work** (ingest, capture, reindex, the model step of a dream; ADR
13). The CLI gives each of these jobs a `Background`. Before every small unit
(two texts to embed, one file to load, one model question) it waits until there
is memory, no search is running and no other job uses a model; afterwards it
rests. A waiting job shows the reason as its stage. A long document saves its
embedded chunks as it goes and a reindex saves its position, so a killed job
continues where it was.

**Search** (`kos search`, MCP `search`, prompt hook). Embed the query, score
every chunk in the memory-mapped snapshot, add chunks that contain an
identifier from the query, raise candidates whose title shares words with the
query, then attach provenance (every document holding the
chunk) and optional neighbouring chunks of the same document.

**Memory** (`kos remember`, MCP `remember` / `update_fact`). Facts are embedded
and stored with a status and, when stated, their dates of validity; every
transition is appended to `fact_events`. In the same transaction a new fact is
compared with the live facts of its scope (`resolution.detect`): a conflict opens
a row in `proposals`, which makes both facts contested, or is settled by the
automatic rule. `recall` attaches the open conflicts to each fact. Accepting a proposed
fact writes its citations to `fact_sources`; the MCP tools `recall` and `list_facts`
attach the last five. `kos pages` and `get_knowledge_page` put the facts of one scope on a
page, also as of a past day, and check that each document still says what was quoted.

**Dreaming** (`kos dream`, after the nightly ingest). Promote candidates with
enough evidence; compare every fact with events after the checkpoint
(`meta.dream_fact_event`), moving the checkpoint in the same transaction as the
result; look again at open conflicts. A report goes to `<data_dir>/dreams/`.
`kos review` then accepts or rejects what is open.

With `[memory] learn_from_sessions`, `retain.run` then reads the user's words in new
transcript chunks and proposes the sentences that `cues.py` recognises, without a
model. Its position is `meta.dream_cues_chunk`.

When `[llm]` turns it on, the cycle ends with the model step
(`classifier.run`): a second opinion on new proposals, then similar pairs the
rules found nothing about; then `extraction.run`, which reads the user's words in
new transcript chunks and proposes facts with their quotation and sources. Every question goes through a `Shift`, which stops at
the time budget, when `may_continue` reports too few resources, or when memory
runs short during a question. The position
(`meta.dream_classifier`, `meta.dream_extraction_chunk`) is saved with each result. The model can add a proposal
or an opinion; it cannot change a fact, and its failure does not fail the cycle.
`kos dream` passes the check of `background.py`; without one the step does not
run and reports `skipped`.

## Invariants

- Every chunk has a vector of the recorded embedding identity; a document and
  the vectors of its new chunks commit together. A chunk without a document is
  a checkpoint of unfinished work: it is never returned by a search, and only a
  full run in which embedding never failed collects it.
- No source of a piece of content is ever lost: identical text is one chunk
  linked to every document that contains it.
- An active fact changes without a person only through the automatic
  supersession rule, which never applies to what a model found; every other suggestion is a proposal, one per pair of facts.
- Secrets are scrubbed before chunking, so they never reach the database, the
  embedder or an agent.
- Database writes use `BEGIN IMMEDIATE`; other files are written to a temporary
  file and renamed into place.
