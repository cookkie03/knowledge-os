"""Live updates for the dashboard over Server-Sent Events (ADR 4).

One watcher thread reads a cheap fingerprint of the store, logs, jobs and
units every few seconds (views.fingerprint) and, when part of it changed,
puts the names of the changed parts on every connected client's queue. The
HTTP handler of /api/events drains that queue into the response. The page
then refetches only what changed, so idle pages cost almost nothing.
"""

import queue
import sys
import threading
import traceback
from contextlib import closing

from ..config import database_path
from ..store.db import StoreError, open_store_readonly
from . import schema, views

MAX_CLIENTS = 8
HEARTBEAT_SECONDS = 15


class Broadcaster:
    """Holds one queue per connected SSE client, at most MAX_CLIENTS."""

    def __init__(self, max_clients=MAX_CLIENTS):
        self.max_clients = max_clients
        self.lock = threading.Lock()
        self.clients = []

    # Register a client; returns its queue, or None when the limit is reached.
    def add(self):
        with self.lock:
            if len(self.clients) >= self.max_clients:
                return None
            client = queue.Queue(maxsize=100)
            self.clients.append(client)
            return client

    # Forget a client whose connection ended.
    def remove(self, client):
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)

    # Send a list of changed part names to every client. A client that does
    # not keep up loses events, which is harmless: the next event refreshes.
    def publish(self, parts):
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            try:
                client.put_nowait(list(parts))
            except queue.Full:
                pass


# Names of the fingerprint keys whose values differ.
def changed_parts(before, after):
    parts = []
    for key in after:
        if before.get(key) != after[key]:
            parts.append(key)
    return parts


# Compute one fingerprint, or None when the database cannot be read yet.
def _read_fingerprint(config):
    try:
        with closing(open_store_readonly(database_path(config))) as db:
            schema.check(db)
            return views.fingerprint(config, db)
    except StoreError:
        return None


# Watcher loop, run in a daemon thread until `stop` is set. Errors are printed
# to stderr (journald) and the loop keeps going: live updates are a comfort,
# never a reason to crash the dashboard.
def watch(config, broadcaster, stop, read=_read_fingerprint):
    previous = None
    interval = float(config["dashboard"]["watch_seconds"])
    while not stop.is_set():
        try:
            current = read(config)
            if current is not None:
                if previous is not None:
                    parts = changed_parts(previous, current)
                    if parts:
                        broadcaster.publish(parts)
                previous = current
        except Exception:  # noqa: BLE001 - see the comment above
            traceback.print_exc(file=sys.stderr)
        stop.wait(interval)


# Start the watcher thread and return it.
def start_watcher(config, broadcaster, stop):
    thread = threading.Thread(target=watch, args=(config, broadcaster, stop), daemon=True, name="kos-watch")
    thread.start()
    return thread
