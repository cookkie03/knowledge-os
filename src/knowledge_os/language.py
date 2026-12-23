"""Telling Italian from English by their most common words.

Enough to notice that a model translated a sentence. It answers only when it is
clear: names, code and mixed sentences are frequent here.
"""

import re

# Words left out because both languages have them: a, i, in, no, me, come, per, do, due, sole.
_COMMON = {
    "Italian": set("""
        il lo la gli le un uno una di del dello della dei degli delle dal dalla al allo alla ai agli alle nel nella nei
        nelle sul sulla con da su tra fra e ed o è sono siamo ho ha hanno abbiamo non che chi cui si mi ti ci vi
        mio mia miei mie suo sua nostro nostra questo questa quello quella anche più meno sempre mai solo quando dove
        perché ogni tutti tutte invece l' d' un' dell' all' dall' nell' sull' c' uso usa usiamo preferisco preferisce
        voglio vuole
        """.split()),
    "English": set("""
        the an of to from with by on at and or is are was were be been has have had not that this these those which who
        we you he she it they my your his her our their its always never only when where because every all also instead
        more than will would should must can i'm i've don't doesn't isn't it's uses use prefer prefers want wants
        """.split()),
}
# An Italian elision counts as its own word: "dell'utente" is "dell'" and "utente".
_ELISION = re.compile(r"\b(l|d|un|dell|all|dall|nell|sull|c)'(?=\w)")
_WORD = re.compile(r"\w+(?:'\w*)?")
MIN_WORDS = 2


# "Italian", "English", or None when unclear: at least two different common
# words of one language, and none of the other, are needed for an answer.
def language(text):
    text = _ELISION.sub(r"\1' ", text.casefold().replace("’", "'"))
    words = set(_WORD.findall(text))
    found = [name for name, common in _COMMON.items() if words & common]
    if len(found) != 1 or len(words & _COMMON[found[0]]) < MIN_WORDS:
        return None
    return found[0]


# True only when both texts are clearly in a language, and not the same one.
def languages_differ(first, second):
    languages = {language(first), language(second)}
    return None not in languages and len(languages) == 2
