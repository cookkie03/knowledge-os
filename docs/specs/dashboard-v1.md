# Dashboard v1: specification

Status: Implemented on branch claude/monitoring-ui-b72442; awaiting the owner check of section 11. Issue #36. Decisions: ADR 4 (process, stack,
versions, layout), ADR 5 (network boundary), ADR 6 (actions). Terms:
[GLOSSARY](../GLOSSARY.md). Layout reference: variant A ("cockpit") on the
`prototype/dashboard` branch.

## 1. Goal

One page, opened from any device on the owner's tailnet, that shows whether
Knowledge OS is healthy and what each source and job is doing, and offers the
v1 actions of ADR 6 with confirmation. Everything else keeps working when the
dashboard is stopped.

Done when the owner's check in section 11 passes.

## 2. Scope

In v1:

- Overview: overall status, totals, last run of each source, candidate facts,
  timers, health, action buttons.
- Sections: Sources, Facts (with history), Duplicates, Logs, Jobs.
- Actions: fact confirm / retire / supersede; start ingest, capture, dream,
  backup.
- Live updates over Server-Sent Events.

Not in v1: search and document browsing (v2); a `jobs` table, cancel, retry,
reindex, restore, source configuration (v3); search quality, graph, the #38
review queue (later). Chunk text is never shown in v1.

## 3. Code layout

A new package `src/knowledge_os/dashboard/`, at the same layer as `agents/`:

```text
cli  ->  agents, dashboard  ->  search, memory, maintenance, ingest  ->  store  ->  text, config
```

`dashboard` never imports from `agents` or `cli`. ARCHITECTURE.md and the
ADR 3 package list are updated.

| File | Responsibility |
|---|---|
| `dashboard/server.py` | `ThreadingHTTPServer`, routing, the request checks of section 6, JSON and static responses, `serve(config, host, port)` |
| `dashboard/views.py` | Read model: builds the JSON of every GET endpoint from a read-only connection; no HTML |
| `dashboard/security.py` | The request checks of section 6 |
| `dashboard/actions.py` | POST handlers: validate input, call `memory` or start jobs |
| `dashboard/jobs.py` | Dashboard jobs (dream, backup), their in-memory table and `dashboard-jobs.log` |
| `dashboard/system.py` | Thin wrappers around `systemctl --user` and `journalctl --user` (argument lists, timeouts, "unavailable" when missing) |
| `dashboard/events.py` | The change watcher thread and the SSE client registry |
| `dashboard/static/index.html`, `app.js`, `app.css` | The page; served from the package |

Each file stays under about 400 lines.

Shared changes outside the package:

- `store/db.py`: new `open_store_readonly(path)`. It opens
  `file:<path>?mode=ro` as a URI, sets `PRAGMA query_only = ON` and
  `busy_timeout`, and never runs the schema script. It fails with a clear
  `StoreError` when the file does not exist.
- `store/vectors.py`: the private `_published_generation` gets a public
  wrapper `published_generation(data_dir)`, so the dashboard can compare it
  with `db.generation` without loading the snapshot.
- New top-level module `logfiles.py`: `rotate(path)` (moved from
  `agents/hooks.py`, which then imports it) and `tail(path, lines)`, which
  reads at most the last 256 KiB.
- `is_loopback(host)` moves from `agents/mcp_server.py` to `config.py`, so
  `kos mcp` and `kos dashboard` share one check.

## 4. Configuration

New section, all keys optional:

```toml
[dashboard]
host = "127.0.0.1"         # must be a loopback address (ADR 5)
port = 8744
allowed_hosts = []          # extra accepted Host names, e.g. the machine's tailnet name
allowed_logins = []         # optional Tailscale-User-Login allowlist; empty = no check
watch_seconds = 3           # how often the change watcher looks
```

`load_config` validates the types. A non-loopback `host` is a configuration
error.

## 5. CLI, service and install

- `kos dashboard [--host HOST] [--port PORT]`: the flags override the
  configuration. A non-loopback host exits with status 1 and a message naming
  ADR 5. The command prints the local URL and the `tailscale serve` command of
  ADR 5 with the configured port, but never runs it.
- `deploy/systemd/kos-dashboard.service`, modelled on `kos-mcp.service`:
  `ExecStart=@KOS@ dashboard`, `Restart=on-failure`.
- `install.sh` installs the unit with the others but does not enable it, the
  same as `kos-mcp.service`. The user guide shows
  `systemctl --user enable --now kos-dashboard.service` and the `tailscale serve`
  line.
- `kos doctor` calls `GET /healthz` on the configured port with a 2 s timeout.
  It reports `ok` when the dashboard answers and `info: dashboard not running`
  otherwise. A dashboard that is not running is not a failure.

## 6. Request checks (ADR 5)

Every request goes through these checks, in this order. The first failure
answers with an error and a short plain-text reason.

1. A `Tailscale-Funnel-Request` header is present: 403.
2. The `Host` name, without its port, is not `localhost`, `127.0.0.1`, `::1` or
   in `allowed_hosts`: 403.
3. `allowed_logins` is not empty and `Tailscale-User-Login` is not in it: 403.
4. POST only:
   - `Origin` must be present and its host must pass check 2;
   - `Content-Type` must be `application/json`;
   - the body must be at most 16 KiB;
   - `X-KOS-CSRF` must equal the process token, compared with
     `hmac.compare_digest`.
   Any failure is a 403, or a 413 for an oversized body.

The CSRF token is generated at start with `secrets.token_urlsafe(32)`, stored
only in memory and embedded in the served `index.html`. It is never logged.

Every response carries:

- `Cache-Control: no-store`;
- `X-Content-Type-Options: nosniff`;
- `X-Frame-Options: DENY`;
- `Referrer-Policy: no-referrer`;
- `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'`.

The page loads nothing from other origins.

`GET /healthz` passes checks 1 and 2 only and returns `{"ok": true}`.

## 7. HTTP API

All bodies are JSON. Errors return `{"error": "<message>"}` with 400, 403, 404,
409 or 500. Tracebacks are logged to stderr (journald), never sent to the client.

### Reads

| Endpoint | Content |
|---|---|
| `GET /` | `index.html` with the CSRF token |
| `GET /static/<file>` | Files from `dashboard/static/` only: the name is checked against the directory listing, with no path joining of user input |
| `GET /api/overview` | `status` (`ok` / `warn` / `bad` plus reasons), `totals` (`runs.totals`), `sources` (`runs.source_summary`), `candidates` (count), `timers`, `health`, `jobs` (running and last 10) |
| `GET /api/sources` | `runs.source_summary` plus each source's kind from the configuration |
| `GET /api/facts?status=&category=&limit=` | `memory.list_facts`; `limit` at most 500 |
| `GET /api/facts/<id>/history` | `memory.history` |
| `GET /api/duplicates?near=0|1` | `maintenance.duplicates`. The exact report is cached per database generation; `near=1` is computed only on request, at most once per generation |
| `GET /api/logs/<name>?lines=N` | `N` at most 1000. `name` must be one of `hooks`, `capture`, `dashboard-jobs`, `journal-sync`, `journal-capture`, `journal-mcp`, `journal-dashboard`. Every line passes through `scrub` before it is sent |
| `GET /api/events` | SSE stream (section 8) |

The overview `status` is computed in `views.py` with these rules:

- **bad**: a source whose last run is `failed`, an unreachable embedder, an
  inactive `kos-mcp` unit while it is enabled, or an unreadable database;
- **warn**: `unreadable > 0` in a source's last run, a stale snapshot, a last
  backup older than 48 h, or less than 5 % free disk;
- **ok**: none of the above.

The `health` object contains:

- database and WAL size;
- free disk (`shutil.disk_usage`);
- `generation` and `published_generation`;
- the embedder's model, dimensions and reachability (`available_models()`,
  cached for 60 s, 2 s timeout);
- the newest file in `<data_dir>/backups` and the count kept;
- the time of the last line in `hooks.log`.

`timers` holds the following values for `kos-sync` and `kos-capture`. Each
value is `null` when systemd is unavailable.

- From `systemctl --user show` on the `.timer`: `LastTriggerUSec` and
  `NextElapseUSecRealtime`.
- From `systemctl --user show` on the `.service`: `ActiveState`, `Result` and
  `ExecMainExitTimestamp`.

`kos-mcp` reports only `ActiveState`.

Statuses of source runs are those written by the pipeline: `running`, `ok`,
`failed`. Stats keys are those of `ingest/pipeline.py`: `scanned`,
`unreadable`, `unchanged`, `added`, `updated`, `kept`, `empty`, `failed`,
`deleted`, `embedded_chunks`, `seconds`. The details of problem entries are not
stored in `source_runs`; v1 shows their count and the journal lines.

### Actions (ADR 6)

| Endpoint | Body | Calls |
|---|---|---|
| `POST /api/facts/<id>/confirm` | `{}` | `memory.confirm(db, id, origin="dashboard")` |
| `POST /api/facts/<id>/retire` | `{"reason": str}` (max 500 chars) | `memory.retire(..., origin="dashboard")` |
| `POST /api/facts/<id>/supersede` | `{"text": str}` (1 to 2000 chars) | `memory.supersede(db, embedder, config, id, text, origin="dashboard")` |
| `POST /api/jobs/<kind>` | `{}` | `kind` in `ingest`, `capture`, `dream`, `backup` |

- **Fact actions** open a write runtime (`open_runtime`) for the request and
  close it afterwards; reads keep using the read-only connection. A `FactError`
  becomes 409 with its message.
- **`ingest` and `capture`** run `systemctl --user start --no-block
  kos-sync.service` (or `kos-capture.service`). If the service `ActiveState` is
  `active` or `activating`, the answer is 409 "already running". If systemd is
  unavailable, the answer is 409 with that reason.
- **`dream` and `backup`** run `[sys.executable, "-m", "knowledge_os", kind]`
  with `start_new_session=True`. stdout and stderr go to a pipe, and a waiter
  thread collects them. One job per kind: a second request while one runs gets
  409. When the job ends, one line is appended to `<data_dir>/dashboard-jobs.log`:
  ISO time, command, exit status and the last 2000 characters of output, after
  `scrub`. The log is rotated with `logfiles.rotate`.
- Every action is also logged to stderr as one line: time, action, target and
  outcome.

Known v1 limit: if the dashboard restarts while `dream` or `backup` runs, the
job finishes but its line is not written. v3 replaces this with the `jobs`
table.

## 8. Live updates

`events.py` runs one daemon thread. Every `watch_seconds` it reads a small
fingerprint:

- `generation`;
- the `(source, started_at, finished_at, status)` rows of `source_runs`;
- `MAX(id)` of `fact_events`;
- the sizes and mtimes of the log files;
- the running dashboard jobs;
- the `ActiveState` of the sync and capture services.

For each part that changed, it sends
`event: change\ndata: {"parts": ["sources", "facts", ...]}` to every client.
Every 15 s it also sends a comment line as a heartbeat.

The page opens one `EventSource('/api/events')` and refetches only the
endpoints of the changed parts. The browser reconnects by itself. The server
accepts at most 8 SSE clients and answers 503 beyond that. Client threads end
when a write fails.

## 9. Page

- Layout of prototype variant A:
  - a left sidebar with the sections Overview, Sources, Facts, Duplicates, Logs
    and Jobs, which becomes a horizontal bar on narrow screens;
  - on the overview, a row of key numbers, then cards: Sources and Candidate
    facts on the left; Actions, Timers and Health on the right.
- Text in English. Times are shown as relative ("5 min ago"), with the ISO time
  in the `title`.
- Hash routing: `#/sources`, `#/facts`, and so on. No framework, no build step.
- All data enters the DOM through `textContent` or `createElement`, never
  through `innerHTML` with server data.
- Every action opens a confirmation dialog that says what will happen. It
  includes the `systemctl` or `kos` command for jobs, and the fact text and new
  status for fact actions. After the action, a toast shows the outcome and the
  affected panel refreshes.
- Job buttons are disabled, with the reason in a tooltip, while the job runs or
  when systemd is unavailable.
- A "live" indicator shows the SSE state: connected, reconnecting or offline.

## 10. Tests (offline, synthetic data only)

`tests/test_dashboard.py`, with a server started on an ephemeral loopback port,
a temporary data dir and the hash embedder. `system.py` is replaced by a fake,
so no real `systemctl` runs.

- **Request checks**:
  - funnel header → 403;
  - foreign `Host` → 403;
  - an allowed host from configuration → 200;
  - login allowlist on and off;
  - POST without `Origin`, with a foreign `Origin`, without or with a wrong
    CSRF token, with the wrong content type, or with an oversized body → 403
    or 413;
  - `/healthz` works.
- **Static files**: path traversal attempts (`/static/../config.py`, encoded
  variants) → 404.
- **Non-loopback host**: refused by `kos dashboard` and by the configuration.
- **Read endpoints**: correct JSON on a seeded store, empty store, missing
  database file. Log lines are scrubbed (a synthetic token in `hooks.log` never
  appears in the response).
- **Read-only**: `open_store_readonly` refuses writes; the dashboard never
  creates the database.
- **Fact actions**:
  - each action changes the status and appends a `fact_events` row with
    "dashboard";
  - an invalid transition → 409;
  - text length limits → 400.
- **Jobs**:
  - ingest and capture call the fake `systemctl` with the right arguments;
  - a second start while active → 409;
  - dream and backup write one line to `dashboard-jobs.log`;
  - a second concurrent start → 409.
- **SSE**: a change to `source_runs` or `facts` produces a `change` event with
  the right parts; the client limit is enforced.
- **Doctor**: reports `ok` when the dashboard answers and `info` when it does
  not.

`ruff check src tests` and `pytest` pass.

## 11. Owner check at the end of v1

1. `kos dashboard` starts; `http://127.0.0.1:8744` shows the overview with real
   numbers.
2. `kos dashboard --host 0.0.0.0` is refused.
3. After the one-time `tailscale serve` commands of ADR 5, the page opens from a
   phone at `https://knowledge.<tailnet>.ts.net/`.
4. Starting a capture from the page shows it running, then finished, without
   reloading.
5. Promoting or retiring a candidate fact asks for confirmation and appears in
   `kos facts` history with "dashboard".
6. `systemctl --user stop kos-dashboard.service`: CLI, MCP, hooks and timers
   keep working.

## 12. Suggested order of work

1. `open_store_readonly`, `published_generation`, `logfiles.py`, the move of
   `is_loopback`, the `[dashboard]` configuration.
2. `views.py` and the read endpoints, with `server.py` and the request checks.
3. `events.py` (SSE).
4. `system.py` and `actions.py`.
5. The page.
6. CLI subcommand, systemd unit, `install.sh`, `kos doctor`, USER_GUIDE and
   ARCHITECTURE.
