"""Learning from sessions with rules and no model (ADR 20). Synthetic sessions only."""

import json
from pathlib import Path

import pytest

from knowledge_os import cli, cues, dreaming, memory, retain, review
from knowledge_os.config import ConfigError, load_config
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.store import documents, proposals

# (sentence, category). Each is durable, clear alone and announced by its words.
STATED = [
    ("Preferisco le risposte brevi", "preference"),
    ("We prefer small pull requests", "preference"),
    ("Per il sito usiamo Svelte", "habit"),
    ("I never use tabs in Python files", "habit"),
    ("Abbiamo deciso di tenere un solo database", "decision"),
    ("We've decided to drop the old exporter", "decision"),
    ("D'ora in poi i backup vanno sul NAS", "decision"),
    ("Da oggi in poi le note si scrivono in inglese", "decision"),
    ("Rispondimi sempre in italiano", "rule"),
    ("Non pubblicare mai senza i test", "rule"),
    ("Ricordati che il server di prova si spegne di notte", "rule"),
    ("Always run the linter before a commit", "rule"),
    ("Ho scoperto che il modem si blocca con IPv6", "experience"),
    ("We learned that the importer needs two passes", "experience"),
    ("Mi chiamo Ottavia e abito a Trieste", "profile"),
    ("I'm allergic to peanuts", "profile"),
    ("Il mio editor è Helix", "profile"),
    ("La mia gatta si chiama Zuppa", "profile"),
]
# Sentences with similar words that must not be taken.
NOT_STATED = [
    "Preferisco la seconda opzione",               # a choice inside this session
    "I prefer this one",
    "Usiamo la tabella nel database",              # a proposal
    "Per ora usiamo sempre la porta 8080",         # temporary
    "Oggi lavoro solo sui test",
    "Se abbiamo deciso di migrare, dimmelo subito",  # a condition
    "Usi sempre lo stesso modello?",               # a question
    "Il mio problema è Docker",                    # the moment, not the person
    "Il mio server è lento",
    "My last commit is 4f2a9c1",
    "Non abbiamo deciso nulla sul nome",
    "Marco ha detto che usiamo sempre npm",        # somebody else's words
    "Il lavoro per la prossima settimana è pronto",
    "Forse preferisco il tema scuro",              # a guess
    "Ricordati di fare il commit",                 # a task
    "Never mind, it works",
    "The test fails again",
    "Riesci a rendere più corta questa funzione?",
    "La chiave che uso sempre è [REDACTED]",
]


@pytest.mark.parametrize("sentence, category", STATED)
def test_announced_statements_are_found(sentence, category):
    assert cues.find(sentence + ".") == [{"text": sentence + ".", "category": category, "in_project": False}]


@pytest.mark.parametrize("sentence", NOT_STATED)
def test_passing_and_unclear_sentences_are_left_alone(sentence):
    assert cues.find(sentence) == []


def test_a_sentence_is_copied_whole_from_its_line():
    line = "- Grazie. In questo progetto usiamo Python 3.13 con uv. Puoi correggere il test?"
    [found] = cues.find(line)
    assert found == {"text": "In questo progetto usiamo Python 3.13 con uv.", "category": "habit", "in_project": True}


# The floor on the 36 passages of the model benchmark: a third of the facts, no
# wrong one. Rules must stay silent rather than guess.
def test_the_rules_never_guess_on_the_benchmark_passages():
    path = Path(__file__).parent.parent / "bench" / "small_models" / "cases" / "facts.json"
    found, wrong, expected = 0, 0, 0
    for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
        facts = {fact["line"] for fact in case["facts"]}
        expected += len(facts)
        for number, line in enumerate(case["lines"], start=1):
            if line.startswith("User: ") and cues.find(line.removeprefix("User: ")):
                found += number in facts
                wrong += number not in facts
    assert expected == 30 and found >= 10 and wrong == 0


def test_injected_and_pasted_text_is_not_the_user():
    text = ("**User:** <note>\nI always use npm.\n</note>\nI always use uv.\n\n**Assistant:** I always use pip.\n\n"
            "**User:** <reminder>\nWe use yarn.\n\n**User:** We use bun here.")
    assert retain.user_lines(text) == ["I always use uv.", "We use bun here."]


@pytest.fixture
def rt(runtime):
    runtime["config"]["memory"]["learn_from_sessions"] = True
    retain.skip(runtime["db"])
    return runtime


def _session(rt, name, *messages, cwd="/work/alpha"):
    parts = []
    for index, text in enumerate(messages):
        parts.append(f"**{'Assistant' if index % 2 else 'User'}:** {text}")
    doc = {"uri": f"claude-code:{name}", "title": f"alpha: {name}", "kind": "transcript", "text": "\n\n".join(parts),
           "updated_at": "2026-12-01T10:00:00+00:00", "meta": {"cwd": cwd}}
    index_document(rt["db"], rt["embedder"], rt["config"], "sessions", doc, name + str(len(messages)))


def _dream(rt):
    return dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions)["learned"]


UV = "Uso sempre uv per i pacchetti Python."


def test_a_statement_leads_back_to_its_exact_place(rt):
    _session(rt, "one", "Ciao. " + UV + " Puoi iniziare?", "Fatto.")
    learned = _dream(rt)
    [proposal] = proposals.select(rt["db"])
    assert learned["status"] == "ok" and learned["proposed"] == [proposal["id"]]
    assert proposal["payload"] == {"text": UV, "project": "/work/alpha", "category": "habit"}
    assert (proposal["process"], proposal["model"], proposal["confidence"]) == ("cues-1", "", None)
    [source] = proposal["evidence"]
    chunk = rt["db"].execute("SELECT text FROM chunks WHERE id = ?", (source["chunk_id"],)).fetchone()["text"]
    assert chunk[source["start"]:source["end"]] == UV == source["quote"]
    assert UV in documents.get_document(rt["db"], source["document_id"])["text"]
    assert memory.list_facts(rt["db"]) == [], "nothing is a fact before it is accepted"


def test_accepting_keeps_category_scope_and_dates(rt):
    _session(rt, "one", "In questo progetto usiamo la porta 9090 dal 2026-05-01.", "Va bene.")
    _dream(rt)
    [proposal] = proposals.select(rt["db"])
    assert proposal["resolution"] == "remember-in-project"
    fact = review.accept(rt["db"], proposal["id"], embedder=rt["embedder"], config=rt["config"])["older"]
    assert (fact["category"], fact["scope"], fact["valid_from"]) == ("habit", "/work/alpha", "2026-05-01")


def test_repeating_the_work_changes_nothing(rt):
    _session(rt, "one", UV, "Va bene.")
    _dream(rt)
    before = [tuple(row) for row in rt["db"].execute("SELECT * FROM proposals")]
    assert _dream(rt)["read"] == 0
    rt["db"].execute("UPDATE meta SET value = '0' WHERE key = ?", (retain.POSITION,))
    again = _dream(rt)
    assert again["read"] == 1 and again["proposed"] == again["reinforced"] == []
    assert [tuple(row) for row in rt["db"].execute("SELECT * FROM proposals")] == before


def test_only_the_same_words_are_merged(rt):
    said = [UV, UV.upper(), "Uso sempre pip per i pacchetti Python.", "Non uso mai uv per i pacchetti Python."]
    for number, text in enumerate(said):
        _session(rt, f"s{number}", text, f"Va bene, {number}.")
    _dream(rt)
    found = proposals.select(rt["db"])
    assert [len(proposal["evidence"]) for proposal in found] == [2, 1, 1], "repeated evidence, and no false merge"


def test_known_rejected_and_retired_statements_do_not_return(rt):
    db = rt["db"]
    fact = memory.remember(db, rt["embedder"], rt["config"], UV)["fact"]
    memory.retire(db, fact["id"])
    _session(rt, "one", UV, "Va bene.")
    _session(rt, "two", "Preferisco le risposte brevi.", "Va bene.")
    _dream(rt)
    [proposal] = proposals.select(db)
    review.reject(db, proposal["id"])
    _session(rt, "three", "Ciao. Preferisco le risposte brevi.", "Certo.")
    _dream(rt)
    assert proposals.select(db) == []


def test_a_correction_is_compared_when_accepted(rt):
    db = rt["db"]
    memory.remember(db, rt["embedder"], rt["config"], "Il team usa vim come editor")
    _session(rt, "one", "Abbiamo deciso: il team usa helix come editor.", "Va bene.")
    _session(rt, "two", "La mia porta è 9090.", "Va bene.")
    memory.remember(db, rt["embedder"], rt["config"], "La mia porta è 8080")
    _dream(rt)
    for proposal in proposals.select(db):
        review.accept(db, proposal["id"], embedder=rt["embedder"], config=rt["config"])
    [conflict] = proposals.select(db)
    assert conflict["fact_id"] and conflict["other_id"], "the older fact is contested, not overwritten"


def test_an_interruption_neither_loses_nor_repeats(rt, monkeypatch):
    for name in ("one", "two", "three"):
        _session(rt, name, f"Uso sempre lo strumento {name} per i test.", "Va bene.")
    original = retain.record
    calls = []

    def failing(db, chunk, *args, **options):
        original(db, chunk, *args, **options)
        calls.append(chunk["id"])
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(retain, "record", failing)
    with pytest.raises(KeyboardInterrupt):
        _dream(rt)
    assert len(proposals.select(rt["db"])) == 1, "the interrupted chunk left nothing behind"
    monkeypatch.setattr(retain, "record", original)
    assert _dream(rt)["read"] == 2
    assert len(proposals.select(rt["db"])) == 3


def test_a_full_queue_pauses_the_reading(rt, monkeypatch):
    monkeypatch.setattr(retain, "MAX_WAITING", 1)
    _session(rt, "one", UV, "Va bene.")
    _session(rt, "two", "Preferisco le risposte brevi.", "Va bene.")
    learned = _dream(rt)
    assert learned["read"] == 1 and "waiting for review" in learned["stopped"]
    review.reject(rt["db"], learned["proposed"][0])
    assert len(_dream(rt)["proposed"]) == 1


def test_it_is_off_by_default_and_never_reads_the_past(runtime):
    _session(runtime, "one", UV, "Va bene.")
    assert _dream(runtime) == {"status": "off"}
    runtime["config"]["memory"]["learn_from_sessions"] = True
    assert _dream(runtime)["read"] == 0
    assert proposals.select(runtime["db"]) == []


def test_the_model_does_not_propose_the_same_words_again(rt):
    _session(rt, "one", UV, "Va bene.")
    _dream(rt)
    chunk = retain.next_chunk(rt["db"], 0)
    outcome = {"proposed": [], "reinforced": []}
    rewritten = {"text": "L'utente gestisce i pacchetti con uv.", "quote": UV.rstrip("."), "confidence": 1.0}
    retain.record(rt["db"], chunk, [rewritten], "extraction-test", "", outcome, model="fake-small")
    assert outcome == {"proposed": [], "reinforced": []}


def test_review_shows_the_category(rt, capsys):
    _session(rt, "one", UV, "Va bene.")
    _dream(rt)
    assert cli.main(["review"]) == 0
    assert "proposed (habit): " + UV in capsys.readouterr().out


def test_the_switch_must_be_a_boolean(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[memory]\nlearn_from_sessions = "no"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="learn_from_sessions"):
        load_config(path)
