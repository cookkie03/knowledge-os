"""Runs one local model on the synthetic tasks and stores one row per case.

    python -m bench.small_models.run --media                    # draw and record the inputs once
    python -m bench.small_models.run --model qwen3.5:4b --tasks facts,conflicts,entities
    python -m bench.small_models.run --whisper base --python /usr/bin/python3

Rows go to bench/results/small_models/ (not committed); `report` turns them
into aggregate numbers. A run that stops can be started again: cases already
stored are skipped. The model is unloaded at the end, whatever happens.
"""

import argparse
import json
import os
import subprocess
import time

from knowledge_os import classifier, extraction
from knowledge_os.llm import BadAnswer, OllamaModel

from . import machine, media, ollama, scoring, tasks

HERE = os.path.dirname(os.path.abspath(__file__))
# Growth of a loaded model that leads to unloading it, in MB.
GROWTH_MB = 1000
RESULTS = os.path.join(os.path.dirname(HERE), "results", "small_models")
MEDIA = os.path.join(RESULTS, "media")


# Load one of the committed case files.
def load_cases(name):
    with open(os.path.join(HERE, "cases", name + ".json"), encoding="utf-8") as handle:
        return json.load(handle)


# --- One function per task. Each takes the model (a dict with its name and
# whether it can reason) and a case, and returns the fields to store. ---

# Ask a generative model through the provider Knowledge OS uses, so that the
# numbers apply to it. An unusable answer is returned as None with the reason.
def ask(model, prompt, schema, num_predict=700):
    provider = OllamaModel(ollama.URL, model["name"], options=ollama.options(4096, num_predict))
    try:
        return provider.ask(prompt, schema, 1800), ""
    except BadAnswer as error:
        return None, str(error)


# Score extracted facts. A fact whose quotation is not in the passage is
# dropped, as a job must do to keep the link to its source.
def score_answer(facts, case):
    kept = []
    invented = 0
    for fact in facts:
        line = tasks.line_of(fact["quote"], case["lines"])
        if line is None:
            invented += 1
        else:
            kept.append({"line": line, "statement": fact["statement"]})
    return {"invented": invented, **scoring.score_facts(kept, case["facts"])}


# Generate facts from a passage.
def run_facts(model, case):
    answer, error = ask(model, tasks.FACTS_PROMPT + tasks.numbered(case["lines"]), tasks.FACTS_SCHEMA)
    return {"valid": answer is not None, "raw": answer or error,
            **score_answer(answer["facts"] if answer else [], case)}


# The fact extraction step of Knowledge OS itself (issue #11): only what the
# user wrote is read, and every statement passes two checks.
def run_extraction(model, case):
    session = "\n".join("**" + line.replace(":", ":**", 1) for line in case["lines"])
    shift = DirectShift(model)
    outcome = {"discarded": 0}
    found, error = [], ""
    try:
        for passage in extraction.user_passages(session):
            found += extraction.candidates(shift, passage, outcome)
    except BadAnswer as bad:
        error = str(bad)
    facts = [{"quote": item["quote"], "statement": item["text"]} for item in found]
    return {"valid": not error, "raw": {"facts": facts}, "answers": shift.answers,
            "calls": shift.calls, "discarded": outcome["discarded"],
            **score_answer(facts, case)}


# Select the lines that hold a fact, without generating anything.
def run_gate(model, case):
    answers = ollama.decide(model["name"], tasks.numbered(case["lines"]), tasks.line_questions(case["lines"]))
    probabilities = {number: answers[f"line_{number}"]["noul"] for number in range(1, len(case["lines"]) + 1)}
    wanted = {gold["line"] for gold in case["facts"]}
    pairs = [(probability, number in wanted) for number, probability in probabilities.items()]
    return {"valid": True, "pairs": pairs, **scoring.score_lines(probabilities, case["facts"])}


class DirectShift:
    """Stands in for nightshift.Shift: the benchmark has its own memory checks and no time budget."""

    # Count the questions, because the classifier asks one to three per pair.
    def __init__(self, model):
        self.model = OllamaModel(ollama.URL, model["name"], options=ollama.options(4096, 300))
        self.calls = 0
        self.answers = []

    # Same contract as Shift.ask. Answers are kept to see which check rejects a fact.
    def ask(self, prompt, schema):
        self.calls += 1
        answer = self.model.ask(prompt, schema, 1800)
        self.answers.append(answer)
        return answer


# The classifier of Knowledge OS itself (issue #12) on a pair.
def run_judge(model, case):
    shift = DirectShift(model)
    try:
        verdict, error = classifier.judge(shift, {"text": case["older"]}, {"text": case["newer"]}), ""
    except BadAnswer as bad:
        verdict, error = None, str(bad)
    return {"valid": verdict is not None, "label": case["label"], "answer": verdict, "raw": error,
            "calls": shift.calls}


# The same decision with a decision model: same questions, both orders.
def run_judge_decision(model, case):
    def relation(first, second):
        state = {"statement_1": first, "statement_2": second}
        return ollama.decide(model["name"], state, tasks.judge_questions())
    forward = relation(case["older"], case["newer"])
    backward = relation(case["newer"], case["older"])
    if forward["same_thing"]["choice"] == "no":
        verdict = "different"
    elif forward["relation"]["choice"] != backward["relation"]["choice"]:
        verdict = "unsure"
    else:
        verdict = forward["relation"]["choice"]
    return {"valid": True, "label": case["label"], "answer": verdict, "raw": [forward, backward]}


# Classify a pair into the five classes with one generated word.
def run_conflicts(model, case):
    answer, error = ask(model, tasks.CONFLICT_PROMPT + tasks.pair_text(case), tasks.CONFLICT_SCHEMA, 40)
    return {"valid": answer is not None, "raw": error, "label": case["label"],
            "answer": answer["relation"] if answer else None}


# Classify a pair with one multiple-choice question.
def run_conflict_choice(model, case):
    answer = ollama.decide(model["name"], tasks.pair_text(case), tasks.relation_question())["relation"]
    return {"valid": True, "label": case["label"], "answer": answer["choice"],
            "probability": max(answer["probabilities"].values())}


# Classify a pair with simpler yes/no questions.
def run_conflict_steps(model, case):
    answers = ollama.decide(model["name"], tasks.pair_text(case), tasks.relation_steps())
    return {"valid": True, "label": case["label"], "answer": tasks.relation_from_steps(answers),
            "steps": {name: answer["noul"] for name, answer in answers.items()}}


# Generate entities and relations from a sentence.
def run_entities(model, case):
    answer, error = ask(model, tasks.ENTITIES_PROMPT + case["text"], tasks.ENTITIES_SCHEMA)
    found = answer or {"entities": [], "relations": []}
    return {"valid": answer is not None, "raw": answer or error,
            "entities": scoring.score_entities(found["entities"], case["entities"]),
            "relations": scoring.score_relations(found["relations"], case["relations"])}


# Read the text of a page.
def run_pages(model, case):
    prompt = "Text Recognition:" if model["name"].startswith("glm-ocr") else tasks.READ_PROMPT
    text, complete = ollama.chat(model["name"], prompt, files=[case["file"]], thinking=model["thinking"])
    expected = "\n".join(case["lines"])
    return {"valid": complete, "raw": text, "style": case["style"],
            "cer": scoring.character_error_rate(text, expected), "wer": scoring.word_error_rate(text, expected)}


# Describe a scene in Italian; scored by the words it must mention.
def run_scenes(model, case):
    text, complete = ollama.chat(model["name"], tasks.DESCRIBE_PROMPT, files=[case["file"]],
                                 thinking=model["thinking"])
    found = sum(scoring.mentions(text, [group]) for group in case["must"])
    return {"valid": complete, "raw": text, "hits": found, "expected": len(case["must"])}


# Tell which kind of image a file is.
def run_image_kind(model, case):
    answer = ollama.decide(model["name"], "An image from a document.", tasks.image_question(), [case["file"]])["kind"]
    return {"valid": True, "label": case["kind"], "answer": answer["choice"]}


# Transcribe a recording with a generative model that accepts audio.
def run_speech(model, case):
    text, complete = ollama.chat(model["name"], tasks.LISTEN_PROMPT, files=[case["file"]],
                                 thinking=model["thinking"])
    return {"valid": complete, "raw": text, "style": case["style"],
            "wer": scoring.word_error_rate(text, case["text"])}


# --- Case lists of the tasks that work on files. ---

# Every page in both styles.
def page_cases():
    cases = []
    for page in load_cases("media")["pages"]:
        for style in ("clean", "scan"):
            cases.append({**page, "id": f"{page['id']}-{style}", "style": style,
                          "file": os.path.join(MEDIA, f"{page['id']}-{style}.png")})
    return cases


# The four scenes.
def scene_cases():
    cases = []
    for scene in load_cases("media")["scenes"]:
        cases.append({**scene, "lang": "it", "file": os.path.join(MEDIA, scene["id"] + ".png")})
    return cases


# Scenes and pages together, for the image-kind question.
def image_cases():
    return scene_cases() + [{**case, "kind": "page"} for case in page_cases()]


# Every recording, clean and noisy.
def speech_cases():
    cases = []
    for item in load_cases("media")["speech"]:
        for style in ("clean", "noisy"):
            cases.append({**item, "id": f"{item['id']}-{style}", "style": style,
                          "file": os.path.join(MEDIA, f"{item['id']}-{style}.wav")})
    return cases


TASKS = {
    "facts": (run_facts, lambda: load_cases("facts")["cases"]),
    "extraction": (run_extraction, lambda: load_cases("facts")["cases"]),
    "gate": (run_gate, lambda: load_cases("facts")["cases"]),
    "judge": (run_judge, lambda: load_cases("conflicts")["cases"]),
    "judge_decision": (run_judge_decision, lambda: load_cases("conflicts")["cases"]),
    "conflicts": (run_conflicts, lambda: load_cases("conflicts")["cases"]),
    "conflict_choice": (run_conflict_choice, lambda: load_cases("conflicts")["cases"]),
    "conflict_steps": (run_conflict_steps, lambda: load_cases("conflicts")["cases"]),
    "entities": (run_entities, lambda: load_cases("entities")["cases"]),
    "pages": (run_pages, page_cases),
    "scenes": (run_scenes, scene_cases),
    "image_kind": (run_image_kind, image_cases),
    "speech": (run_speech, speech_cases),
}


# --- Storage. ---

# File that holds the rows of one model.
def rows_path(model_name):
    return os.path.join(RESULTS, model_name.replace(":", "_").replace("/", "_") + ".jsonl")


# Read stored rows; a last line cut short by a crash is ignored.
def read_rows(path):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


# Append one row and make sure it reaches the disk.
def append_row(path, row):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


# --- Running. ---

# Run the missing cases of the chosen tasks on one Ollama model. The first case
# of the run pays for loading, so the model is loaded before the clock starts.
def run_model(name, task_names, patience):
    path = rows_path(name)
    done = {(row["task"], row["id"]) for row in read_rows(path) if "id" in row}
    background = machine.background_check(name, os.path.join(RESULTS, "locks"))
    model = {"name": name, "thinking": "thinking" in ollama.capabilities(name)}
    with machine.benchmark_lock():
        machine.wait_for_room(background, name, ollama.URL, patience)
        print(f"{name}: {machine.available_mb()} MB available", flush=True)
        weights = ollama.weights_file(name)
        try:
            for task_name in task_names:
                run_task(model, task_name, path, done, weights, background)
        finally:
            ollama.unload(name)
            background.close()


# Memory of the process that runs a model, in MB. Stored after every case, it
# shows how much the model grows with each question.
def memory_of(weights):
    return sum(machine.process_mb(pid) for pid in machine.pids_running(weights))


# Unload a model that has grown by more than GROWTH_MB since `baseline_mb`, its
# size after the first answer. llama-server caches old prompts, up to 8 GB:
# about 100 MB for each question with qwen3.5:4b, which the resource check does
# not count. The next question loads the model again, with an empty cache.
def unload_if_grown(name, weights, baseline_mb):
    if memory_of(weights) <= baseline_mb + GROWTH_MB:
        return
    print(f"  unloading {name}: it has grown by more than {GROWTH_MB} MB", flush=True)
    ollama.unload(name)
    deadline = time.monotonic() + 60
    while machine.pids_running(weights) and time.monotonic() < deadline:
        time.sleep(1)


# Run one task, recording load time, peak memory and one row per case.
def run_task(model, task_name, path, done, weights, background):
    function, cases = TASKS[task_name]
    todo = [case for case in cases() if (task_name, case["id"]) not in done]
    if not todo:
        return
    with machine.MemoryWatch(lambda: machine.pids_running(weights)) as watch:
        started = time.monotonic()
        function(model, todo[0])
        first = time.monotonic() - started
        baseline_mb = memory_of(weights)
        for case in todo:
            unload_if_grown(model["name"], weights, baseline_mb)
            machine.wait_for_room(background, model["name"], ollama.URL, 600)
            started = time.monotonic()
            fields = function(model, case)
            row = {"task": task_name, "id": case["id"], "lang": case["lang"],
                   "seconds": round(time.monotonic() - started, 2), "memory_mb": memory_of(weights), **fields}
            append_row(path, row)
            print(f"  {task_name} {case['id']} {row['seconds']}s", flush=True)
    append_row(path, {"task": task_name, "peak_mb": watch.peak_mb, "first_call_seconds": round(first, 1)})


# Transcribe the recordings with OpenAI Whisper, in another interpreter so that
# the package stays outside the project. The child prints one JSON line per file.
def run_whisper(size, python, patience):
    path = rows_path("whisper-" + size)
    cases = {case["file"]: case for case in speech_cases()}
    with machine.benchmark_lock():
        background = machine.background_check("", os.path.join(RESULTS, "locks"))
        machine.wait_for_room(background, None, None, patience)
        child = subprocess.Popen([python, os.path.join(HERE, "whisper_worker.py"), size, *cases],
                                 stdout=subprocess.PIPE, text=True)
        with machine.MemoryWatch(lambda: {child.pid}) as watch:
            for line in child.stdout:
                reply = json.loads(line)
                if "file" not in reply:
                    append_row(path, {"task": "speech", "load_seconds": reply["load_seconds"]})
                    continue
                case = cases[reply["file"]]
                append_row(path, {"task": "speech", "id": case["id"], "lang": case["lang"], "style": case["style"],
                                  "seconds": reply["seconds"], "valid": True, "raw": reply["text"],
                                  "wer": scoring.word_error_rate(reply["text"], case["text"])})
        if child.wait() != 0:
            raise RuntimeError(f"the Whisper process ended with code {child.returncode}")
    append_row(path, {"task": "speech", "peak_mb": watch.peak_mb})


# Command line entry point.
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", help="name of an installed Ollama model")
    parser.add_argument("--tasks", default="", help="comma-separated: " + ", ".join(TASKS))
    parser.add_argument("--media", action="store_true", help="draw the images and record the speech")
    parser.add_argument("--tts", default="pocket-tts", help="text-to-speech command; empty to skip the recordings")
    parser.add_argument("--whisper", help="size of an already downloaded Whisper model")
    parser.add_argument("--python", default="python3", help="interpreter that has the whisper package")
    parser.add_argument("--patience", type=int, default=3600, help="seconds to wait for free memory")
    args = parser.parse_args()
    if args.media:
        media.build(load_cases("media"), MEDIA, args.tts or None)
    if args.whisper:
        run_whisper(args.whisper, args.python, args.patience)
    if args.model:
        names = [name for name in args.tasks.split(",") if name]
        unknown = set(names) - set(TASKS)
        if unknown or not names:
            parser.error(f"choose tasks among {', '.join(TASKS)}")
        run_model(args.model, names, args.patience)


if __name__ == "__main__":
    main()
