# 8. `kos restore` copies a verified backup into the live database

Date: 2026-12-17
Status: Accepted by the owner (new CLI command approved 2026-12-17). Dashboard v3, issue #36.

## Context

`kos backup` writes consistent copies with SQLite's backup API, but there is
no way back short of stopping every service and copying a file by hand. The
MCP server, hooks and the dashboard keep connections open, so replacing the
file under them is unsafe. Issue #36 asks for a restore workflow with explicit
confirmation and safety checks.

## Decision

1. **New command `kos restore BACKUP [--yes]`** (a change to the frozen CLI
   contract, approved by the owner). Without `--yes` it prints what it would do
   and exits. The dashboard calls the same function.
2. **Only files in `<data_dir>/backups/` are accepted**, given by name; the
   resolved path must stay inside that folder.
3. **Checks before anything changes**, each one a refusal with a reason:
   - the ingest lock is free (no ingest, reindex or other restore runs);
   - the backup opens read-only and `PRAGMA integrity_check` answers `ok`;
   - its schema version is not newer than this program's;
   - its embedding identity equals the live one (otherwise a reindex would be
     needed; the message says so).
4. **Steps, under the ingest lock**:
   1. a safety backup of the live database, named `pre-restore-<time>.db`,
      kept outside the normal pruning;
   2. the backup is copied to a staged file next to the backups, and the
      staged copy is prepared: the schema script runs (upgrading an older
      backup), the live `jobs` rows replace the backup's, the live sources
      are kept when the backup predates the `sources` table (ADR 9), and
      `generation` is set above both the live and the backup's value so the
      vector snapshot is rebuilt;
   3. SQLite's backup API copies the staged file into the live database in
      one step. It takes the write lock and replaces pages in place, so open
      readers simply see the restored state at their next transaction. An
      interruption before this step leaves the live database untouched.
5. The restore is a job (ADR 7) and its row is part of the copied history.

## Consequences

- Facts, documents and source settings return to the backup's state;
  everything indexed since is gone until the next ingest. The confirmation
  dialog shows the backup's time and its totals next to the live ones.
- The safety backup makes a restore itself reversible.
