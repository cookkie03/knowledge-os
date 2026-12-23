"""MCP server exposing search, documents and memory to agents.

Runs over stdio (what Claude Code and Codex launch) or streamable HTTP bound
to localhost, optionally reached through a proxy named in mcp.allowed_hosts.
With `[public] enabled`, the HTTP transport asks for a login (ADR 19). Tools
are thin: each validates its arguments and calls the same functions the CLI
uses, so behaviour is identical everywhere.

Write tools are deliberately narrow. Agents can add facts and change their
status, but cannot delete anything or modify indexed documents; an agent's own
inference is stored as a *candidate* unless it states that the user confirmed
it.
"""

import threading
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.responses import Response

from .. import __version__, maintenance, memory, pages, query_history
from ..config import is_loopback
from ..funnel import FUNNEL_REFUSAL, came_through_funnel
from ..runtime import open_runtime
from ..store import documents, fact_sources, runs

INSTRUCTIONS = """\
Knowledge OS is the user's personal, local knowledge base: past ChatGPT and Claude
conversations, notes, documents, Notion pages, Google Drive files, saved messages and
agent memory files, plus durable facts (preferences, decisions) about the user.

Use `search` before answering questions about the user's past work, projects, decisions
or preferences, and cite the source titles you rely on. Use `get_document` to read a
whole hit.

When a question has several parts, compares things or asks about a change:
- search each part on its own; if one is missing, try other words, then mode="keyword"
  for exact names;
- a search always returns its nearest passages, even when none answers: check that a
  passage says what you need, and read its document when it is not enough;
- when facts are contested or sources disagree, give both sides with their dates;
- cite the source of each claim, say which parts were not found, and never fill a gap
  with a guess: if the evidence is not there, say that you cannot answer.

Use `remember` only for durable facts worth keeping across sessions; pass
confirmed=true only when the user explicitly stated or approved the fact.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


# Accept a list or a comma-separated string for list filters (some clients
# send strings even when the schema says array).
def _as_list(value):
    if value is None or value == "":
        return None
    if isinstance(value, str):
        items = []
        for part in value.split(","):
            if part.strip():
                items.append(part.strip())
        return items or None
    return list(value)


# Build the server. `runtime` is injectable so tests can use a temporary
# database and a fake embedder. `access` is the PublicAccess of public mode;
# without it the server has no login and no audit log.
def build_server(runtime=None, access=None):
    runtime = runtime or open_runtime()
    config = runtime["config"]
    db = runtime["db"]
    embedder = runtime["embedder"]
    login = access.server_arguments() if access else {}
    server = MCPServer(name="knowledge-os", version=__version__, instructions=INSTRUCTIONS, **login)
    if access:
        access.add_login(server)
    # One SQLite connection is shared by all tools. The server may run sync
    # tools on worker threads, and a connection must not be used by two
    # threads at once, so every tool body runs under this lock.
    lock = threading.Lock()

    # Run the body of a write tool, leaving a trace of it in public mode.
    def write(tool, action, work):
        if access is None:
            return work()
        return access.audit.write(tool, action, work)

    # Search tool: return matching facts and chunks.
    @server.tool(annotations=READ_ONLY)
    def search(query: str, k: int = 8, sources: list[str] | None = None, kinds: list[str] | None = None,
               since: str | None = None, mode: str = "semantic", context: int = 0) -> dict:
        """Search the knowledge base.

        Returns matching facts and text chunks with their sources (title, source name,
        uri, date). `sources` and `kinds` filter by source name or document kind
        (conversation, note, document, page, transcript, memory, record...), `since` is an
        ISO date, `mode` is "semantic" (default, meaning-based) or "keyword" (exact words),
        and `context` adds that many neighbouring chunks from the same document. A fact with
        contested=true disagrees with the facts in its `conflicts`: weigh both.
        """
        with lock:
            k = max(1, min(int(k), 50))
            context = max(0, min(int(context), 3))
            facts = []
            if mode == "semantic":
                facts = memory.recall(db, embedder, query, k=3, min_score=config["hooks"]["min_score"])
            hits = query_history.search_and_record("mcp", db, embedder, config, query, k=k,
                                                   sources=_as_list(sources), kinds=_as_list(kinds),
                                                   since=since, mode=mode, context=context)
            return {"facts": facts, "hits": hits}

    # Read tool: return a document by id.
    @server.tool(annotations=READ_ONLY)
    def get_document(document_id: int, offset: int = 0, max_chars: int = 20000) -> dict:
        """Read a document by id (from search results), in pages of `max_chars` characters."""
        with lock:
            document = documents.get_document(db, int(document_id))
            if document is None:
                raise ValueError(f"document {document_id} does not exist")
            offset = max(0, int(offset))
            max_chars = max(1000, min(int(max_chars), 100000))
            text = document["text"]
            document["total_chars"] = len(text)
            document["text"] = text[offset:offset + max_chars]
            document["offset"] = offset
            document["next_offset"] = offset + max_chars if offset + max_chars < len(text) else None
            return document

    # Recall tool: return relevant facts.
    @server.tool(annotations=READ_ONLY)
    def recall(query: str, k: int = 5, scope: str | None = None) -> list[dict]:
        """Recall stored facts (preferences, decisions, rules) relevant to a query.

        Facts with status "candidate" are unconfirmed and should be treated with care.
        A fact with contested=true disagrees with the facts listed in its `conflicts`:
        weigh both, with their origin and dates, and do not state either as certain.
        `valid_from` and `valid_to` say when a fact holds, and applies_now=false marks one
        that does not hold today. `sources` lists up to 5 passages a fact comes from, the
        last recorded first; `document_id` is null when that document is no longer indexed.
        """
        with lock:
            return fact_sources.attach(db, memory.recall(db, embedder, query, k=max(1, min(int(k), 20)), scope=scope))

    # Remember tool: store a durable fact.
    @server.tool(annotations=WRITE)
    def remember(text: str, category: str = "general", scope: str = "global", confirmed: bool = False) -> dict:
        """Store a durable fact about the user or their projects.

        Set confirmed=true only when the user explicitly stated or approved it; otherwise
        it is stored as a candidate. `scope` can be "global" or a project path. When the
        fact holds from a known day, end the text with "since YYYY-MM-DD" (or "until
        YYYY-MM-DD"). Returns the fact, any similar existing facts, which may need
        `update_fact` (supersede), and the older facts it `replaced`.
        """
        with lock:
            status = "active" if confirmed else "candidate"
            return write("remember", status, lambda: memory.remember(
                db, embedder, config, text, category=category, scope=scope, origin="agent", status=status))

    # Update tool: change a fact's status.
    @server.tool(annotations=WRITE)
    def update_fact(fact_id: int, action: str, text: str | None = None, reason: str = "") -> dict:
        """Change a fact's status: action is "confirm", "retire" or "supersede" (needs `text`).

        History is always preserved; nothing is deleted.
        """
        with lock:
            if action == "confirm":
                return write("update_fact", action, lambda: memory.confirm(db, int(fact_id), origin="agent"))
            if action == "retire":
                return write("update_fact", action, lambda: memory.retire(
                    db, int(fact_id), reason=reason, origin="agent"))
            if action == "supersede":
                if not text:
                    raise ValueError("supersede needs the replacement text")
                return write("update_fact", action, lambda: memory.supersede(
                    db, embedder, config, int(fact_id), text, origin="agent"))
            raise ValueError("action must be confirm, retire or supersede")

    # List tool: return stored facts.
    @server.tool(annotations=READ_ONLY)
    def list_facts(status: str | None = None, category: str | None = None, limit: int = 50) -> list[dict]:
        """List stored facts, newest first, optionally filtered by status or category.

        Each fact has its `sources`, as in `recall`.
        """
        with lock:
            facts = memory.list_facts(db, status=status, category=category, limit=max(1, min(int(limit), 500)))
            return fact_sources.attach(db, facts)

    # Page tool: everything known in one scope, computed now.
    @server.tool(annotations=READ_ONLY)
    def get_knowledge_page(scope: str = "global", at: str | None = None, since: str | None = None) -> dict:
        """Read what is known about the user (scope "global") or a project (its path), on one page.

        `sections` groups the confirmed facts by category; `contested` ones disagree with
        those in their `conflicts`, `candidates` are unconfirmed and `not_in_force` do not
        hold on that day. Each source has a `state`: "current", "changed" (the document no
        longer contains the quotation: check before relying on it) or "gone". `at`
        (YYYY-MM-DD) shows the page as known at the end of that day, `since` adds the
        `changes` made after that day. `omitted` counts what did not fit, `other_pages`
        lists the other scopes.
        """
        with lock:
            return pages.build(db, scope, at=at or None, since=since or None, max_facts=pages.MCP_FACTS,
                               max_sources=pages.MCP_SOURCES, max_changes=pages.MCP_CHANGES)

    # List tool: return source summaries.
    @server.tool(annotations=READ_ONLY)
    def list_sources() -> dict:
        """List the indexed sources with document and chunk counts and the last ingest run."""
        with lock:
            return {"totals": runs.totals(db), "sources": runs.source_summary(db)}

    # Find tool: report duplicated content.
    @server.tool(annotations=READ_ONLY)
    def find_duplicates(near: bool = False, threshold: float = 0.95, limit: int = 20) -> dict:
        """Report information duplicated across sources (identical documents, shared chunks,
        and with near=true similar chunks above `threshold`). Read-only."""
        with lock:
            return maintenance.duplicates(db, config, embedder.dimensions, near=bool(near),
                                          threshold=float(threshold), limit=max(1, min(int(limit), 200)))

    return server


# Host names that always reach the HTTP transport: this machine's loopback.
LOOPBACK_NAMES = ["127.0.0.1", "localhost", "[::1]"]


# Header checks for the HTTP transport. The MCP library refuses a request whose
# Host or Origin header names another site, which stops a web page from reaching
# the server through DNS rebinding. Loopback names always pass; mcp.allowed_hosts
# adds the names of a proxy in front (such as `tailscale serve`), which forwards
# the client's Host header unchanged. Any port is accepted for each name. In
# public mode the host of public.url passes too.
def transport_security(config, public_host=None):
    hosts = []
    origins = []
    names = LOOPBACK_NAMES + config["mcp"]["allowed_hosts"]
    if public_host:
        names = names + [public_host]
    for name in names:
        hosts.extend([name, name + ":*"])
        for scheme in ("http://", "https://"):
            origins.extend([scheme + name, scheme + name + ":*"])
    return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                     allowed_hosts=hosts, allowed_origins=origins)


class RefuseFunnel:
    """Refuses requests from the internet before the MCP library sees them. This
    server has no login, so a mistaken `tailscale funnel` must not open it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and came_through_funnel(Headers(scope=scope)):
            await Response(FUNNEL_REFUSAL, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# The web application without a login, for this machine and the tailnet.
def private_app(runtime, host, path):
    app = build_server(runtime).streamable_http_app(
        streamable_http_path=path, transport_security=transport_security(runtime["config"]), host=host)
    return RefuseFunnel(app)


# Serve with the login of public mode. PublicAccess raises when the setup is
# incomplete, so there is no path from here to a server without a login.
def serve_public(runtime, host, port, path):
    from .public import server as public_server

    config = runtime["config"]
    access = public_server.PublicAccess(config, path)
    security = transport_security(config, urlsplit(config["public"]["url"]).hostname)
    app = access.app(build_server(runtime, access), security, host)
    public_server.run(app, host, int(port))


# Entry point used by `kos mcp`.
def serve(transport="stdio", host="127.0.0.1", port=8743, path="/mcp", config_path=None):
    if transport == "streamable-http" and not is_loopback(host):
        raise ValueError(
            f"refusing to serve on {host}: the HTTP transport has no authentication and exposes write tools; "
            "bind to a loopback address and put an authenticating proxy in front for remote access"
        )
    runtime = open_runtime(config_path)
    if transport == "stdio":
        build_server(runtime).run("stdio")
    elif transport == "streamable-http" and runtime["config"]["public"]["enabled"]:
        serve_public(runtime, host, port, path)
    elif transport == "streamable-http":
        import uvicorn  # here, because stdio sessions start faster without it

        # What the library's own `run` does, with RefuseFunnel around the application.
        uvicorn.run(private_app(runtime, host, path), host=host, port=int(port), log_level="info")
    else:
        raise ValueError("transport must be stdio or streamable-http")
