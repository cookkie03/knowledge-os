# 14. An optional query history in its own file

Date: 2026-12-22
Status: Accepted. Decided by the owner ("optional history", against the
recommendation of no history). Issue #36; amends ADR 4.7.

## Context

Issue #36 asks to "inspect recent or sampled queries" to find searches that
go badly. Dashboard v4 shows diagnostics for the search being run, stored
nowhere (spec v4 section 4). Seeing which searches go badly over time needs
them stored. Queries are often personal: a stored copy is one more place where
private text lives.

## Decision

1. **Off by default.** It is switched on in `config.toml`:

   ```toml
   [history]
   enabled = true
   days = 30        # entries older than this are dropped
   max_mb = 5       # the oldest entries beyond this size are dropped
   low_score = 0.5  # a semantic search whose best dense score is below this is "low score"
   slow_ms = 2000   # a search slower than this is "slow"
   ```

   The processes read it at start, so the dashboard, `kos-mcp` and agent
   sessions pick a change up when they restart.
2. **Its own file, not a table:** `<data_dir>/query-history.jsonl`, one JSON
   line per search. This way:
   - the frozen schema does not change;
   - backups and restore never copy or bring back queries;
   - deleting the history is deleting one file.

   It is created with mode 0600. Writes take an `fcntl.flock` lock; pruning
   rewrites the file with `mkstemp` and `os.replace`.
3. **Callers:**
   - recorded: the dashboard search, `kos search` and the MCP `search` tool,
     that is the searches a person or an agent chose to run;
   - not recorded: the prompt hook. It searches with every prompt the owner
     types, so recording it would turn the history into a log of every
     prompt. If ever wanted, it needs its own switch and its own decision.
   - `recall` and fact lookups are not searches of the index and are not
     recorded.
4. **What a line holds:**
   - the time and the caller;
   - the query, passed through `scrub`, with spaces collapsed and cut to 500
     characters;
   - mode, fallback, result count, best final and dense scores;
   - total time, and the slowest stage with its time.

   No hit text and no document titles.
5. **Expiry:** entries older than `days` and the oldest beyond `max_mb` are
   dropped when a search is recorded and when the dashboard reads the
   history. Expiry therefore also runs while the history is switched off.
6. **Never elsewhere:** queries do not go to the dashboard log, the journal or
   the audit log. Deleting the history writes only the count to the audit
   log.
7. **Failure is silent:** a full disk or a permission error never makes a
   search fail; that line is simply lost.
8. **Dashboard:**
   - a History section showing whether the history is on, its limits and its
     size;
   - the entries, newest first, with their problems marked: no results,
     keyword fallback, low score, slow;
   - a "problems only" filter;
   - "Delete history", confirmed by typing `delete`.

## Consequences

- With the history on, private questions sit on disk for up to `days`. They
  are protected only by the file mode and `scrub`, which removes recognised
  secrets, not personal text.
- The history is not in backups: a restore neither brings back nor deletes
  it, and it is lost with the data directory.
- `low_score` depends on the embedding model; 0.5 suits the default model and
  may need changing with another one.
