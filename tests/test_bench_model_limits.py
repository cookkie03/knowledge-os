"""Offline tests of the check of the memory limits. No model is called."""

import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

# `bench` is not installed with the package; it is imported from the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.small_models import limits, machine  # noqa: E402

from knowledge_os.llm import OllamaModel  # noqa: E402


class FakeBackground:
    """Counts the checks before a question; `reasons` are given in order, then ""."""

    def __init__(self, reasons=()):
        self.checks = 0
        self.reasons = list(reasons)

    def may_continue(self, model, url):
        self.checks += 1
        return self.reasons.pop(0) if self.reasons else ""

    def watch(self, stop):
        class Watch(nullcontext):
            reason = ""
        return Watch()


# Answer every question with values its schema allows, without Ollama.
@pytest.fixture
def no_model(monkeypatch):
    def answer(self, prompt, schema, timeout):
        reply = {}
        for name, field in schema["properties"].items():
            if "enum" in field:
                reply[name] = field["enum"][0]
            else:
                reply[name] = [] if field["type"] == "array" else "text"
        return reply
    monkeypatch.setattr(OllamaModel, "ask", answer)
    monkeypatch.setattr(OllamaModel, "close", lambda self: None)
    monkeypatch.setattr(machine, "pids_running", lambda text: set())


@pytest.mark.parametrize("bounded, checks", [(True, 71), (False, 1)])
def test_growth_is_measured_without_the_checks_of_the_product(no_model, capsys, bounded, checks):
    background = FakeBackground()
    limits.check_questions(limits.RecordingModel("m", "/none", 70), background, bounded)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["question"] for row in rows] == list(range(1, 71))
    # The question after the last one is checked, but not asked.
    assert background.checks == checks


def test_a_refused_question_ends_the_check(no_model, capsys):
    limits.check_questions(limits.RecordingModel("m", "/none", 70), FakeBackground(["", "memory too low"]), True)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 2 and rows[1] == {"stopped": "memory too low"}


def test_cpu_time_of_a_process():
    sum(range(3000000))
    assert limits.cpu_seconds({os.getpid()}) > 0
    assert limits.cpu_seconds({2 ** 30}) == 0
