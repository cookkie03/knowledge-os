"""Reading one statement: its words, its subject and the value it gives.

Pure functions used by conflicts.py. A form is read only when a second statement
of the same form with another value is probably a conflict. Everything else is
left alone: a missed conflict costs less than a stream of false ones (ADR 15).
"""

import re

from .text import normalize

_ARTICLES = {"the", "a", "an", "il", "lo", "la", "i", "gli", "le", "un", "uno", "una"}
_NEGATIONS = {"not", "no", "never", "cannot", "non", "mai"}
_STRIPPED = ".,;:!?()[]{}\"'`"
# "Subject is value", "Subject: value", "Subject = value". Plural verbs are
# left out: "the admins are X" and "the admins are Y" can both be true.
_COPULA = re.compile(r"^(.+?)(?:\s+(?:is|è)\s+|:\s+|\s+=\s+)(.+)$")

# Subjects that name nobody in particular: "un cliente vive a Milano" and "un
# cliente vive a Genova" are about two people.
_VAGUE = re.compile(r"(?:un|uno|una|ogni|qualche|qualcuno|chi|quest[oa]|quell[oa]|lui|lei|a|an|each|every|some|"
                    r"someone|it|this|that|he|she)(?:\s|$)|un'")
# Words that make a list or an addition out of a value.
_SEVERAL = {"e", "ed", "o", "od", "oppure", "anche", "and", "or", "also"}
_ONLY = {"solo", "soltanto", "solamente", "sempre", "esclusivamente"}

# Italian forms. Each has a third person with a subject, and a first person
# whose subject is the user. Matched on the original letters, because a city is
# recognised by its capital.
_NOW = r"(?:\s+(?:ora|adesso|attualmente))?"
_PLACE = (r"\s+(?:(?:a|ad)\s+(?P<city>[A-ZÀ-Ý][\w'-]*(?:\s+[A-ZÀ-Ý][\w'-]*)*)"
          r"(?:,?\s+in\s+(?:via|viale|piazza|corso)\s.+)?"
          r"|in\s+(?P<street>(?:via|viale|piazza|corso)\s+[^,]+))$")
_LOCATED = re.compile(r"^(?P<subject>.+?)\s+(?:si trova|è situat[oa]|ha sede)" + _NOW + _PLACE)
_LIVES = re.compile(r"^(?:(?P<subject>.+?)\s+(?:vive|abita|risiede)|(?:[Ii]o\s+)?(?:[Vv]ivo|[Aa]bito|[Rr]isiedo))"
                    + _NOW + _PLACE)
_NAMED = re.compile(r"^(?:(?P<subject>.+?)\s+si chiama|(?:[Ii]o\s+)?[Mm]i chiamo)" + _NOW + r"\s+(?P<name>[^,]+)$")
_CHOICE = re.compile(r"^(?:(?P<subject>.+?)\s+(?:(?P<uses>usa|utilizza)|preferisce)"
                     r"|(?:[Ii]o\s+)?(?:(?P<use>[Uu]so|[Uu]tilizzo)|[Pp]referisco))" + _NOW + r"\s+(?P<value>.+)$")
_ROLE = re.compile(r"^(.+?)\s+come\s+(.+)$")
_OVER = re.compile(r"^(.+?)\s+(?:(?:invece|al posto) d(?:i|el|ello|ella|ei|egli|elle)\s+|(?:invece|al posto) dell'"
                   r"|piuttosto che\s+)(.+)$")
# "Preferisce il tè al caffè"; not for "usa", where "a" has other meanings.
_PREFERRED_TO = re.compile(r"^(.+?)\s+(?:rispetto\s+)?(?:(?:a|ad|al|allo|alla|ai|agli|alle)\s+|all')(.+)$")


# The statement with single spaces and one kind of apostrophe.
def _clean(core):
    return normalize(core).replace("\u2019", "'")


# Words of a statement, lower case, without punctuation and articles.
def words_of(core):
    words = []
    for word in _clean(core).casefold().split():
        word = word.strip(_STRIPPED)
        if word and word not in _ARTICLES:
            words.append(word)
    return words


def is_negation(word):
    return word in _NEGATIONS or word.endswith("n't")


# Words of a subject, or None when it is vague. No subject at all is the first
# person, the user.
def _subject(text):
    if text is None:
        return ["io"]
    if _VAGUE.match(text.casefold()):
        return None
    return words_of(text) or None


# Split "The API port is 8080" into (["api", "port"], "8080"). None when the
# statement has another form.
def split_copula(core):
    found = _COPULA.match(_clean(core).casefold())
    if not found:
        return None
    subject = words_of(found.group(1))
    value = " ".join(words_of(found.group(2)))
    if not subject or not value or is_negation(value.split()[0]):
        return None
    if len(subject) == 1 and _VAGUE.match(found.group(1)):
        return None
    return subject, value


# Read an Italian statement that gives one thing a value it can have only once
# at a time: (key, words of the value), else None. Two statements with the same
# key and different values contradict each other.
#
#   "La serra si trova a Milano"        place
#   "Marco vive a Genova"               home
#   "Il cane si chiama Argo"            name
#   "Il team usa vim come editor"       choice for a stated role
#   "Marco preferisce il tè al caffè"   order of two alternatives
def single_value(core):
    text = _clean(core).rstrip(" .!;")
    words = words_of(text)
    if any(is_negation(word) or word in _SEVERAL for word in words):
        return None
    for relation, pattern in (("place", _LOCATED), ("home", _LIVES)):
        found = pattern.match(text)
        if found:
            # A city and a street of it can both be true, so they are two keys.
            detail = "city" if found["city"] else "street"
            return _keyed(relation, found["subject"], detail, words_of(found["city"] or found["street"]))
    found = _NAMED.match(text)
    if found:
        return _keyed("name", found["subject"], "", words_of(found["name"]))
    found = _CHOICE.match(text)
    if found:
        return _single_choice(found)
    return None


# "Usa" and "preferisce" take many values, so a choice counts only when the
# statement says what for, or against which alternative.
def _single_choice(found):
    relation = "use" if found["uses"] or found["use"] else "preference"
    role = _ROLE.match(found["value"])
    if role:
        return _keyed(relation, found["subject"], "as " + " ".join(words_of(role.group(2))), words_of(role.group(1)))
    over = _OVER.match(found["value"])
    if not over and relation == "preference":
        over = _PREFERRED_TO.match(found["value"])
    if over:
        first, second = words_of(over.group(1)), words_of(over.group(2))
        return _keyed(relation, found["subject"], " / ".join(sorted([" ".join(first), " ".join(second)])), first)
    return None


# The result of `single_value`, or None when the subject or the value is empty.
def _keyed(relation, subject, detail, value):
    subject = _subject(subject)
    if subject is None or not value:
        return None
    return (relation, " ".join(subject), detail), value


# True for two statements such as "il team usa Python" and "il team usa Rust":
# the same subject and verb with two plain names, which can both be true. Not
# when one says "solo", nor when only a number changes.
def several_values(first, second):
    keys = []
    for core in (first, second):
        found = _CHOICE.match(_clean(core).rstrip(" .!;"))
        if not found or _ONLY & set(words_of(core)):
            return False
        value = words_of(found["value"])
        if len(value) != 1 or re.search(r"\d", value[0]):
            return False
        keys.append((bool(found["uses"] or found["use"]), _subject(found["subject"])))
    return keys[0] == keys[1]
