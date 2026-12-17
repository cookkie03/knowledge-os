"""HTTP server of the dashboard (`kos dashboard`, ADR 4 and 5).

A standard-library ThreadingHTTPServer bound to a loopback address. It serves
the page from `static/`, JSON read endpoints built by views.py, the actions of
actions.py and a Server-Sent Events stream. Every request first passes the
checks of security.py. Reads use a fresh read-only connection per request, so
the dashboard can never change the store except through an action.
"""

import json
import queue
import re
import secrets
import socket
import sys
import threading
import traceback
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import memory, restore
from ..config import database_path, is_loopback
from ..embedding import make_embedder
from ..store.db import StoreError, open_store_readonly
from . import actions, browse, events, jobs, security, views

STATIC_DIR = Path(__file__).parent / "static"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
TOKEN_PLACEHOLDER = "{{CSRF_TOKEN}}"

FACT_HISTORY = re.compile(r"^/api/facts/(\d{1,12})/history$")
FACT_ACTION = re.compile(r"^/api/facts/(\d{1,12})/([a-z]+)$")
JOB_ACTION = re.compile(r"^/api/jobs/([a-z]+)$")
JOB_CONTROL = re.compile(r"^/api/jobs/(\d{1,12})/(cancel|retry)$")
BACKUP_PATH = re.compile(r"^/api/backups/([A-Za-z0-9._-]{1,130})$")
DOCUMENT_PATH = re.compile(r"^/api/documents/(\d{1,12})$")
LOG_PATH = re.compile(r"^/api/logs/([a-z-]+)$")


# Load the static files once. Only files present in static/ at start can be
# served, and they are looked up by exact name: no path from a request is ever
# joined to a directory, so path traversal is impossible by construction.
def load_static(token):
    files = {}
    for entry in STATIC_DIR.iterdir():
        if entry.is_file() and entry.suffix in CONTENT_TYPES:
            data = entry.read_bytes()
            if entry.name == "index.html":
                data = data.replace(TOKEN_PLACEHOLDER.encode(), token.encode())
            files[entry.name] = (data, CONTENT_TYPES[entry.suffix])
    return files


# First value of a query parameter, or the default.
def _param(query, name, default=None):
    values = query.get(name)
    return values[0] if values else default


class DashboardHandler(BaseHTTPRequestHandler):
    """Routes one request. Shared state lives on the server object."""

    server_version = "kos-dashboard"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # Access log lines go to stderr (journald).
    def log_message(self, format, *args):
        sys.stderr.write(f"dashboard: {self.address_string()} {format % args}\n")

    # Errors raised while parsing a request (send_error) carry the raw request
    # line in their message, query string included; log only the status code.
    def log_error(self, format, *args):
        code = args[0] if args else "-"
        self.log_message("request refused with status %s", code)

    # The access log line without the query string: a search query is the
    # owner's own words and must not end up in the journal. command and path
    # may be unset when the request line itself was malformed.
    def log_request(self, code="-", size="-"):
        path = urllib.parse.urlsplit(getattr(self, "path", "") or "").path
        line = f"{self.command or '-'} {path} {self.request_version}"
        self.log_message('"%s" %s %s', line, getattr(code, "value", code), size)

    # Write a complete response with the security headers.
    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        for name, value in security.SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, value):
        self._send(status, json.dumps(value, default=str).encode("utf-8"))

    def _error(self, status, message):
        self._json(status, {"error": message})

    # Checks 1-3 of security.py; returns True when the request may go on.
    def _allowed(self, check_login=True):
        refusal = security.check_common(self.headers, self.server.config, self.server.hosts, check_login)
        if refusal:
            self._error(*refusal)
            return False
        return True

    # Run `work(db)` with a fresh read-only connection.
    def _read(self, work):
        try:
            with closing(open_store_readonly(database_path(self.server.config))) as db:
                return work(db)
        except StoreError as error:
            raise ServiceUnavailable(str(error)) from error

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if path == "/healthz":
            if self._allowed(check_login=False):
                self._json(200, {"ok": True})
            return
        if not self._allowed():
            return
        try:
            self._route_get(path, urllib.parse.parse_qs(url.query))
        except Exception as error:  # noqa: BLE001 - one place turns errors into responses
            self._handle_error(error)

    def _route_get(self, path, query):
        config = self.server.config
        if path == "/":
            data, content_type = self.server.static["index.html"]
            self._send(200, data, content_type)
        elif path.startswith("/static/"):
            entry = self.server.static.get(path[len("/static/"):])
            if entry is None:
                self._error(404, "not found")
            else:
                self._send(200, entry[0], entry[1])
        elif path == "/api/overview":
            self._json(200, self._read(lambda db: views.overview(config, db)))
        elif path == "/api/sources":
            self._json(200, self._read(lambda db: views.sources(config, db)))
        elif path == "/api/facts":
            status = _param(query, "status")
            category = _param(query, "category")
            limit = _param(query, "limit", "100")
            self._json(200, self._read(lambda db: views.facts(db, status, category, int(limit), _param(query, "text"))))
        elif FACT_HISTORY.match(path):
            fact_id = int(FACT_HISTORY.match(path).group(1))
            self._json(200, self._read(lambda db: views.fact_history(db, fact_id)))
        elif path == "/api/duplicates":
            near = _param(query, "near", "0") == "1"
            self._json(200, self._read(lambda db: views.duplicates(config, db, near)))
        elif LOG_PATH.match(path):
            name = LOG_PATH.match(path).group(1)
            self._json(200, views.logs(config, name, int(_param(query, "lines", "200"))))
        elif path == "/api/search":
            self._json(200, self._read(lambda db: browse.search_view(
                config, db, self.server.embedder, _param(query, "q"), mode=_param(query, "mode"),
                k=_param(query, "k"), sources=query.get("source"), kinds=query.get("kind"),
                since=_param(query, "since"))))
        elif path == "/api/documents":
            self._json(200, self._read(lambda db: browse.document_list(
                db, sources=query.get("source"), kinds=query.get("kind"), title=_param(query, "title"),
                since=_param(query, "since"), sort=_param(query, "sort"), offset=_param(query, "offset"),
                limit=_param(query, "limit"))))
        elif path == "/api/documents/facets":
            self._json(200, self._read(browse.document_facets))
        elif DOCUMENT_PATH.match(path):
            document_id = int(DOCUMENT_PATH.match(path).group(1))
            self._json(200, self._read(lambda db: browse.document_view(
                db, document_id, _param(query, "offset"), _param(query, "max_chars"))))
        elif path == "/api/jobs":
            self._json(200, self._read(lambda db: jobs.list_jobs(
                db, status=_param(query, "status"), kind=_param(query, "kind"), limit=_param(query, "limit"))))
        elif path == "/api/backups":
            self._json(200, {"backups": restore.list_backups(config)})
        elif BACKUP_PATH.match(path):
            self._json(200, restore.backup_details(config, BACKUP_PATH.match(path).group(1)))
        elif path == "/api/events":
            self._stream_events()
        else:
            self._error(404, "not found")

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        if not self._allowed():
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        refusal = security.check_post(self.headers, self.server.hosts, self.server.token, length)
        if refusal:
            self.close_connection = True
            self._error(*refusal)
            return
        try:
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "the request body is not valid JSON")
            return
        try:
            self._route_post(url.path, body)
        except Exception as error:  # noqa: BLE001 - one place turns errors into responses
            self._handle_error(error)

    def _route_post(self, path, body):
        config = self.server.config
        fact = FACT_ACTION.match(path)
        job = JOB_ACTION.match(path)
        control = JOB_CONTROL.match(path)
        if not isinstance(body, dict):
            self._error(400, "the request body must be a JSON object")
            return
        if fact:
            result = actions.fact_action(config, int(fact.group(1)), fact.group(2), body)
        elif job:
            result = jobs.start(config, job.group(1), body)
        elif control and control.group(2) == "cancel":
            result = jobs.cancel(config, int(control.group(1)))
        elif control:
            result = jobs.retry(config, int(control.group(1)))
        else:
            self._error(404, "not found")
            return
        sys.stderr.write(f"dashboard: action {path} ok\n")
        self.server.broadcaster.publish(["facts", "jobs"])
        self._json(200, result)

    # Map exceptions to responses; unexpected ones are logged, never sent.
    def _handle_error(self, error):
        if isinstance(error, (actions.ActionError, jobs.JobError)):
            sys.stderr.write(f"dashboard: action {urllib.parse.urlsplit(self.path).path} refused: {error.message}\n")
            self._error(error.status, error.message)
        elif isinstance(error, restore.RestoreError):
            self._error(404, str(error))
        elif isinstance(error, memory.FactError):
            self._error(404, str(error))
        elif isinstance(error, views.NotFound):
            self._error(404, str(error))
        elif isinstance(error, ValueError):
            self._error(400, str(error))
        elif isinstance(error, views.BusyError):
            self._error(409, str(error))
        elif isinstance(error, ServiceUnavailable):
            self._error(503, str(error))
        else:
            traceback.print_exc(file=sys.stderr)
            self._error(500, "internal error; see the dashboard log")

    # Server-Sent Events: one "change" event per batch of changed parts and a
    # comment line every HEARTBEAT_SECONDS so proxies keep the stream open.
    def _stream_events(self):
        client = self.server.broadcaster.add()
        if client is None:
            self._error(503, "too many live connections")
            return
        try:
            self.send_response(200)
            for name, value in security.SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 5000\n\n")
            self.wfile.flush()
            while not self.server.stopping.is_set():
                try:
                    parts = client.get(timeout=events.HEARTBEAT_SECONDS)
                    message = "event: change\ndata: " + json.dumps({"parts": parts}) + "\n\n"
                except queue.Empty:
                    message = ": ping\n\n"
                self.wfile.write(message.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.broadcaster.remove(client)


class ServiceUnavailable(RuntimeError):
    """The database cannot be opened yet (not created, or unreadable)."""


class DashboardServer(ThreadingHTTPServer):
    """Threaded server holding the shared state of the dashboard."""

    daemon_threads = True

    def __init__(self, address, config, token=None):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.config = config
        self.token = token or secrets.token_urlsafe(32)
        self.hosts = security.accepted_hosts(config)
        self.static = load_static(self.token)
        self.broadcaster = events.Broadcaster()
        self.stopping = threading.Event()
        self._embedder = None
        self._embedder_lock = threading.Lock()
        super().__init__(address, DashboardHandler)

    # The embedder for semantic search, built on first use and then shared:
    # keyword searches and every other page never need one.
    def embedder(self):
        with self._embedder_lock:
            if self._embedder is None:
                self._embedder = make_embedder(self.config)
            return self._embedder


# Build the server after refusing any non-loopback address (ADR 5).
def make_server(config, host=None, port=None):
    host = host or config["dashboard"]["host"]
    port = int(port if port is not None else config["dashboard"]["port"])
    if not is_loopback(host):
        raise ValueError(f"refusing to serve on {host}: the dashboard binds only to loopback (ADR 5); "
                         "use `tailscale serve` for tailnet access")
    return DashboardServer((host, port), config)


# Entry point of `kos dashboard`: serve until interrupted.
def serve(config, host=None, port=None, announce=print):
    server = make_server(config, host, port)
    events.start_watcher(config, server.broadcaster, server.stopping)
    bound_host, bound_port = server.server_address[:2]
    shown = f"[{bound_host}]" if ":" in bound_host else bound_host
    announce(f"Knowledge OS dashboard on http://{shown}:{bound_port}/")
    announce("Tailnet access (run once, see the user guide): "
             f"tailscale serve --service=svc:knowledge --bg --set-path=/ http://127.0.0.1:{bound_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stopping.set()
        server.server_close()
