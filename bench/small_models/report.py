"""Turns the stored rows into aggregate tables in Markdown.

    python -m bench.small_models.report

Only counts, rates and times are printed: no case text and no model output.
"""

import os

from . import scoring
from .run import RESULTS, load_cases, read_rows, score_answer

LANGUAGES = ("it", "en", "mixed")
# Verdicts of the classifier that are right for each kind of pair.
RIGHT_VERDICTS = {"contradiction": ("incompatible",), "update": ("incompatible",), "duplicate": ("same",),
                  "different_scope": ("different", "compatible"), "unrelated": ("different", "compatible")}


# A rate as a whole percentage; a dash when there is nothing to measure.
def percent(value):
    return "–" if value is None else f"{100 * value:.0f}%"


# Mean of a list, or None.
def mean(values):
    return sum(values) / len(values) if values else None


# Sum the counts of several rows and compute precision, recall and F1.
def totals(rows, hits="hits"):
    return scoring.prf(sum(row[hits] for row in rows), sum(row["predicted"] for row in rows),
                       sum(row["expected"] for row in rows))


# Apply `measure` to the rows of each language, joined as "IT / EN / mixed".
def by_language(rows, measure):
    return " / ".join(percent(measure([row for row in rows if row["lang"] == language])) for language in LANGUAGES)


# Valid answers, median seconds and first call, common to every table.
def common(rows, info):
    seconds = sorted(row["seconds"] for row in rows)
    return [percent(mean([row["valid"] for row in rows])), f"{seconds[len(seconds) // 2]:.1f}",
            str(info.get("peak_mb", "–"))]


# --- One summary per task: the column names and the cells for its rows. ---

# Extracted facts, or lines selected by a decision model.
def facts_cells(rows):
    empty = [row for row in rows if row["expected"] == 0]
    every = totals(rows)
    pairs = [pair for row in rows for pair in row.get("pairs", [])]
    return [percent(every["precision"]), percent(every["recall"]), percent(every["f1"]),
            by_language(rows, lambda part: totals(part)["f1"]),
            f"{sum(row['predicted'] > 0 for row in empty)}/{len(empty)}",
            str(sum(row.get("invented", 0) for row in rows)), percent(scoring.ranking_quality(pairs))]


# Verdicts of the classifier. A false conflict costs a review, a missed one
# leaves a stale fact looking certain.
def judge_cells(rows):
    real = [row for row in rows if row["label"] in scoring.CONFLICTS]
    others = [row for row in rows if row["label"] not in scoring.CONFLICTS]
    twins = [row for row in rows if row["label"] == "duplicate"]
    different = [row for row in rows if row["label"] != "duplicate"]

    def right(part):
        return mean([row["answer"] in RIGHT_VERDICTS[row["label"]] for row in part])
    return [percent(right(rows)), by_language(rows, right),
            f"{sum(row['answer'] == 'incompatible' for row in real)}/{len(real)}",
            f"{sum(row['answer'] == 'incompatible' for row in others)}/{len(others)}",
            f"{sum(row['answer'] == 'same' for row in twins)}/{len(twins)}",
            f"{sum(row['answer'] == 'same' for row in different)}/{len(different)}",
            str(sum(row["answer"] in (None, "unsure") for row in rows))]


# One of the five classes.
def class_cells(rows):
    def right(part):
        return mean([row["answer"] == row["label"] for row in part])
    labels = sorted({row["label"] for row in rows})
    each = [f"{label} {percent(right([row for row in rows if row['label'] == label]))}" for label in labels]
    return [percent(right(rows)), by_language(rows, right), ", ".join(each)]


# Entities and relations.
def entity_cells(rows):
    names = [row["entities"] for row in rows]
    links = [row["relations"] for row in rows]
    empty = [row for row in rows if row["entities"]["expected"] == 0]

    def entity_f1(part):
        return totals([row["entities"] for row in part])["f1"]

    def relation_f1(part):
        return totals([row["relations"] for row in part])["f1"]
    return [percent(totals(names)["f1"]), by_language(rows, entity_f1), percent(totals(names, "typed_hits")["f1"]),
            percent(totals(links)["precision"]), percent(totals(links)["recall"]), by_language(rows, relation_f1),
            f"{sum(row['entities']['predicted'] > 0 for row in empty)}/{len(empty)}"]


# Error rates of pages, split by style.
def page_cells(rows):
    clean = [row for row in rows if row["style"] == "clean"]
    scans = [row for row in rows if row["style"] == "scan"]
    return [percent(mean([row["cer"] for row in clean])), percent(mean([row["cer"] for row in scans])),
            by_language(rows, lambda part: mean([row["cer"] for row in part]))]


# Error rates of transcripts, split by style. There is no English recording.
def speech_cells(rows):
    cells = []
    for style in ("clean", "noisy"):
        for language in ("it", "mixed"):
            part = [row["wer"] for row in rows if row["style"] == style and row["lang"] == language]
            cells.append(percent(mean(part)))
    return cells


# Expected elements named in a description.
def scene_cells(rows):
    return [f"{sum(row['hits'] for row in rows)}/{sum(row['expected'] for row in rows)}"]


FACT_COLUMNS = ["Precision", "Recall", "F1", "F1 IT / EN / mixed", "False alarms on empty passages",
                "Invented quotes", "Ranking (AUC)"]
JUDGE_COLUMNS = ["Right", "IT / EN / mixed", "Conflicts found", "False conflicts", "Duplicates found",
                 "False duplicates", "No verdict"]
CLASS_COLUMNS = ["Right", "IT / EN / mixed", "Per class"]
SECTIONS = {
    "facts": ("Fact extraction", FACT_COLUMNS, facts_cells),
    "extraction": ("Fact extraction, with the step of Knowledge OS", FACT_COLUMNS, facts_cells),
    "gate": ("Lines holding a fact, selected by a decision model", FACT_COLUMNS, facts_cells),
    "judge": ("Conflicts, with the classifier of Knowledge OS", JUDGE_COLUMNS, judge_cells),
    "judge_decision": ("Conflicts, same questions to a decision model", JUDGE_COLUMNS, judge_cells),
    "conflicts": ("Conflicts in five classes, generated", CLASS_COLUMNS, class_cells),
    "conflict_choice": ("Conflicts in five classes, one choice", CLASS_COLUMNS, class_cells),
    "conflict_steps": ("Conflicts in five classes, yes/no steps", CLASS_COLUMNS, class_cells),
    "entities": ("Entities and relations",
                 ["Entity F1", "IT / EN / mixed", "Entity and type F1", "Relation precision", "Relation recall",
                  "Relation F1 IT / EN / mixed", "False alarms on empty texts"], entity_cells),
    "pages": ("Reading pages (character error rate)", ["Clean", "Scan", "IT / EN / mixed"], page_cells),
    "scenes": ("Describing images in Italian", ["Expected elements named"], scene_cells),
    "image_kind": ("Kind of image", CLASS_COLUMNS, class_cells),
    "speech": ("Transcription (word error rate)", ["Clean IT", "Clean mixed", "Noisy IT", "Noisy mixed"],
               speech_cells),
}


# Build the table of one task from {model: rows}, or "" without results.
def table(task, models):
    title, columns, cells = SECTIONS[task]
    lines = []
    for model, stored in models.items():
        rows = [row for row in stored if row["task"] == task and "id" in row]
        if not rows:
            continue
        info = {}
        for row in stored:
            if row["task"] == task and "id" not in row:
                info.update(row)
        lines.append("| " + " | ".join([model, str(len(rows)), *cells(rows), *common(rows, info)]) + " |")
    if not lines:
        return ""
    head = ["Model", "Cases", *columns, "Valid", "Median s", "Peak MB"]
    return "\n".join([f"### {title}", "", "| " + " | ".join(head) + " |", "|" + "---|" * len(head), *lines, ""])


# Score stored facts again, so that a corrected expected answer does not need
# the model to run again.
def rescore(rows):
    cases = {case["id"]: case for case in load_cases("facts")["cases"]}
    for row in rows:
        if row["task"] in ("facts", "extraction") and row.get("valid"):
            row.update(score_answer(row["raw"]["facts"], cases[row["id"]]))
    return rows


# Print every table that has results.
def main():
    models = {}
    for name in sorted(os.listdir(RESULTS)):
        if name.endswith(".jsonl"):
            models[name.removesuffix(".jsonl")] = rescore(read_rows(os.path.join(RESULTS, name)))
    for task in SECTIONS:
        text = table(task, models)
        if text:
            print(text)


if __name__ == "__main__":
    main()
