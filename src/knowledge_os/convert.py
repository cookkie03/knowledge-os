"""File-to-text conversion.

Plain-text formats are read directly. Office documents, PDFs and HTML go
through MarkItDown, which produces Markdown that keeps headings, lists and
tables, so the structure-aware chunker has something to work with. MarkItDown
is imported lazily: commands that never convert files do not pay for it.
"""

import json
from pathlib import Path

TEXT_EXTENSIONS = {
    ".md", ".markdown", ".txt", ".rst", ".org", ".tex", ".csv", ".tsv", ".log",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".h", ".cpp", ".sh",
    ".sql", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".json",
}
RICH_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".html", ".htm", ".epub", ".odt", ".rtf"}
NOTEBOOK_EXTENSIONS = {".ipynb"}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | RICH_EXTENSIONS | NOTEBOOK_EXTENSIONS

KIND_BY_EXTENSION = {
    ".md": "note", ".markdown": "note", ".txt": "note", ".rst": "note", ".org": "note",
    ".pdf": "document", ".docx": "document", ".odt": "document", ".rtf": "document", ".epub": "document",
    ".pptx": "slides", ".xlsx": "sheet", ".xls": "sheet", ".csv": "sheet", ".tsv": "sheet",
    ".html": "web", ".htm": "web", ".ipynb": "notebook",
}

_MARKITDOWN = None


class ConversionError(RuntimeError):
    """Raised when a file cannot be converted to text."""


# Document kind for a path, based on its extension ("code" for source files).
def kind_for(path):
    suffix = Path(path).suffix.lower()
    if suffix in KIND_BY_EXTENSION:
        return KIND_BY_EXTENSION[suffix]
    if suffix in TEXT_EXTENSIONS:
        return "code"
    return "document"


# Read a text file, tolerating invalid UTF-8 (old exports are not always clean).
def _read_text(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


# Notebook cells as Markdown: markdown cells verbatim, code cells fenced.
# Outputs are skipped: they are large, noisy and often binary.
def _notebook_text(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        notebook = json.load(handle)
    parts = []
    for cell in notebook.get("cells", []):
        source = cell.get("source", "")
        if isinstance(source, list):
            source = "".join(source)
        if not source.strip():
            continue
        if cell.get("cell_type") == "code":
            parts.append("```python\n" + source.rstrip() + "\n```")
        else:
            parts.append(source.strip())
    return "\n\n".join(parts)


# Return the cached MarkItDown converter.
def _markitdown():
    global _MARKITDOWN
    if _MARKITDOWN is None:
        from markitdown import MarkItDown

        _MARKITDOWN = MarkItDown(enable_plugins=False)
    return _MARKITDOWN


# Convert one file to text. Raises ConversionError with a short reason; the
# ingest records it and moves on to the next file.
def to_text(path):
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix in TEXT_EXTENSIONS:
            return _read_text(path)
        if suffix in NOTEBOOK_EXTENSIONS:
            return _notebook_text(path)
        if suffix in RICH_EXTENSIONS:
            return _markitdown().convert(str(path)).text_content or ""
    except Exception as error:  # third-party converters raise anything
        raise ConversionError(f"{path.name}: {type(error).__name__}: {error}") from error
    raise ConversionError(f"{path.name}: unsupported extension {suffix!r}")
