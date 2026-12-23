"""Approved clients and their tokens, in one private file (ADR 19).

`<data_dir>/public-access.json` (0600) holds the clients the owner approved
and one *grant* per approval. A token is "<grant id>.<secret>"; the file keeps
only the SHA-256 of it. A plain hash is enough because the secrets are 256
random bits, not something a person chose.

The file is read again on every request, so deleting it disconnects every
client at once, without a restart. It is tied to the owner's password hash:
after a change of password its content counts as empty.
"""

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import stat
import tempfile
import time
from pathlib import Path

FILE_NAME = "public-access.json"
LOCK_NAME = ".public-access.lock"


class StoreError(ValueError):
    """The file cannot be trusted. Requests fail; nothing is let through."""


# The form in which a token is stored.
def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# A new token that names its grant.
def new_token(grant_id):
    return grant_id + "." + secrets.token_urlsafe(32)


class Store:
    """Reads and changes the file. `clock` is injectable for tests."""

    def __init__(self, data_dir, password_hash, clock=time.time):
        self.path = Path(data_dir) / FILE_NAME
        self.lock_path = Path(data_dir) / LOCK_NAME
        self.password = hashlib.sha256(password_hash.encode("utf-8")).hexdigest()
        self.clock = clock

    # Current content; empty when the file is missing or belongs to an earlier
    # password. O_NOFOLLOW: a link planted there must not be read.
    def read(self):
        empty = {"password": self.password, "clients": {}, "grants": {}}
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return empty
        with os.fdopen(descriptor, encoding="utf-8") as file:
            if stat.S_IMODE(os.fstat(file.fileno()).st_mode) & 0o077:
                raise StoreError(f"{self.path} is readable by other users; run chmod 600 on it or delete it")
            try:
                state = json.load(file)
                password = state["password"]
                state["clients"].items()
                state["grants"].items()
            except (ValueError, KeyError, TypeError, AttributeError):
                raise StoreError(f"{self.path} is damaged; delete it and connect the clients again") from None
        if password != self.password:
            return empty
        return state

    # Run `action(state)` under the lock, save, and return its result. The lock
    # makes "check the token, then replace it" one step across processes.
    def change(self, action):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.read()
            result = action(state)
            now = self.clock()
            for grant_id, grant in list(state["grants"].items()):
                if grant["refresh_expires_at"] <= now:
                    del state["grants"][grant_id]
            self._write(state)
            return result

    # Replace the file atomically; mkstemp creates it readable only by the owner.
    def _write(self, state):
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".public-access.")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(state, file, indent=1)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise


# The grant a presented token names, and whether the token is the current one
# of `kind` ("access" or "refresh"). Compared in constant time.
def find_grant(state, token, kind):
    grant_id = token.partition(".")[0]
    grant = state["grants"].get(grant_id)
    if grant is None:
        return grant_id, None, False
    return grant_id, grant, hmac.compare_digest(token_hash(token), grant[kind + "_hash"])
