"""Notion adapter (integration token, read-only: Notion -> Knowledge OS).

One source is one integration token, so one workspace; several workspaces are
several sources. An integration sees only the pages shared with it and what is
under them.

The scan lists pages through ``/search`` and the rows of every database
through its data sources, because Notion documents that search is not a
complete inventory. For the same reason an indexed page missing from the
listing is looked up on its own before it counts as deleted.
``last_edited_time`` is the fingerprint, so unchanged pages are never read
again. Content comes from the page Markdown endpoint. Database rows are pages
too: their properties are rendered as ``Name: value`` lines above the body, so
filters such as status or tags stay searchable.

A page is recognised by its id. Its address changes when it is renamed (and
when Notion changes its link format), so an indexed document keeps the uri it
was first stored with; the current address is in its metadata.

Configuration keys:
- ``token_file``: file holding the integration token (default
  ``~/.config/notion/api_key``). The token is read at run time and never
  stored, logged or copied into the index;
- ``token_env``: alternatively, the name of an environment variable;
- ``include_pages``: addresses or ids of pages and databases; only they and
  what is under them are indexed (default: everything shared);
- ``exclude_pages``: the same, for areas to leave out; it wins over include;
- ``include_archived``: index archived database rows too (default false).
  Pages in the trash are never indexed;
- ``include_transcripts``: index meeting transcripts too (default false).
"""

import datetime
import urllib.parse

from . import notion_api as api
from .notion_api import DEFAULT_TOKEN_FILE, NotionError, NotionRefused  # noqa: F401 (used by callers)
from .notion_text import (
    fill_unknown,
    missing_blocks,
    page_id,
    page_title,
    property_text,
    strip_signatures,
)
from .notion_workspace import Workspace, discover, look_up_missing, parent_ids, selected_ids

# A page response holds at most this many people or mentions of a property.
_INLINE_LIMIT = 25
# Most separately fetched blocks for one page.
_MAX_PARTS = 500


# Fingerprint of a page. Notion rounds edit times down to the minute, so a
# page edited moments ago could change again under the same time: its
# fingerprint is marked, and the next scan reads it once more.
def _fingerprint(page):
    edited = page.get("last_edited_time") or ""
    try:
        age = datetime.datetime.now(datetime.UTC) - datetime.datetime.fromisoformat(edited)
    except (TypeError, ValueError):
        return edited
    return edited + "~" if age < datetime.timedelta(minutes=2) else edited


# Scan Notion pages without knowing what is indexed.
def scan(source, config):
    return scan_indexed(source, config, {}, False, False)


# Scan Notion pages, given the uris already indexed for this source.
# `check_missing` is true when the ingest will delete what the scan lacks.
def scan_indexed(source, config, existing, check_missing, allow_mass_delete):
    token = api.read_token(source)
    workspace = Workspace(token, source)
    me = api.call(token, "GET", "/users/me")
    entries = discover(workspace)
    for address in workspace.unshared():
        # Without a uri, this problem stops every deletion of the run: an
        # area the owner chose is out of reach, not empty.
        entries.append({"problem": f"include_pages: {address} is not visible to this integration (not shared with it, "
                                   "or in the trash)"})
    indexed = {}
    for uri in existing:
        digits = page_id(uri)
        if digits is None:
            entries.append({"uri": uri, "problem": "the document does not name a Notion page"})
        else:
            indexed.setdefault(digits, uri)
    if check_missing:
        entries.extend(look_up_missing(workspace, indexed, allow_mass_delete))
    titles = {}
    for digits, page in workspace.pages.items():
        titles[digits] = page_title(page)
    context = {"workspace": (me.get("bot") or {}).get("workspace_name") or "", "titles": titles,
               "databases": workspace.databases}
    for digits, page in workspace.pages.items():
        if workspace.is_selected(page):
            entries.append({
                "uri": indexed.get(digits) or page.get("url") or f"notion:{page['id']}",
                "fingerprint": _fingerprint(page),
                "page": page,
                "context": context,
            })
    return entries


# Check the chosen areas without contacting Notion (`kos doctor`).
def check_selection(source):
    selected_ids(source, "include_pages")
    selected_ids(source, "exclude_pages")


# Check the token and the chosen areas (the dashboard's "Test connection").
# Returns a sentence saying what the integration sees; raises NotionError when
# nothing, or not everything the source asks for, is shared with it.
def check(source):
    token = api.read_token(source)
    workspace = Workspace(token, source)
    me = api.call(token, "GET", "/users/me")
    who = me.get("name") or "the Notion integration"
    name = (me.get("bot") or {}).get("workspace_name")
    if name:
        who += f" in workspace {name}"
    counts = []
    for kind, label in (("page", "pages"), ("data_source", "databases")):
        body = {"page_size": 100, "filter": {"property": "object", "value": kind}}
        data = api.call(token, "POST", "/search", body)
        found = len(data.get("results", []))
        counts.append(f"{found}{'+' if data.get('has_more') else ''} {label}")
        if kind == "page" and not found:
            raise NotionError(f"connected as {who}, but no page is shared with it: in Notion open a page, then "
                              "••• > Connections, and add the integration")
    unshared = workspace.unshared()
    if unshared:
        raise NotionError(f"connected as {who}, but these include_pages are not shared with it (or in the trash): {', '.join(unshared)}")
    return f"{who}; it sees {' and '.join(counts)}"


# Text of a page, with the parts Notion left out fetched one by one. Returns
# (text, {what is still missing: count}).
def _page_markdown(token, page, transcripts):
    query = "?markdown_version=v2" + ("&include_transcript=true" if transcripts else "")
    data = api.call(token, "GET", f"/pages/{page['id']}/markdown{query}")
    text = data.get("markdown") or ""
    pending = list(data.get("unknown_block_ids") or [])
    seen = set()
    while pending and len(seen) < _MAX_PARTS:
        block = pending.pop(0)
        if block in seen:
            continue
        seen.add(block)
        try:
            part = api.call(token, "GET", f"/pages/{block}/markdown{query}")
        except NotionRefused:
            continue  # not shared: its tag stays in the text and is counted
        text = fill_unknown(text, block, part.get("markdown") or "")
        pending.extend(part.get("unknown_block_ids") or [])
    missing = missing_blocks(text)
    if pending:
        missing["block"] = max(missing.get("block", 0), len(pending))
    if data.get("truncated") and not data.get("unknown_block_ids") and not missing:
        missing["block"] = 1  # cut short, without a word on where
    return strip_signatures(text).strip(), missing


# The property with all its values: a page response cuts long relations,
# people and mentions short.
def _whole_property(token, page, prop):
    kind = prop.get("type")
    value = prop.get(kind)
    if kind == "relation":
        cut = prop.get("has_more")
    elif kind == "people":
        cut = len(value or []) >= _INLINE_LIMIT
    elif kind in ("title", "rich_text"):
        cut = sum(part.get("type") == "mention" for part in value or []) >= _INLINE_LIMIT
    else:
        cut = False
    if not cut:
        return prop
    values = []
    cursor = None
    while True:
        # The id comes URL-encoded from Notion and is passed back as it is.
        path = f"/pages/{page['id']}/properties/{prop['id']}?page_size=100"
        data = api.call(token, "GET", path + (f"&start_cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""))
        for item in data.get("results", []):
            values.append(item[kind])
        if not data.get("has_more"):
            return {"type": kind, kind: values}
        if not data.get("next_cursor") or data["next_cursor"] == cursor:
            raise NotionError("Notion reported more property values but no new cursor to fetch them")
        cursor = data["next_cursor"]


# Load one Notion page.
def load(source, ref):
    page = ref["page"]
    context = ref["context"]
    token = api.read_token(source)
    parent = page.get("parent") or {}
    is_row = parent.get("type") in ("data_source_id", "database_id")
    body, missing = _page_markdown(token, page, bool(source.get("include_transcripts")))
    title = page_title(page)
    lines = []
    relations = []
    if is_row:
        for name, prop in sorted((page.get("properties") or {}).items()):
            if prop.get("type") == "title":
                continue
            try:
                prop = _whole_property(token, page, prop)
            except NotionRefused:
                missing["property values"] = missing.get("property values", 0) + 1
            relations.extend(_relation_ids(prop))
            value = strip_signatures(property_text(prop, context["titles"])).strip()
            if value:
                lines.append(f"{name}: {value}")
    if not body and not lines and title == "Untitled":
        return None
    parts = ["# " + title]
    if lines:
        parts.append("\n".join(lines))
    if body:
        parts.append(body)

    above = parent_ids(parent)
    meta = {"page_id": page["id"], "url": page.get("url"), "workspace": context["workspace"],
            "parent": parent.get("type"), "truncated": bool(missing)}
    place = ""
    if above:
        meta["parent_id"] = above[0][1]
        place = context["databases"].get(above[0][1]) or context["titles"].get(above[0][1]) or ""
    if is_row:
        meta["database"] = place
        meta["database_id"] = page_id(parent.get("database_id") or "")
    if missing:
        meta["not_imported"] = missing
    location = " / ".join(part for part in (context["workspace"], place) if part)
    if location:
        meta["location"] = location
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": "database-row" if is_row else "page",
        "text": "\n\n".join(parts),
        "created_at": page.get("created_time"),
        "updated_at": page.get("last_edited_time"),
        "meta": meta,
        # Related pages, for explicit-link edges (issue #39); not stored as meta.
        "relations": relations,
    }


# Ids of the pages named by one relation property (none for other types).
# Called on the property with all its values, so a long relation is whole.
def _relation_ids(prop):
    ids = []
    if prop.get("type") != "relation":
        return ids
    for item in prop.get("relation") or []:
        if isinstance(item, dict) and item.get("id"):
            ids.append(item["id"])
    return ids
