"""Which folders the dashboard may show and point sources at (ADR 9.7).

The dashboard is reachable over the tailnet, so a source setting written from
it must not be able to reach outside the folders the owner allowed
(`dashboard.browse_roots`, the home folder by default): no `~/.ssh` indexed by
a crafted request, no Drive mirror on top of the home folder. The same rules
drive the folder browser and the check of every path setting, so what can be
picked is exactly what can be saved.

Rules for a path set from the dashboard:
- it is resolved first (symbolic links and ".." included), and must then lie
  inside an allowed root;
- below the root, no part of it may be hidden (start with "."), so dot
  folders such as `.ssh` or `.gnupg` stay out of reach;
- a glob pattern is checked by its fixed part (before the first `*`, `?`,
  `[`);
- exceptions: the type's own default (the agent session folders, which are
  hidden by nature), a value the source already had (set in config.toml before
  the import), and the uploads folder `<data_dir>/imports`;
- a Drive mirror must stay inside `<data_dir>/mirrors`, because rclone sync
  deletes whatever the mirror holds that the remote does not.
"""

from pathlib import Path

MAX_FOLDERS = 500
GLOB_CHARS = "*?["


class LocationError(ValueError):
    """A path outside what the dashboard may show or save."""


# The configured browse roots that exist, resolved.
def roots(config):
    result = []
    for root in config["dashboard"]["browse_roots"]:
        path = Path(root).expanduser().resolve()
        if path.is_dir():
            result.append(path)
    return result


# The fixed part of a path or glob pattern: everything before the first
# component holding a wildcard.
def _fixed_part(value):
    parts = []
    for part in Path(value).expanduser().parts:
        if any(char in part for char in GLOB_CHARS):
            break
        parts.append(part)
    return Path(*parts) if parts else Path(".")


# The root that holds `path` (already resolved) with no hidden part below it,
# or None.
def _allowed_root(path, allowed):
    for root in allowed:
        if path == root or root in path.parents:
            below = path.relative_to(root).parts
            if not any(part.startswith(".") for part in below):
                return root
    return None


# True when `path` (resolved) is `folder` or inside it.
def _inside(path, folder):
    folder = folder.resolve()
    return path == folder or folder in path.parents


# True when `value` equals `known`, or is one of the entries of a list `known`.
def _is_one_of(value, known):
    if isinstance(known, list):
        return value in known
    return known is not None and value == known


# Check one path value of field `field` (a type description field). Raises
# LocationError with a message for the form.
def check_value(config, field, value, previous):
    if _is_one_of(value, field.get("default")) or _is_one_of(value, previous):
        return
    path = _fixed_part(value).resolve()
    data_dir = Path(config["data_dir"])
    if field["name"] == "mirror":
        if not _inside(path, data_dir / "mirrors") or path == (data_dir / "mirrors").resolve():
            raise LocationError(f"the mirror must be a folder inside {data_dir / 'mirrors'}")
        return
    if _inside(path, data_dir / "imports"):
        return
    if _allowed_root(path, roots(config)) is None:
        raise LocationError(f"{value} is outside the folders the dashboard may use (dashboard.browse_roots), "
                            "or inside a hidden folder")


# Check every path setting of a source written from the dashboard. `fields`
# is the type's field list, `settings` the cleaned new settings, `old` the
# stored settings (empty for a new source). Returns {field: message}.
def check_settings(config, fields, settings, old):
    errors = {}
    for field in fields:
        if field["kind"] not in ("path", "paths") or field["name"] not in settings:
            continue
        values = settings[field["name"]]
        if field["kind"] == "path":
            values = [values]
        for value in values:
            try:
                check_value(config, field, value, old.get(field["name"]))
            except LocationError as error:
                errors[field["name"]] = str(error)
                break
    return errors


# Child folders of `path` (GET /api/folders?path=). Without a path, the roots
# themselves. Hidden folders and symbolic links are neither listed nor opened.
def folders(config, path=None):
    allowed = roots(config)
    if not path:
        listed = []
        for root in allowed:
            listed.append({"name": root.name or str(root), "path": str(root)})
        return {"path": None, "parent": None, "folders": listed}
    folder = Path(path).expanduser().resolve()
    root = _allowed_root(folder, allowed)
    if root is None or not folder.is_dir():
        raise LocationError("that folder is outside the folders the dashboard may show")
    listed = []
    try:
        children = sorted(folder.iterdir())
    except OSError as error:
        raise LocationError(f"cannot list that folder: {error.strerror}") from error
    for child in children:
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        listed.append({"name": child.name, "path": str(child)})
        if len(listed) >= MAX_FOLDERS:
            break
    parent = str(folder.parent) if folder != root else None
    return {"path": str(folder), "parent": parent, "folders": listed}
