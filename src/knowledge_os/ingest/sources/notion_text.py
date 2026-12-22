"""Turning Notion pages into text: property values, page titles, the parts of
a page Notion could not render, and links to stored files."""

import re

# Tag Notion writes where it left a block out: not shared, cut off because the
# page is too long, or of a type the Markdown format does not support.
_UNKNOWN_TAG = re.compile(r"<unknown\b[^>]*>")
_ALT = re.compile(r'\balt="([^"]*)"')
_URL_WITH_QUERY = re.compile(r"(https?://[^\s<>\"'()?]+)\?([^\s<>\"')]+)")
# Block types without content of their own: leaving them out loses nothing.
_EMPTY_BLOCKS = {"breadcrumb"}


# Plain text of a rich-text array.
def plain(rich_text):
    pieces = []
    for part in rich_text or []:
        pieces.append(part.get("plain_text") or "")
    return "".join(pieces)


# Extract a page's title.
def page_title(page):
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return plain(prop.get("title")) or "Untitled"
    return "Untitled"


# A 32-digit id without dashes, from an id or a Notion address, or None. The
# id closes the path; "?v=" (the view) and "#" (a block) come after it.
def page_id(address):
    path = re.split(r"[?#]", str(address).strip())[0].rstrip("/")
    digits = path.replace("-", "")[-32:].lower()
    return digits if re.fullmatch(r"[0-9a-f]{32}", digits) else None


# Join the non-empty texts of a list with commas.
def _joined(texts):
    kept = []
    for text in texts:
        if text:
            kept.append(text)
    return ", ".join(kept)


# Human-readable value of one database property, or "" when empty. `titles`
# maps page ids (without dashes) to titles, so a relation reads as names; a
# related page the integration cannot see is shown as its address.
def property_text(prop, titles=None):
    kind = prop.get("type")
    value = prop.get(kind)
    if value in (None, "", []):
        return ""
    if kind in ("title", "rich_text"):
        return plain(value)
    if kind in ("select", "status"):
        return value.get("name", "")
    if kind == "multi_select":
        return _joined([option.get("name") for option in value])
    if kind == "date":
        end = value.get("end")
        return (value.get("start") or "") + (f" → {end}" if end else "")
    if kind in ("number", "string", "url", "email", "phone_number", "created_time", "last_edited_time"):
        return str(value)
    if kind in ("checkbox", "boolean"):
        return "yes" if value else "no"
    if kind == "people":
        return _joined([person.get("name") for person in value])
    if kind in ("created_by", "last_edited_by"):
        return value.get("name") or ""
    if kind == "relation":
        names = []
        for related in value:
            digits = page_id(related.get("id"))
            names.append((titles or {}).get(digits) or f"https://app.notion.com/p/{digits}")
        return _joined(names)
    if kind == "files":
        names = []
        for file in value:
            address = (file.get("external") or {}).get("url")
            name = file.get("name") or ""
            names.append(f"{name} ({address})" if address and address != name else name)
        return _joined(names)
    if kind == "unique_id":
        prefix = value.get("prefix")
        return (f"{prefix}-" if prefix else "") + str(value.get("number", ""))
    if kind == "verification":
        return value.get("state") or ""
    if kind == "place":
        return _joined([value.get("name"), value.get("address")])
    if kind in ("formula", "rollup"):
        # The result is itself typed: a number, a date, a text, a yes/no.
        return property_text(value, titles)
    if kind == "array":
        return _joined([property_text(item, titles) for item in value])
    return ""


# Put the text of a block fetched on its own where the page had its <unknown>
# tag (at the end when the tag is not there).
def fill_unknown(text, block_id, part):
    digits = page_id(block_id) or block_id
    for match in _UNKNOWN_TAG.finditer(text):
        if digits in match.group(0).replace("-", ""):
            return text[:match.start()] + part + text[match.end():]
    return text + "\n\n" + part


# What the text still lacks: {block type: count}, from the remaining tags.
def missing_blocks(text):
    counts = {}
    for match in _UNKNOWN_TAG.finditer(text):
        alt = _ALT.search(match.group(0))
        kind = (alt.group(1) if alt else "") or "block"
        if kind not in _EMPTY_BLOCKS:
            counts[kind] = counts.get(kind, 0) + 1
    return counts


# Drop the signature from links to files stored by Notion. It is a short-lived
# credential, and it changes on every request: keeping it would make unchanged
# text look new and embed it again.
def strip_signatures(text):
    return _URL_WITH_QUERY.sub(_without_signature, text)


# Replacement for one address with a query string.
def _without_signature(match):
    query = match.group(2)
    if "X-Amz-" in query or "expirationTimestamp=" in query:
        return match.group(1)
    return match.group(0)
