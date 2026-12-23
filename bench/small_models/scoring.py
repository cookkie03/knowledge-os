"""Deterministic scoring: no model judges another model's answers."""

import re
import unicodedata

CONFLICTS = ("contradiction", "update")


# Precision, recall and F1 from counts; None where nothing can be measured.
def prf(hits, predicted, expected):
    precision = hits / predicted if predicted else None
    recall = hits / expected if expected else None
    f1 = 2 * hits / (predicted + expected) if predicted + expected else None
    return {"precision": precision, "recall": recall, "f1": f1}


# True when every group has at least one of its words in the text.
def mentions(text, groups):
    folded = text.casefold()
    return all(any(word in folded for word in group) for group in groups)


# Compare extracted facts with the expected ones. Each expected fact can be
# matched once, so a repeated fact counts as a false positive.
def score_facts(predicted, expected):
    left = list(expected)
    hits = 0
    right_line = 0
    for fact in predicted:
        # Prefer the expected fact of the same line when several could match.
        candidates = [gold for gold in left if mentions(fact["statement"], gold["must"])]
        candidates.sort(key=lambda gold: gold["line"] != fact["line"])
        if candidates:
            left.remove(candidates[0])
            hits += 1
            right_line += candidates[0]["line"] == fact["line"]
    return {"hits": hits, "predicted": len(predicted), "expected": len(expected), "right_line": right_line}


# Compare the lines a decision model selected with the lines that hold a fact.
def score_lines(probabilities, expected, threshold=0.5):
    chosen = {line for line, probability in probabilities.items() if probability >= threshold}
    wanted = {gold["line"] for gold in expected}
    return {"hits": len(chosen & wanted), "predicted": len(chosen), "expected": len(wanted)}


# How well probabilities rank true items above false ones, whatever the
# threshold: 0.5 is chance, 1.0 is perfect. `pairs` holds (probability, truth).
def ranking_quality(pairs):
    positives = [probability for probability, truth in pairs if truth]
    negatives = [probability for probability, truth in pairs if not truth]
    if not positives or not negatives:
        return None
    wins = 0.0
    for positive in positives:
        for negative in negatives:
            if positive > negative:
                wins += 1
            elif positive == negative:
                wins += 0.5
    return wins / (len(positives) * len(negatives))


# Lower case, single spaces, no leading article: enough to compare names.
def normalize_name(name):
    words = re.sub(r"\s+", " ", name.casefold()).strip(" .,;:'\"").split(" ")
    if len(words) > 1 and words[0] in ("the", "il", "la", "lo", "i", "gli", "le", "progetto", "project"):
        words = words[1:]
    return " ".join(words)


# Compare entities by name, then by name and type.
def score_entities(predicted, expected):
    names = {normalize_name(entity["name"]) for entity in predicted}
    typed = {(normalize_name(entity["name"]), entity["type"]) for entity in predicted}
    gold_names = {normalize_name(entity["name"]) for entity in expected}
    gold_typed = {(normalize_name(entity["name"]), entity["type"]) for entity in expected}
    return {"hits": len(names & gold_names), "predicted": len(names), "expected": len(gold_names),
            "typed_hits": len(typed & gold_typed)}


# Compare relations as exact (subject, predicate, object) triples.
def score_relations(predicted, expected):
    def triples(relations):
        return {(normalize_name(item["subject"]), item["predicate"], normalize_name(item["object"]))
                for item in relations}
    return {"hits": len(triples(predicted) & triples(expected)), "predicted": len(triples(predicted)),
            "expected": len(triples(expected))}


# Words for comparing transcripts: no punctuation, case or accents variants.
def plain_words(text):
    text = unicodedata.normalize("NFC", text).casefold().replace("’", "'")
    return re.findall(r"[^\W_]+", text)


# Number of insertions, deletions and substitutions between two sequences.
def edit_distance(first, second):
    previous = list(range(len(second) + 1))
    for row, left in enumerate(first, 1):
        current = [row]
        for column, right in enumerate(second, 1):
            current.append(min(previous[column] + 1, current[column - 1] + 1, previous[column - 1] + (left != right)))
        previous = current
    return previous[-1]


# Word error rate of a transcript.
def word_error_rate(heard, expected):
    words = plain_words(expected)
    return edit_distance(plain_words(heard), words) / len(words)


# Character error rate of recognised text, ignoring layout but not accents,
# case or punctuation: those matter when a page is searched or quoted.
def character_error_rate(read, expected):
    def flat(text):
        return " ".join(unicodedata.normalize("NFC", text).split())
    return edit_distance(flat(read), flat(expected)) / len(flat(expected))
