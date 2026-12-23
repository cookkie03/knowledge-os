"""Folder and file-pattern adapter.

Configuration keys:
- ``paths``: list of folders or glob patterns (``~`` allowed). A folder is
  walked recursively; a glob selects matching files (``**`` allowed);
- ``extensions``: optional list restricting the formats (default: all
  supported formats);
- ``exclude``: glob patterns matched against each path relative to its root
  (default excludes VCS, dependency and trash folders);
- ``max_bytes``: files larger than this are reported and not loaded (default 20 MB).

Safety: symbolic links are never followed (a link could point anywhere on
the disk), and every file must resolve inside the root it was found under.
The fingerprint is ``size:mtime_ns``, so an unchanged file is never re-read.
"""

import fnmatch
import glob
import os
from pathlib import Path

from ...config import expand_path
from ...text import iso_from_epoch
from .. import convert

DEFAULT_EXCLUDE = [
    ".git", ".git/*", "*/.git/*", "node_modules", "*/node_modules/*", ".venv", "*/.venv/*",
    "__pycache__", "*/__pycache__/*", ".trash", ".trash/*", "*/.trash/*", ".Trash*", "*/.obsidian/*",
    ".obsidian/*", "*/.DS_Store", ".DS_Store", "*~", "*.tmp", "*/.cache/*",
]
DEFAULT_MAX_BYTES = 20 * 1024 * 1024


# True when `relative` (a POSIX path relative to its root) matches an exclude
# pattern. Each pattern is also tried against every path prefix so excluding
# "build" excludes everything below a top-level "build" folder.
def is_excluded(relative, patterns):
    parts = relative.split("/")
    for pattern in patterns:
        if fnmatch.fnmatch(relative, pattern):
            return True
        for depth in range(1, len(parts)):
            if fnmatch.fnmatch("/".join(parts[:depth]), pattern):
                return True
    return False


# True when `path` resolves inside `root` (both resolved, symlinks expanded).
def is_inside(path, root):
    try:
        resolved = Path(path).resolve()
        root = Path(root).resolve()
    except OSError:
        return False
    return resolved == root or root in resolved.parents


# Resolve file source settings.
def read_settings(source):
    extensions = source.get("extensions")
    if extensions:
        allowed = set()
        for extension in extensions:
            extension = extension.lower()
            allowed.add(extension if extension.startswith(".") else "." + extension)
    else:
        allowed = set(convert.SUPPORTED_EXTENSIONS)
    exclude = list(DEFAULT_EXCLUDE) + list(source.get("exclude") or [])
    max_bytes = int(source.get("max_bytes") or DEFAULT_MAX_BYTES)
    return allowed, exclude, max_bytes


# Build a ref for a regular file, or None when it must be skipped. A file
# larger than max_bytes becomes a problem entry, so the ingest reports it and
# keeps any copy indexed while it was smaller.
def _ref_for(path, root, allowed, exclude, max_bytes, uri_prefix):
    if path.suffix.lower() not in allowed:
        return None
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return None
    if is_excluded(relative, exclude):
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    if not path.is_file() or path.is_symlink() or info.st_size == 0:
        return None
    if not is_inside(path, root):
        return None
    uri = uri_prefix + relative if uri_prefix else str(path)
    if info.st_size > max_bytes:
        return {"problem": f"too large ({info.st_size} bytes, max_bytes is {max_bytes})", "uri": uri,
                "path": str(path)}
    return {
        "uri": uri,
        "fingerprint": f"{info.st_size}:{info.st_mtime_ns}",
        "path": str(path),
        "relative": relative,
        "mtime": info.st_mtime,
    }


# Walk one folder without following symlinks, pruning excluded folders early
# so huge ignored trees (node_modules, .git) are never descended into.
def _walk(root, allowed, exclude, max_bytes, uri_prefix):
    refs = []
    for current, folders, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept = []
        for folder in sorted(folders):
            relative = (current_path / folder).relative_to(root).as_posix()
            if not is_excluded(relative, exclude):
                kept.append(folder)
        folders[:] = kept
        for filename in sorted(filenames):
            ref = _ref_for(current_path / filename, root, allowed, exclude, max_bytes, uri_prefix)
            if ref is not None:
                refs.append(ref)
    return refs


# Scan every configured path. For a glob, the root used for containment and
# exclusion is the fixed directory part before the first wildcard.
def scan_paths(paths, source, uri_prefix=""):
    allowed, exclude, max_bytes = read_settings(source)
    refs = []
    seen = set()
    for entry in paths:
        text = os.path.expandvars(os.path.expanduser(str(entry)))
        if glob.has_magic(text):
            root = Path(text.split("*")[0].split("?")[0].split("[")[0])
            if not root.is_dir():
                root = root.parent
            root = root.resolve()
            for match in sorted(glob.glob(text, recursive=True)):
                ref = _ref_for(Path(match).absolute(), root, allowed, exclude, max_bytes, uri_prefix)
                if ref is not None and ref["uri"] not in seen:
                    seen.add(ref["uri"])
                    refs.append(ref)
            continue
        root = expand_path(text)
        if root.is_file():
            ref = _ref_for(root, root.parent, allowed, exclude, max_bytes, uri_prefix)
            candidates = [ref] if ref is not None else []
        elif root.is_dir():
            candidates = _walk(root, allowed, exclude, max_bytes, uri_prefix)
        else:
            candidates = []
        for ref in candidates:
            if ref["uri"] not in seen:
                seen.add(ref["uri"])
                refs.append(ref)
    return refs


# Scan files on disk.
def scan(source, config):
    paths = source.get("paths") or ([source["path"]] if source.get("path") else [])
    return scan_paths(paths, source)


# Title of a file document, in order of preference: a "title" or "name" key
# in YAML frontmatter, the first Markdown H1 near the top, the file name.
def title_of(path, text):
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:40]:
            if line.strip() == "---":
                break
            key, _, value = line.partition(":")
            if key.strip() in ("title", "name") and value.strip():
                return value.strip().strip("\"'")
    for line in lines[:20]:
        if line.startswith("# "):
            return line[2:].strip()
    return Path(path).stem


# Load one file document.
def load(source, ref):
    text = convert.to_text(ref["path"])
    if not text.strip():
        return None
    modified = iso_from_epoch(ref["mtime"])
    return {
        "uri": ref["uri"],
        "title": title_of(ref["path"], text),
        "kind": convert.kind_for(ref["path"]),
        "text": text,
        "created_at": None,
        "updated_at": modified,
        "meta": {"path": ref["relative"]},
    }
