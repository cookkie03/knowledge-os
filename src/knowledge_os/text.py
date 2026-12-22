"""Text normalization, content hashing, previews and ISO timestamps shared by every module."""

import datetime
import hashlib
import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")


# Canonical form used for content addressing. Two texts that differ only in
# Unicode composition or whitespace layout must map to the same chunk, so they
# are embedded once and every source stays attached to that one chunk (#23).
def normalize(text):
    text = unicodedata.normalize("NFC", text)
    return _WHITESPACE.sub(" ", text).strip()


# SHA-256 of the normalized text. This is the identity of a chunk and of a fact.
def content_hash(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


# Current UTC time as an ISO-8601 string with seconds precision.
def now_iso():
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat()


# Convert a Unix timestamp (int, float or numeric string) into ISO-8601 UTC.
# Export formats are inconsistent, so anything unparsable becomes None instead
# of aborting the import of a whole archive.
def iso_from_epoch(value):
    if value in (None, ""):
        return None
    try:
        moment = datetime.datetime.fromtimestamp(float(value), tz=datetime.UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.replace(microsecond=0).isoformat()


# Shorten text for display without cutting in the middle of a word when possible.
def preview(text, limit):
    flat = normalize(text)
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut + "…"


NOTION_ID = re.compile(r"([0-9a-f]{8})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{12})")


# The Notion page id in a URL or id string, as 32 lowercase hex digits, or
# None. In a URL only the path counts: a "#..." fragment names a block
# inside the page, and the page id is the last id before it.
def notion_id(value):
    value = str(value or "").lower()
    value = value.split("#", 1)[0].split("?", 1)[0]
    matches = NOTION_ID.findall(value)
    if not matches:
        return None
    return "".join(matches[-1])


# The lookup key of a wikilink or of a file path: forward slashes, no
# leading slash, no ".md" extension, lowercase. None for an empty name or one
# with a ".." part.
def wikilink_key(name):
    name = name.strip().replace("\\", "/").strip("/")
    if name.lower().endswith(".md"):
        name = name[:-3]
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts).lower()
