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

**Index format**: the chunk sizes, chunking version and header the whole index was
built with, recorded in `meta.chunking`. A change is reported, not refused.

**Generation**: a counter increased by every committed change to chunks.
Derived data (the vector snapshot) is valid for exactly one generation.

**Vector snapshot**: the memory-mapped copy of all chunk vectors used for search,
rebuilt when its generation is stale and published atomically.

**Identifier boost**: a score bonus for chunks that contain, verbatim, an
identifier found in the query (UUID, path, file name, error code, e-mail).

**Title boost**: a score bonus for candidates whose document title shares words
with the query (`search.title_boost` times the share of the query's words of four
letters or more).

**Fact**: a short durable statement for agents (a preference, a decision), with a
status: `candidate`, `active`, `superseded` or `retired`, an evidence count and a
full event history.

**Valid time**: from when to when a fact holds in the world (`valid_from`, the
first day; `valid_to`, the first day it no longer holds). Empty means unknown.

**Record time**: when Knowledge OS learned or changed something: `created_at` and
the event history of a fact. It never stands in for valid time.

**Confirmed fact**: a fact the owner stated or confirmed, or an agent stored with
`confirmed=true`. A candidate promoted only by repeated evidence is active but
not confirmed.

**Proposal**: a suggested change to memory, with its evidence, waiting for a
decision or recording one (`proposals` table). Its status is `open`, `accepted`,
`rejected` or `obsolete` (a fact it is about is no longer live).

**Conflict kinds**: *contradiction* (two incompatible statements), *update* (a new
value from a stated day), *supersession* (a later confirmed value without a
day), *retraction* (the older statement no longer holds), *duplicate* (the same
statement in other words).

**Contested fact**: a live fact with an open conflict proposal. It is always
returned together with the fact that contradicts it. Contested is derived, not a
status.

**Automatic supersession**: the only change to an active fact made without a
person: same subject and scope, an explicit later start that has arrived, and a
confirmed source (ADR 11, ADR 15).

**Dreaming**: the nightly, deterministic consolidation of facts: promote
candidates with enough independent evidence, compare the facts that changed since
the last cycle, and open proposals for conflicts. It resumes from a checkpoint and
writes a **dream report** for each cycle in `<data_dir>/dreams/`.

**Local model**: an optional small language model served by Ollama, used only by
nightly jobs and off by default (`[llm]`, ADR 12).

**Opinion**: what the local model says about an open proposal. It can change the
suggested resolution, never the facts or their contested state.

**Proposed new fact**: a proposal of kind `new-fact`: a statement found
in the user's words of a new session, by the rules or by the local model, with the
quotation, its position and the documents it comes from. It becomes a fact only when
accepted; the fact's `sourced` event then names the proposal.

**Source of a fact**: a citation in `fact_sources`: the document, the quotation and
the date. It keeps its own copy, so it stays when the document is deleted (ADR 21).

**Knowledge page**: what is known in one scope (`global` or a project folder),
computed from the facts on each read: grouped by category, with doubts apart and the
sources of each fact. It can be read as of a past day (ADR 22).

**State of a source**: `current` when the document still contains the quotation,
`changed` when it does not, `gone` when it is not indexed any more.

**Cue**: words that announce a statement worth remembering ("abbiamo deciso", "I
always use"). The rules propose only sentences that contain one (ADR 20).

**Shift**: the bounded part of a night in which jobs may question the local model:
a time budget and a check of the machine's resources before every question.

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

**Review queue**: the proposals waiting for a decision, in `kos review` and in
the dashboard's Review section; a fact with an open conflict is *contested* until
one is decided.

**Query history**: the optional, expiring file of past searches (ADR 14), off
by default; the prompt hook is never recorded in it.

**Accepted host**: a host name the dashboard answers to: `localhost`,
`127.0.0.1` or one listed in `[dashboard] allowed_hosts`. Requests for any other
`Host` are refused, against DNS rebinding.

**Public mode**: the HTTP MCP server with a login, for clients outside the
tailnet (ADR 19). Off by default; stdio never needs it.

**Approved client**: an application the owner let in by typing the password on
the login page. Before that it is only *registered*, which anyone can do.

**Grant**: what one approval gives: a current access token and a current
refresh token. Using an old refresh token ends the grant.

**Graph layer**: nodes (chunks and documents) and edges derived from the
store, used to widen search results (ADR 10). Deterministic edges are derived
data, rebuilt for each generation like the vector snapshot.

**Explicit link**: a link a document makes to another document of the same
source: a `[[wikilink]]`, a relative Markdown link, or a Notion relation or
page link. Stored per document in `document_links` with the target as the
link names it, so a link to a document not indexed yet *dangles* and
resolves once the target is indexed. Links never leave the source's root.

**Edge evidence**: the chunks, documents or facts that justify an edge. An
edge disappears when its last evidence goes.

**Seed**: a dense or identifier hit used as a starting point for graph
expansion.

**Personalized PageRank (PPR)**: a random walk that restarts at the seeds; its
scores rank nodes connected to the query's hits.

**Protected top**: the first dense results (3 by default), which graph
expansion may not displace.

**Via**: the optional explanation on a result that names the edge and the hit
it was reached from.

**Benchmark gate**: the four conditions (no regression on the existing
queries, a gain on the multi-target set, bounded latency, bounded rebuild
cost) a retrieval change must pass to become the default.

**Valid time**: when a fact holds in the world (`valid_from`, `valid_to`),
as opposed to record time, when Knowledge OS learned it (`created_at` and
`fact_events`).

**Contested fact**: an active fact with an open conflict proposal against it;
`recall` returns it together with the contradicting fact.

**Proposal**: a suggested change to facts (supersede, retire, split by
validity) with its evidence, waiting for review with `kos review`.

**Local model tasks**: the opt-in nightly uses of the local model
(`conflicts`, `facts`, `graph`), each switched on by the owner (ADR 12).

**Background work**: work nobody waits for (ingest, capture, reindex, the
model step of a dream). It runs in small units that wait for room (ADR 13).

**Waiting job**: a running job that has no room to go on; its stage says why.

**Remote folder**: a folder of another computer that its browser sends through
the dashboard (ADR 17).

**Listing**: the description of a remote folder sent by the page: path, size,
date and hash of every file.

**Manifest**: the last committed listing of a remote folder; the ingest reads
only what it names.

**Folder sync**: one exchange of listing, missing contents and commit, shown as
a job of kind `folder-sync`.

**Embedding-free fallback**: the search path used when the embedder is
unavailable: keyword and identifier hits, plus projects named in the query,
seed PPR over the document and project edges (ADR 10).
