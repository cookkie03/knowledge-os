"""Source management from the dashboard (ADR 9): add, edit, enable, remove,
secrets, uploads, the folder browser and the rclone remote list.

Settings sent by a form are validated by ingest/source_types.py, and every
path in them must stay inside the allowed folders (locations.py). The two
values the server itself writes, the path of a secret file and the path of an
uploaded export, skip the form validation because no request chooses them.
Every change reads and writes the row in one transaction
(store.sources.modify) on a short-lived write connection; the dashboard
otherwise only reads. Secrets are written to private files and never sent
back: the page only learns whether one is present.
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
from ..shared_files import share
from ..store import jobs as job_rows
from ..store import sources as rows
from ..store.db import open_store
from . import jobs, locations, remote_folders

MAX_SECRET_CHARS = 4096
# File extensions each uploadable source type accepts.
UPLOAD_EXTENSIONS = {"chatgpt-export": (".zip", ".json"), "claude-export": (".zip", ".json"), "jsonl": (".jsonl",)}
UPLOAD_CHUNK = 1024 * 1024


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
            raise SourceError(error.status, str(error)) from error


# The stored source `name`, or SourceError(404).
def _existing(db, name):
    source = rows.get(db, name)
    if source is None:
        raise SourceError(404, f"no source named {name!r}")
    return source


# Validate the settings a form sent against the type description and the
# allowed folders. `old` is the stored settings ({} for a new source). Secret
# fields are refused (only set_secret writes them, so a form can never point
# a secret at an arbitrary file) and kept from `old`; a locked field may only
# keep the value it already has. Returns the settings to store.
def _clean_settings(config, type_name, settings, old):
    if not isinstance(settings, dict):
        raise SourceError(400, "settings must be an object", {"settings": "must be an object"})
    errors = {}
    fields = source_types.TYPES.get(type_name, {}).get("fields", [])
    for field in fields:
        if field["kind"] == "secret" and field["name"] in settings:
            errors[field["name"]] = "set it with the secret form, not as a setting"
        if field["locked"] and field["name"] in settings and settings[field["name"]] != old.get(field["name"]):
            errors[field["name"]] = "can only be set in config.toml"
    try:
        cleaned = source_types.validate(type_name, settings)
    except source_types.SettingsError as error:
        errors.update(error.errors)
        cleaned = {}
    errors.update(locations.check_settings(config, fields, cleaned, old))
    if errors:
        raise SourceError(400, "some settings are not valid", errors)
    for field in fields:
        if (field["kind"] == "secret" or field["locked"]) and field["name"] in old:
            cleaned[field["name"]] = old[field["name"]]
    return cleaned


# Refuse a name whose documents a purge job is still deleting: a new source
# with that name would lose its documents to the purge.
def _check_no_purge(db, name):
    job = job_rows.running(db, "purge")
    if job is not None and job["args"] == [name]:
        raise SourceError(409, f"the documents of an earlier {name!r} are still being purged; try again shortly")


# Settings as the page sees them: a secret field becomes {"present": bool}.
def masked_settings(source):
    settings = {}
    secrets = source_types.secret_fields(source["type"])
    for key, value in rows.settings_of(source).items():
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
    if type_name not in source_types.TYPES:
        raise SourceError(400, f"unknown source type {type_name!r}", {"type": "unknown source type"})
    settings = _clean_settings(config, type_name, body.get("settings", {}), {})
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SourceError(400, "enabled must be true or false")
    table = {"name": name, "type": type_name, "enabled": enabled}
    table.update(settings)

    # Check for a running purge of the name, then insert.
    def work(db):
        _check_no_purge(db, name)
        return rows.create(db, table)

    _write(config, work)
    jobs.record(config, f"source {name} ({type_name}) added by dashboard")
    return {"created": name}


# Change a source's settings and/or enabled flag (POST /api/sources/<name>).
# New settings replace the old ones, except secret and locked fields, which
# are kept.
def update(config, name, body):
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise SourceError(400, "enabled must be true or false")

    # Validate against the stored row inside the same transaction.
    def edit(source):
        settings = None
        if "settings" in body:
            settings = _clean_settings(config, source["type"], body["settings"], rows.settings_of(source))
        return settings, enabled

    _write(config, lambda db: rows.modify(db, name, edit))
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
    if purge:
        # Refuse before anything changes when the purge could not start now.
        jobs.check_can_start(config, "purge")
    _write(config, lambda db: rows.delete(db, name))
    remote_folders.forget(config, name)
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

    # Check the field, write the file, store its path (one transaction).
    def edit(source):
        if field not in source_types.secret_fields(source["type"]):
            raise SourceError(400, f"{field!r} is not a secret of a {source['type']} source")
        path = _secrets_folder(config, name) / field
        _write_private(path, value.strip())
        settings = rows.settings_of(source)
        settings[field] = str(path)
        return settings, None

    _write(config, lambda db: rows.modify(db, name, edit))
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
    if length <= 0:
        raise SourceError(400, "the upload is empty")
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
        share(temporary)
        os.replace(temporary, target)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise

    # Point the source at the new file.
    def edit(source):
        settings = rows.settings_of(source)
        settings["path"] = str(source_path)
        return settings, None

    _write(config, lambda db: rows.modify(db, name, edit))
    jobs.record(config, f"source {name}: export uploaded ({length} bytes) by dashboard")
    return {"uploaded": target.name, "bytes": length}


# Child folders for the folder browser (GET /api/folders).
def folders(config, path=None):
    try:
        return locations.folders(config, path)
    except locations.LocationError as error:
        raise SourceError(400, str(error)) from error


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
