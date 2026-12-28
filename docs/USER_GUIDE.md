# Knowledge OS user guide

This guide covers day-to-day use of Knowledge OS: install it, add sources,
connect your agents, search, manage memory and keep it healthy. For the
design and the retrieval benchmark, see the [README](../README.md).

## 1. What it is, in one paragraph

Knowledge OS reads your chats, notes, documents and agent memory files and
indexes them all in **one local SQLite file**
(`~/.local/share/knowledge-os/kos.db`). Every session you have with Claude
Code, Codex or OpenCode is saved there too, and it stays there after the
client deletes it. You and your agents use that file in three ways:

- through the MCP server, by calling its tools;
- through the `kos` command, which is how you use it directly;
- optionally, through context hooks that add relevant knowledge to each
  prompt for you.

Nothing leaves the machine. Embeddings are computed locally by Ollama.

### Why a database and not just files?

The sources come in very different shapes: JSON exports, a web API, PDFs on
Drive, JSONL transcripts. The agents need one fast answer drawn from all of
them. The database is what makes that possible:

- **One place to search.** A query runs against one index instead of seven
  formats spread across folders, the network and an API.
- **Embeddings are computed once.** Each paragraph is stored under the hash
  of its text, together with its vector. Re-running an ingest, renaming a file
  or finding the same text in two sources costs no embedding work. On a CPU
  machine that is the difference between minutes and days.
- **Provenance.** Each passage links to every document it appears in, so
  `kos duplicates` can list the same information in ChatGPT, Notion and Drive.
- **Transactions.** Each document is written in a single transaction, so an
  interrupted run never leaves half-indexed data behind. Hooks, the MCP server
  and the nightly job can all read while an ingest is writing.
- **Memory with history.** Facts have a status (candidate, active, superseded,
  retired) and an event log. Plain files would lose that history.

Everything in the database can be rebuilt from your sources, except the
facts. The facts are your own memory, so the database is backed up every
night.

## 2. Install

Requirements: Linux or macOS, Python 3.11+, [uv](https://docs.astral.sh/uv/),
[Ollama](https://ollama.com). Install `rclone` only if you want Google Drive.

```bash
git clone https://github.com/cookkie03/knowledge-os.git
cd knowledge-os
./install.sh
```

`install.sh` does the following:

1. creates `.venv`;
2. links `~/.local/bin/kos` to it;
3. pulls the embedding model;
4. writes a configuration template;
5. on Linux, enables the nightly systemd timer.

Run it again whenever you want: it is idempotent.

To update an existing install:

```bash
kos backup
cd knowledge-os && git pull
```

The backup is the way back: an update may upgrade the database the next time any `kos`
command or timer runs, and an older version then refuses to open it (see section 9,
"Going back to an older version").

The package is installed in editable mode, so a pull is enough. Re-run
`./install.sh` only when the dependencies change.

## 3. Configure your sources

Sources live in the database and are managed in the dashboard's **Sources**
section (ADR 9): "Add source" shows every type, builds the form for it, lets
you pick folders on this machine, paste a Notion token (stored in a private
file, never shown again) and upload a chat export. "Run now", "Edit",
"Disable" and "Remove" sit next to each source.

The page only uses folders inside `[dashboard] browse_roots` (your home
folder by default), never hidden folders such as `~/.ssh`. Extra rclone
arguments (`rclone_args`) can only be set in `config.toml`.

The general settings stay in `~/.config/knowledge-os/config.toml` (or the file
named by `KOS_CONFIG`). A new setup can also start from `[[sources]]` tables
in that file: they are imported into the database the first time `kos` runs,
and ignored from then on (`kos doctor` reminds you to delete them):

```toml
[[sources]]
name = "chatgpt"               # a-z, 0-9, - and _ only
type = "chatgpt-export"
path = "~/Downloads/chatgpt-export"   # the unzipped folder or the .zip
```

| Type | Point it at | Notes |
|---|---|---|
| `chatgpt-export` | the ChatGPT data export (Settings → Data controls → Export) | archive: deleted chats are kept |
| `claude-export` | the claude.ai export (Settings → Privacy → Export data) | conversations, projects, [memory](#what-chatgpt-and-claude-remember); archive |
| `claude-code` | `~/.claude/projects/*/*.jsonl` (default) | Claude Code sessions; archive |
| `codex` | `~/.codex/sessions/**/rollout-*.jsonl` (default) | Codex sessions, without injected context or sub-agent threads; archive. Codex compresses older ones: install `zstd` to read those too |
| `opencode` | `~/.local/share/opencode/opencode.db` (default) | OpenCode sessions, read-only; archive |
| `files` | `paths = [...]`: folders or globs | Markdown, text, code, PDF, Office, HTML, notebooks |
| `gdrive` | `remote = "gdrive:"` or `"gdrive:Folder"` | mirrored with `rclone sync`, then read like `files` |
| `notion` | pages shared with your integration | one source per workspace; token read from `token_file`, never stored |
| `remote-folder` | a folder of another computer, sent by its browser | see [below](#a-folder-of-another-computer) |
| `jsonl` | one record per line | map fields with `title_fields`, `text_fields`, `date_field` |

**Archive** sources keep a document after its original disappears. That
matters because agents prune or delete old sessions, and a newer export does
not contain the chats you deleted. Mirror sources (`files`, `gdrive`,
`notion`) follow deletions.

Options for the folder and Drive sources: `exclude = ["Archive"]`,
`extensions = ["md", "pdf"]` and `max_bytes`. For `gdrive` there is also
`rclone_args = [...]`.

Technical folders are always left out, without any setting: `.git`,
`node_modules`, `venv` and `.venv`, `__pycache__`, caches, trash, and the
`@eaDir`, `#recycle` and `#snapshot` folders of a NAS. This also holds for
Notion pages with such a name, which appear when a folder is imported there.

### What ChatGPT and Claude remember

A Claude export brings its memory along: the general summary, one summary per
project and every memory file become separate documents of kind `memory`, each
with its path and date. Memory files in a `people` folder, which describe other
people, are left out. The summary Claude wrote of a conversation is shown at
the top of that conversation, labelled as such.

A ChatGPT export holds no memory list. It does hold the fragments of memory and
custom instructions that ChatGPT quoted in its answers: each distinct one becomes
a document, marked as partial and dated by the last answer that quotes it.

For what an export lacks or holds only in part, copy the text by hand into these
files, next to the export file of that service (the `path` of the source):

| File | Where to copy the text from |
|---|---|
| `claude-memory.md` | claude.ai → Settings → Your Claude → Claude's memory → Open (older layout: Settings → Memory) |
| `claude-preferences.md` | claude.ai → Settings → Your Claude (older layout: Account) → Instructions (older layout: Instructions for Claude) |
| `claude-style.md` | claude.ai → style menu in the message box: the instructions of your own style |
| `chatgpt-memory.md` | ChatGPT → Settings → Personalization → Memory |
| `chatgpt-instructions.md` | ChatGPT → Settings → Personalization → Custom instructions |
| `chatgpt-projects.md` | ChatGPT → each project → ••• → Project settings → Instructions |
| `chatgpt-gpts.md` | Custom GPTs were retired on 2026-12-11 (some Enterprise workspaces: 2027-02-28): use your saved copies, the skill inside the plugin a GPT was migrated to, or the project that replaced it |

Menu names change over time. Each file with text becomes one document at the
next ingest; put a heading before each project or GPT to tell them apart. Secrets
are redacted as in any other document, and none of this becomes a fact by itself.
An empty file adds nothing; emptying a file does not remove a document that was
already indexed, since exports are archive sources.

### Google Drive

1. Create the remote with `rclone config`, using the Google Drive type.
2. **Create your own OAuth client ID** (rclone docs: "Making your own client_id").
   rclone's built-in client ID is shared by every rclone user and Google
   rate-limits it hard. On a large drive the first sync then fails with
   `rateLimitExceeded`.
3. Run the first sync. A large drive can take hours. Each run keeps the files
   already mirrored, so an interrupted sync resumes where it stopped.

### A folder of another computer

Knowledge OS can index a folder of your Mac or PC without installing anything
there: the dashboard, open in that computer's browser, reads the folder and
sends what changed.

1. On the other computer open the dashboard at its `https://` address (see
   [Dashboard](#dashboard)). Use Chrome or Edge.
2. In **Sources**, choose "Add source", then "Folder on another computer", and
   give the source and the computer a name.
3. In the card "Folders from this computer", drop the folder on the source's
   box, or press "Choose folder…". Check the summary and confirm.
4. Turn on "Sync every 15 minutes while this page is open", if you want it.
5. On a later visit press "Sync now". The browser asks again: choose **Allow on
   every visit**, and from then on syncs run without asking. The browser's text
   says "view and edit", but the page only asks to read.

Jobs shows the progress and can cancel. A sync that stops halfway changes
nothing and continues the next time. Files you delete leave the index at the
next sync; if most of them are gone, the page asks first. To keep them, turn on
the source's "keep missing" setting.

What browsers do not allow:

- **No sync with the page closed.** The browser reads the folder only while the
  dashboard is open in it.
- **No full path.** Knowledge OS learns the folder's name and the paths inside
  it, never where the folder is.
- **Only HTTPS or localhost.**
- **Firefox and Safari cannot remember a folder.** Use "Send once…" and choose it
  again each time; only what changed is sent.
- **System folders are refused**, for example `~/Library` on a Mac, and so are
  your whole home, Desktop and Documents folders. Choose a folder inside
  them, or use "Send once…".

Limits: 10,000 files, `[dashboard] max_upload_mb` in total, and the source's own
`max_bytes` for each file. Hidden files are skipped. The received files are kept
in `remotes/` in the data directory and are not part of the backups: after a
restore on a new machine, sync again.

**OpenWhispr** keeps its data in `~/Library/Application Support/open-whispr`,
which the browser refuses to remember. There are two ways:

- *Everything, by hand.* Press "Send once…"; in the Mac's window press
  Cmd+Shift+G, paste that path and confirm. Only the transcription
  database is sent, not the recordings or the credentials in the folder.
  Dictations (one document per day) and notes are taken out of it, then the
  received copy is deleted. Repeat when you want newer dictations.
- *Notes only, automatic.* In OpenWhispr turn on "Save notes as files" and
  choose a folder inside Documents, then sync that folder as above. It has notes
  and meeting transcripts, **not the dictation history**.

### Notion

Knowledge OS reads from Notion and never writes to it: changes flow from
Notion to your index only.

**Set it up.**

1. In the [Developer portal](https://app.notion.com/developers/connections),
   create an internal integration in your workspace. Give it only the **Read
   content** capability, plus user information without e-mail addresses if you
   want people's names.
2. Share what you want indexed: open a page or database in Notion, then
   ••• > Connections, and add the integration. Everything under that page is
   shared too. **The integration sees nothing else**, whatever your own account
   can see.
3. In the dashboard, "Add source" > Notion, then paste the token. Without the
   dashboard, save it in a file readable only by you (mode `600`) and point
   `token_file` at it. `token_env` names an environment variable instead.
4. Press **Test connection**: it says which workspace the token belongs to and
   how many pages and databases it sees.

**Several workspaces.** A token belongs to one workspace, so add one source
per workspace, each with its own integration, name and token. They sync, fail
and delete independently, and search results name the source and workspace.

```toml
[[sources]]
name = "notion-home"
type = "notion"
token_file = "~/.config/notion/home"

[[sources]]
name = "notion-work"
type = "notion"
token_file = "~/.config/notion/work"
include_pages = ["https://app.notion.com/p/Handbook-..."]
exclude_pages = ["https://app.notion.com/p/Handbook-drafts-..."]
```

**Choose areas.** Sharing is the first choice: do not share what you do not
want indexed. `include_pages` narrows a source to some pages or databases and
everything under them; `exclude_pages` leaves areas out, and wins. Both take
links (••• > Copy link). Narrowing a source removes the documents that are now
outside it; if that is more than half, the mass-deletion guard asks you to
confirm with `--allow-mass-delete`.

Two more settings: `include_archived` adds archived database rows (pages in
the trash are never indexed), and `include_transcripts` adds meeting
transcripts.

**What happens to changes.** An edited or renamed page is read again; an
unchanged one costs nothing. A page that is deleted, in the trash or no longer
shared leaves the index, but only after Notion confirms it for that page. An
outage, a revoked token or a partial listing never deletes anything. To
replace a token, paste the new one (or change the file): the next run
continues with nothing to redo.

**When something is missing.**

| You see | Meaning and fix |
|---|---|
| a page is not found by search | share it (or a page above it) with the integration, then run the source again; check `include_pages` and `exclude_pages` |
| `include_pages: ... is not visible to this integration` | that area is not shared, or is in the trash. Nothing is deleted until you share it again or change the setting |
| `refused the token` | the token was revoked or mistyped; paste a new one |
| `none of the indexed pages is visible` | the token belongs to another workspace, or the integration was removed. If you did it on purpose, use `--allow-mass-delete` |
| `indexed without: 2 child_page, 1 link_preview` | those parts of the page are not shared or cannot be read through the API; the document's metadata lists them under `not_imported` |
| `asks to wait N seconds` | Notion's rate limit; the next run continues |

**Limits.**

- Attached files and images appear as names and links; their content is not
  read. Links to files stored in Notion lose their temporary signature, so they
  open from the page, not on their own.
- Comments, a database's description and its views are not imported. Rows of a
  database that is not shared cannot appear in relations.
- Notion does not report a change of a formula, a rollup, a related page's
  title or a page's position as an edit of the page that shows it, so these are
  refreshed when that page is edited, or for all pages with
  `kos ingest NAME --force`. Notion calculates formulas and rollups on a limited
  number of related pages.
- Only the first 10,000 rows of a database are listed directly; the others are
  indexed when Notion's search lists them, and the run reports it.

A first sync makes about one request per page at 3 requests per second (500
pages take about 3 minutes), plus the time to embed the text. To check the
integration against test workspaces, follow
[NOTION_INTEGRATION_TEST.md](NOTION_INTEGRATION_TEST.md).

Then check everything:

```bash
kos doctor
```

`doctor` checks Ollama, the model, the database, every source and the hooks of
each client. It exits non-zero if anything fails.

## 4. Index

```bash
kos ingest                 # all sources; the first run embeds everything
kos ingest notion gdrive   # only some sources
kos ingest --limit 20      # try a new source on 20 documents (never deletes)
kos status                 # documents and chunks per source, last run, errors
```

Later runs are incremental. Each source reports a cheap fingerprint for every
item, such as its modification time or edit time, and unchanged items are
skipped without being read.

The first run is the slow one, because every passage has to be embedded on the
CPU. Expect about 1–4 seconds per chunk on a small machine. An interrupted run
loses nothing: start it again and it continues, even in the middle of a long
document.

Indexing is deliberately calm. It waits when the machine is short of memory,
gives way to searches and rests between passages, so it can run while you work.
`kos status` says when a job is waiting and why. See "Running on a small
machine" in section 9 to change this.

There are two guards:

- **Mass-deletion guard.** A run that would delete more than half of a source
  is refused, because that usually means an unmounted disk or an expired
  token. If the deletion is real, run
  `kos ingest SOURCE --allow-mass-delete`.
- **Lock.** Only one ingest runs at a time, and a second one exits with an
  error. Searches keep working during an ingest.

Secrets are removed before indexing: API keys, tokens, private keys, labelled
passwords and credentials in URLs. They never reach the database, the embedder
or an agent. A key pasted with no label at all is recognised by how random it
looks (20 or more characters mixing letters and digits). Hexadecimal keys are
the exception: they look exactly like checksums, commit ids and UUIDs, which
stay searchable, so an unlabelled one is not removed.

A change to these rules applies to documents indexed from then on. To apply it
to a source already indexed, run `kos ingest SOURCE --force`: it reads every
document again, but only text that changed is embedded again.

## 5. Save your agent sessions and connect your agents

Add one source per agent you use (section 3): `claude-code`, `codex`,
`opencode`. From then on each session is saved twice over:

- **at the end of the session**, by a hook (Claude Code and Codex);
- **every 15 minutes**, by `kos-capture.timer`, which runs `kos capture` and
  indexes any new or changed session of every agent. This is how OpenCode
  sessions are saved, and it catches any session whose hook did not run.

**Any other agent** needs no special support if it can write its conversations
to a file: put one JSON object per conversation on each line and add a `jsonl`
source (section 3). The nightly sync reads it.

A capture never deletes anything and does not wait for a running ingest. You
can run one yourself at any time:

```bash
kos capture                          # every new or changed session
kos capture --source codex           # one agent
kos capture ~/.claude/projects/-home-me-app/1234.jsonl
```

### Claude Code

```bash
kos install claude-code              # MCP server + session capture
kos install claude-code --context    # ... plus the optional context hooks
```

Both register the `knowledge-os` MCP server at user scope and add hooks to
`~/.claude/settings.json`. A backup is written first, and only Knowledge OS's
own entries are touched.

| Hook | Installed | What it does |
|---|---|---|
| `SessionEnd` | always | indexes the finished session in the background (`kos capture`) |
| `SessionStart` | with `--context` | tells the agent the knowledge base exists and lists the active facts for this project |
| `UserPromptSubmit` | with `--context` | adds a `<knowledge-os>` block with up to 3 relevant facts and passages, only when they clear the similarity threshold |

To turn context off again, run `kos install claude-code` without
`--context`. Session capture stays.

### Codex

```bash
kos install codex                    # MCP server + session capture
kos install codex --context          # ... plus the optional context hooks
```

This registers the MCP server with `codex mcp add`. The same hooks as for
Claude Code go into a marked block at the end of `~/.codex/config.toml`:

```toml
# >>> knowledge-os hooks (managed by `kos install codex`)
...
# <<< knowledge-os hooks
```

Your own hooks in that file are left untouched. The file must parse as TOML
before and after the edit, and a backup is kept.

**Codex runs a new or changed hook only after you trust it.** Open `codex`, run
`/hooks` and trust the `kos hook` entries. In the desktop app, use
Settings → Hooks. Until you do, the capture timer still saves your Codex
sessions.

### OpenCode

There is nothing to install. The `opencode` source reads OpenCode's own
database in read-only mode, and the capture timer picks up new sessions. No
OpenCode plugin is used, because OpenCode often runs in a sandbox where a
plugin could not reach the index.

### Any other MCP client

```bash
kos mcp                                   # stdio (default)
kos mcp --transport streamable-http       # http://127.0.0.1:8743/mcp, loopback only
```

Unless you set up [public access](#public-access-with-a-login-tailscale-funnel),
the HTTP transport has no authentication. It always refuses to bind to anything
other than loopback.

To reach it from another device, put a proxy on this machine in front of it,
for example `tailscale serve`, and list the names clients will use:

```toml
[mcp]
allowed_hosts = ["knowledge.example.ts.net"]
```

Requests whose Host or Origin header names anything else are refused with
HTTP 421, which blocks DNS rebinding from web pages. Entries are plain host
names: no scheme, port or wildcard. Anyone who can reach the proxy can read and
write the index, so only use a proxy limited to your own devices.

### Public access with a login (Tailscale Funnel)

Off by default, and not needed for your own devices: `tailscale serve` above is
simpler and safer. Public access is for clients that cannot join your tailnet,
such as a hosted assistant. The MCP server is then on the internet, and one
password protects everything it can read and write. Design and risks: ADR 19.

**Turn it on**

1. Create a password. This prints it once, with its hash. Save the password in
   your password manager:

   ```bash
   python3 -c 'import hashlib, secrets; p = secrets.token_urlsafe(24); s = secrets.token_bytes(16); h = hashlib.scrypt(p.encode(), salt=s, n=16384, r=8, p=1); print("password:", p); print(f"password_hash = \"scrypt:{s.hex()}:{h.hex()}\"")'
   ```

2. Add this to `config.toml`, with your machine's own tailnet name (not the
   `knowledge` Service: use the name `tailscale status` shows) and the hash:

   ```toml
   [public]
   enabled = true
   url = "https://machine.my-tailnet.ts.net/mcp"
   password_hash = "scrypt:..."
   # The exact callback address of every client you will connect.
   redirect_uris = ["https://claude.ai/api/mcp/auth_callback"]
   # access_token_minutes = 15   # 1 to 60
   # refresh_token_days = 30     # 1 to 90; an unused client is logged out after this
   ```

3. Restart the server and check that it asks for a login. **Go on only if this
   prints `401`**:

   ```bash
   systemctl --user restart kos-mcp.service
   ```

   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8743/mcp
   ```

   If the server does not start, `journalctl --user -u kos-mcp.service` says
   which setting is missing.

4. Publish it. Funnel must be allowed for your tailnet; the command says so if
   it is not. Port 443 of the machine must not already be used by
   `tailscale serve` (check with `tailscale serve status`); otherwise use
   `--https=8443` and write `:8443` in `url` too:

   ```bash
   tailscale funnel --bg --https=443 http://127.0.0.1:8743
   ```

   Never publish the dashboard this way. It has no login, and refuses requests
   that come through Funnel.

   This setup has been tested on one machine only, not yet with a real Funnel.
   Before connecting anything, open `https://machine.my-tailnet.ts.net/mcp` from
   a phone with Tailscale off: it must answer "Authentication required".

5. In the client, add the address in `url` as a custom connector, leaving client
   ID and secret empty. A login page opens: check that the name and the callback
   host are the ones you expect, then enter the password.

For Claude Code on a computer outside the tailnet, add
`http://localhost:8765/callback` to `redirect_uris` and fix the port:

```bash
claude mcp add --transport http --callback-port 8765 knowledge-os https://machine.my-tailnet.ts.net/mcp
```

While public mode is on, **every** HTTP client needs the login, those on your
tailnet too: connect them to the address in `url`. Agents that start `kos mcp`
themselves (stdio) are not affected.

**What to watch.** In the data directory, `public-audit.log` lists every client
you approved, every revocation and every write: the tool, the client and the
number of the fact, never the text. `public-login.log` lists refused passwords.
After 10 attempts from one address, or 50 in all, logins stop for 15 minutes;
connected clients go on working.

**Disconnect every client at once**, for example after losing a laptop. It takes
effect immediately. To change the password, replace `password_hash` and restart;
that disconnects everyone too:

```bash
rm ~/.local/share/knowledge-os/public-access.json
```

**Turn it off, in this order.** Without the login the server is open, so the
address must disappear first. As a safety net, a server with public mode off
answers 403 to requests that come through Funnel, but not to a raw TCP Funnel
(`--tcp`), so do not rely on it:

1. Stop publishing, and check that nothing is listed any more:

   ```bash
   tailscale funnel --https=443 off
   ```

   ```bash
   tailscale funnel status
   ```

2. Only then set `enabled = false` in `[public]`, restart, and delete the tokens:

   ```bash
   systemctl --user restart kos-mcp.service
   ```

   ```bash
   rm -f ~/.local/share/knowledge-os/public-access.json
   ```

### Agents on another machine

Knowledge OS runs on one machine. Agents on your other computers reach it
over Tailscale once the `knowledge` Service publishes `/mcp` (see
[Dashboard](#dashboard)). On the other computer, with no `kos` installed:

```bash
claude mcp add --transport http --scope user knowledge-os https://knowledge.<your-tailnet>.ts.net/mcp
codex mcp add knowledge-os --url https://knowledge.<your-tailnet>.ts.net/mcp
```

These agents can search and remember. The hooks (per-prompt context, session
capture) run only on the machine that holds the index, so sessions on the
other computer are not saved.

### Removing an integration

```bash
kos uninstall claude-code
kos uninstall codex
```

Each command removes the MCP server and the hooks. Everything else in the
client's configuration stays as it was. Sessions already saved stay in the
index.

## 6. Search

```bash
kos search "how did we configure the backup timer"
kos search "invoice" --source gdrive --since 2026-01-01 -k 5
kos search "ERR_CONNECTION_RESET" --keyword    # exact match (BM25)
kos search "retry policy" --context 1          # with neighbouring passages
kos show 12607                                  # the whole document
```

Search is dense first: it matches meaning, works across languages and handles
paraphrases. When the query contains an identifier, such as a path, UUID, file
name, error code or e-mail address, passages that contain it word for word are
ranked higher. Each result lists every document it appears in.

Agents call the same search through the MCP tools:

| Tool | Use |
|---|---|
| `search` | query the index, optionally by source, kind or date |
| `get_document` | read a whole document, page by page (`offset`, `max_chars`) |
| `recall` | find the facts relevant to a query and a project, each with the passages it comes from |
| `remember` | store a fact (it starts as a candidate unless `confirmed`) |
| `update_fact` | confirm, retire or supersede a fact |
| `get_knowledge_page` | read everything known about you or a project, on one page |
| `list_facts`, `list_sources`, `find_duplicates` | inspect |

The MCP server can add and change facts. It cannot delete anything.

## 7. Memory (facts)

A fact is a short, durable statement, for example "the deploy runs from the
`main` branch" or "never use free models on this repository". Each fact has a
**scope**: either `global`, or a project path, in which case it applies only
when the agent's working directory is inside that path.

```bash
kos remember "Backups rotate after 7 days" --category ops
kos remember "Use uv, not pip" --scope ~/code/myproject
kos recall "package manager"
kos facts                         # list every fact, newest first
kos facts --status candidate
kos facts confirm 12
kos facts supersede 12 "Use uv 0.9 or later, not pip"
kos facts retire 12 "no longer true"
kos facts history 12
kos facts list --at 2026-05-01    # what Knowledge OS believed at the end of that day
```

The lifecycle:

```text
candidate ──(confirmation, a user statement, or restatements on different days)──► active
active ──(supersede, or an accepted conflict)──► superseded, linked to its replacement
any ──(retire)──► retired
```

A fact you write yourself with `kos remember` starts out active. A fact an
agent writes starts as a candidate. An agent repeating its own guess never
promotes it; independent evidence does. Nothing is overwritten: every change
is recorded in the fact's history.

### Knowledge pages

A page gathers what is known about you, or about one project:

```bash
kos pages                                 # which pages exist, and how many facts each has
kos pages global                          # the page about you
kos pages ~/code/myproject                # the page of a project
kos pages global --at 2026-05-01          # as it was at the end of that day
kos pages global --since 2026-05-01       # also what changed after that day
```

Facts are grouped by category, in the words they were stored with. Facts in conflict,
facts not confirmed and facts that do not hold today are listed apart. A project page also has the
facts of the folders above it; the global ones are only on yours.

Under each fact are the passages it comes from. A note says when a document **no longer
says this** or is **no longer indexed**: the fact stays, but check it. A fact stored by
hand says "no recorded source".

There is nothing to create or refresh: a page is worked out each time from the facts. To
correct a page, correct the fact with `kos facts` or `kos review`. Work done in a separate
folder, such as a Git worktree, has a page of its own. Agents read the same pages with
`get_knowledge_page`, at most 50 facts at a time.

### Facts that change over time

A fact can say from when, or until when, it holds. End (or start) the sentence
with the date:

```bash
kos remember "The API port is 9090 since 2026-05-01"
kos remember "Deploys are frozen until 2026-06-01"
```

Knowledge OS keeps these dates (`valid_from`, `valid_to`) apart from the day you
told it. Without a date they stay unknown. A fact that does not hold today is
still found by `kos recall`, marked `applies_now: false`, and is left out of the
facts listed when an agent session starts.

### Conflicts and review

When a new fact conflicts with one you already have, both are kept and both
become **contested**: `recall`, `search` and the context hooks show each with the
other, its origin and its dates, until you decide.

Without a model, a conflict is recognised between nearly identical sentences,
between a sentence and its negation, and between two values of the same subject:
"The API port is ...", and in Italian "... si trova a Milano", "... vive a
Milano", "... si chiama ...", "... usa vim come editor", "... preferisce il tè al
caffè". "Il team usa Python" and "Il team usa Rust" can both be true, so they are
not a conflict.

Only one case is settled without you: both facts have the form "subject is
value" with the same subject and scope, the values differ only in their numbers,
the new one says since when it holds, that day has come, and you stated or
confirmed it. The old fact then becomes superseded and its history is kept.

Everything else waits for you:

```bash
kos review                        # what is waiting, with a suggestion
kos review show 3
kos review accept 3               # do what is suggested
kos review accept 3 --resolution keep-both --date 2026-05-01
kos review reject 3 --reason "two different servers"
kos review --status all           # decisions already taken
```

| `--resolution` | Effect |
|---|---|
| `supersede` | the newer fact replaces the older one |
| `keep-both` | both stay active; with `--date`, the older ends and the newer starts that day |
| `retire-older`, `retire-newer` | one of them is withdrawn |
| `duplicate` | the older fact stays and takes over the evidence of the newer one |
| `remember-in-project` | only for a proposed new fact: store it for the project folder of its session |

Rejecting means "no conflict": both facts stay as they are, and the pair is not
proposed again.

`kos dream` runs every night. It promotes candidates that have enough evidence,
compares the facts that changed since the previous night, and settles updates
whose date has come. By default it uses no language model, and it never merges or deletes a
fact. If it is interrupted, the next run continues where it stopped. Each run
leaves a report in `~/.local/share/knowledge-os/dreams/`.

### Optional: learn from your sessions

Knowledge OS can propose facts from what you write to your agents, without any
model. It is off by default:

```toml
[memory]
learn_from_sessions = true
```

Every night it reads the new sessions, only the parts you wrote, and picks the
sentences that say something lasting in so many words: "Abbiamo deciso di...", "Uso
sempre...", "Ricordati che...", "From now on...", "I prefer...". Each one waits in
`kos review` (or in the dashboard) exactly as you wrote it, with its session. Nothing
is remembered until you accept it:

```bash
kos review accept 7      # store it
kos review reject 7      # never proposed again
```

It misses facts you state without such words, so keep using `kos remember` for what
matters. When you say again something already stored, the session is added to the
sources of that fact. Sessions from before you turned it on are not read. When 50 proposed facts
are waiting it pauses, and goes on after you have decided on some.

### Optional: a local model at night

The rules above miss facts that contradict each other in different words. A small
local model can read similar facts at night and add what it finds to
`kos review`, with its opinion next to the suggestion. It never changes a fact,
and the facts it doubts stay contested until you decide. It is off by default:

```toml
[llm]
enabled = true
facts = true       # propose new facts from new agent sessions
conflicts = false  # read similar facts and look for contradictions; not recommended yet
model = "name-of-an-installed-ollama-model"
# url = "http://127.0.0.1:11434"
# think = false              # reasoning mode, much slower
# timeout = 300              # seconds for one answer
# budget_minutes = 60        # per night; the rest waits for the next one
# conflict_similarity = 0.70 # how similar two facts must be to be read
# options = { num_ctx = 4096, presence_penalty = 0 }
```

**Neither task is recommended yet.** The memory Ollama takes grows with each
question; the limits described below are new and have not been tried with a real
model. On synthetic texts a 4B model found 14 of 24 real conflicts, with 2 false ones among 36 other
pairs. For facts, its stored answers give 20 of 30 with the present questions, and
nothing from the 12 texts without facts.

Set `options` as shown. `num_ctx` limits the memory the model takes for its
context. Some models come with a `presence_penalty` meant for chat, which pushes
them away from repeating words, while here they must copy yours exactly.

With `facts = true` the model also reads your new agent sessions, only the parts
you wrote, and proposes the lasting preferences, decisions and facts it finds.
Each one appears in `kos review` with your exact words, the session they come
from, and a confidence. A statement the model translated into another language is
discarded. It is not a fact yet: `recall` ignores it until you
accept it. `--date` then says since when it holds:

```bash
kos review show 7
kos review accept 7      # store it, valid in every project
kos review accept 7 --resolution remember-in-project   # only in the project of that session
kos review reject 7      # never proposed again
```

Only facts and sessions that arrive after you turn it on are read. If the model is missing, slow
or answers nonsense, the result of the rules stands. The outcome is in the
`model` part of the dream report.

Before each question Knowledge OS checks that the model fits in the free memory
and unloads the embedding model. If there is no room for 10 minutes, the step
stops, the report says why, and the next night goes on from there.

Ollama keeps old prompts in memory, about 100 MB for each question with a 4B
model. So the model is unloaded every 8 questions, and a question is stopped when
memory runs short while it is being answered; it is asked again the next night.

## 8. Duplicates

```bash
kos duplicates           # passages stored once but found in several documents
kos duplicates --near    # nearly identical passages (cosine similarity)
```

Use it to find the same notes copied across Drive, Notion and chats.

## 9. Operations

`install.sh` enables three timers. They catch up after a reboot.

| Timer | When | What |
|---|---|---|
| `kos-sync.timer` | every night at 03:17 | `ingest`, then `dream` |
| `kos-backup.timer` | every night at 05:30 | `backup`, even when the sync failed or is still waiting |
| `kos-capture.timer` | every 15 minutes | `kos capture`: saves new agent sessions |

```bash
systemctl --user list-timers 'kos-*'
journalctl --user -u kos-sync.service -n 50
journalctl --user -u kos-backup.service -n 20
journalctl --user -u kos-capture.service -n 20
```

| Path | Contents |
|---|---|
| `~/.local/share/knowledge-os/kos.db` | the database |
| `~/.local/share/knowledge-os/backups/` | the last 7 nightly backups (`[backup] keep`) |
| `~/.local/share/knowledge-os/mirrors/` | Google Drive mirror |
| `~/.local/share/knowledge-os/remotes/` | files received from other computers, one folder per source (not in backups) |
| `~/.local/share/knowledge-os/hooks.log` | hook errors (hooks never fail the agent); rotated to `hooks.log.1` past 1 MB |
| `~/.local/share/knowledge-os/capture.log` | session-end captures; rotated to `capture.log.1` past 1 MB |
| `~/.local/share/knowledge-os/dashboard-jobs.log` | actions taken from the dashboard and the results of its jobs; rotated past 1 MB |
| `~/.local/share/knowledge-os/embedding_status.json` | when the last query embedding worked or failed (hooks, MCP, dashboard); read by the dashboard |

You can move the data with `KOS_DATA_DIR` or `data_dir` in the configuration.

**A copy on another machine.** Backups are written next to the database, so
they do not survive a broken disk. Give a folder on a mounted network share or
another disk to keep a second copy of each one:

```toml
[backup]
keep = 7                             # how many to keep, in both places; 0 keeps all
target = "/mnt/nas/knowledge-os"     # create this folder yourself
```

The folder must be on another disk than the data directory and the system. That
is how an unmounted share is noticed: `kos backup` then keeps the local copy,
says what is wrong and exits with status 1. Use one folder for each machine,
because old copies in it are deleted. The copies are not encrypted, and hold
everything you indexed.

`kos doctor` opens the newest backup in each place, runs SQLite's integrity
check and compares its totals with the live database. It fails on a damaged or
empty backup or a missing target, and warns when the newest one is older than
48 hours or much smaller than the database. Over a slow network this can take
some minutes.

To restore from the target, copy the file into
`~/.local/share/knowledge-os/backups/` and restore it as below.

**Restoring a backup.** `kos restore kos-20261217-031700.db` shows the backup
next to the live database and changes nothing; add `--yes` to restore. It
refuses while an ingest runs, and refuses a damaged backup, one from a newer
version or one built with another embedding model. It first writes a safety
copy `pre-restore-<time>.db` next to the backups, so a restore can be undone
the same way. Nothing has to be stopped: the MCP server and the dashboard see
the restored data at once. The dashboard's Jobs section offers the same.

**Going back to an older version.** `kos restore` upgrades what it restores, so it
cannot do this. Run `kos backup` to keep the newer data, then stop everything that uses the database (`systemctl --user stop
'kos-*.timer' 'kos-*.service'`, and close the agent sessions), go back to the older
version of the code, delete `kos.db-wal` and `kos.db-shm` in
`~/.local/share/knowledge-os/`, and copy the backup taken before the update over
`kos.db`. What was indexed or remembered since is only in the newer backup. Then start the timers and services again.

**Changing the embedding model.** Edit `[embedding] model` and `dimensions`.
`kos ingest` then refuses to mix vectors from two models. Run `kos reindex`
to embed everything again. If it is interrupted, run it again and it continues.

**Changing the size of the passages.** Edit `[chunking]`. New and changed
documents use the new sizes; the others keep their passages and stay searchable.
`kos ingest` and `kos doctor` say so. `kos ingest --force` reads every document
again, which takes as long as the first time. The notice ends when no document
is left with the old sizes: those whose original is gone keep them.

### Running on a small machine

Ingest, capture, reindex and the nightly model questions wait instead of
failing when there is no room, and use one model at a time (ADR 13):

```toml
[background]
min_available_mb = 1000      # memory to leave to other programs
max_memory_pressure = 20     # % of time programs may be stuck waiting for memory
rest = 0.5                   # pause after each step, as a share of its duration
```

Raise `rest` for a cooler, quieter machine; set it to `0` for a first import on
a machine nobody is using. A waiting job shows `waiting: ...` in `kos status`
and in the dashboard. A capture started at the end of a session gives up after 10
minutes (exit status 75) and the capture timer saves the session later.

The systemd units also carry limits, in case something goes wrong: the nightly
sync may use one CPU core, is slowed down above 2 GB of memory and killed at 3
GB, and continues the next night. To change them, use
`systemctl --user edit kos-sync.service`. Re-run `./install.sh` after an upgrade
to install new unit files.

Ollama is a separate service. On a machine with little memory, two settings of
its own help: `OLLAMA_MAX_LOADED_MODELS=1` and `OLLAMA_NUM_PARALLEL=1`.

### Dashboard

`kos dashboard` serves a browser page with the state of Knowledge OS:
sources and their last runs, totals, facts and their history, the duplicate
report, timers, health and logs. It updates by itself while open. It can also
promote, retire or supersede a fact, manage sources, and start an ingest, a
capture, `dream`, `backup`, `reindex` or a restore; every action asks for
confirmation and is recorded.

**Jobs.** Every long command (ingest, capture, reindex, dream, backup,
restore), whether started from a terminal, a timer, a hook or the dashboard,
is recorded with its progress and outcome. The Jobs section shows what runs
now with a progress bar and a Cancel button, and the history with Retry for
failed, cancelled or lost jobs. A job whose process died without finishing is
shown as *lost*.

**Search and documents.** The Search section runs the same search as
`kos search` and the MCP server, semantic by default or by keyword, with
filters by source and kind; each hit shows its text and links to its
document. If the embedder does not answer, the search falls back to keywords
and says so with a warning banner and a "fallback: no embeddings" label.
Under the hits, "Diagnostics" shows where the time went (embedding the query,
loading the index, finding the nearest chunks...), how many chunks were
searched, and for each hit its dense score and whether the identifier boost
raised it. They belong to that search only and are never stored.

**Review and contested facts.** The nightly cycle compares facts. When two
facts disagree and it cannot tell which is right, it opens a proposal instead
of guessing; until it is decided, both facts are marked "contested" in Facts,
each with the other side. The Review section lists the proposals with both
facts, and the new facts the nightly cycle found in your sessions with the
words they come from. Accept applies a resolution (the same as `kos review accept`): you see
what it does first, and anything that withdraws or replaces a fact asks for
confirmation. Reject means there is no conflict. If the dashboard says the
database "needs its upgrade", run `kos init` once and reload.

**Query history (optional, off by default).** With `[history] enabled = true`
in `config.toml` (then restart the dashboard and `kos-mcp`), searches from the
dashboard, `kos search` and the MCP `search` tool are kept in
`<data_dir>/query-history.jsonl`, readable only by you, for `days` (default
30) and up to `max_mb` (default 5). The prompt hook is never recorded. The
History section lists them with their problems (no results, keyword fallback,
low score, slow) and has "Delete history". Queries are scrubbed of secrets but
are otherwise your own words on disk, and they are not part of backups (ADR 14).

**MCP servers.** The Health card counts the running `kos mcp` processes: one
per open Claude Code or Codex session, plus the shared `kos-mcp` server. After
an upgrade it says how many still run the old code; restart those sessions
to load the new one.

**Hooks.** The Health card says for Claude Code and Codex whether the
Knowledge OS hooks are installed, and counts the hook errors of the last day.

**Embedding indicator.** The side bar always shows whether query embeddings
work. It reflects the real outcome of the latest query embedding made by the
hooks, the MCP server or the dashboard, so it turns amber when Ollama is
running but too busy to answer in time (during a large ingest, for example),
and red when Ollama cannot be reached. While it is not green, searches and
the prompt hook use keyword matches only. "Test now" embeds one short query
on demand. Documents lists everything indexed, with filters and sorting; a
document page shows its text and the other documents that share passages
with it. Queries are not stored unless you switch on the query history (above), and
the dashboard log leaves them out.

It is optional: stopping it changes nothing for the CLI, the MCP server, the
hooks or the timers. `install.sh` installs its unit without enabling it:

```bash
systemctl --user enable --now kos-dashboard.service
```

Then open <http://127.0.0.1:8744/>. The dashboard only listens on a loopback
address; `kos dashboard --host 0.0.0.0` is refused.

**From your other devices (Tailscale).** Publish Knowledge OS once under one
tailnet name, with the dashboard at `/` and the MCP server at `/mcp`. Create a
Service named `knowledge` in the Tailscale admin console first, then:

```bash
tailscale serve --service=svc:knowledge --bg --set-path=/ http://127.0.0.1:8744
tailscale serve --service=svc:knowledge --bg --set-path=/mcp http://127.0.0.1:8743/mcp
```

The dashboard is then at `https://knowledge.<your-tailnet>.ts.net/` and MCP
clients use `https://knowledge.<your-tailnet>.ts.net/mcp`. Add that name to
the configuration, otherwise the dashboard refuses the request (a protection
against DNS rebinding):

```toml
[dashboard]
allowed_hosts = ["knowledge.my-tailnet.ts.net"]
# allowed_logins = ["me@example.com"]   # optional: only these Tailscale users
```

Use `tailscale serve`, never `tailscale funnel`: Funnel would publish the page
to the internet, and the dashboard refuses requests that come through it.
Anyone on your tailnet who can reach the machine can use the dashboard; restrict
it with your tailnet access rules or `allowed_logins`. `kos doctor` reports
whether the dashboard answers. Details: ADR 4, 5 and 6 in `docs/adr/`.

### Tuning the context hooks

These settings only matter if you installed the context hooks with
`--context`. They live in the `[hooks]` section:

| Key | Default | Meaning |
|---|---|---|
| `prompt_context` | `true` | turn per-prompt context on or off |
| `min_score` | `0.6` | similarity needed to inject an item; raise it if you see noise |
| `max_items` | `3` | at most this many facts and this many passages |
| `snippet_chars` | `320` | length of each injected snippet |
| `timeout` | `8` | seconds to wait for Ollama before falling back to keyword matches |

Prompts shorter than 15 characters, and slash commands, are never sent to the
index.

When Ollama does not answer within `timeout` (typically while an ingest keeps
it busy), the prompt hook does not wait: it adds keyword (BM25) matches for
the words of the prompt instead, without facts, and notes the fallback in
`hooks.log`.

## 10. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `kos doctor`: Ollama not reachable | start Ollama (`systemctl start ollama` or `ollama serve`) and pull the model in `[embedding] model` |
| A session is missing from search | run `kos capture` and check `journalctl --user -u kos-capture.service`; the source must be in the configuration |
| The prompt hook adds nothing | nothing cleared `min_score`, or Ollama was busy with an ingest past `timeout`; see `hooks.log` |
| A job shows `waiting: ...` | it goes on by itself when there is room; close something, or lower `[background] min_available_mb` |
| `another ingest is already running` | wait for it to finish (`kos status`), or check `systemctl --user list-units 'kos*'` |
| `source ... would delete N of M documents` | a disk is unmounted or a token expired; fix the source, or pass `--allow-mass-delete` if the deletion is intended |
| Drive: `rateLimitExceeded` | use your own rclone client ID (section 3) and run again; finished files are kept |
| Codex ignores the hooks | trust them with `/hooks` in Codex; the capture timer saves sessions meanwhile |
| Embedding model changed | `kos reindex` |
