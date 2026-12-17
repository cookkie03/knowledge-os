"""Notion adapter (integration token, read-only).

The scan lists every page shared with the integration through ``/search``;
``last_edited_time`` is the fingerprint, so unchanged pages cost nothing after
the first run. Content comes from the page Markdown endpoint
(``GET /v1/pages/{id}/markdown``). Database rows are pages too: their
properties are rendered as ``Name: value`` lines above the body, so filters
such as status or tags stay searchable.

Configuration keys:
- ``token_file``: file holding the integration token (default
  ``~/.config/notion/api_key``). The token is read at run time and never
  stored, logged or copied into the index;
- ``token_env``: alternatively, the name of an environment variable;
- ``include_archived``: index archived pages too (default false).

Requests are paced to Notion's documented average of 3 per second and retried
on 429/5xx, honouring Retry-After.
"""

import json
import os
import time
import urllib.error
import urllib.request

from ...config import expand_path

API = "https://api.notion.com/v1"
DEFAULT_TOKEN_FILE = "~/.config/notion/api_key"
VERSION = "2022-06-28"
_MIN_INTERVAL = 0.34
_last_request = [0.0]


class NotionError(RuntimeError):
    """Raised when the Notion API cannot be used."""


# Return the Notion API token.
def _token(source):
    env_name = source.get("token_env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip()
    path = expand_path(source.get("token_file") or DEFAULT_TOKEN_FILE)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise NotionError(f"cannot read the Notion token file {path}: {error.strerror}") from error
    if not token:
        raise NotionError(f"the Notion token file {path} is empty")
    return token


# One API call with pacing and retries. Error bodies are truncated and never
# include the request headers, so the token cannot end up in a log line.
def _call(token, method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for attempt in range(6):
        wait = _MIN_INTERVAL - (time.monotonic() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()
        request = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Notion-Version": VERSION,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            if error.code == 429 or error.code >= 500:
                time.sleep(_retry_delay(error.headers.get("Retry-After"), attempt))
                continue
            detail = error.read().decode("utf-8", "replace")[:200]
            raise NotionError(f"Notion API {method} {path.split('?')[0]} failed with HTTP {error.code}: {detail}") from error
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == 5:
                raise NotionError(f"cannot reach the Notion API: {error}") from error
            time.sleep(2 ** attempt)
            continue
        try:
            return json.loads(raw)
        except json.JSONDecodeError as error:
            raise NotionError(f"Notion API {method} {path.split('?')[0]} returned a reply that is not valid JSON") from error
    raise NotionError(f"Notion API {method} {path} kept failing after retries")


# Seconds to wait before retrying: Retry-After when it is a number of seconds,
# otherwise (absent, or an HTTP date) exponential backoff.
def _retry_delay(retry_after, attempt):
    try:
        return float(retry_after)
    except (TypeError, ValueError):
        return 2 ** attempt


# Plain text of a rich-text array.
def _plain(rich_text):
    pieces = []
    for part in rich_text or []:
        pieces.append(part.get("plain_text") or "")
    return "".join(pieces)


# Human-readable value of one database property, or "" when empty.
def property_text(prop):
    kind = prop.get("type")
    value = prop.get(kind)
    if value in (None, "", []):
        return ""
    if kind in ("title", "rich_text"):
        return _plain(value)
    if kind in ("select", "status"):
        return value.get("name", "")
    if kind == "multi_select":
        names = []
        for option in value:
            names.append(option.get("name", ""))
        return ", ".join(names)
    if kind == "date":
        end = value.get("end")
        return value.get("start", "") + (f" → {end}" if end else "")
    if kind in ("number", "url", "email", "phone_number", "created_time", "last_edited_time"):
        return str(value)
    if kind == "checkbox":
        return "yes" if value else "no"
    if kind == "people":
        names = []
        for person in value:
            names.append(person.get("name") or "")
        return ", ".join(names)
    if kind == "formula":
        inner = value.get(value.get("type"))
        return "" if inner is None else str(inner)
    return ""


# Extract a page's title.
def page_title(page):
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return _plain(prop.get("title")) or "Untitled"
    return "Untitled"


# Check the token with one API call (the dashboard's "Test connection").
# Returns the integration's name; raises NotionError.
def check(source):
    me = _call(_token(source), "GET", "/users/me")
    return me.get("name") or "the Notion integration"


# Scan Notion pages.
def scan(source, config):
    token = _token(source)
    include_archived = bool(source.get("include_archived"))
    refs = []
    cursor = None
    while True:
        body = {"page_size": 100, "filter": {"property": "object", "value": "page"}}
        if cursor:
            body["start_cursor"] = cursor
        data = _call(token, "POST", "/search", body)
        for page in data.get("results", []):
            if page.get("object") != "page":
                continue
            if (page.get("archived") or page.get("in_trash")) and not include_archived:
                continue
            refs.append({
                "uri": page.get("url") or f"notion:{page['id']}",
                "fingerprint": page.get("last_edited_time") or "",
                "page": page,
            })
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
        if not cursor:
            # Paging again without a cursor would restart the listing forever,
            # and stopping early would make the missing pages look deleted.
            raise NotionError("Notion search reported more results but no cursor to fetch them")
    return refs


# Load one Notion page.
def load(source, ref):
    page = ref["page"]
    token = _token(source)
    data = _call(token, "GET", f"/pages/{page['id']}/markdown")
    body = (data.get("markdown") or "").strip()
    title = page_title(page)
    lines = []
    parent = page.get("parent") or {}
    if parent.get("type") == "database_id":
        for name, prop in sorted((page.get("properties") or {}).items()):
            if prop.get("type") == "title":
                continue
            value = property_text(prop).strip()
            if value:
                lines.append(f"{name}: {value}")
    parts = ["# " + title]
    if lines:
        parts.append("\n".join(lines))
    if body:
        parts.append(body)
    text = "\n\n".join(parts)
    if not body and not lines:
        return None
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": "database-row" if parent.get("type") == "database_id" else "page",
        "text": text,
        "created_at": page.get("created_time"),
        "updated_at": page.get("last_edited_time"),
        "meta": {"truncated": bool(data.get("truncated")), "parent": parent.get("type")},
    }
