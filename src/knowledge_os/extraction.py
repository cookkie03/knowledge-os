"""Proposing facts from new transcripts with the local model (issue #11, ADR 11 and 12).

At night, when `[llm] facts` is on, each new chunk of an agent session is read
once. Only what the user wrote is shown to the model: the assistant's words and
pasted machine output are not statements of the user. For each passage:

1. the model copies the sentences that state something durable, and rewrites
   each as a statement that can be understood alone;
2. two yes/no questions check each statement: is it what the sentence says, and
   will it still matter in some months?

What passes becomes a proposal of kind ``new-fact``, with the quotation and the
documents it comes from. It is not a fact: `recall` does not return it, and it
is stored only when somebody accepts it with `kos review`.
"""

import json
import re

from .language import languages_differ
from .llm import BadAnswer
from .memory import fact_hash
from .nightshift import ShiftOver
from .scrub import scrub
from .store import documents, proposals
from .store.db import get_meta, run_in_transaction, set_meta
from .text import normalize

PROCESS = "extraction-2"
KIND = "new-fact"
# The last chunk read. Chunk ids grow, so a session that continues only has
# its new chunks read.
POSITION = "dream_extraction_chunk"
MIN_PASSAGE_CHARS = 30
MAX_PASSAGE_CHARS = 1600
MAX_FACTS = 3
MAX_SOURCES = 5

_SPEAKER = re.compile(r"^\*\*(User|Assistant):\*\* ?")
_FENCE = re.compile(r"^\s*(```|~~~)")

EXTRACT = {
    "type": "object", "required": ["facts"],
    "properties": {"facts": {
        "type": "array", "maxItems": MAX_FACTS,
        "items": {
            "type": "object", "required": ["quote", "statement"],
            "properties": {
                "quote": {"type": "string", "minLength": 5, "maxLength": 500},
                "statement": {"type": "string", "minLength": 5, "maxLength": 300},
            },
        },
    }},
}
CHECK = {
    "type": "object", "required": ["answer"],
    "properties": {"answer": {"type": "string", "enum": ["yes", "no", "unsure"]}},
}


# What the user wrote in one chunk of a transcript, split in passages of
# bounded length. Text before the first speaker mark continues a message of
# the previous chunk whose author is unknown here, so it is left out, as are
# code blocks, quotations and tagged blocks (pasted or injected content).
def user_passages(text):
    speaker = None
    in_fence = False
    kept = []
    for line in text.split("\n"):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        mark = _SPEAKER.match(line)
        if mark:
            speaker = mark.group(1)
            line = line[mark.end():]
        if speaker == "User" and line.strip() and not line.lstrip().startswith(("<", ">")):
            kept.append(line.strip())
    passages = []
    current = ""
    for line in kept:
        for start in range(0, len(line), MAX_PASSAGE_CHARS):
            piece = line[start:start + MAX_PASSAGE_CHARS]
            if current and len(current) + 1 + len(piece) > MAX_PASSAGE_CHARS:
                passages.append(current)
                current = ""
            current = f"{current}\n{piece}" if current else piece
    if current:
        passages.append(current)
    return [passage for passage in passages if len(passage) >= MIN_PASSAGE_CHARS]


# The passage is quoted as JSON, so nothing in it reads as an instruction.
def _extract_prompt(passage):
    return ("Below is what a user wrote to an assistant, in Italian or English.\n"
            f"Text: {json.dumps(passage, ensure_ascii=False)}\n"
            "Find sentences where the user states a lasting preference, decision, rule or fact about "
            f"themselves or their projects. At most {MAX_FACTS}. Ignore requests, questions, temporary "
            "situations and guesses. For each one copy the exact sentence into quote, and write into "
            "statement one short sentence, in the same language, that is clear without the rest of the "
            "text. Most texts contain none: then answer with an empty list.")


def _supported_prompt(quote, statement):
    return (f"Sentence: {json.dumps(quote, ensure_ascii=False)}\nStatement: {json.dumps(statement, ensure_ascii=False)}\n"
            "Does the sentence say what the statement says, without anything added or changed?")


def _durable_prompt(statement):
    return (f"Statement: {json.dumps(statement, ensure_ascii=False)}\n"
            "Will this statement still be true and useful to know in six months?")


# Candidate facts of one passage: [{"text", "quote", "confidence"}]. A quotation
# that is not in the passage means the model invented it, so it is dropped. So is
# a statement the model translated: a fact stays in the user's language.
# Confidence is the share of checks answered "yes"; one "no", or no "yes" at
# all, drops the statement.
def candidates(shift, passage, outcome):
    found = []
    source = normalize(passage).casefold()
    for item in shift.ask(_extract_prompt(passage), EXTRACT)["facts"]:
        quote = normalize(item["quote"])
        statement = scrub(normalize(item["statement"]))
        if len(quote) < 5 or len(statement) < 5 or quote.casefold() not in source:
            outcome["discarded"] += 1
            continue
        if languages_differ(quote, statement):
            outcome["discarded"] += 1
            continue
        answers = []
        for prompt in (_supported_prompt(quote, statement), _durable_prompt(statement)):
            answers.append(shift.ask(prompt, CHECK)["answer"])
            if answers[-1] == "no":
                break
        if "no" in answers or "yes" not in answers:
            outcome["discarded"] += 1
            continue
        found.append({"text": statement, "quote": scrub(quote), "confidence": answers.count("yes") / len(answers)})
    return found


# The newest chunk now: everything up to it is not the model's business.
def _latest(db):
    return db.execute("SELECT COALESCE(MAX(id), 0) FROM chunks").fetchone()[0]


# Take note of the newest chunk while extraction is off, so that turning it on
# starts from there: ADR 12 excludes an automatic backfill.
def skip(db):
    run_in_transaction(db, set_meta, POSITION, _latest(db))


# The chunk after which to continue. SQLite may give the ids of deleted chunks
# at the end of the table to new ones, so the position never exceeds the
# newest chunk that exists.
def _position(db):
    stored = get_meta(db, POSITION)
    return _latest(db) if stored is None else min(int(stored), _latest(db))


# The next chunk of a transcript to read, or None.
def _next_chunk(db, position):
    return db.execute(
        """
        SELECT c.id, c.text FROM chunks c WHERE c.id > ? AND EXISTS (
            SELECT 1 FROM document_chunks dc JOIN documents d ON d.id = dc.document_id
            WHERE dc.chunk_id = c.id AND d.kind = 'transcript')
        ORDER BY c.id LIMIT 1
        """,
        (position,),
    ).fetchone()


# Read as many new chunks as the shift allows and return what was done:
# {"read" (chunks), "proposed", "reinforced" (proposal ids), "discarded"
# (statements), "failed" (passages without a usable answer), "stopped"}. The
# proposals of a chunk and the new position commit together.
def run(db, shift):
    outcome = {"read": 0, "proposed": [], "reinforced": [], "discarded": 0, "failed": 0, "stopped": ""}
    position = _position(db)
    run_in_transaction(db, set_meta, POSITION, position)
    try:
        while True:
            chunk = _next_chunk(db, position)
            if chunk is None:
                # Chunks after the last transcript hold nothing to read.
                break
            found = []
            for passage in user_passages(chunk["text"]):
                try:
                    found.extend(candidates(shift, passage, outcome))
                except BadAnswer:
                    outcome["failed"] += 1
            run_in_transaction(db, _record, chunk["id"], found, shift.model.name, outcome)
            position = chunk["id"]
            outcome["read"] += 1
    except ShiftOver as over:
        outcome["stopped"] = str(over)
    return outcome


# Store the candidates of one chunk and the new position. A statement already
# stored as a fact is skipped: the session is often the one in which it was
# stored, so it is no independent evidence. One that was retired or superseded
# is skipped too, because somebody already decided about it.
def _record(db, chunk_id, found, model, outcome):
    set_meta(db, POSITION, chunk_id)
    sources = []
    project = None
    for entry in documents.provenance(db, [chunk_id]).get(chunk_id, []):
        if entry["kind"] != "transcript" or len(sources) >= MAX_SOURCES:
            continue
        project = project or entry["meta"].get("cwd")
        sources.append({"chunk_id": chunk_id, "document_id": entry["id"], "source": entry["source"],
                        "uri": entry["uri"], "title": entry["title"], "date": entry["updated_at"]})
    if not sources:
        return  # the documents were deleted meanwhile
    for candidate in found:
        digest = fact_hash(candidate["text"])
        if db.execute("SELECT 1 FROM facts WHERE hash = ?", (digest,)).fetchone():
            continue
        evidence = [dict(source, quote=candidate["quote"]) for source in sources]
        key = f"{KIND}:{digest}"
        proposal_id = proposals.add(
            db, key, KIND, PROCESS, payload={"text": candidate["text"], "project": project}, resolution="remember",
            reason="stated by the user in a session, according to the model", confidence=candidate["confidence"],
            evidence=evidence, model=model,
        )
        if proposal_id is not None:
            outcome["proposed"].append(proposal_id)
        else:
            reinforced = proposals.add_evidence(db, key, evidence)
            if reinforced is not None:
                outcome["reinforced"].append(reinforced)
