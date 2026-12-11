"""JSON Lines adapter: one document per line.

Fits record dumps such as a classified message archive. Field mapping:
- ``id_field``: unique id per record (default ``"id"``; falls back to the
  line number when missing);
- ``title_fields``: first non-empty one becomes the title;
- ``text_fields``: rendered in order; the first verbatim, the others under a
  heading with the field name (lists are joined one per line);
- ``date_field``: ISO date or Unix timestamp;
- ``meta_fields``: copied into the document metadata;
- ``kind``: document kind (default ``"record"``);
- ``min_chars``: records whose rendered text is shorter are skipped.

The fingerprint is a hash of the raw line, so editing a record re-indexes
exactly that record.
"""

import hashlib
import json

from ...config import expand_path
from ...text import iso_from_epoch, preview
from .conversations import iter_json_lines


# Read JSONL records from a file. Returns (records, bad_lines): the numbers of
# lines that are not a JSON object, which the scan reports as problems.
def _records(source):
    records = []
    bad_lines = []
    for number, line, record in iter_json_lines(expand_path(source["path"]), bad_lines):
        if isinstance(record, dict):
            records.append((number, line, record))
        else:
            bad_lines.append(number)
    return records, bad_lines


# Convert a value to text.
def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, list):
        lines = []
        for item in value:
            if item not in (None, ""):
                lines.append(str(item))
        return "\n".join(lines)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


# Normalize a date value.
def _date(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return iso_from_epoch(value)
    return str(value)


# Scan JSONL records. An unreadable line cannot be matched to its record, so
# it is reported as a problem without a uri, and the ingest then deletes
# nothing in that run rather than dropping the record it used to hold.
def scan(source, config):
    id_field = source.get("id_field", "id")
    records, bad_lines = _records(source)
    refs = []
    for number in sorted(bad_lines):
        refs.append({"problem": f"line {number} is not a JSON object"})
    seen = set()
    for number, line, record in records:
        identifier = record.get(id_field)
        uri = f"{source['name']}:{identifier if identifier not in (None, '') else 'line-' + str(number)}"
        if uri in seen:
            uri = f"{uri}#line-{number}"
        seen.add(uri)
        refs.append({
            "uri": uri,
            "fingerprint": hashlib.sha256(line.encode("utf-8")).hexdigest()[:32],
            "record": record,
        })
    return refs


# Load one JSONL record.
def load(source, ref):
    record = ref["record"]
    text_fields = source.get("text_fields") or ["text"]
    parts = []
    for index, field in enumerate(text_fields):
        value = _as_text(record.get(field)).strip()
        if not value:
            continue
        parts.append(value if index == 0 else f"## {field}\n\n{value}")
    text = "\n\n".join(parts)
    if len(text) < int(source.get("min_chars", 1)):
        return None
    title = ""
    for field in source.get("title_fields") or []:
        candidate = _as_text(record.get(field)).strip()
        if candidate:
            title = candidate
            break
    if not title:
        title = preview(text, 80)
    meta = {}
    for field in source.get("meta_fields") or []:
        if record.get(field) not in (None, "", []):
            meta[field] = record.get(field)
    date = _date(record.get(source.get("date_field", "date")))
    return {
        "uri": ref["uri"],
        "title": title,
        "kind": source.get("kind", "record"),
        "text": text,
        "created_at": date,
        "updated_at": date,
        "meta": meta,
    }
