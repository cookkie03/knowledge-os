"""Folders that hold no knowledge, whatever the source: version control,
dependencies, caches, trash and the service folders of a NAS."""

SKIPPED_FOLDERS = (
    ".git", ".hg", ".svn",
    "node_modules", ".venv", "venv", "site-packages", "__pycache__",
    ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".obsidian", ".trash", "$RECYCLE.BIN",
    "@eaDir", "#recycle", "#snapshot",
)


# Exclude patterns that match these folders at any depth. files.is_excluded
# tries every path prefix, so naming a folder also covers what is inside it.
def folder_patterns():
    patterns = []
    for name in SKIPPED_FOLDERS:
        patterns.append(name)
        patterns.append("*/" + name)
    return patterns
