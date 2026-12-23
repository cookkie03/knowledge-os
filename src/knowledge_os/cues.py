"""Finding statements worth remembering by the words that announce them.

Pure functions, no model: "abbiamo deciso...", "I always use...", "ricordati
che...". A sentence is taken whole, in the words of the user, so nothing is
rewritten or guessed. Most durable facts are stated without any such words and are
missed: the rules prefer silence to a queue full of noise (ADR 20).
"""

import re

from .scrub import REDACTED

MIN_WORDS = 3
MAX_CHARS = 300

# Words that open a sentence without changing it.
_OPENING = r"^(?:(?:e|ma|però|quindi|poi|allora|sì|inoltre|comunque|and|but|so|also|ok|okay|yes|well|please)[,:]?\s+)*"
_NOT_A_NOUN = r"(?<!\bil )(?<!\bun )(?<!\bdel )(?<!\bal )(?<!\bnel )(?<!\bdi )(?<!\bmio )(?<!\bquesto )"
_ORDER_IT = (r"(?:rispond(?:i|imi|ere)|scriv(?:i|imi|ere)|us(?:a|are)|mett(?:i|ere)|chied(?:i|imi|ere)|esegu(?:i|ire)"
             r"|fa(?:i|re|mmi)?|aggiung(?:i|ere)|cre(?:a|are)|modific(?:a|are)|tocc(?:a|are)|cancell(?:a|are)"
             r"|elimin(?:a|are)|pubblic(?:a|are)|lanci(?:a|are))")
_ORDER_EN = (r"(?:use|answer|reply|write|run|commit|push|ask|add|delete|create|put|keep|touch|edit|make|publish|send"
             r"|include|mention|show)")
_HABIT_IT = r"(?:uso|usiamo|utilizzo|utilizziamo|lavoro|lavoriamo|scrivo|scriviamo|faccio|facciamo|bevo|mangio)"
_HABIT_EN = r"(?:use|work|write|run|drink|eat|deploy|test|commit|keep|publish)"
# "Il mio problema è ..." speaks of the moment, not of the person.
_PASSING = (r"(?:problema|dubbio|domanda|errore|idea|obiettivo|piano|proposta|ultim\w+|prossim\w+|prim\w+|problem|question"
            r"|issue|error|guess|point|goal|concern|plan|last|first|next|current)\b")

# What announces a statement, by category; the first that matches gives it.
_CUES = [
    ("rule", [
        r"\b(?:ricorda(?:ti|tevi)?|tieni (?:presente|a mente|conto)) che\b", r"\bla regola è\b",
        r"\b(?:remember|keep in mind) that\b", r"\bthe rule is\b",
        r"\b" + _ORDER_IT + r"(?:\s+\w+)?\s+(?:sempre|mai)\b",
        _OPENING + r"(?:always|never)\s+" + _ORDER_EN + r"\b",
    ]),
    ("decision", [
        r"(?<!non )\b(?:ho|abbiamo|si è|è stato) deciso\b", r"\b(?:we|i)(?:'ve| have)? (?:decided|agreed)\b",
        r"\bd'ora in (?:poi|avanti)\b", r"\bda (?:ora|adesso|oggi) in (?:poi|avanti)\b",
        r"\bfrom now on\b", r"\bgoing forward\b",
    ]),
    ("experience", [
        r"(?<!non )\b(?:ho|abbiamo) (?:scoperto|imparato|notato) che\b", r"\bmi sono accort[oa] che\b",
        r"\b(?:i|we) (?:learned|learnt|discovered|found out|realized|noticed) that\b", r"\bit turned out that\b",
    ]),
    ("preference", [r"(?<!non )\b(?:preferisco|preferiamo)\b", r"\b(?:i|we) prefer\b"]),
    ("habit", [
        _NOT_A_NOUN + r"\b" + _HABIT_IT + r" (?:quasi )?(?:sempre|solo|soltanto)\b", r"\bdi solito " + _HABIT_IT + r"\b",
        r"\bnon " + _HABIT_IT + r" (?:mai|più)\b",
        # "Usiamo la seconda" at the start is a proposal, "per il sito usiamo X" a habit.
        r"\w+ (?:usiamo|utilizziamo)\b",
        r"\b(?:i|we) (?:always|never|usually|only|no longer) " + _HABIT_EN + r"\b", r"\bwe use\b",
    ]),
    ("profile", [
        r"\bmi chiamo\b", r"\bmy name is\b", r"\b(?:vivo|abito) (?:a|in)\b", r"\bi live in\b",
        _NOT_A_NOUN + r"\blavoro (?:per|alla|al|presso|come) ", r"\bi work (?:for|at|as)\b",
        r"(?<!non )\bsono (?:allergic|intollerant|vegetarian|vegan|celiac)\w+", r"\bi(?:'m| am) (?:allergic|vegetarian|vegan|celiac)\b",
        r"\b(?:il mio|la mia|mio|mia|my) (?!" + _PASSING + r")[\w'-]+ si chiama\b",
    ]),
]
_CUES = [(category, [re.compile(pattern) for pattern in patterns]) for category, patterns in _CUES]
# "Il mio editor è Helix": the value must be a name or a number, so that "il
# mio server è lento" is not taken. Needs the original capitals.
_MINE = re.compile(r"\b(?i:il mio|la mia|my) (?!(?i:" + _PASSING + r"))[\w'-]+(?: [\w'-]+)? (?:è|is) (?=[A-ZÀ-Ý0-9])")

# Phrases that contain a word of _PASSING_TIME but mean the opposite.
_FROM_TODAY = re.compile(r"\bda (?:ora|adesso|oggi) in (?:poi|avanti)\b")
_THIS_PROJECT = re.compile(r"\b(?:in|per|su|di|for|on|in|of) (?:questo|questa|this) (?:progetto|repo|repository|project|codebase)\b")
# Statements about the moment, guesses, conditions and other people's words.
_DOUBTFUL = re.compile(
    r"\b(?:per (?:ora|adesso|il momento)|al momento|oggi|stasera|stamattina|domani|questa volta|stavolta|forse|magari"
    r"|credo|penso|immagino|mi sembra|probabilmente|for now|right now|at the moment|today|tonight|tomorrow|this time"
    r"|just this once|maybe|perhaps|i think|i guess|probably|would|(?:ha|hanno) detto|dice che|says|said)\b"
    r"|" + _OPENING + r"(?:se|if|suppose|metti che)\b")
# Words that point at something outside the sentence.
_POINTING = re.compile(r"\b(?:quest[oaie]|quell[oaie]|così|this|these|those|that one|(?:il|la) (?:prim|second|terz|ultim)[oa]"
                       r"|(?:first|second|third|last) (?:one|option|version)|opzion[ei]|option)\b")
# The end of a sentence: a stop followed by a capital, so "3.11" and "es. uv" hold.
_END = re.compile(r"(?<=[.!?;])\s+(?=[\"'(]?[A-ZÀ-Ý])")
_LIST_MARK = re.compile(r"^(?:[-*•]|\d+[.)])\s+")


# The category of a sentence and whether it speaks of the project at hand, or
# None when it announces nothing or cannot stand alone.
def classify(sentence):
    sentence = sentence.replace("’", "'")
    if len(sentence) > MAX_CHARS or len(sentence.split()) < MIN_WORDS:
        return None
    if sentence.endswith("?") or REDACTED in sentence:
        return None
    folded = sentence.casefold()
    if _DOUBTFUL.search(_FROM_TODAY.sub("", folded)) or _POINTING.search(_THIS_PROJECT.sub("", folded)):
        return None
    category = None
    for name, patterns in _CUES:
        if any(pattern.search(folded) for pattern in patterns):
            category = name
            break
    if category is None and _MINE.search(sentence):
        category = "profile"
    if category is None:
        return None
    return {"category": category, "in_project": bool(_THIS_PROJECT.search(folded))}


# Statements in one line of text: [{"text", "category", "in_project"}]. `text`
# is copied from the line.
def find(line):
    found = []
    for sentence in _END.split(line):
        sentence = _LIST_MARK.sub("", sentence.strip())
        kind = classify(sentence)
        if kind is not None:
            found.append(dict(kind, text=sentence))
    return found
