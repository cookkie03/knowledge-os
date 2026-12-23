# Dashboard v4: specification

Status: Built, in three pull requests (#50, #56 and the review queue). Issue #36. Builds on ADR 4-9 and
the [v1](dashboard-v1.md), [v2](dashboard-v2.md) and [v3](dashboard-v3.md)
specs.

## 1. Goal

Close issue #36. v4 adds what v1-v3 left out (section 2):

- search quality diagnostics without storing queries (section 4);
- the running MCP servers (section 5);
- an optional query history (section 8, ADR 14);
- the consolidation review queue, built on the work of the memory session
  (section 6, #38);
- the knowledge graph view, if the graph passes its gate (section 7, #37).

Sections 4, 5, 6 and 8 are built. Section 7 (the graph) is not: see there.

## 2. Issue #36 against v1-v3

### Acceptance criteria

| Criterion | State after v3 | Where |
|---|---|---|
| Health and what each source and job is doing, from one overview | Met | v1 overview: status line, sources, timers, health; v3 running jobs |
| Ingestion runs and failures inspectable down to source and stage, with error details | Met | `source_runs` stats and error per source; job stages and progress (v3); journal logs |
| Search, provenance, facts, safe memory operations | Met | v2 search and document pages; v1 confirm, retire, supersede with history |
| Jobs started and monitored; unsafe actions confirmed | Met | v3 jobs, cancel, retry; typed confirmation for restore and remove |
| UI actions use the same services as CLI/MCP and leave auditable outcomes | Met | ADR 6; `fact_events`, `jobs`, `dashboard-jobs.log` |
| The UI can be disabled without affecting the rest | Met | Separate process and unit (ADR 4.1) |
| Tests: permissions, validation, job states, errors, core workflows | Met | `tests/test_dashboard*.py`, `test_jobs.py`, `test_restore.py` |
| Docs: startup, configuration, local access, security | Met | USER_GUIDE "Dashboard"; ADR 5 |

### Monitoring scope

| Item | State after v3 | v4 |
|---|---|---|
| Search: scores, provenance, retrieval mode, latency and quality diagnostics | Scores, provenance and mode shown; no latency or ranking diagnostics | **Section 4** |
| Search: recent or sampled queries | Not shown (no query is stored) | Owner decision, section 8 |
| Integrations: MCP server health | `kos-mcp` unit state | Kept |
| Integrations: connected clients "where observable" | Not shown | **Section 5**: the running `kos mcp` processes |
| Installed hooks and their health | Hook errors only | Health also says, per agent, whether the hooks are installed (the checks of `kos doctor`) |
| Embedder, connectors | Embedder and query embeddings, source checks | Kept |
| Database locks, stale jobs, disk, backups | Lock holders as running jobs, lost jobs, disk, backups | Kept |
| Review candidate facts with evidence | Confirm, retire, supersede, history | Review queue and contested facts, **section 6** |
| Knowledge graph (not in #36) | None | Not built, section 7 |

## 3. Code

| File | Responsibility |
|---|---|
| `search.py` | `search(..., trace=None)`: fills an optional dict with stage times, search size, identifiers, dense scores and boosted chunks; hits unchanged |
| `store/documents.py` | `chunk_count(db)` |
| `dashboard/browse.py` | `search_view` returns `diagnostics` for the request |
| `dashboard/system.py` | `mcp_processes()`: reads `/proc`; `installed_hooks()` |
| `dashboard/views.py` | `health` lists the MCP processes and the installed hooks |
| `static/browse.js`, `static/sections.js` | Diagnostics card on the search page; "MCP servers" row in Health |

## 4. Search diagnostics

ADR 4.7 tied diagnostics to a query log. v4 splits the two: the diagnostics of
a search are computed for that request, returned with its hits and forgotten.
Nothing is written to disk or to the logs.

- **Stages, with milliseconds:**
  - semantic: `filter`, `embed query`, `load index`, `nearest`, `identifier boost`, `build hits`;
  - keyword: `filter`, `keyword match`, `build hits`;
  - fallback: `embed query (failed)`, then the keyword stages.
- **Size:**
  - chunks searched: all chunks, or those left by the filters;
  - nearest candidates considered: `4k + 10`;
  - identifiers found in the query (the owner's own query, echoed back).
- **Per hit:**
  - rank, chunk id, final score;
  - dense score, and whether the identifier boost raised it;
  - number of documents that hold the chunk (provenance).
- The page shows them in a collapsed "Diagnostics" card under the hits. Its
  open or closed state is kept while the page is open.
- `search()` keeps its behaviour and result when `trace` is not passed (MCP,
  CLI, hooks): one test checks that the hits are identical with and without
  `trace`.

## 5. MCP servers

Each Claude Code or Codex session starts its own stdio `kos mcp` process. The
shared HTTP server runs as `kos-mcp`. Clients cannot be observed otherwise, so
the Health card lists these processes from `/proc`:

- count, and transport (stdio or HTTP);
- how long ago each one started;
- whether a process started before the newest change to the package's code.
  Such a process still runs the old code, for example after an upgrade. The
  row then says to restart those sessions.

Only `/proc` is read; no process is signalled. On systems without `/proc` the
row reads "none running".

## 6. Review queue (#38)

The nightly cycle opens a proposal for a conflict it cannot settle (ADR 11);
`kos review` decides them. The Review section is a second front end to the same
functions (`review.py`, `store/proposals.py`): no table and no rule of its own.

- **Queue:** proposals by status (open by default, with counts), each with
  the reason, both facts (text, status, origin, recorded date, validity), the
  evidence of the rules and any opinion of the local model.
- **Proposed new facts** (`new-fact`): the proposed text, the project of the
  session and the owner's own words, each with a link to its document.
  Accepting stores the fact everywhere (`remember`) or only for that project
  (`remember-in-project`, offered when the session had a project folder). It needs the
  embedding model: without it the answer is a 503 and the proposal stays open.
- **Choices:** each proposal carries the resolutions that apply to it
  (`choices`), so a conflict never offers `remember` and the reverse.
- **Accept:** choose a resolution (the suggested one is preselected; a
  contradiction has none, so the owner must choose), see in words what it does
  to the two facts, optionally give the date of the change. Decided by
  `dashboard`.
- **Confirmation:** `supersede`, `retire-older`, `retire-newer` and `duplicate`
  withdraw or replace a fact. The dialog says so, and the server refuses them
  unless the request carries `"confirmed": true`, so a request cannot skip the
  dialog. `keep-both` and reject change no fact's status and need no flag.
- **Reject:** no conflict; the pair is not proposed again. An optional reason.
- **Audit:** the decision is in `proposals` (who, when, what) and in the
  history of the facts; `dashboard-jobs.log` gets one line without the reason
  text.
- **Contested facts:** the Facts list marks a fact with an open conflict as
  "contested" and shows the fact on the other side (text, origin, status,
  recorded date, validity) and a link to the proposal. The overview shows how
  many proposals wait; the side bar shows the number.
- **Older database:** the dashboard opens the database read-only and cannot
  upgrade it. For a file at an older schema every page answers, plainly, that the
  database needs its upgrade and which command does it (`kos init`), instead of
  failing on a missing column.

| File | Responsibility |
|---|---|
| `dashboard/review_api.py` (new) | Queue view, one proposal, accept and reject through `review.py`, the confirmation rule, the audit line |
| `dashboard/schema.py` (new) | The "needs its upgrade" check, run before every read |
| `dashboard/routes.py` | `GET /api/review`, `GET /api/review/<id>`, `POST /api/review/<id>/accept` and `/reject` |
| `dashboard/views.py`, `dashboard/server.py`, `dashboard/events.py` | Open count in the overview, a `proposals` live signal, the schema check |
| `static/review.js` (new), `sections.js`, `app.js`, `index.html`, `app.css` | Review section, contested facts in Facts, side bar count |

## 7. Knowledge graph (#37): not built

The graph has to improve retrieval first (the gate of ADR 10). It has not
passed that gate so far, so v4 has no graph page. #36 does not ask for one: it is tracked in
#37. If the graph passes later, the page is a "Graph" section with neighbours
of a document or entity, the links with their provenance, and a link from
each search hit.

## 8. Query history (owner's decision, ADR 14)

The owner chose an optional history ("recent or sampled queries", #36).
ADR 14 holds the decision and the details:

- Off by default; switched on with `[history] enabled = true` in
  `config.toml`.
- Expiry after `days` (default 30) and a size limit `max_mb` (default 5).
- One file, `<data_dir>/query-history.jsonl`, with mode 0600. It sits outside
  the database, so the schema, backups and restore are unaffected.
- The query goes through `scrub` and is cut to 500 characters. It never
  appears in the ordinary logs.
- Recorded callers: dashboard, `kos search`, MCP `search`. The prompt hook is
  not recorded: it sees every prompt (ADR 14.3).
- The dashboard History section shows:
  - the state, the limits and the size;
  - the entries, newest first, with their problems marked: no results,
    keyword fallback, low score (best dense score below `low_score`), slow
    (above `slow_ms`);
  - counts per problem and a "problems only" filter;
  - "Delete history", confirmed by typing `delete`.

| File | Responsibility |
|---|---|
| `query_history.py` (new, top level) | `record`, `search_and_record`, `read`, `delete`; expiry and size pruning |
| `config.py` | `[history]` defaults and validation |
| `cli/commands.py`, `agents/mcp_server.py` | `search_and_record("cli" / "mcp", ...)` |
| `dashboard/browse.py`, `dashboard/routes.py` | Record dashboard searches; `GET /api/history`, `POST /api/history/delete` |
| `static/history.js` (new) | History section |

## 9. Owner check at the end of v4

1. Search for something with semantic mode. Open "Diagnostics": the stages add
   up to roughly the total, and each hit shows its dense score.
2. Search for a code such as an error number or a file name. The hit that
   contains it is marked "identifier boost".
3. Switch to keyword mode: three stages, BM25 scores.
4. The Health card shows "MCP servers" with the number of open agent sessions.
   After an upgrade, it says which ones still run the old code.
5. History says "off". Set `[history] enabled = true`, restart the dashboard,
   run a few searches (one with no results): they appear, with "no results"
   marked. "Delete history" empties it after typing `delete`.
6. Facts: remember two conflicting facts (for example `kos remember "The API
   port is 8080"` and `kos remember "The API port is 9090" --candidate`). The
   first shows "contested" with the other side, and Review shows "1".
7. In Review, accept with "retire-newer": the dialog says fact 2 is withdrawn.
   After Confirm the queue is empty and the facts are no longer contested.
