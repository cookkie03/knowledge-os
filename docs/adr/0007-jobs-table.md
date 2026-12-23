# 7. A jobs table for every long-running command

Date: 2026-12-17
Status: Accepted by the owner (schema change approved 2026-12-17). Dashboard v3, issue #36.

## Context

Dashboard v1 knows only the jobs it started itself, in memory, plus the last run
of each source (`source_runs`) and what journald keeps. Issue #36 asks for
active, completed and failed operations with stage, progress, duration,
cancel and retry. The owner chose to record every long-running command,
wherever it starts, so the timers get a real history too.

## Decision

1. **Schema version 2 adds one table**:

   ```sql
   CREATE TABLE jobs (
       id INTEGER PRIMARY KEY,
       kind TEXT NOT NULL,            -- ingest, capture, reindex, dream, backup, restore, purge, folder-sync (ADR 17)
       args TEXT NOT NULL DEFAULT '[]',  -- JSON list of command arguments, for retry
       origin TEXT NOT NULL,          -- cli, systemd, dashboard, hook
       status TEXT NOT NULL,          -- running, ok, failed, cancelled, lost
       stage TEXT NOT NULL DEFAULT '',
       done INTEGER NOT NULL DEFAULT 0,
       total INTEGER NOT NULL DEFAULT 0,
       pid INTEGER,
       started_at TEXT NOT NULL,
       finished_at TEXT,
       summary TEXT NOT NULL DEFAULT '',
       error TEXT NOT NULL DEFAULT ''
   );
   ```

   The migration only adds tables (`CREATE TABLE IF NOT EXISTS`), so an older
   program reading a version 2 file refuses it with the usual "newer schema"
   message, and a version 1 file is upgraded in place on first open.
2. **`store/jobs.py` is the only writer.** `kos ingest`, `capture`, `reindex`,
   `dream`, `backup`, `restore` and the source purge record a row when they
   start, update `stage`, `done` and `total` as they go (at most once per
   second), and close the row with a status, a short summary and, on failure,
   the error. Each update is its own short `BEGIN IMMEDIATE` transaction.
   Summaries and errors pass through the secret scrubber.
3. **Origin** comes from the environment variable `KOS_JOB_ORIGIN`
   (`systemd` in the shipped units, `dashboard` for subprocesses the dashboard
   starts, `hook` for the session-end hook); it defaults to `cli`. No CLI flag
   is added.
4. **Cancel** sends `SIGTERM` to the job's process: for a unit, through
   `systemctl --user stop`; for a dashboard subprocess, to its process group.
   Every job command turns `SIGTERM` into the existing "interrupted" path, so
   the open transaction rolls back and the row ends as `cancelled`. Work
   already committed stays (one document, one reindex batch); an interrupted
   reindex is resumed by running it again (ADR 2 invariants unchanged).
5. **Retry** starts a new job with the same `kind` and `args`. It is offered
   for `failed`, `cancelled` and `lost` jobs only.
6. **Lost jobs**: a `running` row whose process no longer exists (checked
   with `os.kill(pid, 0)` on the same machine) is shown as `lost`, and
   rewritten as `lost` the next time any job starts.
7. **Retention**: when a job starts, rows beyond the newest 1000 are deleted.
   Captures from the session-end hook are frequent; 1000 rows cover weeks.
8. The in-memory table of v1 is replaced: the dashboard reads `jobs`. Fact
   actions keep their history in `fact_events`. `dashboard-jobs.log` stays as
   the dashboard's audit log (who started, cancelled or changed what, and the
   output of the processes it started); outcomes are read from `jobs`.

## Consequences

- Every long command writes a few extra rows; the cost is negligible next to
  embedding.
- A restore (ADR 8) keeps the live `jobs` table rather than the backup's, so
  history describes what really ran.
- `source_runs` stays: it is the per-source summary used by `kos status` and
  the MCP `list_sources` tool, which are frozen contracts.
