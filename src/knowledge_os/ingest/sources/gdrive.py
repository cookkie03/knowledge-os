"""Google Drive adapter: an rclone mirror plus the folder adapter.

Indexing through the FUSE mount would issue one Drive API call per file
metadata lookup and trips Google's rate limits on large drives. Instead the
``prepare`` step runs ``rclone sync`` into a local mirror (incremental: only
changed files transfer, deletions propagate), and the scan walks the mirror.
Google Docs, Sheets and Slides are exported as docx/xlsx/pptx and converted
like any other office file.

Configuration keys:
- ``remote``: rclone remote and optional folder, e.g. ``"gdrive:"`` or
  ``"gdrive:Work/Notes"``;
- ``mirror``: local mirror folder (default ``<data_dir>/mirrors/<name>``);
- ``include``: rclone include patterns (default: the supported extensions);
- ``exclude``, ``extensions``, ``max_bytes``: as in the folder adapter;
- ``rclone_args``: extra arguments passed to rclone.
"""

import shutil
import subprocess
from pathlib import Path

from ...config import expand_path
from .. import convert
from . import files


class DriveError(RuntimeError):
    """Raised when the rclone mirror cannot be updated."""


# Folders never worth mirroring, whatever the source's own excludes say.
_ALWAYS_EXCLUDED = [".git", "node_modules", ".trash", ".obsidian", ".venv", "__pycache__"]


# Return the mirror directory path.
def mirror_path(source, config):
    if source.get("mirror"):
        return expand_path(source["mirror"])
    return Path(config["data_dir"]) / "mirrors" / source["name"]


# Build the rclone command line. Ordered --filter rules (first match wins)
# keep the mirror to indexable formats; mixing --include and --exclude would
# leave the order undefined. --max-delete caps the damage if the remote
# suddenly looks empty (an expired token can make a listing come back short).
# No --fast-list: it lists the whole drive before copying anything, so a rate
# limit hit hours into a large drive loses all the work. Directory-by-directory
# listing copies as it goes, and every retry keeps what earlier runs mirrored.
def rclone_command(source, config):
    mirror = mirror_path(source, config)
    command = [
        "rclone", "sync", source["remote"], str(mirror),
        "--tpslimit", "5", "--transfers", "4", "--checkers", "8",
        "--drive-export-formats", "docx,xlsx,pptx", "--drive-skip-shortcuts",
        "--max-size", str(int(source.get("max_bytes") or files.DEFAULT_MAX_BYTES)) + "B",
        "--max-delete", str(int(source.get("max_delete", 200))),
        "--stats-one-line", "--stats", "60s",
    ]
    for pattern in _ALWAYS_EXCLUDED + list(source.get("exclude") or []):
        command.extend(["--filter", "- " + (pattern if "*" in pattern else pattern.rstrip("/") + "/**")])
    includes = source.get("include")
    if not includes:
        names = []
        for extension in sorted(source.get("extensions") or convert.SUPPORTED_EXTENSIONS):
            names.append(extension.lstrip("."))
        includes = ["*.{" + ",".join(names) + "}"]
    for pattern in includes:
        command.extend(["--filter", "+ " + pattern])
    command.extend(["--filter", "- *"])
    command.extend(source.get("rclone_args") or [])
    return command


# Mirror a Google Drive remote.
def prepare(source, config, log):
    if not source.get("remote"):
        raise DriveError(f"source {source['name']!r} needs a 'remote' such as 'gdrive:'")
    if shutil.which("rclone") is None:
        raise DriveError("rclone is not installed")
    mirror = mirror_path(source, config)
    mirror.mkdir(parents=True, exist_ok=True)
    command = rclone_command(source, config)
    log(f"mirroring {source['remote']} into {mirror}")
    completed = subprocess.run(command, capture_output=True, text=True, timeout=int(source.get("timeout", 6 * 3600)))
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).strip().splitlines()[-5:]
        raise DriveError("rclone failed: " + " | ".join(tail))


# Scan the mirrored drive files.
def scan(source, config):
    mirror = mirror_path(source, config)
    prefix = source["remote"].rstrip("/")
    if not prefix.endswith(":"):
        prefix += "/"
    return files.scan_paths([mirror], source, uri_prefix=prefix)


# Load one mirrored file.
def load(source, ref):
    return files.load(source, ref)
