"""Notion API client for the Notion adapter: token, requests, retries, paging.

Every request here only reads: GET, or POST on the two listing endpoints
(``/search`` and ``/data_sources/<id>/query``). The adapter never writes to
Notion (ADR 16).

Requests are paced to 3 per second, the lowest documented limit, and retried
on 429, 5xx and network errors, honouring Retry-After. The API version is
pinned: 2026-03-11 is the newest one whose listings carry every property.
"""

import http.client
import json
import os
import time
import urllib.error
import urllib.request

from ...config import expand_path
from .errors import SourceUnavailable

API = "https://api.notion.com/v1"
DEFAULT_TOKEN_FILE = "~/.config/notion/api_key"
VERSION = "2026-03-11"
_MIN_INTERVAL = 0.34
_MAX_ATTEMPTS = 6
# A longer Retry-After (the shared workspace limit can ask for one) ends the
# run instead of holding the ingest lock; the next run continues.
_MAX_WAIT = 300
_last_request = [0.0]


class NotionError(RuntimeError):
    """Raised when the Notion API cannot be used."""


class NotionUnavailable(NotionError, SourceUnavailable):
    """Notion is unreachable or refuses the token: no request can succeed."""


class NotionRefused(NotionError):
    """Notion refused one request (not shared, not allowed, not valid).
    `status` is the HTTP status; other requests may still succeed."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# Return the Notion API token of a source.
def read_token(source):
    env_name = source.get("token_env")
    if env_name and os.environ.get(env_name, "").strip():
        return _checked_token(os.environ[env_name], f"environment variable {env_name}")
    if env_name and not source.get("token_file"):
        # Falling back to the default file here could read another
        # workspace's token and mix two workspaces in one source.
        raise NotionError(f"the environment variable {env_name} with the Notion token is not set")
    path = expand_path(source.get("token_file") or DEFAULT_TOKEN_FILE)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        reason = getattr(error, "strerror", None) or "it is not a text file"
        raise NotionError(f"cannot read the Notion token file {path}: {reason}") from None
    return _checked_token(text, f"token file {path}")


# Strip and check a token. Python's HTTP client quotes a malformed header
# value in its error message, so a token with a space or a line break inside
# would end up in the log; refuse it first, without showing it.
def _checked_token(text, origin):
    token = text.strip()
    if not token:
        raise NotionError(f"the Notion {origin} is empty")
    if not token.isascii() or not token.isprintable() or " " in token:
        raise NotionError(f"the Notion {origin} does not hold a single token")
    return token


# One API call with pacing and retries. Returns the decoded JSON reply.
# Raises NotionUnavailable when no call can succeed and NotionRefused when
# only this one was refused.
def call(token, method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    name = f"Notion API {method} {path.split('?')[0]}"
    reason = ""
    for attempt in range(_MAX_ATTEMPTS):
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
            detail, limit = _error_detail(error, token)
            reason = f"HTTP {error.code}: {detail}"
            if error.code == 401:
                raise NotionUnavailable(f"Notion refused the token (revoked, expired or mistyped): {reason}") from None
            if limit == "public_api_request_blocked":
                raise NotionUnavailable(f"Notion blocked this integration's API access: {reason}") from None
            if error.code != 429 and error.code < 500:
                raise NotionRefused(f"{name} failed with {reason}", error.code) from None
            delay = _retry_delay(error.headers.get("Retry-After"), attempt)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            reason = str(error) or type(error).__name__
            delay = 2 ** attempt
        else:
            try:
                return json.loads(raw)
            except ValueError as error:
                raise NotionError(f"{name} returned a reply that is not valid JSON") from error
        if delay > _MAX_WAIT:
            raise NotionUnavailable(f"Notion asks to wait {delay} seconds before the next request; run again later")
        if attempt < _MAX_ATTEMPTS - 1:
            time.sleep(delay)
    raise NotionUnavailable(f"cannot reach the Notion API: {name} kept failing after {_MAX_ATTEMPTS} attempts ({reason})")


# Notion's own explanation of an HTTP error, shortened and with the token
# removed in case a reply ever repeats it, plus the rate-limit reason.
def _error_detail(error, token):
    try:
        text = error.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        text = ""
    limit = None
    try:
        reply = json.loads(text)
        limit = (reply.get("additional_data") or {}).get("rate_limit_reason")
        text = f"{reply.get('code')}: {reply.get('message')}"
    except (ValueError, AttributeError):
        pass
    return text.replace(token, "[token]")[:200], limit


# Seconds to wait before retrying: Retry-After when it is a number of seconds,
# otherwise (absent, or an HTTP date) exponential backoff.
def _retry_delay(retry_after, attempt):
    try:
        return max(0, int(retry_after))
    except (TypeError, ValueError):
        return 2 ** attempt


# Yield every result of a paged POST listing. Stopping early would make the
# missing pages look deleted, so a broken paging is an error; a listing Notion
# itself cuts short raises NotionRefused after its last result.
def listing(token, path, body):
    body = dict(body, page_size=100)
    cursors = set()
    while True:
        data = call(token, "POST", path, body)
        yield from data.get("results", [])
        if not data.get("has_more"):
            if (data.get("request_status") or {}).get("type") == "incomplete":
                raise NotionRefused("Notion lists only the first 10,000 rows of a database")
            return
        cursor = data.get("next_cursor")
        if not cursor or cursor in cursors:
            raise NotionError("Notion reported more results but no new cursor to fetch them")
        cursors.add(cursor)
        body["start_cursor"] = cursor
