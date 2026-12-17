# 6. Dashboard actions reuse application services and systemd units

Date: 2026-12-14
Status: Accepted.

## Context

The owner wants actions in the first version of the dashboard (ADR 4), not only
monitoring. Issue #36 requires that UI actions use the same validated services
as the CLI and MCP, leave an auditable outcome and ask for confirmation. There
is no job model in the store yet.

## Decision

1. **Actions in v1**:
   - facts: confirm (promote), retire, supersede;
   - start an ingest or a capture now;
   - start `dream` or `backup` now.
   Reindex, restore and source configuration are not in v1 (see ADR 4, v3).
2. **Every action asks for explicit confirmation** that summarises its effect.
3. **Fact actions call `memory.confirm`, `memory.retire` and `memory.supersede`**
   with `origin="dashboard"`, so each change is recorded in `fact_events` like
   one made from the CLI or MCP.
4. **Ingest and capture start the existing units** with
   `systemctl --user start kos-sync.service` or `kos-capture.service`. They take
   the usual ingest lock, log to journald, and the dashboard does no heavy work.
5. **Dream and backup run as a detached `kos dream` / `kos backup` subprocess.**
   The dashboard refuses a second start while one is running, and appends the
   start time, command, exit status and output to `dashboard-jobs.log` in the
   data directory, rotated like `hooks.log`.
6. Cancel and retry are not offered until the `jobs` table of v3 exists.

## Consequences

- No schema change in v1: job outcomes are read from journald,
  `dashboard-jobs.log` and `source_runs`.
- The dashboard needs `systemctl --user` to start ingest and capture; where the
  units are not installed, those two buttons are disabled with an explanation.
