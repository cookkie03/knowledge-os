"""Receive a folder of another computer (ADR 17).

The other computer describes the folder in a *listing*: the relative path,
size, date and SHA-256 of every file. The exchange has three steps:

1. ``plan``: which contents of the listing are not here yet, and what the
   sync would change. Writes nothing;
2. ``receive``: store one content, checked against its hash;
3. ``commit``: replace the manifest with the listing. Refused while a content
   is missing, so an interrupted sync never changes what is indexed.

The ingest then reads the manifest (ingest/sources/remote_folder.py). No step
keeps state in memory: a sync that stopped halfway starts again from step 1
and only the contents still missing are asked for.

Safety: a path in a listing is only a label. It is never joined to a folder;
contents are stored under their hash. Everything a client sends is checked
here, whatever the client filtered already.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from pathlib import PurePosixPath

from . import openwhispr
from .sources import files
from .sources.remote_folder import folder_name, read_manifest, storage_path
from .sources.skipped import SKIPPED_FOLDERS

SOURCE_TYPE = "remote-folder"
MAX_FILES = 10_000
MAX_PATH_CHARS = 1024
# Largest JSON body of a plan or a commit: MAX_FILES entries fit easily.
MAX_LISTING_BYTES = 8 * 1024 * 1024
# An application database is one file for years of text, so it may be larger
# than the source's max_bytes.
MAX_APP_BYTES = 512 * 1024 * 1024
APP_FILES = (openwhispr.DATABASE, openwhispr.WAL)
# Never fill the disk that holds the database.
MIN_FREE_BYTES = 1024 * 1024 * 1024
# Contents no manifest uses are kept this long, so an interrupted sync can
# continue and an ingest that is reading them can finish.
UNUSED_SECONDS = 24 * 3600
READ_CHUNK = 1024 * 1024

SHA256 = re.compile(r"[0-9a-f]{64}")
OBJECT_NAME = re.compile(r"([0-9a-f]{64})(\.[a-z0-9-]{1,10})")


class RemoteError(ValueError):
    """A step refused, with the HTTP status to answer. 412 means the folder
    changed meanwhile: list it again and retry."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# What a client needs to choose the files worth listing. It does not even walk
# into the skipped folders, which the server ignores anyway.
def rules(source):
    allowed, exclude, max_bytes = files.read_settings(source)
    return {"extensions": sorted(allowed), "exclude": exclude, "max_bytes": max_bytes, "max_files": MAX_FILES,
            "app_files": list(APP_FILES), "max_app_bytes": MAX_APP_BYTES, "skip_folders": list(SKIPPED_FOLDERS)}


# True when the text has a control character or half a surrogate pair. Other
# unusual characters are real in file names (macOS puts a narrow no-break
# space in its screenshot names).
def _has_control(text):
    return any(unicodedata.category(char) in ("Cc", "Cs") for char in text)


# Check one listed path and return it in composed Unicode (macOS lists names
# decomposed, some browsers do not). Raises for anything but a plain relative
# path.
def check_path(value):
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_PATH_CHARS:
        raise RemoteError(400, f"a path must be text of 1 to {MAX_PATH_CHARS} characters")
    if value.startswith("/") or _has_control(value):
        raise RemoteError(400, f"not a relative path: {value[:200]!r}")
    for part in value.split("/"):
        if part in ("", ".", ".."):
            raise RemoteError(400, f"not a relative path: {value[:200]!r}")
    return unicodedata.normalize("NFC", value)


# A whole number, zero or more, from a listing.
def _whole(entry, key):
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 2**53:
        raise RemoteError(400, f"{key} must be a number, zero or more")
    return int(value)


# The name of the folder a listing describes. The browser only knows this
# name, not where the folder is.
def _check_folder(source, body):
    folder = body.get("folder")
    if not isinstance(folder, str) or _has_control(folder) or not 1 <= len(folder.strip()) <= MAX_PATH_CHARS:
        raise RemoteError(400, "folder must be the name of the folder")
    name = unicodedata.normalize("NFC", folder_name(folder.strip()))
    if name in ("", ".", "..", "~") or name.startswith("."):
        raise RemoteError(400, "choose a named folder that is not hidden")
    known = source.get("folder")
    if known and unicodedata.normalize("NFC", folder_name(known)) != name:
        raise RemoteError(409, f"this source follows the folder {folder_name(known)!r}, not {name!r}; "
                               "add another source for another folder")
    return known or name


# Turn a listing into manifest entries, applying the source's rules.
# Returns {"folder", "entries": {path: entry}, "app": bool, "ignored": count}.
# `app` is true for an application's data folder: only its database is taken.
def _clean_listing(config, source, body):
    folder = _check_folder(source, body)
    listed = body.get("files")
    if not isinstance(listed, list):
        raise RemoteError(400, "files must be a list")
    if len(listed) > MAX_FILES:
        raise RemoteError(413, f"more than {MAX_FILES} files; choose a smaller folder")
    allowed, exclude, max_bytes = files.read_settings(source)
    paths = {}
    for entry in listed:
        if not isinstance(entry, dict):
            raise RemoteError(400, "each file must be an object")
        path = check_path(entry.get("path"))
        if path in paths:
            raise RemoteError(400, f"listed twice: {path[:200]!r}")
        paths[path] = entry
    app = openwhispr.DATABASE in paths
    entries = {}
    total = 0
    for path, entry in paths.items():
        suffix = PurePosixPath(path).suffix.lower()
        if app:
            if path not in APP_FILES:
                continue
            limit = MAX_APP_BYTES
        else:
            hidden = any(part.startswith(".") for part in path.split("/"))
            if hidden or suffix not in allowed or files.is_excluded(path, exclude):
                continue
            limit = max_bytes
        size = _whole(entry, "size")
        if "problem" in entry:
            entries[path] = {"problem": f"could not be read there: {str(entry['problem'])[:200]}"}
        elif size == 0:
            continue
        elif size > limit:
            entries[path] = {"problem": f"too large ({size} bytes, the limit is {limit})"}
        else:
            digest = entry.get("sha256")
            if not isinstance(digest, str) or not SHA256.fullmatch(digest):
                raise RemoteError(400, f"no valid sha256 for {path[:200]!r}")
            entries[path] = {"sha256": digest, "object": digest + suffix, "size": size,
                             "mtime": _whole(entry, "mtime") / 1000}
            total += size
    limit_mb = int(config["dashboard"]["max_upload_mb"])
    if total > limit_mb * 1024 * 1024:
        raise RemoteError(413, f"the files are over the {limit_mb} MB limit (dashboard.max_upload_mb)")
    if not entries:
        # An empty listing looks the same as an unreadable folder: never take
        # it as "everything was deleted".
        raise RemoteError(409, "no supported file found in this folder; nothing was changed")
    if app and any("problem" in entry for entry in entries.values()):
        raise RemoteError(409, "the OpenWhispr database could not be read, or is too large; try again")
    return {"folder": folder, "entries": entries, "app": app, "ignored": len(listed) - len(entries)}


# Identity of an entry when comparing two listings.
def _digest(entry):
    return entry.get("sha256")


# Compare a cleaned listing with the last manifest. A file that is now a
# problem counts as unchanged: its document stays.
def _changes(config, listing, manifest):
    old = manifest["files"] if manifest else {}
    counts = {"added": 0, "changed": 0, "unchanged": 0, "removed": 0, "problems": 0}
    for path, entry in listing["entries"].items():
        if "problem" in entry:
            counts["problems"] += 1
        elif path not in old:
            counts["added"] += 1
        elif _digest(old[path]) != _digest(entry):
            counts["changed"] += 1
        else:
            counts["unchanged"] += 1
    for path in old:
        # OpenWhispr drops its write-ahead log when it closes: not a deletion.
        if path not in listing["entries"] and path != openwhispr.WAL:
            counts["removed"] += 1
    counts["ignored"] = listing["ignored"]
    settings = config["ingest"]
    counts["mass_delete"] = (len(old) >= int(settings["mass_delete_min_documents"])
                             and counts["removed"] / len(old) > float(settings["mass_delete_ratio"]))
    counts["same"] = bool(old) and _same_files(old, listing["entries"])
    return counts


# True when two manifests describe the same contents, problems included.
def _same_files(old, new):
    if set(old) != set(new):
        return False
    for path, entry in new.items():
        if _digest(old[path]) != _digest(entry) or old[path].get("problem") != entry.get("problem"):
            return False
    return True


# Names of the contents still to be sent. An application database is deleted
# once its records are taken out, so it is asked for again only when one of
# its files changed.
def _needed(objects, listing, manifest):
    if listing["app"] and manifest and manifest.get("records") and _same_files(manifest["files"], listing["entries"]):
        if (objects / manifest["records"]).is_file():
            return []
    needed = set()
    for entry in listing["entries"].values():
        if "object" in entry and not (objects / entry["object"]).is_file():
            needed.add(entry["object"])
    return sorted(needed)


# Step 1: what a listing would change and which contents are missing.
def plan(config, source, body):
    listing = _clean_listing(config, source, body)
    manifest = read_manifest(config, source["name"])
    result = _changes(config, listing, manifest)
    result["needed"] = _needed(storage_path(config, source["name"]) / "objects", listing, manifest)
    result["openwhispr"] = listing["app"]
    return result


# The folder for received contents, readable only by the owner's account.
def _objects_folder(config, name):
    folder = storage_path(config, name)
    objects = folder / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    return objects


# Step 2: store one content of `length` bytes read from `stream`. Written to a
# temporary file and renamed only when complete and equal to its hash.
def receive(config, source, object_name, stream, length):
    match = OBJECT_NAME.fullmatch(object_name)
    allowed, _, max_bytes = files.read_settings(source)
    app_suffixes = [PurePosixPath(name).suffix for name in APP_FILES]
    if match is None or (match.group(2) not in allowed and match.group(2) not in app_suffixes):
        raise RemoteError(400, "not a valid content name")
    limit = MAX_APP_BYTES if match.group(2) in app_suffixes else max_bytes
    if not 0 < length <= limit:
        raise RemoteError(413, f"a file must be 1 to {limit} bytes")
    objects = _objects_folder(config, source["name"])
    if shutil.disk_usage(objects).free - length < MIN_FREE_BYTES:
        raise RemoteError(507, "less than 1 GB would be left on the Knowledge OS disk")
    handle, temporary = tempfile.mkstemp(dir=objects, prefix=".receiving-")
    try:
        digest = hashlib.sha256()
        with os.fdopen(handle, "wb") as file:
            remaining = length
            while remaining > 0:
                chunk = stream.read(min(READ_CHUNK, remaining))
                if not chunk:
                    raise RemoteError(400, "the upload ended early")
                file.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
        if digest.hexdigest() != match.group(1):
            raise RemoteError(412, "the file changed while it was being sent")
        os.replace(temporary, objects / object_name)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


# Hold the source's lock, so that two commits never overlap.
@contextmanager
def _locked(config, name):
    _objects_folder(config, name)
    with open(storage_path(config, name) / "lock", "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# Write a private file atomically.
def _write(path, text):
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".receiving-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


# Take the records out of a received OpenWhispr database, store them as one
# file and delete the database, which also holds calendar tokens and contacts.
# Returns the name of the records file.
def _store_records(objects, entries):
    received = [objects / entry["object"] for entry in entries.values()]
    database = objects / entries[openwhispr.DATABASE]["object"]
    wal = objects / entries[openwhispr.WAL]["object"] if openwhispr.WAL in entries else None
    try:
        records = openwhispr.read_records(database, wal)
    except openwhispr.OpenWhisprError as error:
        raise RemoteError(409, str(error)) from error
    finally:
        for path in received:
            path.unlink(missing_ok=True)
    text = ""
    for record in records:
        text += json.dumps(record, ensure_ascii=False) + "\n"
    name = hashlib.sha256(text.encode("utf-8")).hexdigest() + ".records"
    _write(objects / name, text)
    return name


# Delete contents the manifest does not use and that are older than
# UNUSED_SECONDS, leftovers of interrupted uploads included.
def _drop_unused(objects, manifest):
    used = {manifest.get("records")}
    for entry in manifest["files"].values():
        used.add(entry.get("object"))
    oldest = time.time() - UNUSED_SECONDS
    for path in objects.iterdir():
        if path.name not in used and path.stat().st_mtime < oldest:
            path.unlink(missing_ok=True)


# Step 3: make the listing the folder's current state. This one file
# replacement is the only moment a sync takes effect. A listing that would
# delete a large share of the folder needs `confirm_mass_delete`.
# Returns the counts of plan().
def commit(config, source, body):
    name = source["name"]
    listing = _clean_listing(config, source, body)
    with _locked(config, name):
        objects = storage_path(config, name) / "objects"
        manifest = read_manifest(config, name)
        counts = _changes(config, listing, manifest)
        if counts["mass_delete"] and body.get("confirm_mass_delete") is not True:
            raise RemoteError(409, f"this would remove {counts['removed']} files from the index; confirm it first")
        needed = _needed(objects, listing, manifest)
        if needed:
            raise RemoteError(412, f"{len(needed)} files have not arrived yet; sync again")
        records = None
        if listing["app"]:
            if manifest and manifest.get("records") and _same_files(manifest["files"], listing["entries"]):
                records = manifest["records"]
            else:
                records = _store_records(objects, listing["entries"])
        new = {"computer": source["computer"], "folder": listing["folder"], "files": listing["entries"],
               "records": records}
        _write(storage_path(config, name) / "manifest.json", json.dumps(new, ensure_ascii=False))
        _drop_unused(objects, new)
    return counts


# Delete everything received for a source (when the source is removed). The
# name was checked when the source was created, so it is a plain folder name.
def forget(config, name):
    folder = storage_path(config, name)
    if folder.is_dir() and not folder.is_symlink():
        shutil.rmtree(folder)
