"""Outgoing links of a document, extracted at ingest (issue #39).

Three kinds of explicit link are recognised:

- ``wikilink``: ``[[Note]]``, ``[[folder/Note|alias]]``, ``![[Note#Heading]]``
  in files and Drive mirrors. The target is the note's name, lowercased,
  without extension or heading; it is matched to a document by file name
  when links are resolved (store.links);
- ``markdown``: ``[text](../other.md)`` between files of the same source.
  The target is the uri the linked file has, or would have, in this source;
- ``notion``: Notion relation properties (collected by the Notion adapter as
  ``doc["relations"]``) and Notion page URLs in the page text (mentions,
  sub-pages, links). The target is the page id, 32 lowercase hex digits.

Extraction only looks at text: it never reads the file system, so a link
cannot reach a file the configured source does not cover. A relative link
that climbs above the source's root is dropped (path validation), as are
absolute paths and links with a scheme (http, mailto, file, ...).
"""

import posixpath
import re
import urllib.parse

from ..text import notion_id, wikilink_key

# Source types whose documents are files with a path relative to a root.
FILE_TYPES = {"files", "gdrive"}

# A document with more links than this keeps the first ones only: the table
# is evidence for a graph, and a generated index page should not flood it.
MAX_LINKS = 2000

FENCE = re.compile(r"^(```|~~~)")
INLINE_CODE = re.compile(r"`[^`\n]*`")
WIKILINK = re.compile(r"!?\[\[([^\[\]\n]+?)\]\]")
MARKDOWN_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^)\s]+)(?:\s+[\"'][^\"'\n]*[\"'])?\s*\)")
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
NOTION_URL = re.compile(r"https?://(?:www\.)?(?:[a-z0-9-]+\.)?notion\.(?:so|site|com)/[^\s\"'<>)\]]*")


# The outgoing links of a loaded document, as a list of
# {"kind", "target"} dicts in order of first appearance, without duplicates.
# `source_type` is the source's `type`; other types have no explicit links.
def extract_links(source_type, doc):
    found = []
    text = doc.get("text") or ""
    if source_type in FILE_TYPES:
        path = (doc.get("meta") or {}).get("path")
        if path:
            body = _without_code(text)
            for target in _wikilinks(body):
                found.append({"kind": "wikilink", "target": target})
            for target in _markdown_links(body, doc["uri"], path):
                found.append({"kind": "markdown", "target": target})
    elif source_type == "notion":
        for page_id in doc.get("relations") or []:
            normal = notion_id(page_id)
            if normal:
                found.append({"kind": "notion", "target": normal})
        for url in NOTION_URL.findall(text):
            normal = notion_id(url)
            if normal:
                found.append({"kind": "notion", "target": normal})
    result = []
    seen = set()
    for link in found:
        key = (link["kind"], link["target"])
        if key in seen:
            continue
        seen.add(key)
        result.append(link)
        if len(result) >= MAX_LINKS:
            break
    return result


# Text without fenced code blocks and inline code, where brackets are code,
# not links.
def _without_code(text):
    lines = []
    fenced = False
    for line in text.split("\n"):
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(INLINE_CODE.sub("", line))
    return "\n".join(lines)


# Wikilink targets, normalised by wikilink_key. Targets that would climb out
# of the source (a ".." part) are dropped.
def _wikilinks(text):
    targets = []
    for inner in WIKILINK.findall(text):
        name = inner.split("|", 1)[0].split("#", 1)[0].split("^", 1)[0]
        key = wikilink_key(name)
        if key:
            targets.append(key)
    return targets


# Uris of the files that relative markdown links point to. `uri` and `path`
# are the linking document's uri and its path relative to the source root;
# every file uri of a source ends with that relative path, so the part before
# it is the source's prefix (a root folder or a mirror prefix).
def _markdown_links(text, uri, path):
    if not uri.endswith(path):
        return []
    prefix = uri[: len(uri) - len(path)]
    folder = posixpath.dirname(path)
    targets = []
    for raw in MARKDOWN_LINK.findall(text):
        target = raw.strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1].strip()
        if not target or target.startswith("#") or target.startswith("/") or SCHEME.match(target):
            continue
        target = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0])
        if not target:
            continue
        joined = posixpath.normpath(posixpath.join(folder, target.replace("\\", "/")))
        # Path validation: the link must stay under the source's root.
        if joined == ".." or joined.startswith("../") or joined.startswith("/") or joined == ".":
            continue
        targets.append(prefix + joined)
    return targets
