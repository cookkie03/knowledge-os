"""Offline tests of the small-model benchmark: scoring, guards, storage. No model is called."""

import datetime
import json
import sys
import time
from pathlib import Path

import pytest

# `bench` is not installed with the package; it is imported from the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.small_models import machine, media, ollama, report, run, scoring, tasks  # noqa: E402

from knowledge_os import classifier, llm  # noqa: E402

FACT = {"line": 1, "must": [["uv"], ["python", "pacchett"]]}


# --- Cases ---

def test_every_fact_points_to_a_line_that_contains_its_words():
    for case in run.load_cases("facts")["cases"]:
        for fact in case["facts"]:
            assert 1 <= fact["line"] <= len(case["lines"]), case["id"]


def test_cases_are_balanced_and_ids_unique():
    for name in ("facts", "conflicts", "entities"):
        cases = run.load_cases(name)["cases"]
        assert len({case["id"] for case in cases}) == len(cases)
        counts = {language: sum(case["lang"] == language for case in cases) for language in report.LANGUAGES}
        assert len(set(counts.values())) == 1, name


def test_entity_cases_use_the_schema_and_relations_link_listed_entities():
    for case in run.load_cases("entities")["cases"]:
        answer = {"entities": case["entities"], "relations": case["relations"]}
        assert llm.problem(answer, tasks.ENTITIES_SCHEMA) == ""
        names = {entity["name"] for entity in case["entities"]}
        for name in names:
            assert name in case["text"]
        for relation in case["relations"]:
            assert {relation["subject"], relation["object"]} <= names


def test_conflict_labels_are_known():
    for case in run.load_cases("conflicts")["cases"]:
        assert case["label"] in tasks.LABELS and case["label"] in report.RIGHT_VERDICTS


# --- Scoring ---

def test_facts_match_once_and_repeats_are_false_positives():
    said = [{"line": 1, "statement": "L'utente usa uv per i pacchetti."}] * 2
    assert scoring.score_facts(said, [FACT]) == {"hits": 1, "predicted": 2, "expected": 1, "right_line": 1}


def test_nothing_predicted_on_an_empty_passage_is_not_an_error():
    score = scoring.score_facts([], [])
    assert (score["hits"], score["predicted"], score["expected"]) == (0, 0, 0)
    assert scoring.prf(0, 0, 0) == {"precision": None, "recall": None, "f1": None}


def test_ranking_quality():
    assert scoring.ranking_quality([(0.9, True), (0.1, False)]) == 1.0
    assert scoring.ranking_quality([(0.5, True), (0.5, False)]) == 0.5
    assert scoring.ranking_quality([(0.5, True)]) is None


def test_names_are_compared_without_article_and_case():
    assert scoring.normalize_name("Il progetto  Corallo.") != ""
    assert scoring.normalize_name("The Heron") == scoring.normalize_name("heron")


def test_relations_need_the_right_direction():
    gold = [{"subject": "A", "predicate": "uses", "object": "B"}]
    turned = [{"subject": "B", "predicate": "uses", "object": "A"}]
    assert scoring.score_relations(gold, gold)["hits"] == 1
    assert scoring.score_relations(turned, gold)["hits"] == 0


def test_error_rates():
    assert scoring.word_error_rate("Il backup, parte!", "il backup parte") == 0
    assert scoring.word_error_rate("il parte", "il backup parte") == pytest.approx(1 / 3)
    assert scoring.character_error_rate("perché\nno", "perché no") == 0
    assert scoring.character_error_rate("perche", "perché") == pytest.approx(1 / 6)


# --- Tasks ---

def test_a_quotation_is_located_or_refused():
    lines = ["User: Uso sempre uv.", "Assistant: Ok."]
    assert tasks.line_of("uso sempre UV", lines) == 1
    assert tasks.line_of("uso pip", lines) is None
    assert tasks.line_of("  ", lines) is None


@pytest.mark.parametrize("answers, label", [
    ({"same_meaning": 1, "changed": 1, "both_true": 1, "same_kind": 1}, "duplicate"),
    ({"same_meaning": 0, "changed": 1, "both_true": 0, "same_kind": 0}, "update"),
    ({"same_meaning": 0, "changed": 0, "both_true": 0, "same_kind": 0}, "contradiction"),
    ({"same_meaning": 0, "changed": 0, "both_true": 1, "same_kind": 1}, "different_scope"),
    ({"same_meaning": 0, "changed": 0, "both_true": 1, "same_kind": 0}, "unrelated"),
])
def test_steps_combine_into_one_class(answers, label):
    assert tasks.relation_from_steps({name: {"noul": value} for name, value in answers.items()}) == label


# Replace the provider with fixed answers, in order.
def fake_answers(monkeypatch, answers):
    left = list(answers)

    def ask(self, prompt, schema, timeout):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return llm.parse_answer(json.dumps(answer), schema)
    monkeypatch.setattr(llm.OllamaModel, "ask", ask)


def test_facts_with_invented_quotes_are_dropped(monkeypatch):
    fake_answers(monkeypatch, [{"facts": [
        {"quote": "uso uv", "kind": "preference", "statement": "Usa uv per Python."},
        {"quote": "never said", "kind": "fact", "statement": "Usa uv per Python."}]}])
    row = run.run_facts({"name": "m"}, {"lines": ["User: uso uv per Python"], "facts": [FACT]})
    assert (row["valid"], row["hits"], row["predicted"], row["invented"]) == (True, 1, 1, 1)


def test_the_judge_task_runs_the_real_classifier(monkeypatch):
    pair = {"older": "La porta è 8080.", "newer": "La porta è 9090.", "label": "contradiction"}
    forward = {"words_1": "8080", "words_2": "9090", "answer": "incompatible"}
    backward = {"words_1": "9090", "words_2": "8080", "answer": "incompatible"}
    fake_answers(monkeypatch, [{"answer": "yes"}, forward, backward])
    row = run.run_judge({"name": "m"}, pair)
    assert (row["answer"], row["calls"], row["valid"]) == ("incompatible", 3, True)
    assert row["answer"] in classifier.NOTES


def test_an_unusable_answer_is_counted_not_raised(monkeypatch):
    fake_answers(monkeypatch, [llm.BadAnswer("the answer is not JSON")] * 2)
    assert run.run_judge({"name": "m"}, {"older": "a", "newer": "b", "label": "update"})["valid"] is False
    assert run.run_facts({"name": "m"}, {"lines": ["a"], "facts": []})["valid"] is False


# --- Machine guards ---

def test_quiet_period_covers_the_nightly_sync():
    assert machine.in_quiet_period(datetime.datetime(2027, 1, 1, 3, 30))
    assert machine.in_quiet_period(datetime.datetime(2027, 1, 1, 5, 59))
    assert not machine.in_quiet_period(datetime.datetime(2027, 1, 1, 12, 0))


def test_a_model_that_does_not_fit_is_refused(monkeypatch):
    class Check:
        def may_continue(self, model, url, max_wait):
            return reason
    monkeypatch.setattr(machine, "in_quiet_period", lambda now: False)
    monkeypatch.setattr(machine, "sync_is_running", lambda: False)
    reason = ""
    machine.wait_for_room(Check(), "m", "http://x", 0)
    reason = "memory too low"
    with pytest.raises(machine.NotEnoughMemory, match="too low"):
        machine.wait_for_room(Check(), "m", "http://x", 0)


def test_the_check_never_unloads_the_embedding_model_of_the_live_service(tmp_path):
    assert machine.background_check("m", tmp_path).models == {"m:latest"}


def test_the_sync_has_precedence(monkeypatch):
    monkeypatch.setattr(machine, "in_quiet_period", lambda now: False)
    monkeypatch.setattr(machine, "sync_is_running", lambda: True)
    with pytest.raises(machine.NotEnoughMemory, match="sync"):
        machine.wait_for_room(None, "m", "http://x", 0)


def test_low_memory_interrupts_a_question_in_progress(monkeypatch):
    monkeypatch.setattr(machine, "available_mb", lambda: machine.FLOOR_MB - 1)
    started = time.monotonic()
    with pytest.raises(machine.NotEnoughMemory):
        with machine.MemoryWatch(lambda: set(), interval=0.01):
            time.sleep(5)  # stands for a slow request
    assert time.monotonic() - started < 4


def test_the_model_is_unloaded_even_when_a_task_fails(monkeypatch, tmp_path):
    unloaded = []
    monkeypatch.setattr(run, "RESULTS", str(tmp_path))
    monkeypatch.setattr(machine, "LOCK_PATH", str(tmp_path / "lock"))
    monkeypatch.setattr(machine, "wait_for_room", lambda *args: None)
    monkeypatch.setattr(machine, "benchmark_lock", lambda: open(tmp_path / "lock", "a"))
    monkeypatch.setattr(ollama, "capabilities", lambda name: [])
    monkeypatch.setattr(ollama, "weights_file", lambda name: "/none")
    monkeypatch.setattr(ollama, "unload", unloaded.append)

    def broken(*args):
        raise machine.NotEnoughMemory("low")
    monkeypatch.setattr(run, "run_task", broken)
    with pytest.raises(machine.NotEnoughMemory):
        run.run_model("m", ["facts"], 0)
    assert unloaded == ["m"]


# --- Storage and report ---

def test_a_row_cut_by_a_crash_is_ignored(tmp_path):
    path = str(tmp_path / "rows.jsonl")
    run.append_row(path, {"task": "facts", "id": "a"})
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"task": "fa')
    assert run.read_rows(path) == [{"task": "facts", "id": "a"}]


def test_report_prints_numbers_and_no_text():
    rows = [
        {"task": "judge", "id": "1", "lang": "it", "seconds": 2, "valid": True, "label": "update",
         "answer": "incompatible", "raw": "SECRET"},
        {"task": "judge", "id": "2", "lang": "en", "seconds": 4, "valid": True, "label": "unrelated",
         "answer": "incompatible", "raw": "SECRET"},
        {"task": "judge", "peak_mb": 900},
    ]
    text = report.table("judge", {"model": rows})
    assert "| model | 2 | 50% | 100% / 0% / – | 1/1 | 1/1 |" in text
    assert "900" in text and "SECRET" not in text
    assert report.table("facts", {"model": rows}) == ""


def test_media_are_drawn(tmp_path):
    if not Path(media.FONT).exists():
        pytest.skip("the DejaVu font is not installed")
    cases = {**run.load_cases("media"), "speech": []}
    media.build(cases, str(tmp_path), None)
    assert (tmp_path / "p-it-scan.png").stat().st_size > 0
    assert (tmp_path / "s-table.png").stat().st_size > 0


def test_a_model_that_keeps_growing_is_unloaded(monkeypatch):
    unloaded = []
    running = {7}
    monkeypatch.setattr(machine, "pids_running", lambda text: set(running))
    monkeypatch.setattr(ollama, "unload", lambda name: (unloaded.append(name), running.clear()))
    monkeypatch.setattr(machine, "process_mb", lambda pid: 3000 + run.GROWTH_MB)
    run.unload_if_grown("m", "weights", 3000)
    assert unloaded == []
    monkeypatch.setattr(machine, "process_mb", lambda pid: 3001 + run.GROWTH_MB)
    run.unload_if_grown("m", "weights", 3000)
    assert unloaded == ["m"]
