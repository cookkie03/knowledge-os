"""Learning from sessions: proposing facts from what the user wrote (issue #43, ADR 20).

New chunks of agent sessions are read once, in order, by up to two readers:

- the rules of cues.py, here, with no model (`[memory] learn_from_sessions`);
- the local model, in extraction.py (`[llm] facts`).

Both read only the words of the user, and both record what they find with
`record`: a proposal with the quotation, its place in the chunk and the documents
that hold it. A proposal is not a fact until somebody accepts it.

Each reader keeps its own position, saved in the same transaction as the
proposals of a chunk, so an interruption neither repeats nor loses work.
"""

import datetime
import re

from . import cues
from .memory import fact_hash
from .scrub import scrub
from .store import documents, fact_sources, facts, proposals
from .store.db import get_meta, run_in_transaction, set_meta
from .text import normalize, now_iso

PROCESS = "cues-1"
KIND = "new-fact"
# The last chunk read by the rules. Chunk ids grow, so a session that continues
# only has its new chunks read.
POSITION = "dream_cues_chunk"
MAX_SOURCES = 5
# Statements taken from one chunk: more than this is usually pasted text.
MAX_PER_CHUNK = 3
# Reading waits while this many proposed facts are undecided. It goes on from
# the same place, so nothing is lost and the queue stays readable.
MAX_WAITING = 50
# How the event of a fact restated in a later session begins.
RESTATED = "restated in a session"

_SPEAKER = re.compile(r"^\*\*(User|Assistant):\*\* ?")
_FENCE = re.compile(r"^\s*(```|~~~)")
_TAG = re.compile(r"^\s*<([A-Za-z][\w-]*)")


# The lines the user wrote in one chunk of a transcript. Text before the first
# speaker mark continues a message of the previous chunk whose author is unknown
# here, so it is left out, as are code blocks, quotations and tagged blocks
# (pasted or injected content). A tag that is never closed hides the rest of
# its message: missing a statement is better than believing injected text.
def user_lines(text):
    speaker = None
    in_fence = False
    tag = None
    kept = []
    for line in text.split("\n"):
        mark = _SPEAKER.match(line)
        if mark:
            speaker = mark.group(1)
            in_fence = False
            tag = None
            line = line[mark.end():]
        if tag is not None:
            if f"</{tag}>" in line:
                tag = None
            continue
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        opened = None if in_fence else _TAG.match(line)
        if opened:
            if f"</{opened.group(1)}>" not in line and not line.rstrip().endswith("/>"):
                tag = opened.group(1)
            continue
        if speaker == "User" and not in_fence and line.strip() and not line.lstrip().startswith(("<", ">")):
            kept.append(line.strip())
    return kept


# The newest chunk now: what is older is not read, there is no backfill (ADR 12).
def _latest(db):
    return db.execute("SELECT COALESCE(MAX(id), 0) FROM chunks").fetchone()[0]


# Take note of the newest chunk while a reader is off, so that turning it on
# starts from there.
def skip(db, key=POSITION):
    run_in_transaction(db, set_meta, key, _latest(db))


# The chunk after which a reader continues. SQLite may give the ids of deleted
# chunks at the end of the table to new ones, so the position never exceeds the
# newest chunk that exists.
def position(db, key):
    stored = get_meta(db, key)
    return _latest(db) if stored is None else min(int(stored), _latest(db))


# The next chunk of a transcript to read, or None.
def next_chunk(db, after):
    return db.execute(
        """
        SELECT c.id, c.text FROM chunks c WHERE c.id > ? AND EXISTS (
            SELECT 1 FROM document_chunks dc JOIN documents d ON d.id = dc.document_id
            WHERE dc.chunk_id = c.id AND d.kind = 'transcript')
        ORDER BY c.id LIMIT 1
        """,
        (after,),
    ).fetchone()


# The sessions that hold a chunk, as evidence entries, and the project folder
# of the first one that has it.
def _sources(db, chunk_id):
    sources = []
    project = None
    chunk_hash = db.execute("SELECT hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()["hash"]
    for entry in documents.provenance(db, [chunk_id]).get(chunk_id, []):
        if entry["kind"] != "transcript" or len(sources) >= MAX_SOURCES:
            continue
        project = project or entry["meta"].get("cwd")
        sources.append({"chunk_id": chunk_id, "chunk_hash": chunk_hash, "document_id": entry["id"], "source": entry["source"],
                        "uri": entry["uri"], "title": entry["title"], "date": entry["updated_at"],
                        "began": entry["created_at"]})
    return sources, project


# Quotations of a chunk that already led to a proposal under another wording:
# {quotation: key of the proposal}. The rules and the model read the same text.
def _quoted(db, chunk_id):
    quoted = {}
    for row in proposals.quoting(db, KIND, chunk_id):
        for entry in row["evidence"]:
            if entry.get("chunk_id") == chunk_id:
                quoted[normalize(entry["quote"]).casefold()] = row["key"]
    return quoted


# A moment as a datetime, or None when it is missing, malformed or without a
# time zone, and so cannot be compared.
def _moment(text):
    try:
        moment = datetime.datetime.fromisoformat(text or "")
    except ValueError:
        return None
    return moment if moment.tzinfo else None


# True when every session began after the fact was last stated or confirmed in
# another way. A session already open at that moment is probably the one in which
# it was done, and a session without a start could be.
def _independent(db, fact_id, evidence):
    row = db.execute(
        "SELECT MAX(at) FROM fact_events WHERE fact_id = ? AND event IN ('created', 'reinforced', 'promoted', "
        "'confirmed') AND detail NOT LIKE ?", (fact_id, RESTATED + "%")).fetchone()
    stated = _moment(row[0])
    for entry in evidence:
        began = _moment(entry["began"])
        if began is None or stated is None or began <= stated:
            return False
    return True


# Record a session as a source of a stored fact. It counts as one more piece of
# evidence only when it is independent and the fact does not cite it yet; what
# the model found never counts, because the model cannot change a fact (ADR 12).
# Returns True when a source was new.
def _support(db, fact_id, evidence, process, counts):
    counts = counts and not fact_sources.cites(db, fact_id, evidence) and _independent(db, fact_id, evidence)
    if not fact_sources.add(db, fact_id, evidence):
        return False
    if counts:
        db.execute("UPDATE facts SET evidence = evidence + 1, updated_at = ? WHERE id = ?", (now_iso(), fact_id))
        facts.event(db, fact_id, "reinforced", f"{RESTATED}, {process}")
    return True


# Store what a reader found in one chunk, inside the caller's transaction. `found`
# holds {"text", "quote", "confidence", "category", "in_project"}; the last two
# are optional. Ids of the proposals opened or reinforced, and of the stored facts
# that gained a source (`restated`), go into `outcome`.
#
# A statement already stored as a fact is not proposed: the session becomes a
# source of that fact (`_support`). One that was retired or superseded is
# skipped, because somebody already decided about it.
def record(db, chunk, found, process, reason, outcome, model=""):
    sources, project = _sources(db, chunk["id"])
    if not sources:
        return  # the documents were deleted meanwhile
    quoted = _quoted(db, chunk["id"])
    for candidate in found:
        digest = fact_hash(candidate["text"])
        key = f"{KIND}:{digest}"
        # Where the quotation is in the chunk, or None when scrubbing or line
        # breaks changed it.
        start = chunk["text"].find(candidate["quote"])
        span = {"start": start, "end": start + len(candidate["quote"])} if start >= 0 else {"start": None, "end": None}
        evidence = [dict(source, quote=candidate["quote"], **span) for source in sources]
        stored = db.execute("SELECT * FROM facts WHERE hash = ? ORDER BY id", (digest,)).fetchall()
        if stored:
            for fact in stored:
                if (fact["status"] in facts.LIVE_STATUSES and facts.scope_applies(fact["scope"], project)
                        and _support(db, fact["id"], evidence, process, counts=not model)):
                    outcome["restated"].append(fact["id"])
            continue
        quote = normalize(candidate["quote"]).casefold()
        if any(other != key and (quote in known or known in quote) for known, other in quoted.items()):
            continue
        in_project = bool(candidate.get("in_project") and project)
        proposal_id = proposals.add(
            db, key, KIND, process, evidence=evidence, model=model, reason=reason, confidence=candidate["confidence"],
            payload={"text": candidate["text"], "project": project, "category": candidate.get("category", "general")},
            resolution="remember-in-project" if in_project else "remember",
        )
        if proposal_id is not None:
            outcome["proposed"].append(proposal_id)
        else:
            reinforced = proposals.add_evidence(db, key, evidence)
            if reinforced is not None:
                outcome["reinforced"].append(reinforced)


# Statements the rules find in one chunk. They carry no confidence: a number
# would be invented, and the reviewer sees the words anyway.
def _announced(text):
    found = []
    for line in user_lines(text):
        for statement in cues.find(line):
            clean = scrub(statement["text"])
            found.append(dict(statement, text=clean, quote=clean, confidence=None))
    return found[:MAX_PER_CHUNK]


# Read every new chunk with the rules. Returns {"process", "read" (chunks),
# "proposed", "reinforced" (proposal ids), "restated" (fact ids), "stopped" (""
# or the reason)}.
def run(db):
    outcome = {"process": PROCESS, "read": 0, "proposed": [], "reinforced": [], "restated": [], "stopped": ""}
    after = position(db, POSITION)
    run_in_transaction(db, set_meta, POSITION, after)

    # The proposals of a chunk and the new position commit together.
    def work(db, chunk):
        record(db, chunk, _announced(chunk["text"]), PROCESS, "stated by the user in a session", outcome)
        set_meta(db, POSITION, chunk["id"])

    while True:
        if proposals.waiting(db, KIND) >= MAX_WAITING:
            outcome["stopped"] = f"{MAX_WAITING} proposed facts are waiting for review"
            return outcome
        chunk = next_chunk(db, after)
        if chunk is None:
            return outcome
        run_in_transaction(db, work, chunk)
        after = chunk["id"]
        outcome["read"] += 1
