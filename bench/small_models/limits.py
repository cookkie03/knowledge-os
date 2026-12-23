"""Tries the memory limits of the night shift (ADR 13, point 9) with a real model.

    python -m bench.small_models.limits --model NAME --check growth      # no unloading between questions
    python -m bench.small_models.limits --model NAME --check bounded     # the limits of the product
    python -m bench.small_models.limits --model NAME --check reload      # time to load the model again
    python -m bench.small_models.limits --model NAME --check interrupt   # stop a question midway

The questions are those of the classifier and of the fact extraction step, on
the synthetic cases. The numbers are printed as JSON lines, without any text.
"""

import argparse
import json
import os
import time

from knowledge_os import classifier, extraction
from knowledge_os.background import MB, MemoryWatch, available_memory
from knowledge_os.llm import BadAnswer, OllamaModel
from knowledge_os.nightshift import Shift, ShiftOver

from . import machine, ollama
from .run import RESULTS, load_cases, memory_of

LONG_PROMPT = "List the numbers from one to one thousand, in words, separated by commas."
LONG_ANSWER = {"type": "object", "required": ["text"],
               "properties": {"text": {"type": "string", "maxLength": 100000}}}


class EnoughQuestions(Exception):
    """The number of questions asked for has been reached."""


# Processor time used so far by some processes, in seconds. A process that is
# still generating uses several seconds of it for each second that passes.
def cpu_seconds(pids):
    ticks = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        ticks += int(fields[11]) + int(fields[12])
    return ticks / os.sysconf("SC_CLK_TCK")


class RecordingModel(OllamaModel):
    """The provider of the product, which also prints one row for each question."""

    def __init__(self, name, weights, limit):
        super().__init__(ollama.URL, name, options=ollama.options(4096, 300))
        self.weights = weights
        self.limit = limit
        self.asked = 0
        self.process = set()
        self.ended = time.monotonic()

    # `pause` is the time since the previous answer: the rest, the wait for
    # room and, before a reload, the unloading.
    def ask(self, prompt, schema, timeout):
        if self.asked == self.limit:
            raise EnoughQuestions()
        self.asked += 1
        started = time.monotonic()
        pause = started - self.ended
        try:
            return super().ask(prompt, schema, timeout)
        finally:
            self.ended = time.monotonic()
            process = machine.pids_running(self.weights)
            print(json.dumps({"question": self.asked, "seconds": round(self.ended - started, 2),
                              "pause": round(pause, 2), "loaded": process != self.process,
                              "memory_mb": memory_of(self.weights),
                              "available_mb": machine.available_mb()}), flush=True)
            self.process = process


# Ask the questions of the product until the model has answered enough of them.
def ask_questions(shift):
    try:
        while True:
            for case in load_cases("conflicts")["cases"]:
                try:
                    classifier.judge(shift, {"text": case["older"]}, {"text": case["newer"]})
                except BadAnswer:
                    pass
            for case in load_cases("facts")["cases"]:
                session = "\n".join("**" + line.replace(":", ":**", 1) for line in case["lines"])
                for passage in extraction.user_passages(session):
                    try:
                        extraction.candidates(shift, passage, {"discarded": 0})
                    except BadAnswer:
                        pass
    except EnoughQuestions:
        return


# Ask many questions. With `bounded`, the model is unloaded as the product does.
# Without, only the first question waits for room, and the watch of the
# benchmark stops the run when memory runs short.
def check_questions(model, background, bounded):
    def may_continue():
        if bounded or model.asked == 0:
            return background.may_continue(model.name, ollama.URL)
        return ""
    shift = Shift(model, may_continue, 7200, 600, watch=background.watch)
    try:
        ask_questions(shift)
    except ShiftOver as over:
        print(json.dumps({"stopped": str(over)}), flush=True)
    finally:
        shift.close()


# Unload and load the model a few times. Its file stays in the page cache of
# the system when there is room, as between two groups of questions.
def check_reload(model, background, times=5):
    for _ in range(times):
        ollama.unload(model.name)
        while machine.pids_running(model.weights):
            time.sleep(0.2)
        machine.wait_for_room(background, model.name, ollama.URL, 600)
        started = time.monotonic()
        ollama.call("/api/generate", {"model": model.name, "keep_alive": "5m", "options": model.options})
        print(json.dumps({"load_seconds": round(time.monotonic() - started, 2),
                          "memory_mb": memory_of(model.weights)}), flush=True)


# Make memory look short a few seconds into a long answer. The threshold is
# above what is available, so the watch of the product acts without the machine
# being short of memory. Prints how soon the question ended and whether the
# model went on working.
def check_interrupt(model, background, delay=5):
    machine.wait_for_room(background, model.name, ollama.URL, 600)
    ollama.call("/api/generate", {"model": model.name, "keep_alive": "5m", "options": model.options})
    fired = []

    def watch(stop):
        def stop_and_note():
            fired.append(time.monotonic())
            stop()
        return MemoryWatch(stop_and_note, available_memory() + 100000 * MB, 100, interval=delay)
    long_model = OllamaModel(ollama.URL, model.name, options=ollama.options(4096, 3000))
    shift = Shift(long_model, lambda: "", 3600, 600, watch=watch)
    started = time.monotonic()
    try:
        shift.ask(LONG_PROMPT, LONG_ANSWER)
        reason = "the question was not interrupted"
    except ShiftOver as over:
        reason = str(over)
    ended = time.monotonic()
    pids = machine.pids_running(model.weights)
    time.sleep(1)
    before = cpu_seconds(pids)
    time.sleep(3)
    busy = (cpu_seconds(pids) - before) / 3
    unloading = time.monotonic()
    shift.close()
    while machine.pids_running(model.weights) and time.monotonic() - unloading < 60:
        time.sleep(0.1)
    print(json.dumps({"reason": reason, "asked_for_seconds": round(ended - started, 2),
                      "seconds_to_stop": round(ended - fired[0], 3) if fired else None,
                      "cores_busy_afterwards": round(busy, 2),
                      "seconds_to_unload": round(time.monotonic() - unloading, 2),
                      "still_loaded": bool(machine.pids_running(model.weights))}), flush=True)


# Command line entry point.
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="name of an installed Ollama model")
    parser.add_argument("--check", required=True, choices=("growth", "bounded", "reload", "interrupt"))
    parser.add_argument("--questions", type=int, default=60)
    parser.add_argument("--patience", type=int, default=3600, help="seconds to wait for free memory")
    args = parser.parse_args()
    weights = ollama.weights_file(args.model)
    background = machine.background_check(args.model, os.path.join(RESULTS, "locks"))
    model = RecordingModel(args.model, weights, args.questions)
    with machine.benchmark_lock():
        machine.wait_for_room(background, args.model, ollama.URL, args.patience)
        try:
            with machine.MemoryWatch(lambda: machine.pids_running(weights)) as watch:
                if args.check == "reload":
                    check_reload(model, background)
                elif args.check == "interrupt":
                    check_interrupt(model, background)
                else:
                    check_questions(model, background, args.check == "bounded")
        finally:
            ollama.unload(args.model)
            background.close()
    print(json.dumps({"check": args.check, "peak_mb": watch.peak_mb}), flush=True)


if __name__ == "__main__":
    main()
