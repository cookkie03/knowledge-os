"""The questions asked to the models: prompts, answer schemas and validation."""

from knowledge_os.text import normalize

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
        "properties": {"quote": {"type": "string", "minLength": 1, "maxLength": 300},
                       "kind": {"type": "string", "enum": list(KINDS)},
                       "statement": {"type": "string", "minLength": 1, "maxLength": 300}},
        "required": ["quote", "kind", "statement"]}}},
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
For each fact, first copy into quote the exact words of the conversation that state it, then write the statement as
one complete sentence in the same language.

Example:
1. User: Il mio editor è Helix. Mi apri il file?
2. Assistant: Fatto.
Answer: {"facts": [{"quote": "Il mio editor è Helix", "kind": "preference",
"statement": "L'utente usa l'editor Helix."}]}

Example:
1. User: How do I sort a list?
2. Assistant: Use sorted().
Answer: {"facts": []}

Conversation:
"""

CONFLICT_PROMPT = "You compare two facts from a memory, in Italian or English. Say how the newer one relates to " \
                  "the older one:\n" + "\n".join(f"- {label}: {text}" for label, text in LABELS.items()) + "\n\n"

ENTITIES_PROMPT = """You extract named entities, and the relations the text states between them.
Entity types: person, organization, project (software or work project), tool (software or language), place.
Relations: uses, part_of, located_in (lives in or is based in), works_for, manages, replaces (the new one replaces
the old one). Use only proper names written in the text. If there are none, return empty lists.

Example: "Il progetto Libeccio usa Redis."
Answer: {"entities": [{"name": "Libeccio", "type": "project"}, {"name": "Redis", "type": "tool"}],
"relations": [{"subject": "Libeccio", "predicate": "uses", "object": "Redis"}]}

Text:
"""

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


# The number of the line a quotation comes from, or None when it is invented.
def line_of(quote, lines):
    wanted = normalize(quote).casefold().strip(" .")
    for number, line in enumerate(lines, 1):
        if wanted and wanted in normalize(line).casefold():
            return number
    return None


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


# The two questions of knowledge_os.classifier for a decision model, which
# picks an option instead of writing JSON.
def judge_questions():
    return {
        "same_thing": {"type": "choice",
                       "instructions": "Do the two statements speak about the same attribute of the same thing, even "
                                       "if the values differ?",
                       "criteria": {"yes": "The same attribute of the same thing, with equal or different values.",
                                    "no": "The thing, the project or the attribute is another one."}},
        "relation": {"type": "choice", "instructions": "How do the two statements relate?",
                     "criteria": {"same": "They say the same thing in other words.",
                                  "compatible": "They say different things that can both be true at the same time.",
                                  "incompatible": "They cannot both be true at the same time."}},
    }
