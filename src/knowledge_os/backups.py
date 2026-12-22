"""What happens to a backup after it is written: the copy on another machine,
rotation, and the check that the newest one could really be restored.

`maintenance.backup` writes the local copy and `restore.py` puts one back. The
optional `[backup] target` is a folder on another disk, normally a mounted
network share. It is never created here: when the share is not mounted its
mount point is missing, or is an empty folder on this machine's own disk, and
writing there would look like a safe copy without being one.
"""

import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from .config import expand_path
from .restore import open_backup
from .store import runs

# Only files named by `maintenance.backup`; the time in the name is local.
AUTOMATIC_NAME = re.compile(r"^kos-(\d{8}-\d{6})\.db$")
# A nightly backup older than this has been missed at least once.
WARN_HOURS = 48
# A partial file older than this belongs to a backup that was killed.
STALE_PARTIAL_SECONDS = 24 * 3600


class BackupTargetError(RuntimeError):
    """The copy to `backup.target` failed; the local backup is safe."""


# Automatic backups of a folder, oldest first. Links are ignored.
def automatic_backups(folder):
    found = []
    for path in Path(folder).iterdir():
        if AUTOMATIC_NAME.match(path.name) and path.is_file() and not path.is_symlink():
            found.append(path)
    return sorted(found)


# Delete partial files left by a killed backup. Recent ones may belong to a
# backup that is running now.
def remove_stale_partials(folder):
    for path in Path(folder).glob(".kos-*.partial"):
        try:
            if time.time() - path.stat().st_mtime > STALE_PARTIAL_SECONDS:
                path.unlink()
        except FileNotFoundError:
            pass


# Identity of the filesystem that holds `path`.
def _filesystem(path):
    return os.stat(path).st_dev


# The configured target folder, or None when there is none. Raises
# BackupTargetError when it is not a folder on another filesystem.
def target_folder(config):
    if not config["backup"]["target"]:
        return None
    folder = expand_path(config["backup"]["target"])
    try:
        if not folder.is_dir():
            raise BackupTargetError(f"backup target {folder} does not exist: is the share mounted?")
        if _filesystem(folder) in (_filesystem(config["data_dir"]), _filesystem("/")):
            raise BackupTargetError(f"backup target {folder} is on this machine's own disk: is the share mounted?")
    except OSError as error:
        raise BackupTargetError(f"backup target {folder} cannot be read: {error}") from error
    return folder


# Copy a finished backup to the target folder and keep the newest `keep`
# there (0 keeps all). Returns the new path, or None without a target. The
# file gets its final name only once it is complete and on disk, and old
# copies are deleted only after that.
def copy_to_target(config, backup_path, keep=None):
    folder = target_folder(config)
    if folder is None:
        return None
    keep = int(config["backup"]["keep"] if keep is None else keep)
    backup_path = Path(backup_path)
    final_path = folder / backup_path.name
    partial = None
    try:
        remove_stale_partials(folder)
        # mkstemp makes the file readable by its owner only.
        handle, partial = tempfile.mkstemp(prefix=".kos-", suffix=".partial", dir=folder)
        with os.fdopen(handle, "wb") as target, open(backup_path, "rb") as source:
            shutil.copyfileobj(source, target, 1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        os.replace(partial, final_path)
        partial = None
        if keep > 0:
            for old in automatic_backups(folder)[:-keep]:
                old.unlink()
    except OSError as error:
        raise BackupTargetError(f"cannot copy the backup to {folder}: {error}") from error
    finally:
        if partial is not None:
            try:
                os.unlink(partial)
            except OSError:
                pass  # the share is gone; the next backup removes it when stale
    return final_path


# Check that the newest automatic backup of `folder` could be restored: it
# opens, passes SQLite's integrity check and is not far smaller than the live
# database, whose totals are `live` (None when unknown). Read-only. Returns
# (status, message) for `kos doctor`.
def check_newest(folder, live=None):
    folder = Path(folder)
    try:
        found = automatic_backups(folder)
    except FileNotFoundError:
        found = []
    except OSError as error:
        return "FAIL", f"{folder} cannot be read: {error}"
    if not found:
        return "warn", f"no backup in {folder}: run `kos backup`"
    newest = found[-1]
    try:
        db = open_backup(newest)
        try:
            verdict = db.execute("PRAGMA integrity_check").fetchone()[0]
            totals = runs.totals(db)
        finally:
            db.close()
    except sqlite3.Error as error:
        return "FAIL", f"{newest} cannot be read: {error}"
    if verdict != "ok":
        return "FAIL", f"{newest} is damaged: {verdict}"
    counts = f"{totals['documents']} documents, {totals['chunks']} chunks"
    if live is not None:
        counts += f" (live: {live['documents']} and {live['chunks']})"
        if live["documents"] > 0 and totals["documents"] == 0:
            return "FAIL", f"{newest} is empty: {counts}"
        if totals["documents"] * 2 < live["documents"] or totals["chunks"] * 2 < live["chunks"]:
            return "warn", f"{newest} holds less than half of the live database: {counts}"
    written = _written_at(newest)
    if written is not None and datetime.now() - written > timedelta(hours=WARN_HOURS):
        return "warn", f"{newest} is older than {WARN_HOURS} hours: check kos-backup.timer; {counts}"
    return "ok", f"{newest} passed the integrity check: {counts}"


# When a backup was written, from its name: a copied file may have another
# modification time. None when the digits are not a date.
def _written_at(path):
    try:
        return datetime.strptime(AUTOMATIC_NAME.match(path.name).group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None
