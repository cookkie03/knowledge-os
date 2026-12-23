"""Proposing facts from new transcripts with the local model (issue #11, ADR 11 and 12).

At night, when `[llm] facts` is on, each new chunk of an agent session is read
once. Only what the user wrote is shown to the model: the assistant's words and
pasted machine output are not statements of the user. For each passage:

1. the model copies the sentences that state something durable, and rewrites
   each as a statement that can be understood alone;
2. one question checks each statement: is it what the sentence says? Whether it
   is worth keeping is for the reviewer: asked "will it still matter in six
   months?", a small model said no to nearly everything, allergies included.

What passes becomes a proposal of kind ``new-fact``, with the quotation and the
documents it comes from. It is not a fact: `recall` does not return it, and it
is stored only when somebody accepts it with `kos review`.
"""

import json

from .language import languages_differ
from .llm import BadAnswer
from .nightshift import ShiftOver
from .retain import next_chunk, position, record, user_lines
from .scrub import scrub
from .store.db import run_in_transaction, set_meta
from .text import normalize

PROCESS = "extraction-4"
# The last chunk read. Chunk ids grow, so a session that continues only has
# its new chunks read.
POSITION = "dream_extraction_chunk"
MIN_PASSAGE_CHARS = 30
MAX_PASSAGE_CHARS = 1600
MAX_FACTS = 3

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
# Confidence of a statement for each answer to the check. "no" drops it, a doubt
# is left to the reviewer.
SUPPORT = {"yes": 1.0, "unsure": 0.5, "no": 0.0}


# What the user wrote in one chunk of a transcript, split in passages of
# bounded length.
def user_passages(text):
    passages = []
    current = ""
    for line in user_lines(text):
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


# Candidate facts of one passage: [{"text", "quote", "confidence"}]. A quotation
# that is not in the passage means the model invented it, so it is dropped. So is
# a statement the model translated: a fact stays in the user's language.
# The check decides the confidence, see SUPPORT.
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
        confidence = SUPPORT[shift.ask(_supported_prompt(quote, statement), CHECK)["answer"]]
        if not confidence:
            outcome["discarded"] += 1
            continue
        found.append({"text": statement, "quote": scrub(quote), "confidence": confidence})
    return found


# Read as many new chunks as the shift allows and return what was done:
# {"read" (chunks), "proposed", "reinforced" (proposal ids), "restated" (fact ids),
# "discarded" (statements), "failed" (passages without a usable answer),
# "stopped"}. The proposals of a chunk and the new position commit together.
def run(db, shift):
    outcome = {"read": 0, "proposed": [], "reinforced": [], "restated": [], "discarded": 0, "failed": 0, "stopped": ""}
    after = position(db, POSITION)
    run_in_transaction(db, set_meta, POSITION, after)

    def work(db, chunk, found):
        record(db, chunk, found, PROCESS, "stated by the user in a session, according to the model", outcome,
               model=shift.model.name)
        set_meta(db, POSITION, chunk["id"])

    try:
        while True:
            chunk = next_chunk(db, after)
            if chunk is None:
                # Chunks after the last transcript hold nothing to read.
                break
            found = []
            for passage in user_passages(chunk["text"]):
                try:
                    found.extend(candidates(shift, passage, outcome))
                except BadAnswer:
                    outcome["failed"] += 1
            run_in_transaction(db, work, chunk, found)
            after = chunk["id"]
            outcome["read"] += 1
    except ShiftOver as over:
        outcome["stopped"] = str(over)
    return outcome
