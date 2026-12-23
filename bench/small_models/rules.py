"""The deterministic conflict rules on the same pairs: the baseline to beat.

    python -m bench.small_models.rules

It needs the embedding model, because the rules only look at facts whose
embeddings are close. Rows are stored like those of a model named "rules".
"""

from knowledge_os import conflicts, validity
from knowledge_os.config import DEFAULTS
from knowledge_os.embedding import OllamaEmbedder

from . import ollama
from .run import append_row, load_cases, read_rows, rows_path

# How the kinds of the rules read as verdicts of the classifier.
VERDICTS = {"duplicate": "same", "contradiction": "incompatible", "update": "incompatible",
            "supersession": "incompatible", "retraction": "incompatible"}


# A statement as conflicts.compare expects it: recorded on `day`, unconfirmed.
def as_fact(number, text, day):
    dates = validity.from_text(text)
    return {"id": number, "text": text, "scope": "general", "status": "active", "created_at": day + "T00:00:00Z",
            "valid_from": dates["valid_from"], "valid_to": dates["valid_to"], "confirmed": False}


# Judge every pair and store one row for each.
def main():
    embedding = DEFAULTS["embedding"]
    embedder = OllamaEmbedder(ollama.URL, embedding["model"], embedding["dimensions"])
    near = DEFAULTS["memory"]["near_duplicate"]
    path = rows_path("rules")
    done = {row["id"] for row in read_rows(path)}
    for case in load_cases("conflicts")["cases"]:
        if case["id"] in done:
            continue
        vectors = embedder.embed_documents([case["older"], case["newer"]])
        similarity = float(vectors[0] @ vectors[1])
        finding = conflicts.compare(as_fact(1, case["older"], "2027-01-10"), as_fact(2, case["newer"], "2027-04-10"),
                                    similarity >= near, "2027-05-01")
        verdict = VERDICTS[finding["kind"]] if finding else "different"
        append_row(path, {"task": "judge", "id": case["id"], "lang": case["lang"], "seconds": 0, "valid": True,
                          "label": case["label"], "answer": verdict, "similarity": round(similarity, 3)})


if __name__ == "__main__":
    main()
