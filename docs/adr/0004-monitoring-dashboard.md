# 4. A read-and-act dashboard as a separate standard-library process

Date: 2026-12-14
Status: Accepted. First step of issue #36.

## Context

Issue #36 asks for a browser UI to watch and operate Knowledge OS: sources and
runs, the knowledge base, facts, jobs, logs and system health, plus safe
actions. Today the only views are `kos status`, the MCP tools and log files.
The UI must stay optional: CLI, MCP, hooks and timers keep working when it is
stopped. ADR 2 allows one embedded SQLite file and no servers; AGENTS.md forbids
new dependencies without the owner's approval.

## Decision

1. **New subcommand `kos dashboard`** (approved by the owner as a change to the
   frozen CLI contract). It runs its own process with its own systemd unit,
   `deploy/systemd/kos-dashboard.service`, on `127.0.0.1:8744` by default. It is
   not mounted on the MCP server, so a crash or restart of one never takes the
   other down.
2. **Python standard library only**: `http.server.ThreadingHTTPServer`, JSON
   endpoints, one HTML page with plain JavaScript and CSS shipped inside the
   package. No framework, no build step, no CDN: the page works offline and
   loads nothing from third parties. Starlette, although installed through
   `mcp`, is not used, because it is not a declared dependency.
3. **Reads open SQLite read-only** (`mode=ro` URI). Writes go only through the
   actions of ADR 6, using the same functions as the CLI and MCP; the frontend
   holds no business logic.
4. **Updates are pushed with Server-Sent Events.** One watcher in the server
   checks cheap signals every few seconds (the database generation, the
   `source_runs` rows, the fact count, log file sizes) and sends an event only
   when something changed; the page then fetches the affected panel.
5. **Run history without a schema change in the first version**: the last run of
   each source comes from `source_runs`; earlier runs of the timers come from
   journald (`journalctl --user -u kos-sync`, `kos-capture`).
6. **What is shown**: titles, URIs, fact texts and log lines are shown, because
   the page is reachable only by the owner (ADR 5). Chunk text is not shown in
   the first version; from v2 search hits and document pages show it
   (amended 2026-12-16 with the owner, see `docs/specs/dashboard-v2.md`).
   Tests and prototypes use synthetic data only.
7. **Delivered in versions, each followed by a short check by the owner**:
   - v1: monitoring (sources and last runs, totals, facts and their history,
     duplicate report, log tails, timer state, system health: database size,
     snapshot generation, embedder reachability, last backup) plus the actions
     of ADR 6.
   - v2: search and browsing of documents and facts.
   - v3: a `jobs` table with progress, cancel and retry, and the long or risky
     actions (reindex, restore, source configuration), each with its own ADR.
   - Later: search quality diagnostics (needs a query log, a privacy decision of
     its own), the knowledge graph (issue #37) and the consolidation review
     queue (issue #38).
   - Amended 2026-12-22 (v4, `docs/specs/dashboard-v4.md`): diagnostics of the
     search being run need no query log. They are returned with its hits and
     never stored. A stored query log remains the owner's decision.
8. The layout is responsive: desktop first, readable on a phone.
9. **Layout: the "cockpit"**: a sidebar of sections (overview, sources, facts,
   duplicates, logs, jobs), a row of key numbers, and cards for sources, facts to
   review, actions, timers and health. Chosen by the owner over a timeline, an
   attention inbox and a pipeline map; the four variants are kept on the
   `prototype/dashboard` branch.
10. Interface text is in English, like the CLI and the documentation.

## Consequences

- One more long-running user service and one more port.
- A threaded standard-library server is enough for one user; it is not meant
  for heavy concurrent load.
- Run history is partial until v3 adds the `jobs` table (a schema change that
  will need its own approval).
