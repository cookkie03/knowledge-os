# Project instructions

Knowledge OS: a local-first memory and retrieval engine for coding agents. Map
and flows: [ARCHITECTURE.md](ARCHITECTURE.md). Terms: [docs/GLOSSARY.md](docs/GLOSSARY.md).

## Repository privacy

The repository is public. Never commit private content: no real conversations, queries derived from them, page or file titles, personal names, personal paths, hostnames, IPs or tokens. Tests use synthetic fixtures only.

## No free models

Never use free models on this repository, for anything (tests, implementation, review, exploration, summaries), through any tool. Free providers retain prompts and train on them, and work here carries the owner's personal data. A model counts as free when its name, alias, provider route or agent name contains "free", "pubblico" or "key", in any case. If in doubt, treat it as free.

## Layout and boundaries

- Packages follow responsibilities (ADR 3): `cli/`, `agents/`, `ingest/` (with `ingest/sources/`), `store/`; shared modules at the top level. No `utils` modules.
- Imports point inward: `cli -> agents -> search/memory/maintenance/ingest -> store -> text/config`. No cycles.
- Keep files under about 400 lines; split by responsibility, not by size alone.
- Frozen contracts: the SQLite schema and snapshot layout, MCP tool names and arguments, CLI commands and flags, hook commands, `knowledge_os.cli:main` and `python -m knowledge_os`. Changing one needs the owner's approval.
- One shared Python runtime, one embedded SQLite file under the data directory (ADR 2). No database servers. No new dependencies without approval.

## Code style

Code must be readable by a beginner. Prefer explicit, straightforward Python over clever constructs: plain functions and dicts, simple loops, `argparse`. Use a dataclass, a context manager or a comprehension only when it is the clearest option. Never trade away validation, error handling or data integrity for brevity.

Put a short comment before each function and class saying why it exists, and document invariants, side effects and non-obvious edge cases (security, data integrity, concurrency) in complete English sentences. Do not narrate obvious code; keep comments true when code changes.

## Non-negotiable safety requirements

- **Atomic writes**: database changes go through `BEGIN IMMEDIATE` transactions; other files are written with `tempfile.mkstemp` and `os.replace`, and files in the data directory that are not secrets call `shared_files.share` before the rename so a second account keeps access; shared state is guarded with `fcntl.flock`.
- **Provenance**: deduplication must never lose a source; every document keeps its links to its chunks.
- **Path validation**: resolve paths before reading or writing; never follow symlinks out of a configured root.
- **Secrets**: scrub before chunking; never log tokens.

## Working on the code

- Tests and lint: `pytest` and `ruff check src tests` (CI runs both). Tests are offline: temporary data dirs and the hash embedder.
- Validate ingest changes on synthetic samples only; never run a full ingest on real data.
- The owner's `kos` is an editable install of the main checkout and runs as services: work on a branch in a separate worktree, never switch branches in the main checkout.
- Use Graphify, if available, to locate code before reading it; verify against the source.
