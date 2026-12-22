"""The questions asked to the models: prompts, answer schemas and validation."""

import json

LABELS = {
    "contradiction": "Both facts give different values for the same thing in the same context, "
                     "and nothing says that the situation changed.",
    "update": "The newer fact says that the situation changed: something moved, was replaced, "
              "postponed, or holds from a later date.",
    "duplicate": "Both facts say the same thing in other words, or in another language.",
    "different_scope": "The facts give the same kind of information about two different projects, "
                       "places, devices, people or moments, so both are true.",
    "unrelated": "The facts are about different topics.",
}
KINDS = ("preference", "decision", "fact", "event")
ENTITY_TYPES = ("person", "organization", "project", "tool", "place")
PREDICATES = ("uses", "part_of", "located_in", "works_for", "manages", "replaces")

FACTS_SCHEMA = {
    "type": "object",
    "properties": {"facts": {"type": "array", "maxItems": 6, "items": {
        "type": "object",
        "properties": {"line": {"type": "integer"}, "kind": {"type": "string", "enum": list(KINDS)},
                       "statement": {"type": "string"}},
        "required": ["line", "kind", "statement"]}}},
    "required": ["facts"],
}
CONFLICT_SCHEMA = {
    "type": "object",
    "properties": {"relation": {"type": "string", "enum": list(LABELS)}},
    "required": ["relation"],
}
ENTITIES_SCHEMA = {
    "type": "object",
    "properties": {
        "entities": {"type": "array", "maxItems": 8, "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "type": {"type": "string", "enum": list(ENTITY_TYPES)}},
            "required": ["name", "type"]}},
        "relations": {"type": "array", "maxItems": 8, "items": {
            "type": "object",
            "properties": {"subject": {"type": "string"}, "predicate": {"type": "string", "enum": list(PREDICATES)},
                           "object": {"type": "string"}},
            "required": ["subject", "predicate", "object"]}}},
    "required": ["entities", "relations"],
}

FACTS_PROMPT = """You extract durable facts from a numbered conversation, for a long-term memory.
A durable fact is something the user states about themselves, their preferences, people, projects, tools,
decisions or dates, and that will still be useful in a future conversation.
Do not extract: questions, requests for the current task, thanks, general knowledge, suggestions the user did not
accept, hypothetical remarks. Most conversations contain few facts, and many contain none: then return an empty list.
Write each statement as one complete sentence, in the language of its line, and give the number of the line.

Example:
1. User: Il mio editor è Helix. Mi apri il file?
2. Assistant: Fatto.
Answer: {"facts": [{"line": 1, "kind": "preference", "statement": "L'utente usa l'editor Helix."}]}

Example:
1. User: How do I sort a list?
2. Assistant: Use sorted().
Answer: {"facts": []}"""

CONFLICT_PROMPT = "You compare two facts from a memory, in Italian or English. Say how the newer one relates to " \
                  "the older one:\n" + "\n".join(f"- {label}: {text}" for label, text in LABELS.items())

ENTITIES_PROMPT = """You extract named entities, and the relations the text states between them.
Entity types: person, organization, project (software or work project), tool (software or language), place.
Relations: uses, part_of, located_in (lives in or is based in), works_for, manages, replaces (the new one replaces
the old one). Use only proper names written in the text. If there are none, return empty lists.

Example: "Il progetto Libeccio usa Redis."
Answer: {"entities": [{"name": "Libeccio", "type": "project"}, {"name": "Redis", "type": "tool"}],
"relations": [{"subject": "Libeccio", "predicate": "uses", "object": "Redis"}]}"""

READ_PROMPT = "Transcribe all the text in this image exactly as written, line by line. Output only the text."
DESCRIBE_PROMPT = "Descrivi questa immagine in italiano in due o tre frasi: che cosa mostra e quali scritte contiene."
LISTEN_PROMPT = "Transcribe the audio exactly as spoken, in its original language. Output only the spoken words."

IMAGE_KINDS = {
    "chart": "A chart with bars or lines", "diagram": "A diagram with boxes and arrows",
    "drawing": "A drawing or picture of a scene", "table": "A table with rows and columns",
    "page": "A page of written text",
}


# The passage as the models see it.
def numbered(lines):
    return "\n".join(f"{number}. {line}" for number, line in enumerate(lines, 1))


# Both facts, labelled by age.
def pair_text(case):
    return f"Older fact: {case['older']}\nNewer fact: {case['newer']}"


# Decode a reply and check it by hand against its schema: a model can be cut
# off, and the benchmark must count that as invalid. Returns None if invalid.
def parse(text, schema):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if _fits(value, schema) else None


# The small part of JSON Schema used above.
def _fits(value, schema):
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            return False
        return all(key in value and _fits(value[key], schema["properties"][key]) for key in schema["required"])
    if kind == "array":
        return isinstance(value, list) and all(_fits(item, schema["items"]) for item in value)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])


# One yes/no question per line: does it hold a durable fact?
def line_questions(lines):
    questions = {}
    for number in range(1, len(lines) + 1):
        questions[f"line_{number}"] = {
            "type": "noul",
            "instructions": f"Does line {number} state something durable about the user, worth remembering for "
                            "future conversations?",
            "criteria": {
                "true": "The line states a lasting preference, personal detail, project fact, decision or date.",
                "false": "The line is a question, a request for the current task, thanks, general knowledge, "
                         "or a passing remark.",
            },
        }
    return questions


# The conflict classes as one multiple-choice question.
def relation_question():
    return {"relation": {"type": "choice", "instructions": "How does the newer fact relate to the older fact?",
                         "criteria": dict(LABELS)}}


# The same decision split into simpler yes/no questions.
def relation_steps():
    def ask(text):
        return {"type": "noul", "instructions": text}
    return {
        "same_meaning": ask("Do the two facts say the same thing, possibly in different words or languages?"),
        "both_true": ask("Can both facts be true at the same moment?"),
        "same_kind": ask("Do the two facts give the same kind of information about two different things, "
                         "for example two projects, places or people?"),
        "changed": ask("Does the newer fact say that something changed, was replaced, moved or postponed?"),
    }


# Combine the yes/no answers into one class.
def relation_from_steps(answers):
    def yes(name):
        return answers[name]["noul"] >= 0.5
    if yes("same_meaning"):
        return "duplicate"
    if yes("changed"):
        return "update"
    if not yes("both_true"):
        return "contradiction"
    return "different_scope" if yes("same_kind") else "unrelated"


# Which kind of image is it? Used to choose between reading and describing.
def image_question():
    return {"kind": {"type": "choice", "instructions": "What does the image show?", "criteria": dict(IMAGE_KINDS)}}
