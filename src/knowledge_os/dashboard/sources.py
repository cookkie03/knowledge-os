"""Source management from the dashboard (ADR 9): add, edit, enable, remove,
secrets, uploads, the folder browser and the rclone remote list.

Every write is validated by ingest/source_types.py before it reaches the
`sources` table, and goes through a short-lived write connection (the
dashboard otherwise only reads). Secrets are written to private files and
never sent back: the page only learns whether one is present.
"""

import os
import shutil
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from ..config import database_path
from ..ingest import source_types
from ..ingest.sources import notion
from ..store import sources as rows
from ..store.db import open_store
from . import jobs

MAX_SECRET_CHARS = 4096
# File extensions each uploadable source type accepts.
UPLOAD_EXTENSIONS = {"chatgpt-export": (".zip", ".json"), "claude-export": (".zip", ".json"), "jsonl": (".jsonl",)}
UPLOAD_CHUNK = 1024 * 1024
MAX_FOLDERS = 500


class SourceError(Exception):
    """A source request refused with an HTTP status, a message and, for a
    form, one message per field."""

    def __init__(self, status, message, fields=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.fields = fields or {}


# Run `work(db)` on a write connection, after the one-time import of the
# config.toml sources (so a first write never hides the old ones).
def _write(config, work):
    with closing(open_store(database_path(config))) as db:
        rows.import_once(db, config["sources"])
        try:
            return work(db)
        except rows.SourceStoreError as error:
            status = 409 if "already" in str(error) else 404 if "no source" in str(error) else 400
            raise SourceError(status, str(error)) from error


# The stored source `name`, or SourceError(404).
def _existing(db, name):
    source = rows.get(db, name)
    if source is None:
        raise SourceError(404, f"no source named {name!r}")
    return source


# Validate the settings a form sent. Secret fields are refused here: they
# are only set through set_secret, so a form can never point a secret at an
# arbitrary file.
def _clean_settings(type_name, settings):
    if not isinstance(settings, dict):
        raise SourceError(400, "settings must be an object", {"settings": "must be an object"})
    errors = {}
    for field in source_types.secret_fields(type_name):
        if field in settings:
            errors[field] = "set it with the secret form, not as a setting"
    try:
        cleaned = source_types.validate(type_name, settings)
    except source_types.SettingsError as error:
        errors.update(error.errors)
        cleaned = None
    if errors:
        raise SourceError(400, "some settings are not valid", errors)
    return cleaned


# Settings as the page sees them: a secret field becomes {"present": bool}.
def masked_settings(source):
    settings = {}
    secrets = source_types.secret_fields(source["type"])
    for key, value in source.items():
        if key in rows.COLUMN_KEYS:
            continue
        if key in secrets:
            settings[key] = {"present": bool(value) and Path(value).is_file()}
        else:
            settings[key] = value
    for key in secrets:
        settings.setdefault(key, {"present": False})
    return settings


# Add a source (POST /api/sources).
def create(config, body):
    name = body.get("name")
    type_name = body.get("type")
    try:
        rows.check_name(name)
    except rows.SourceStoreError as error:
        raise SourceError(400, str(error), {"name": str(error)}) from error
    settings = _clean_settings(type_name, body.get("settings", {}))
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SourceError(400, "enabled must be true or false")
    table = {"name": name, "type": type_name, "enabled": enabled}
    table.update(settings)
    _write(config, lambda db: rows.create(db, table))
    jobs.record(config, f"source {name} ({type_name}) added by dashboard")
    return {"created": name}


# Change a source's settings and/or enabled flag (POST /api/sources/<name>).
# New settings replace the old ones, except secret fields, which are kept.
def update(config, name, body):
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise SourceError(400, "enabled must be true or false")

    # Read, validate and write in one connection.
    def work(db):
        source = _existing(db, name)
        settings = None
        if "settings" in body:
            settings = _clean_settings(source["type"], body["settings"])
            for field in source_types.secret_fields(source["type"]):
                if source.get(field):
                    settings[field] = source[field]
        return rows.update(db, name, settings, enabled=enabled)

    _write(config, work)
    jobs.record(config, f"source {name} changed by dashboard")
    return {"updated": name}


# Remove a source (POST /api/sources/<name>/remove). The owner must type the
# name. Documents stay unless `purge` is true, which starts a purge job.
def remove(config, name, body):
    if body.get("confirm") != name:
        raise SourceError(400, "type the name of the source to confirm")
    purge = body.get("purge", False)
    if not isinstance(purge, bool):
        raise SourceError(400, "purge must be true or false")
    _write(config, lambda db: rows.delete(db, name))
    secrets = _secrets_folder(config, name)
    if secrets.is_dir() and not secrets.is_symlink():
        shutil.rmtree(secrets)
    jobs.record(config, f"source {name} removed by dashboard")
    result = {"removed": name}
    if purge:
        result["purge"] = jobs.start_purge(config, name)
    return result


# Folder holding the secret files of one source.
def _secrets_folder(config, name):
    return Path(config["config_path"]).expanduser().parent / "secrets" / name


# Write a file only the owner can read, atomically (mkstemp + os.replace).
def _write_private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".secret-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


# Store a secret (POST /api/sources/<name>/secret). The value is written to
# a private file and only its path is kept in the settings. Never logged and
# never returned.
def set_secret(config, name, body):
    field = body.get("field")
    value = body.get("value")
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_SECRET_CHARS:
        raise SourceError(400, f"the secret must be 1 to {MAX_SECRET_CHARS} characters")

    # Check the field, write the file, store its path.
    def work(db):
        source = _existing(db, name)
        if field not in source_types.secret_fields(source["type"]):
            raise SourceError(400, f"{field!r} is not a secret of a {source['type']} source")
        path = _secrets_folder(config, name) / field
        _write_private(path, value.strip())
        settings = {}
        for key, item in source.items():
            if key not in rows.COLUMN_KEYS:
                settings[key] = item
        settings[field] = str(path)
        rows.update(db, name, settings)

    _write(config, work)
    jobs.record(config, f"source {name}: secret {field} replaced by dashboard")
    return {"secret": field, "present": True}


# Test a source's connection (POST /api/sources/<name>/test). Only Notion
# has a remote to test; other types answer that there is nothing to test.
def test_connection(config, name):
    source = _write(config, lambda db: _existing(db, name))
    if source["type"] != "notion":
        return {"ok": True, "message": "nothing to test for this source type"}
    try:
        who = notion.check(source)
    except notion.NotionError as error:
        return {"ok": False, "message": str(error)}
    return {"ok": True, "message": f"connected as {who}"}


# Receive an export file (PUT /api/uploads/<name>?filename=...). The body is
# streamed to a temporary file in <data_dir>/imports and renamed into place
# only when complete, then the source's path points at it. A .zip export or a
# .jsonl file is kept as <name>.<ext>; a bare conversations .json becomes
# <name>/conversations.json, because the export adapters read a folder or a
# .zip. A newer export replaces the old file; archive sources keep documents
# it lacks.
def upload(config, name, filename, stream, length):
    extension = Path(filename or "").suffix.lower()
    source = _write(config, lambda db: _existing(db, name))
    allowed = UPLOAD_EXTENSIONS.get(source["type"])
    if allowed is None:
        raise SourceError(400, f"a {source['type']} source does not take uploads")
    if extension not in allowed:
        raise SourceError(400, f"upload a {' or '.join(allowed)} file")
    folder = Path(config["data_dir"]) / "imports"
    if extension == ".json":
        folder = folder / name
        target = folder / "conversations.json"
        source_path = folder
    else:
        target = folder / f"{name}{extension}"
        source_path = target
    folder.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".upload-")
    try:
        with os.fdopen(handle, "wb") as file:
            remaining = length
            while remaining > 0:
                chunk = stream.read(min(UPLOAD_CHUNK, remaining))
                if not chunk:
                    raise SourceError(400, "the upload ended early")
                file.write(chunk)
                remaining -= len(chunk)
        os.replace(temporary, target)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise

    # Point the source at the new file.
    def work(db):
        current = _existing(db, name)
        settings = {}
        for key, item in current.items():
            if key not in rows.COLUMN_KEYS:
                settings[key] = item
        settings["path"] = str(source_path)
        rows.update(db, name, settings)

    _write(config, work)
    jobs.record(config, f"source {name}: export uploaded ({length} bytes) by dashboard")
    return {"uploaded": target.name, "bytes": length}


# The configured browse roots, resolved.
def _roots(config):
    roots = []
    for root in config["dashboard"]["browse_roots"]:
        path = Path(root).expanduser().resolve()
        if path.is_dir():
            roots.append(path)
    return roots


# Child folders of `path` (GET /api/folders?path=). Without a path, the
# roots themselves. The path is resolved first, so a symbolic link that
# leaves every root is refused, and hidden folders are not listed.
def folders(config, path=None):
    roots = _roots(config)
    if not path:
        listed = []
        for root in roots:
            listed.append({"name": root.name or str(root), "path": str(root)})
        return {"path": None, "parent": None, "folders": listed}
    folder = Path(path).expanduser().resolve()
    inside = None
    for root in roots:
        if folder == root or root in folder.parents:
            inside = root
    if inside is None or not folder.is_dir():
        raise SourceError(400, "that folder is outside the folders the dashboard may show")
    listed = []
    try:
        children = sorted(folder.iterdir())
    except OSError as error:
        raise SourceError(400, f"cannot list that folder: {error.strerror}") from error
    for child in children:
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        listed.append({"name": child.name, "path": str(child)})
        if len(listed) >= MAX_FOLDERS:
            break
    parent = str(folder.parent) if folder != inside else None
    return {"path": str(folder), "parent": parent, "folders": listed}


# Names of the configured rclone remotes (GET /api/rclone-remotes); empty
# when rclone is not installed. Only `rclone listremotes`, which prints names.
def rclone_remotes():
    if shutil.which("rclone") is None:
        return {"installed": False, "remotes": []}
    try:
        result = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {"installed": True, "remotes": []}
    remotes = []
    for line in result.stdout.splitlines():
        if line.strip():
            remotes.append(line.strip())
    return {"installed": True, "remotes": remotes}
