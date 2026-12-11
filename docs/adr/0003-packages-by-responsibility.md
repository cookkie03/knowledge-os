# 3. Packages by responsibility, imports pointing inward

Date: 2026-12-11
Status: Accepted.

## Context

After the rebuild (ADR 2) the package was flat: 20 modules plus `sources/`.
`store.py` and `cli.py` had grown past 500 lines with several responsibilities
each, session sources duplicated their parsing, and shared helpers lived in
whichever module needed them first.

## Decision

1. Group modules into subpackages named after their responsibility: `cli/`,
   `agents/`, `ingest/` (with `ingest/sources/`) and `store/`. Domain operations
   used by several surfaces (`search`, `memory`, `maintenance`) and the shared
   foundation (`config`, `runtime`, `text`, `embedding`, `scrub`) stay at the
   top level. No generic `utils` module.
2. Imports point inward: `cli -> agents -> search/memory/maintenance/ingest ->
   store -> text/config`. `scrub` stays at the top level because memory scrubs
   facts too.
3. External contracts do not move: the entry point `knowledge_os.cli:main`,
   `python -m knowledge_os`, CLI commands and flags, MCP tool names and
   arguments, hook commands, the SQLite schema and the snapshot layout.
4. Files stay under about 400 lines; a longer file needs a written reason.

## Consequences

- Callers import submodules explicitly (`from .store import documents`); there
  are no re-export facades to keep in sync.
- An existing editable install keeps working without reinstalling, because the
  entry point path is unchanged.
