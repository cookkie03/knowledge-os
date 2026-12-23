"""Calibrates ``hooks.min_score`` on a real store and prints aggregate numbers only (issue #24).

The database is opened read-only. The vector snapshot is built in a temporary
folder, because the product writes a new one into the data directory whenever
the published one is stale. Questions come from private files outside the
repository; no question, title, text or path is ever printed.

Question files hold one JSON object per line: ``query`` and either
``target_conversation_id`` or ``targets`` (document ids). The questions without
an answer are the synthetic ones of ``cases/topics.json``.
"""

import argparse
import json
import tempfile
from pathlib import Path

import numpy as np

from bench.retrieval import corpus
from bench.retrieval.run import MINIMUM_MB
from bench.small_models.machine import available_mb, benchmark_lock
from knowledge_os.config import DEFAULTS
from knowledge_os.embedding import OllamaEmbedder
from knowledge_os.search import search
from knowledge_os.store import vectors
from knowledge_os.store.db import generation, open_store_readonly

THRESHOLDS = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75)


class KnownVectors:
    """Serves query vectors computed beforehand, so the database is read for a short time."""

    # Embed every question once with the product's instruction.
    def __init__(self, texts):
        settings = DEFAULTS["embedding"]
        embedder = OllamaEmbedder(settings["url"], settings["model"], settings["dimensions"],
                                  settings["query_instruction"], query_timeout=300)
        self.dimensions = embedder.dimensions
        self.vectors = {}
        for text in texts:
            if available_mb() < MINIMUM_MB:
                raise SystemExit(f"less than {MINIMUM_MB} MB of memory available; run it again later")
            self.vectors[text] = embedder.embed_query(text)

    # The vector computed for this question.
    def embed_query(self, text):
        return self.vectors[text]


# Read the questions of one file, with the kind shown in the tables.
def read_questions(path):
    questions = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if "target_conversation_id" in entry:
            kind = "one answer, cross-language" if entry.get("is_cross_lingual") else "one answer, same language"
        else:
            kind = "several answers"
        questions.append({"query": entry["query"], "kind": kind, "conversation": entry.get("target_conversation_id"),
                          "targets": set(entry.get("targets", []))})
    return questions


# Replace conversation ids by document ids. Questions whose answer is no longer
# in the store are dropped; returns the others.
def resolve_targets(db, questions):
    kept = []
    for question in questions:
        if question["conversation"]:
            for row in db.execute("SELECT id FROM documents WHERE uri LIKE '%' || ?", (question["conversation"],)):
                question["targets"].add(row["id"])
        marks = ",".join("?" * len(question["targets"]))
        found = db.execute(f"SELECT COUNT(*) FROM documents WHERE id IN ({marks})", list(question["targets"])).fetchone()
        if found[0]:
            kept.append(question)
    return kept


# Load the snapshot and start a read transaction on the same state of the
# database, so that writes of the running services do not change it meanwhile.
def freeze(db, folder, dimensions):
    for _ in range(20):
        index = vectors.load(db, folder, dimensions)
        db.execute("BEGIN")
        if generation(db) == index["generation"]:
            return index["ids"].shape[0]
        db.execute("COMMIT")
    raise SystemExit("the database changes too often; run it again later")


# The hits the prompt hook looks at: (score, whether it is a right answer).
def hook_hits(db, embedder, config, question):
    limit = config["hooks"]["max_items"]
    result = []
    for hit in search(db, embedder, config, question["query"], k=limit * 2):
        documents = {source["document_id"] for source in hit["sources"]}
        result.append((hit["score"], bool(documents & question["targets"])))
    return result


# What the hook would show at one threshold, over a group of questions.
def summary(groups, threshold, limit):
    answered = 0
    showing = 0
    items = 0
    right = 0
    for hits in groups:
        shown = [is_right for score, is_right in hits if score >= threshold][:limit]
        answered += any(shown)
        showing += bool(shown)
        items += len(shown)
        right += sum(shown)
    return {"answered": answered / len(groups), "showing": showing / len(groups), "items": items / len(groups),
            "precision": right / items if items else 0.0}


# Print one table per title boost, plus the spread of the best scores.
def report(db, embedder, folder, questions):
    kinds = list(dict.fromkeys(question["kind"] for question in questions))
    for title_boost in (0, DEFAULTS["search"]["title_boost"]):
        config = json.loads(json.dumps(DEFAULTS))
        config["data_dir"] = folder
        config["search"]["title_boost"] = title_boost
        limit = config["hooks"]["max_items"]
        groups = {kind: [] for kind in kinds}
        for question in questions:
            groups[question["kind"]].append(hook_hits(db, embedder, config, question))
        print(f"\nTitle boost {title_boost}. Best score, 5/50/95%:")
        for kind in kinds:
            best = [hits[0][0] for hits in groups[kind] if hits]
            print(f"- {kind} (n={len(groups[kind])}): "
                  + " / ".join(f"{value:.3f}" for value in np.percentile(best, [5, 50, 95])))
        with_answer = [hits for kind in kinds if kind != "no answer" for hits in groups[kind]]
        print("\n| min_score | right answer shown | " + " | ".join(kind for kind in kinds if kind != "no answer")
              + " | right share of what is shown | no answer: shows something | no answer: items |")
        print("|---" * (len(kinds) + 4) + "|")
        for threshold in THRESHOLDS:
            total = summary(with_answer, threshold, limit)
            none = summary(groups["no answer"], threshold, limit)
            cells = [f"{threshold:.2f}", f"{total['answered']:.0%}"]
            cells += [f"{summary(groups[kind], threshold, limit)['answered']:.0%}" for kind in kinds if kind != "no answer"]
            cells += [f"{total['precision']:.0%}", f"{none['showing']:.0%}", f"{none['items']:.1f}"]
            print("| " + " | ".join(cells) + " |")


# Read the questions, freeze the store, print the tables.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("questions", nargs="+", help="private files of questions, outside the repository")
    arguments = parser.parse_args()
    questions = []
    for path in arguments.questions:
        questions += read_questions(path)
    total = len(questions)
    for query in corpus.build()[1]:
        if query["kind"] == "none":
            questions.append({"query": query["query"], "kind": "no answer", "conversation": None, "targets": set()})
    with benchmark_lock(), tempfile.TemporaryDirectory() as folder:
        embedder = KnownVectors([question["query"] for question in questions])
        db = open_store_readonly(arguments.database)
        count = freeze(db, folder, embedder.dimensions)
        real = resolve_targets(db, [question for question in questions if question["kind"] != "no answer"])
        print(f"{count} chunks; {len(real)} of {total} questions still have their answer in the store")
        report(db, embedder, folder, real + [question for question in questions if question["kind"] == "no answer"])
        db.execute("COMMIT")
        db.close()


if __name__ == "__main__":
    main()
