# Knowledge OS

> A local-first memory and retrieval engine for coding agents.
> One SQLite file, one CPU, no cloud: your chats, notes, documents and agent
> memories become searchable context for Claude Code, Codex and any MCP client.

[![CI](https://github.com/cookkie03/knowledge-os/actions/workflows/ci.yml/badge.svg)](https://github.com/cookkie03/knowledge-os/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![MCP](https://img.shields.io/badge/MCP-server-green)
![License: MIT](https://img.shields.io/badge/license-MIT-yellow)

Agents start every session with amnesia. What you decided last month lives in a
ChatGPT thread, a Notion page, a PDF on Drive or an old Claude Code session.
Knowledge OS pulls those sources into one local index, keeps every piece of
content linked to *all* the places it came from, and serves it back to agents
through three surfaces:

| Surface | What it does |
|---|---|
| **MCP server** | `search`, `get_document`, `recall`, `remember`, `update_fact`, `list_facts`, `get_knowledge_page`, `list_sources`, `find_duplicates` |
| **Session capture** (Claude Code, Codex, OpenCode) | every finished agent session is saved into the index: session-end hooks plus a 15-minute capture timer |
| **Context hooks** (optional) | inject relevant facts and passages into each prompt (`kos install <client> --context`) |
| **`kos` CLI** | ingest, search, inspect, manage memory, report duplicates, back up |

## Design in one picture

```text
 sources                          ingest                                 store (one SQLite file)
 ───────                          ──────                                 ───────────────────────
 ChatGPT export  ─┐                                                      documents (source, uri, title, dates)
 Claude export   ─┤   scan ──► fingerprint unchanged? ──► skip               │ ordered provenance links
 Agent sessions  ─┤     │                                                    ▼
 Notion API      ─┼──►  load ──► scrub secrets ──► chunk ──► sha256 ──►  chunks  (content-addressed, embedded once)
 Google Drive    ─┤                                      │                   │ FTS5 index      │ float32[512] vector
 folders / globs ─┤                                      └─ new hash? ──► Ollama embed         ▼
 JSON Lines      ─┘                                                      mmap vector snapshot (derived, atomic)
                                                                         facts (candidate → active → superseded)

 retrieval: dense cosine over the snapshot ─► + identifier boost (FTS5 exact match) + title boost ─► provenance + same-document context
```

## What makes it robust

- **Content addressing with full provenance.** A chunk's identity is the SHA-256
  of its normalized text. The same paragraph in a ChatGPT answer, a Notion page and
  a Drive doc is stored and embedded **once**, and keeps a link to all three
  documents. Renaming or moving a file costs zero embedding calls. Duplicate
  information across sources is a query, not a heuristic (`kos duplicates`).
- **Incremental and resumable.** Sources report a cheap fingerprint per item
  (`mtime`, `last_edited_time`, `update_time`), so unchanged items are never
  re-read. Each document commits in its own transaction together with the vectors
  of its new chunks, so an interrupted run leaves no half-indexed document behind
  and simply resumes next time.
- **Safe by default.** Secrets (API keys, tokens, private keys, labelled
  passwords, URL credentials) are scrubbed **before** chunking, so they never reach
  the database, the embedder or an agent. A run that would delete more than half of
  a source (an unmounted drive, an expired token) is refused. Symlinks are never
  followed; every file must resolve inside its root. The MCP server can add facts
  but cannot delete anything.
- **Memory with a lifecycle.** Facts written by an agent start as `candidate`
  and become `active` only on independent evidence: a confirmation, a user
  statement, or restatements on different days. One agent repeating itself
  never promotes its own guess. Corrections *supersede* instead of overwrite,
  and every transition is kept in an event history. A nightly, LLM-free `dream`
  pass promotes well-evidenced candidates and never merges similar facts, because
  a near-identical sentence may be the fact's negation.
- **Facts change over time.** A fact can say since when it holds, apart from when
  it was recorded. Conflicting facts are shown together as *contested* until
  `kos review` settles them; only a dated, confirmed change of a number replaces
  the old value by itself.
- **Archives stay archives.** Claude Code prunes old transcripts and a fresh
  chat export lacks what was deleted upstream; documents of these archive
  sources survive the loss of their original. Mirror sources (folders, Drive,
  Notion) follow deletions, behind the mass-deletion guard.
- **Fits a small machine.** Built and measured on a 6-core mini PC with no GPU
  and 13 GiB of RAM: embedding runs on CPU through Ollama, queries hit a
  memory-mapped vector snapshot shared by every process.
- **Hooks never break the agent.** Every hook fails open: errors go to a log
  file and the hook exits cleanly with no output.

## Retrieval choices, backed by a benchmark

The embedding model and retrieval mode were chosen with a benchmark on a private
corpus of 300 conversations (1,941 chunks, 40 queries in Italian and English,
details in [issue #2](https://github.com/cookkie03/knowledge-os/issues/2)):

| Configuration | Recall@5 | Recall@10 | MRR |
|---|---|---|---|
| **qwen3-embedding 0.6b, dense** | **0.925** | **0.950** | **0.877** |
| qwen3-embedding 0.6b, hybrid RRF | 0.850 | 0.900 | 0.684 |
| bge-m3, dense | 0.875 | 0.900 | 0.793 |
| BM25 only | 0.625 | 0.650 | 0.521 |

So retrieval is **dense-first**: reciprocal rank fusion with BM25 diluted
correct dense hits on paraphrased and cross-lingual queries. Keyword search is
kept where it is strictly better: when the query contains an identifier (UUID,
path, file name, error code, e-mail), chunks containing it verbatim get a score
boost. Vectors are truncated to **512 Matryoshka dimensions** (a statistical tie
with 1024 on this benchmark, at half the storage).

Hits whose document title shares words with the query get a small bonus
(`search.title_boost`), because the embedded text does not contain the title. This and
the variants that were tried and rejected are measured in
[retrieval-experiments.md](docs/research/retrieval-experiments.md).

## Quick start

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), [Ollama](https://ollama.com).
`rclone` only for Google Drive.

```bash
git clone https://github.com/cookkie03/knowledge-os.git
cd knowledge-os
./install.sh                 # venv, `kos` on PATH, embedding model, nightly timer
$EDITOR ~/.config/knowledge-os/config.toml
kos doctor                   # checks Ollama, database, every source, hooks
kos ingest                   # first run embeds everything; later runs are deltas
kos install claude-code      # MCP server + session capture   (add --context for prompt context)
kos install codex            # same for Codex, then trust the hooks with /hooks in Codex
```

The **[user guide](docs/USER_GUIDE.md)** walks through sources, agents, search,
memory, operations and troubleshooting.

## Configuration

One TOML file, `~/.config/knowledge-os/config.toml` (override with `KOS_CONFIG`).
Every key has a default; the data lives in `~/.local/share/knowledge-os`.

```toml
[embedding]
model = "qwen3-embedding:0.6b"
dimensions = 512

[[sources]]
name = "chatgpt"
type = "chatgpt-export"
path = "~/Downloads/chatgpt-export"     # unzipped folder or the .zip

[[sources]]
name = "claude"
type = "claude-export"                  # conversations, projects, memory, design chats
path = "~/Downloads/claude-export"

[[sources]]
name = "agent-memory"
type = "files"
paths = ["~/.claude/CLAUDE.md", "~/.claude/projects/*/memory/*.md", "~/.codex/memories/**/*.md"]

[[sources]]
name = "notion"
type = "notion"                         # integration token read from a file, never stored
token_file = "~/.config/notion/api_key"
# include_pages = ["https://app.notion.com/p/..."]   # only these areas; one source per workspace

[[sources]]
name = "drive"
type = "gdrive"                         # rclone mirror; Google Docs exported as docx/xlsx/pptx
remote = "gdrive:"
exclude = ["Archive"]

[[sources]]
name = "saved"
type = "jsonl"                          # one document per line, fields mapped explicitly
path = "~/exports/saved.jsonl"
title_fields = ["title"]
text_fields = ["text", "transcript"]
date_field = "date"

[[sources]]
name = "claude-code"                    # session transcripts; also fed live by the hook
type = "claude-code"
# keep_missing = true                   # default for archives: keep pruned transcripts

[[sources]]
name = "codex"                          # ~/.codex/sessions rollouts
type = "codex"

[[sources]]
name = "opencode"                       # read-only view of OpenCode's own database
type = "opencode"
```

| Source type | Reads | Fingerprint |
|---|---|---|
| `chatgpt-export` | `conversations*.json` (sharded or not), current branch of each message tree; [memory and instructions pasted by hand](docs/USER_GUIDE.md#what-chatgpt-and-claude-remember) | `update_time` + `current_node` |
| `claude-export` | conversations with their summaries, project instructions and documents, one document per memory entry, design chats; [memory, preferences and style pasted by hand](docs/USER_GUIDE.md#what-chatgpt-and-claude-remember) | `updated_at` + message count + summary |
| `claude-code` | `~/.claude/projects/*/*.jsonl`: prompts and text replies only | size + mtime |
| `codex` | `~/.codex/sessions/**/rollout-*.jsonl`: prompts and replies, without injected context or sub-agent threads; older ones that Codex compressed (`.jsonl.zst`) need the `zstd` program | size + mtime |
| `opencode` | `~/.local/share/opencode/opencode.db` (read-only): top-level sessions, prompts and reply text | session update time |
| `files` | folders and globs: Markdown, text, code, PDF, Office, HTML, notebooks | size + mtime |
| `gdrive` | `rclone sync` into a local mirror, then like `files` | size + mtime |
| `notion` | the pages and database rows shared with one integration (one source per workspace), read-only; properties, relations and location included | `last_edited_time` |
| `jsonl` | one record per line with an explicit field mapping | hash of the line |

## Session capture and agent integration

The hooks exist first of all to **save the conversation**. Agent sessions are
archive sources: once captured they stay in the index even after the client
prunes or deletes them.

| Client | Captured by | Installed with |
|---|---|---|
| Claude Code | `SessionEnd` hook starts a detached `kos capture <transcript>` | `kos install claude-code` |
| Codex | `SessionEnd` hook, same handler (Codex speaks the same hook protocol) | `kos install codex`, then trust it with `/hooks` |
| OpenCode | the capture timer reads OpenCode's database (OpenCode often runs sandboxed, where a plugin could not reach the index) | `install.sh` |

`kos-capture.timer` runs `kos capture` every 15 minutes: a targeted run that
indexes only new and changed sessions, never deletes, and works alongside a
long full ingest. It catches sessions whose hook never fired (a crash, a
client without hooks).

Context injection is **optional**. `kos install <client> --context` adds two
more hooks; running `kos install <client>` without it removes them again:

| Hook | Behaviour | Cost |
|---|---|---|
| `SessionStart` | tells the agent the knowledge base exists, lists active facts for the project | no embedding call |
| `UserPromptSubmit` | embeds the prompt; injects facts and passages above a strict similarity threshold | ~0.3 s warm |

Every install also registers the MCP server (`claude mcp add` / `codex mcp
add`). Claude Code hooks are merged into `~/.claude/settings.json`; Codex
hooks go into a marked block at the end of `~/.codex/config.toml`, which must
parse before and after the edit. Both files are backed up first, and only
Knowledge OS's own entries are ever touched.

## CLI

```text
kos ingest [SOURCE...] [--force] [--allow-mass-delete] [--limit N]
kos search QUERY [-k N] [--source S] [--kind K] [--since DATE] [--keyword] [--context N] [--json]
kos show DOCUMENT_ID
kos remember TEXT [--category C] [--scope PATH] [--candidate]
kos recall QUERY | kos facts [list|confirm|retire|supersede|history] [ID] [TEXT] [--at DATE]
kos pages [SCOPE] [--at DATE] [--since DATE] [--json]
kos dream | kos review [list|show|accept|reject] [ID] [--resolution R] [--date DAY]
kos duplicates [--near] | kos backup | kos reindex
kos status | kos doctor | kos mcp [--transport streamable-http]
kos install claude-code|codex [--context] | kos uninstall claude-code|codex
kos capture [TRANSCRIPT|URI...] [--source S] | kos hook EVENT
```

## Operations

- `deploy/systemd/kos-sync.timer` runs `ingest` and `dream` every night;
  `kos-backup.timer` backs up the database afterwards, on its own schedule;
  `kos-capture.timer` saves new agent sessions every 15 minutes (`install.sh`
  enables all three). Backups use SQLite's online backup API and rotate;
  `[backup] target` adds a copy on another disk, such as a mounted NAS share.
- `kos doctor` exits non-zero when something is broken, so it can gate scripts.
- Changing the embedding model is detected (`kos doctor`, `kos ingest` refuse to
  mix vectors); `kos reindex` re-embeds everything.

## Known limitations

- Secret scrubbing is pattern-based (known token formats, labelled
  credentials); there is no entropy-based detection of unlabelled secrets yet.
- Backups stay on the same disk as the database unless `[backup] target` is set.
- Conflicts between facts are found by similarity and sentence form; two facts
  that contradict each other in very different words are not detected.
- Near-duplicate detection compares embeddings pairwise rather than with MinHash
  clusters.
- The HTTP MCP transport only binds to loopback and has no authentication
  unless [public access](docs/USER_GUIDE.md#public-access-with-a-login-tailscale-funnel)
  is set up (off by default);
  use stdio (the default) or a proxy limited to your own devices, whose host
  names go in `mcp.allowed_hosts`.
- Session transcripts (Claude Code, Codex) and OpenCode rows that are not
  valid JSON are skipped without a report. The last line of a live transcript
  is often half-written and is read whole on the next capture; a line that
  stays broken (a client crash) holds no recoverable text, and the indexed
  copy of a damaged session is kept.
- Threads archived in Codex (`~/.codex/archived_sessions`) are not read unless
  that folder is added to the source's `paths`; one captured earlier is kept.
- Google Drive through rclone's shared client ID is heavily rate-limited;
  configure your own OAuth client ID for large drives. Mirroring is
  incremental, so an interrupted first sync resumes.
- Notion is read, never written. Pages not shared with the integration,
  comments and the content of attached files are not imported; a relation,
  formula or rollup is refreshed only when its own page is edited. The [user
  guide](docs/USER_GUIDE.md#notion) lists the rest.
- While a long ingest keeps Ollama busy, interactive queries may wait a few
  seconds; the prompt hook gives up after its time budget and adds nothing.

## Project layout

```text
src/knowledge_os/
  cli/              the kos command (parser, commands, init and doctor)
  agents/           MCP server, lifecycle hooks, client registration
  ingest/           pipeline, chunking, file conversion
    sources/        one adapter per source type (scan + load)
  search.py         dense retrieval, identifier and title boost, same-document context
  memory.py         facts: remember, recall, confirm, retire, supersede
  dreaming.py       nightly consolidation; conflicts.py, statements.py, validity.py: its rules
  review.py         decisions on proposed changes
  backups.py        copy to the backup target, check of the newest backup
  maintenance.py    duplicate reports, backups, re-indexing
  store/            SQLite schema and queries, memory-mapped vector snapshot
  embedding.py      Ollama adapter + deterministic test adapter
  scrub.py          secret scrubber
tests/              offline test suite (synthetic fixtures, fake embedder)
docs/               user guide, glossary and architecture decision records
```

[ARCHITECTURE.md](ARCHITECTURE.md) describes the module map, the dependency
direction and the main flows.

## Development

```bash
uv pip install -e '.[dev]'
pytest            # fully offline: temporary data dirs and a deterministic embedder
ruff check src tests
```

The repository is public, so tests use synthetic fixtures only: no real
conversations, titles, names or tokens are ever committed.

## License

MIT
