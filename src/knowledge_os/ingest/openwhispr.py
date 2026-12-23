"""Dictations and notes out of an OpenWhispr database (ADR 17).

OpenWhispr (https://github.com/OpenWhispr/openwhispr) keeps everything in one
SQLite file, ``transcriptions.db``, in WAL mode: recent rows may still be in
``transcriptions.db-wal``. Two tables matter here:

- ``transcriptions``: one row per dictation (``text``, ``timestamp`` in UTC,
  ``status``, ``deleted_at``). They are short, so a day becomes one document;
- ``notes``: ``title``, ``content``, ``enhanced_content`` (the AI version) and
  ``transcript`` (a JSON list of segments with ``text`` and ``speakerName``).

The columns were added over many releases, so only those present are read.
The other tables (calendar tokens, contacts) are never read.
"""

import datetime
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

from ..text import content_hash

DATABASE = "transcriptions.db"
WAL = "transcriptions.db-wal"


class OpenWhisprError(ValueError):
    """The received files are not a readable OpenWhispr database."""


# Rows of `table` as dicts holding only the wanted columns that exist.
def _rows(db, table, wanted):
    known = set()
    for row in db.execute(f"PRAGMA table_info({table})"):
        known.add(row["name"])
    columns = [name for name in wanted if name in known]
    if "id" not in columns:
        return []
    result = []
    for row in db.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id"):
        result.append(dict(row))
    return result


# Parse a stored date (SQLite "YYYY-MM-DD HH:MM:SS" in UTC, or ISO), or None.
def _moment(value):
    try:
        moment = datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.UTC)
    return moment.astimezone(datetime.UTC).replace(microsecond=0)


# A stored date as ISO text, or None.
def _iso(value):
    moment = _moment(value)
    return moment.isoformat() if moment else None


# Build a record. The fingerprint covers what is indexed, so a record is
# loaded again only when it changed.
def _record(record_id, kind, title, text, created_at, updated_at):
    return {"id": record_id, "kind": kind, "title": title, "text": text, "created_at": created_at,
            "updated_at": updated_at, "fingerprint": content_hash(f"{title}\n{text}")}


# One record per UTC day of finished dictations.
def _dictations(db):
    days = {}
    for row in _rows(db, "transcriptions", ["id", "text", "timestamp", "status", "deleted_at"]):
        text = str(row.get("text") or "").strip()
        if not text or row.get("deleted_at") or row.get("status", "completed") != "completed":
            continue
        moment = _moment(row.get("timestamp"))
        day = moment.date().isoformat() if moment else "undated"
        days.setdefault(day, []).append((moment, text))
    records = []
    for day, entries in sorted(days.items()):
        lines = []
        for moment, text in entries:
            lines.append(f"{moment:%H:%M} UTC: {text}" if moment else text)
        first = entries[0][0]
        last = entries[-1][0]
        records.append(_record(f"dictations/{day}", "transcript", f"OpenWhispr dictations, {day}", "\n\n".join(lines),
                               first.isoformat() if first else None, last.isoformat() if last else None))
    return records


# Readable text of a note's transcript, or "". Anything that is not the
# expected JSON list is left out rather than indexed as raw JSON.
def _transcript(value):
    try:
        segments = json.loads(value or "[]")
    except (TypeError, ValueError):
        return ""
    if not isinstance(segments, list):
        return ""
    lines = []
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            continue
        text = segment["text"].strip()
        if text:
            speaker = segment.get("speakerName")
            lines.append(f"{speaker}: {text}" if speaker else text)
    return "\n".join(lines)


# One record per note: the AI version, the note itself and its transcript.
def _notes(db):
    records = []
    wanted = ["id", "title", "content", "enhanced_content", "transcript", "created_at", "updated_at", "deleted_at"]
    for row in _rows(db, "notes", wanted):
        if row.get("deleted_at"):
            continue
        parts = []
        for name in ("enhanced_content", "content"):
            text = str(row.get(name) or "").strip()
            if text and text not in parts:
                parts.append(text)
        transcript = _transcript(row.get("transcript"))
        if transcript:
            parts.append("## Transcript\n\n" + transcript)
        if parts:
            records.append(_record(f"notes/{row['id']}", "note", str(row.get("title") or "Untitled note"),
                                   "\n\n".join(parts), _iso(row.get("created_at")), _iso(row.get("updated_at"))))
    return records


# Read the records of a received database. `wal` is the path of its
# write-ahead log or None. SQLite must write next to the file to apply the
# log, so it works on a private temporary copy, which is deleted afterwards.
# The two files are copied while OpenWhispr may be writing: a pair that does
# not fit together fails the integrity check and is refused.
def read_records(database, wal=None):
    with tempfile.TemporaryDirectory(prefix="kos-openwhispr-") as folder:
        copy = Path(folder) / DATABASE
        shutil.copyfile(database, copy)
        if wal is not None:
            shutil.copyfile(wal, Path(folder) / WAL)
        db = sqlite3.connect(copy)
        try:
            db.row_factory = sqlite3.Row
            # Never run functions a crafted file may have put in its schema.
            db.execute("PRAGMA trusted_schema = OFF")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise OpenWhisprError("the OpenWhispr database was copied while it was changing; sync again")
            found = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transcriptions'").fetchone()
            if found is None:
                raise OpenWhisprError("transcriptions.db is not an OpenWhispr database")
            return _dictations(db) + _notes(db)
        except sqlite3.DatabaseError as error:
            raise OpenWhisprError(f"cannot read the OpenWhispr database: {error}") from error
        finally:
            db.close()
