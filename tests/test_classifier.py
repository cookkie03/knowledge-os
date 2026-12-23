"""The optional conflict classifier, against a fake model: no network, synthetic facts in English and Italian."""

import http.server
import json
import re
import threading

import pytest

from knowledge_os import classifier, dreaming, llm, memory
from knowledge_os.config import ConfigError, load_config
from knowledge_os.nightshift import Shift, ShiftOver
from knowledge_os.store import facts, proposals


class FakeModel:
    """Answers from a table of {(text, text): relation}, in either order; anything else is "compatible"."""

    name = "fake-small"

    def __init__(self, relations=None, same_thing="yes", fail=None):
        self.relations = relations or {}
        self.same_thing = same_thing
        self.fail = fail
        self.asked = []
        self.closed = 0

    def ask(self, prompt, schema, timeout):
        texts = [json.loads(found) for found in re.findall(r'^Statement \d: (".*")$', prompt, re.MULTILINE)]
        self.asked.append(tuple(texts))
        if self.fail is not None:
            raise self.fail
        if schema is classifier.SAME_THING:
            answer = {"answer": self.same_thing}
        else:
            relation = self.relations.get(tuple(texts)) or self.relations.get(tuple(reversed(texts)), "compatible")
            answer = {"words_1": texts[0], "words_2": texts[1], "answer": relation}
        return llm.parse_answer(json.dumps(answer), schema)

    def close(self):
        self.closed += 1


@pytest.fixture
def rt(runtime):
    runtime["config"]["llm"].update(enabled=True, conflicts=True, model="fake-small", conflict_similarity=0.5)
    # Facts stored from here on arrive after the classifier was turned on.
    classifier.skip(runtime["db"])
    return runtime


def _remember(rt, text, **options):
    return memory.remember(rt["db"], rt["embedder"], rt["config"], text, **options)["fact"]


def _dream(rt, model, may_continue=lambda: ""):
    return dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions, may_continue=may_continue, model=model)


COFFEE = "L'ufficio compra caffè in grani ogni mese"
PODS = "L'ufficio compra caffè in cialde ogni mese"


def test_a_missed_contradiction_becomes_a_proposal_and_changes_no_fact(rt, monkeypatch):
    rt["config"]["memory"]["near_duplicate"] = 0.99  # out of reach of the rules
    first, second = _remember(rt, COFFEE), _remember(rt, PODS)
    assert proposals.select(rt["db"]) == []
    model = FakeModel({(COFFEE, PODS): "incompatible"})
    report = _dream(rt, model)
    [proposal] = proposals.select(rt["db"])
    assert (proposal["kind"], proposal["model"], proposal["process"]) == ("contradiction", "fake-small", "classifier-2")
    assert (proposal["fact_id"], proposal["other_id"]) == (first["id"], second["id"]) and proposal["evidence"]
    assert report["model"]["conflicts"]["proposed"] == [proposal["id"]]
    assert {fact["status"] for fact in memory.list_facts(rt["db"])} == {"active"}
    assert model.closed == 1
    assert len(model.asked) == 3, "one pair: same thing, then the relation in both orders"
    again = FakeModel()
    _dream(rt, again)
    assert again.asked == [] and again.closed == 0, "nothing is asked twice"


def test_a_pair_found_by_the_model_never_supersedes_by_itself(rt):
    rt["config"]["memory"]["near_duplicate"] = 0.99
    old = _remember(rt, COFFEE)
    rt["db"].execute("UPDATE facts SET created_at = '2026-01-10T08:00:00+00:00' WHERE id = ?", (old["id"],))
    dated = PODS + " dal 2026-05-01"
    _remember(rt, dated)
    _dream(rt, FakeModel({(COFFEE, dated): "incompatible"}))
    [proposal] = proposals.select(rt["db"])
    assert proposal["kind"] == "update"
    _dream(rt, FakeModel())
    assert facts.get(rt["db"], old["id"])["status"] == "active"


@pytest.mark.parametrize("same_thing, relation, suggestion", [
    ("no", "incompatible", "keep-both"), ("yes", "compatible", "keep-both"), ("yes", "same", "duplicate"),
    ("yes", "incompatible", ""), ("yes", "unsure", "")])
def test_a_second_opinion_changes_only_the_suggestion(rt, same_thing, relation, suggestion):
    old, new = "The API port is 8080", "The API port is 9090"
    first = _remember(rt, old)
    _remember(rt, new)
    _dream(rt, FakeModel({(old, new): relation}, same_thing))
    [proposal] = proposals.select(rt["db"])
    assert proposal["resolution"] == suggestion and proposal["kind"] == "contradiction"
    assert proposal["payload"]["rule_resolution"] == "" and proposal["payload"]["opinion"]
    assert memory.recall(rt["db"], rt["embedder"], "API port", k=5)[0]["contested"]
    assert facts.get(rt["db"], first["id"])["status"] == "active"


def test_answers_that_depend_on_the_order_count_as_unsure():
    class ByPosition(FakeModel):
        def ask(self, prompt, schema, timeout):
            answer = super().ask(prompt, schema, timeout)
            if "words_1" in answer:
                answer["answer"] = "incompatible" if self.asked[-1][0] == "a b" else "same"
            return answer

    shift = Shift(ByPosition(), lambda: "", 60, 5)
    assert classifier.judge(shift, {"text": "a b"}, {"text": "a c"}) == "unsure"


def test_invalid_answers_leave_the_result_of_the_rules(rt):
    _remember(rt, "The API port is 8080")
    _remember(rt, "The API port is 9090")
    before = proposals.select(rt["db"])
    report = _dream(rt, FakeModel(fail=llm.BadAnswer("the answer is not JSON")))
    assert report["status"] == "ok" and report["model"]["conflicts"]["failed"] == 1
    assert proposals.select(rt["db"]) == before
    invented = {"words_1": "not in the text", "words_2": "c", "answer": "same"}

    class Inventing(FakeModel):
        def ask(self, prompt, schema, timeout):
            return {"answer": "yes"} if schema is classifier.SAME_THING else invented

    with pytest.raises(llm.BadAnswer, match="quotation"):
        classifier.judge(Shift(Inventing(), lambda: "", 60, 5), {"text": "a b"}, {"text": "a c"})


def test_an_unavailable_model_keeps_the_work_for_another_night(rt):
    _remember(rt, "The API port is 8080")
    _remember(rt, "The API port is 9090")
    report = _dream(rt, FakeModel(fail=llm.ModelUnavailable("not running")))
    assert report["status"] == "ok" and report["model"]["status"] == "stopped"
    assert report["model"]["conflicts"]["stopped"] == "not running"
    report = _dream(rt, FakeModel())
    assert report["model"]["conflicts"]["judged"] == [1]


def test_the_work_stops_between_questions_and_resumes(rt):
    rt["config"]["memory"]["near_duplicate"] = 0.999
    texts = [f"L'ufficio compra caffè in grani ogni mese per la sede {name}" for name in ("nord", "sud", "est")]
    for text in texts:
        _remember(rt, text)
    allowed = iter(["", "", "", "low memory"])
    first = FakeModel()
    report = _dream(rt, first, lambda: next(allowed))
    assert report["model"]["conflicts"]["stopped"] == "low memory" and len(first.asked) == 3
    second = FakeModel()
    _dream(rt, second)
    pairs = {frozenset(pair) for pair in first.asked + second.asked}
    assert len(pairs) == 3
    assert not {frozenset(pair) for pair in first.asked} & {frozenset(pair) for pair in second.asked}


def test_off_by_default_and_no_backfill(runtime):
    assert not llm.enabled(runtime["config"], "conflicts")
    _remember(runtime, "The API port is 8080")
    _remember(runtime, "The API port is 9090")
    model = FakeModel()
    assert _dream(runtime, model)["model"] == {"status": "off"}
    runtime["config"]["llm"].update(enabled=True, conflicts=True, model="fake-small")
    _dream(runtime, model)
    assert model.asked == [], "facts from before it was turned on are left alone"
    _remember(runtime, "The API port is 7070")
    _dream(runtime, model)
    assert model.asked


def test_no_model_is_used_without_a_resource_check(rt):
    model = FakeModel()
    _remember(rt, "The API port is 8080")
    _remember(rt, "The API port is 9090")
    assert _dream(rt, model, may_continue=None)["model"]["status"] == "skipped"
    assert model.asked == []


def test_a_question_stopped_by_memory_is_asked_again_the_next_night(rt):
    rt["config"]["memory"]["near_duplicate"] = 0.99
    _remember(rt, COFFEE)
    _remember(rt, PODS)

    # Memory runs short during the first question.
    class Watch:
        reason = ""

        def __init__(self, stop):
            self.stop = stop

        def __enter__(self):
            self.reason = "memory ran short during a question"
            self.stop()
            return self

        def __exit__(self, *exc_info):
            return None

    class Cancelled(FakeModel):
        def cancel(self):
            self.fail = llm.ModelUnavailable("connection closed")

    class ByAnswer(FakeModel):
        def cancel(self):
            pass

    model = Cancelled({(COFFEE, PODS): "incompatible"})
    report = dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions, may_continue=lambda: "", model=model,
                            watch=Watch)
    assert report["status"] == "ok" and report["model"]["status"] == "stopped"
    assert report["model"]["conflicts"]["stopped"] == "memory ran short during a question"
    assert model.closed == 1 and proposals.select(rt["db"]) == []
    # An answer that arrived all the same is kept, and nothing more is asked.
    late = Shift(ByAnswer(), lambda: "", 60, 5, watch=Watch)
    assert late.ask("question", classifier.SAME_THING) == {"answer": "yes"}
    with pytest.raises(ShiftOver, match="memory ran short"):
        late.ask("question", classifier.SAME_THING)
    model = FakeModel({(COFFEE, PODS): "incompatible"})
    assert _dream(rt, model)["model"]["status"] == "ok"
    assert len(proposals.select(rt["db"])) == 1


def test_a_night_that_ended_does_not_wait_for_room_again():
    checks = []

    def may_continue():
        checks.append(True)
        return "memory too low"

    shift = Shift(FakeModel(), may_continue, 60, 5)
    for _task in range(2):
        with pytest.raises(ShiftOver, match="memory too low"):
            shift.ask("question", classifier.SAME_THING)
    assert len(checks) == 1


def test_the_shift_respects_its_time_budget():
    now = [0]
    shift = Shift(FakeModel(), lambda: "", 60, 5, clock=lambda: now[0])
    prompt = 'Statement 1: "a"\nStatement 2: "b"'
    shift.ask(prompt, classifier.SAME_THING)
    now[0] = 61
    with pytest.raises(ShiftOver, match="time budget"):
        shift.ask(prompt, classifier.SAME_THING)


@pytest.mark.parametrize("text", ["", "[1]", '{"answer": "maybe"}', '{"answer": true}', "{}",
                                  '{"answer": "yes", "more": "x"}'])
def test_answers_are_checked_against_the_schema(text):
    with pytest.raises(llm.BadAnswer):
        llm.parse_answer(text, classifier.SAME_THING)


# A local HTTP server standing in for Ollama.
@pytest.fixture
def ollama():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            self.server.requests.append((self.path, json.loads(self.rfile.read(size))))
            status, body = self.server.reply
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_ollama_provider(ollama):
    model = llm.OllamaModel(f"http://127.0.0.1:{ollama.server_port}", "small", options={"num_ctx": 2048})
    ollama.reply = (200, json.dumps({"message": {"content": '{"answer": "no"}'}}).encode())
    assert model.ask("question", classifier.SAME_THING, 5) == {"answer": "no"}
    path, sent = ollama.requests[0]
    assert path == "/api/chat" and sent["format"] == classifier.SAME_THING and sent["think"] is False
    assert sent["options"] == {"temperature": 0, "num_ctx": 2048}
    ollama.reply = (200, b"not json")
    with pytest.raises(llm.BadAnswer):
        model.ask("question", classifier.SAME_THING, 5)
    ollama.reply = (404, b"model not found")
    with pytest.raises(llm.ModelUnavailable, match="404"):
        model.ask("question", classifier.SAME_THING, 5)
    model.close()
    assert ollama.requests[-1] == ("/api/generate", {"model": "small", "keep_alive": 0})
    with pytest.raises(llm.ModelUnavailable):
        llm.OllamaModel("http://127.0.0.1:1", "small").ask("question", classifier.SAME_THING, 5)
    for address in ("localhost:11434", "http://127.0.0.1:port"):
        with pytest.raises(llm.ModelUnavailable, match="wrong address"):
            llm.OllamaModel(address, "small").ask("question", classifier.SAME_THING, 5)


def test_a_question_can_be_cancelled_while_it_waits_for_the_answer(ollama):
    release = threading.Event()
    arrived = threading.Event()

    class Slow(list):
        def append(self, item):
            super().append(item)
            arrived.set()
            release.wait(10)

    ollama.requests = Slow()
    ollama.reply = (200, b"{}")
    model = llm.OllamaModel(f"http://127.0.0.1:{ollama.server_port}", "small")
    failures = []

    def ask():
        try:
            model.ask("question", classifier.SAME_THING, 60)
        except llm.ModelUnavailable as error:
            failures.append(error)

    thread = threading.Thread(target=ask)
    thread.start()
    assert arrived.wait(10)
    model.cancel()
    thread.join(5)
    assert not thread.is_alive() and len(failures) == 1
    release.set()
    # Later questions are refused, but the model can still be unloaded.
    with pytest.raises(llm.ModelUnavailable, match="cancelled"):
        model.ask("question", classifier.SAME_THING, 5)
    model.close()
    assert ollama.requests[-1][0] == "/api/generate"


@pytest.mark.parametrize("line", ['enabled = true', 'enabled = "yes"', 'timeout = 0', 'conflict_similarity = 2',
                                  'options = 3', 'model = 4'])
def test_a_wrong_llm_table_is_refused(tmp_path, line):
    path = tmp_path / "config.toml"
    path.write_text("[llm]\n" + line + "\n")
    with pytest.raises(ConfigError, match="llm"):
        load_config(path)


def test_the_first_question_says_that_values_may_differ():
    prompt = classifier._same_thing_prompt({"text": COFFEE}, {"text": PODS})
    assert "even if the values differ" in prompt and COFFEE in prompt and PODS in prompt
