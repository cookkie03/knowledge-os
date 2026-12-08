# Project instructions

## Code retrieval

Use Graphify to retrieve relevant parts of the codebase whenever a user raises a question about the project, before investigating or answering. Verify relevant details against the source: the graph may be incomplete or stale. If Graphify is unavailable, say so and use direct code search instead.

## Comments

Use Redis-style comments to explain the purpose of functions, classes, decorators and complex loops, including invariants and rationale.

- Place a concise comment immediately before each function, class and decorator definition; avoid merely repeating its name.
- Explain why a decision was made, especially for security, data integrity, constraints and non-obvious edge cases. Do not narrate obvious statements.
- Document preconditions, side effects, errors and result guarantees when important and not evident from the signature.
- For complex loops, explain the invariant and any important ordering constraints.
- Write complete sentences in English. In Python, use `#` comments; use docstrings when documentation must be available through `help()` or other tooling.
- Prefer clear names and simple code to explanatory comments. Update affected comments when behavior changes, and remove stale or redundant comments.

## Repository privacy

The repository is public. Never commit private content: no real conversations, queries derived from them, page or file titles, personal names, hostnames, IPs or tokens. Tests use synthetic fixtures only.

## No free models

Never use free models on this repository (knowledge-os): not for tests, implementation, review, exploration, summaries or anything else, through any tool (Claude Code `--model free`, OpenCode `omniroute/free` or the `pubblico` agent, pi, Codex or any other harness). Free providers retain prompts and train on them, and work on this project carries the owner's personal data. Use only paid or local models here; if none is available, do the work in the main session.

A model counts as free when its name, alias, provider route or agent name contains "free", "pubblico" or "key" anywhere, in any case (e.g. `free`, `omniroute/free`, `*-free`, `:free`, the `pubblico` agent). If in doubt, treat it as free and do not use it.

## Python style

Prefer simple, minimal Python that a beginner can understand. Favor explicit, straightforward code over advanced language features or clever abstractions, without sacrificing security, validation, error handling or data integrity.

- Use plain `dict` and helper functions instead of `@dataclass` or custom classes when a simple record is enough.
- Write procedural code with explicit `try/finally` blocks instead of generators, decorators, or `contextmanager`.
- Use plain `for` loops with `if/else` instead of nested comprehensions, `any()`, `all()`, or lambdas.
- Use `sys.argv` or basic `argparse` instead of complex CLI frameworks.
- Keep one shared Python runtime for CLI, MCP server, hooks and parsers. No database servers (no PostgreSQL, Neo4j, Redis). All state lives in one embedded SQLite file under the data directory (see docs/adr/0002); derived files (the vector snapshot) are published atomically.

## Non-negotiable safety requirements

Even in the simplest possible code, these must never be removed or weakened:

- **Atomic writes**: database changes go through explicit `BEGIN IMMEDIATE` transactions; any other file is written with `tempfile.mkstemp` and `os.replace`, and shared state is guarded with `fcntl.flock`. This prevents corruption on crash or concurrent access.
- **Path validation**: always resolve paths with `os.path.abspath` or `Path.resolve` before reading or writing, to block path traversal attacks.
- **Redis-style comments**: every critical block must document in English why the invariant exists. Never leave security or data integrity logic uncommented.
