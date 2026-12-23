"""Facts proposed from new transcripts, against a fake model. All sessions are synthetic."""

import json
import re

import pytest

from knowledge_os import cli, dreaming, extraction, llm, memory, retain, review
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.nightshift import Shift
from knowledge_os.store import documents, proposals

TEA = "Preferisco sempre il tè verde la mattina."
STATEMENT = "L'utente preferisce il tè verde la mattina."


class FakeModel:
    """Finds the sentences of `known` ({sentence: statement}) and answers the check with `check`."""

    name = "fake-small"

    def __init__(self, known=None, check="yes", fail=None):
        self.known = {TEA: STATEMENT} if known is None else known
        self.check = check
        self.fail = fail
        self.passages = []

    def ask(self, prompt, schema, timeout):
        if self.fail is not None:
            raise self.fail
        if schema is extraction.EXTRACT:
            passage = json.loads(re.search(r'^Text: (".*")$', prompt, re.MULTILINE).group(1))
            self.passages.append(passage)
            found = [{"quote": quote, "statement": text} for quote, text in self.known.items() if quote in passage]
            return llm.parse_answer(json.dumps({"facts": found}), schema)
        return {"answer": self.check}

    def close(self):
        pass


@pytest.fixture
def rt(runtime):
    runtime["config"]["llm"].update(enabled=True, facts=True, model="fake-small")
    retain.skip(runtime["db"], extraction.POSITION)
    return runtime


def _session(rt, name, *messages, kind="transcript", cwd="/work/alpha"):
    parts = [f"# alpha: {name}"]
    for index, text in enumerate(messages):
        parts.append(f"**{'Assistant' if index % 2 else 'User'}:** {text}")
    doc = {"uri": f"claude-code:{name}", "title": f"alpha: {name}", "kind": kind, "text": "\n\n".join(parts),
           "updated_at": "2026-12-01T10:00:00+00:00", "meta": {"cwd": cwd}}
    index_document(rt["db"], rt["embedder"], rt["config"], "sessions", doc, name + str(len(messages)))


def _dream(rt, model, may_continue=lambda: ""):
    return dreaming.dream(rt["db"], rt["config"], rt["embedder"].dimensions, may_continue=may_continue, model=model)


def test_only_the_words_of_the_user_are_read():
    text = ("end of an unknown message that goes on for a while\n\n**User:** Uso sempre uv al posto di pip.\n\n"
            "```\npasted code\n```\n\n<pasted_content>\nUse npm always.\n</pasted_content>\n\n> a quotation\n\nE i test con pytest.\n\n"
            "**Assistant:** Va bene, prefer npm.\n\n**User:** ok")
    assert extraction.user_passages(text) == ["Uso sempre uv al posto di pip.\nE i test con pytest.\nok"]
    assert extraction.user_passages("**User:** ok") == []
    long = extraction.user_passages("**User:** " + "parola " * 600)
    assert len(long) > 1 and max(len(passage) for passage in long) <= extraction.MAX_PASSAGE_CHARS


def test_a_statement_becomes_a_proposal_with_its_source_and_not_a_fact(rt):
    _session(rt, "one", TEA + " Puoi riavviare il server?", "Fatto.")
    report = _dream(rt, FakeModel())
    [proposal] = proposals.select(rt["db"])
    assert proposal["kind"] == "new-fact" and proposal["payload"] == {
        "text": STATEMENT, "project": "/work/alpha", "category": "general"}
    assert proposal["confidence"] == 1.0 and proposal["model"] == "fake-small"
    [source] = proposal["evidence"]
    assert source["quote"] == TEA and source["uri"] == "claude-code:one"
    assert TEA in documents.get_document(rt["db"], source["document_id"])["text"]
    assert report["model"]["facts"]["proposed"] == [proposal["id"]]
    assert report["review"][0]["facts"] == []
    assert memory.list_facts(rt["db"]) == [] and memory.recall(rt["db"], rt["embedder"], "tè verde") == []


@pytest.mark.parametrize("model, discarded", [
    (FakeModel(check="no"), 1), (FakeModel({"mai scritto dall'utente": "Una cosa inventata."}), 0),
])
def test_unsupported_statements_are_dropped(rt, model, discarded):
    _session(rt, "one", TEA, "Va bene.")
    assert _dream(rt, model)["model"]["facts"]["discarded"] == discarded
    assert proposals.select(rt["db"]) == []


def test_an_invented_quotation_is_dropped():
    class Inventing(FakeModel):
        def ask(self, prompt, schema, timeout):
            return {"facts": [{"quote": "never written", "statement": "Something made up."}]}

    outcome = {"discarded": 0}
    assert extraction.candidates(Shift(Inventing(), lambda: "", 60, 5), TEA, outcome) == []
    assert outcome["discarded"] == 1


def test_a_doubt_lowers_the_confidence(rt):
    _session(rt, "one", TEA, "Va bene.")
    _dream(rt, FakeModel(check="unsure"))
    assert proposals.select(rt["db"])[0]["confidence"] == 0.5


def test_the_same_statement_in_two_sessions_is_one_proposal_with_both_sources(rt):
    _session(rt, "one", TEA + " Prima domanda.", "Va bene.")
    _dream(rt, FakeModel())
    _session(rt, "two", TEA + " Seconda domanda.", "Va bene.")
    report = _dream(rt, FakeModel())
    [proposal] = proposals.select(rt["db"])
    assert report["model"]["facts"]["reinforced"] == [proposal["id"]]
    assert [entry["uri"] for entry in proposal["evidence"]] == ["claude-code:one", "claude-code:two"]


def test_only_new_transcripts_are_read_and_nothing_twice(runtime):
    _session(runtime, "before", TEA, "Va bene.")
    _dream(runtime, FakeModel())  # still off
    runtime["config"]["llm"].update(enabled=True, facts=True, model="fake-small")
    _session(runtime, "note", "Una nota che non è una sessione di lavoro.", kind="note")
    model = FakeModel()
    _dream(runtime, model)
    assert model.passages == []
    _session(runtime, "after", "Il lavoro nuovo comincia da questa sessione.", "Va bene.")
    _dream(runtime, model)
    _dream(runtime, model)
    assert model.passages == ["Il lavoro nuovo comincia da questa sessione."]


def test_work_stops_at_a_limit_and_resumes(rt):
    for name in ("one", "two", "three"):
        _session(rt, name, f"Questa è la sessione di prova numero {name}.", "Va bene.")
    allowed = iter(["", "low memory"])
    first = FakeModel()
    report = _dream(rt, first, lambda: next(allowed))
    assert report["model"]["status"] == "stopped" and report["model"]["facts"]["read"] == 1
    second = FakeModel()
    assert _dream(rt, second)["model"]["facts"]["read"] == 2
    assert len(set(first.passages + second.passages)) == 3


def test_a_bad_answer_skips_the_passage_and_an_absent_model_does_not(rt):
    _session(rt, "one", TEA, "Va bene.")
    report = _dream(rt, FakeModel(fail=llm.ModelUnavailable("not running")))
    assert report["status"] == "ok" and report["model"]["facts"]["read"] == 0
    report = _dream(rt, FakeModel(fail=llm.BadAnswer("the answer is not JSON")))
    assert (report["model"]["facts"]["read"], report["model"]["facts"]["failed"]) == (1, 1)


def test_conflicts_come_before_facts(rt, monkeypatch):
    rt["config"]["llm"]["conflicts"] = True
    order = []
    monkeypatch.setattr(dreaming.classifier, "run", lambda *args: order.append("conflicts") or {"stopped": ""})
    monkeypatch.setattr(dreaming.extraction, "run", lambda *args: order.append("facts") or {"stopped": ""})
    _dream(rt, FakeModel())
    assert order == ["conflicts", "facts"]


def test_accepting_stores_a_confirmed_fact_that_leads_back_to_its_source(rt):
    db = rt["db"]
    _session(rt, "one", TEA, "Va bene.")
    _dream(rt, FakeModel())
    proposal = proposals.select(db)[0]
    with pytest.raises(review.ReviewError, match="embedder"):
        review.accept(db, proposal["id"])
    with pytest.raises(review.ReviewError, match="does not apply"):
        review.accept(db, proposal["id"], "supersede", embedder=rt["embedder"], config=rt["config"])
    done = review.accept(db, proposal["id"], "remember-in-project", embedder=rt["embedder"], config=rt["config"])
    fact = done["older"]
    assert (fact["text"], fact["status"], fact["scope"]) == (STATEMENT, "active", "/work/alpha")
    assert memory.history(db, fact["id"])[-1]["detail"] == f"from proposal {proposal['id']}"
    # The same words in a later session are not proposed again.
    _session(rt, "two", TEA + " Altra domanda.", "Va bene.")
    _dream(rt, FakeModel())
    assert proposals.select(db) == []


def test_an_accepted_fact_is_compared_with_the_others(rt):
    db = rt["db"]
    memory.remember(db, rt["embedder"], rt["config"], "The API port is 8080")
    said = "From now on the API port is 9090 for everyone."
    _session(rt, "one", said, "Done.")
    _dream(rt, FakeModel({said: "The API port is 9090"}))
    proposal = proposals.select(db)[0]
    review.accept(db, proposal["id"], embedder=rt["embedder"], config=rt["config"])
    assert proposals.select(db)[0]["kind"] == "contradiction"


def test_review_command_shows_the_quotation(rt, capsys):
    _session(rt, "one", TEA, "Va bene.")
    _dream(rt, FakeModel())
    assert cli.main(["review"]) == 0
    shown = capsys.readouterr().out
    assert STATEMENT in shown and TEA in shown and "kos show 1" in shown
    assert cli.main(["review", "accept", "1"]) == 0
    assert "accepted" in capsys.readouterr().out


@pytest.mark.parametrize("options, scope", [
    ([], "global"), (["--resolution", "remember-in-project"], "/work/alpha"),
])
def test_the_command_accepts_a_new_fact(rt, capsys, options, scope):
    _session(rt, "one", TEA, "Va bene.")
    _dream(rt, FakeModel())
    assert cli.main(["review", "accept", "1", *options]) == 0
    capsys.readouterr()
    [fact] = memory.list_facts(rt["db"])
    assert (fact["text"], fact["scope"]) == (STATEMENT, scope)


def test_the_project_option_is_refused_where_it_does_not_apply(rt, capsys):
    _session(rt, "one", TEA, "Va bene.", cwd=None)
    _dream(rt, FakeModel())
    command = ["review", "accept", "1", "--resolution", "remember-in-project"]
    assert cli.main(command) == 1
    assert "without a project folder" in capsys.readouterr().err
    memory.remember(rt["db"], rt["embedder"], rt["config"], "The API port is 8080")
    memory.remember(rt["db"], rt["embedder"], rt["config"], "The API port is 9090")
    command[2] = "2"
    assert cli.main(command) == 1
    assert "does not apply" in capsys.readouterr().err
    assert len(proposals.select(rt["db"])) == 2


@pytest.mark.parametrize("statement, kept", [
    ("L'utente beve sempre il tè verde.", 0),
    ("The user always drinks green tea.", 1),
    ("Tè verde: abitudine quotidiana.", 1),  # unclear language: left to the reviewer
])
def test_a_translated_statement_is_dropped(rt, statement, kept):
    said = "I always drink green tea in the morning, and that is not going to change."
    _session(rt, "one", said, "Noted.")
    report = _dream(rt, FakeModel({said: statement}))
    assert len(proposals.select(rt["db"])) == kept
    assert report["model"]["facts"]["discarded"] == 1 - kept
