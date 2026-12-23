"""Room for background work: check, wait, go on slowly (ADR 13).

Knowledge OS shares a small machine with other programs. Work nobody waits for
(ingest, capture, reindex, the model questions of a dream) goes through a
`Background`, which decides before each small unit whether it may start:

- enough memory is available and the machine is not short of it already;
- no search happened in the last seconds: interactive retrieval goes first;
- no other Knowledge OS process is using a model, and our other models are out
  of Ollama's memory, so that at most one heavy model is loaded at a time.

When something is missing the job waits, and says why, instead of failing.
After each unit it rests for a share of the time the unit took, which bounds
the average load (heat, power, noise) as well as the peaks.

Two ways to use it, both between database transactions, never inside one:

    with background.step(model, url):      # waits, runs one unit, rests
        ...
    reason = background.may_continue(model, url)   # "" or why to stop now
    with background.watch(model.cancel) as watch:  # stops a question midway
        ...                                        # watch.reason says why

Ollama's model server keeps old prompts in memory, up to 8 GB, and no request
can turn that off. So `may_continue` unloads the model after a few questions,
and `watch` interrupts a question when memory runs short during it.

Units must be short (seconds to minutes) and save their result, because a
job can be made to wait, or be killed, between any two of them.
"""

import fcntl
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .config import is_loopback

LOCK_NAME = "model.lock"
INTERACTIVE_NAME = "interactive.stamp"

# Seconds between two checks while waiting: short at first, then rare.
FIRST_POLL = 2
SLOWEST_POLL = 60
# A search counts as "now" for this long. A unit gives way at most MAX_YIELD
# seconds, so constant use slows a job down but never stops it.
QUIET_SECONDS = 10
MAX_YIELD = 120
LONGEST_REST = 60
# How long `may_continue` waits before it answers with a reason to stop.
MODEL_MAX_WAIT = 600
# A loaded model needs more than its file: context and buffers.
LOADED_SIZE_FACTOR = 1.3
# What the prompt cache may add with each question, and how many questions a
# model answers before it is unloaded to empty that cache. 105 MB was measured
# with a 4B model and prompts of a few hundred tokens (ADR 13).
QUESTION_GROWTH = 125 * 1024 * 1024
QUESTIONS_PER_LOAD = 8
# A question in progress is stopped below this share of the memory reserve, or
# after WATCH_SECONDS above this multiple of the pressure limit. Both are
# looser than the check before a question, so a normal one is let finish.
WATCH_RESERVE = 0.7
WATCH_PRESSURE = 1.5
WATCH_SECONDS = 10
WATCH_INTERVAL = 0.5
# Scheduling priority of work started by a hook or the dashboard, the same
# value the systemd units use.
NICE = 10

MB = 1024 * 1024
INTERACTIVE_REASON = "a search is using the model"


class Postponed(RuntimeError):
    """There was no room within the time allowed; the work is left for a later run."""


# Memory programs can still take without swapping, in bytes. None where the
# kernel does not say (macOS): the check is then skipped.
def available_memory():
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


# Share of the last 10 seconds, in percent, in which some program was stopped
# waiting for memory (Linux pressure stall information). None when unknown.
def memory_pressure():
    try:
        with open("/proc/pressure/memory", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("some "):
                    return float(line.split("avg10=")[1].split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return None


# Note that a search needs the embedding model now. Called by every query
# embedding, in any process. Only a hint: a failure must never break a search.
def note_interactive(data_dir):
    if not data_dir:
        return
    try:
        (Path(data_dir) / INTERACTIVE_NAME).touch()
    except OSError:
        pass


# Send one request to Ollama. Returns the reply, or None when it does not
# answer: the work itself then fails with a proper error and its own retries.
def _ollama(url, path, payload=None, timeout=10):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url.rstrip("/") + path, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            reply = json.load(response)
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return reply if isinstance(reply, dict) else None


# Model sizes in bytes by full name ("name:tag"), from /api/ps (loaded now)
# or /api/tags (installed).
def _model_sizes(url, path):
    sizes = {}
    for entry in (_ollama(url, path) or {}).get("models") or []:
        sizes[_full_name(entry.get("name", ""))] = int(entry.get("size") or 0)
    return sizes


# Ollama reads a name without a tag as ":latest".
def _full_name(name):
    return name if ":" in name else name + ":latest"


class MemoryWatch:
    """Looks at memory while a question runs, and calls `stop` once if it runs short.

    A thread, because the caller is blocked waiting for the answer. `reason` is
    "" or why the question was stopped; it is final after the `with` block.
    """

    def __init__(self, stop, min_available, max_pressure, interval=WATCH_INTERVAL, clock=time.monotonic):
        self.reason = ""
        self._stop = stop
        self._min_available = min_available
        self._max_pressure = max_pressure
        self._interval = interval
        self._clock = clock
        self._strained_since = None
        self._ended = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._ended.set()
        self._thread.join()

    def _run(self):
        while not self._ended.wait(self._interval):
            self.reason = self.shortage()
            if self.reason:
                self._stop()
                return

    # Why the question must stop now, or "". Pressure counts only when it
    # lasts: loading a model causes a short peak of its own.
    def shortage(self):
        available = available_memory()
        if available is not None and available < self._min_available:
            return f"memory ran short during a question: {available / MB:.0f} MB available"
        pressure = memory_pressure()
        if pressure is None or pressure <= self._max_pressure:
            self._strained_since = None
            return ""
        now = self._clock()
        if self._strained_since is None:
            self._strained_since = now
        if now - self._strained_since < WATCH_SECONDS:
            return ""
        return f"memory ran short during a question (pressure {pressure:.0f}%)"


class Background:
    """Admission control for the background work of one process."""

    # `report(reason)` is told why the work waits, and "" when it goes on.
    # `max_wait` is how many seconds a step may wait before Postponed is
    # raised; None waits as long as it takes.
    def __init__(self, config, report=None, max_wait=None, clock=time.monotonic, sleep=time.sleep):
        settings = config["background"]
        self.min_available = float(settings["min_available_mb"]) * MB
        self.max_pressure = float(settings["max_memory_pressure"])
        self.rest_share = float(settings["rest"])
        self.data_dir = Path(config["data_dir"])
        self.models = set()
        for name in (config["embedding"]["model"], config["llm"]["model"]):
            if name:
                self.models.add(_full_name(name))
        self.report = report or (lambda reason: None)
        self.max_wait = max_wait
        self.clock = clock
        self.sleep = sleep
        self._lock = None
        self._granted_at = None
        # Questions the loaded model may still answer. A model found already
        # loaded has a cache of unknown size, so it starts at 0.
        self._questions_left = 0

    # Run one unit of work: wait for room, run the block, then rest. With a
    # model, the block has exclusive use of it among background jobs.
    @contextmanager
    def step(self, model=None, url=None):
        reason = self._wait(model, url, self.max_wait)
        if reason:
            raise Postponed(reason)
        started = self.clock()
        try:
            yield
        finally:
            self.close()
        self._rest(self.clock() - started)

    # Wait for memory before work that loads no model, such as converting a
    # large file.
    def wait_for_room(self):
        reason = self._wait(None, None, self.max_wait)
        if reason:
            raise Postponed(reason)

    # For a session of many calls to one model: ask before each call. Rests
    # for the time since the previous answer, waits for room, and returns ""
    # to go on or a one-line reason to stop. The model stays reserved between
    # calls, so models are not swapped back and forth; `close` releases it.
    # The model is unloaded after QUESTIONS_PER_LOAD answers, or earlier when
    # memory runs short: the next question loads it again with an empty cache.
    def may_continue(self, model, url, max_wait=MODEL_MAX_WAIT):
        if self._granted_at is not None:
            self._rest(self.clock() - self._granted_at)
        reason = self._wait(model, url, max_wait, questions=True)
        if reason:
            self._granted_at = None
        else:
            self._granted_at = self.clock()
            self._questions_left = max(0, self._questions_left - 1)
        return reason

    # Watch memory during a question. `stop` is called from another thread and
    # must make the pending call end soon.
    def watch(self, stop):
        return MemoryWatch(stop, self.min_available * WATCH_RESERVE, self.max_pressure * WATCH_PRESSURE)

    # Release the model reservation. Safe to call at any time.
    def close(self):
        self._granted_at = None
        if self._lock is not None:
            self._lock.close()  # closing the file drops the flock
            self._lock = None

    # Rest after `seconds` of work.
    def _rest(self, seconds):
        pause = min(seconds * self.rest_share, LONGEST_REST)
        if pause > 0:
            self.sleep(pause)

    # Wait until nothing is in the way. Returns "" or, after max_wait seconds,
    # the reason that remains. Nothing is reserved while waiting, so a job
    # short of memory does not block one that could run.
    def _wait(self, model, url, max_wait, questions=False):
        started = self.clock()
        delay = FIRST_POLL
        yielded = 0
        reported = False
        while True:
            reason = self._obstacle(model, url, yielded < MAX_YIELD, questions)
            if not reason:
                if reported:
                    self.report("")
                return ""
            self.close()
            if max_wait is not None and self.clock() - started >= max_wait:
                return reason
            self.report(reason)
            reported = True
            if reason == INTERACTIVE_REASON:
                self.sleep(FIRST_POLL)
                yielded += FIRST_POLL
            else:
                self.sleep(delay)
                delay = min(delay * 2, SLOWEST_POLL)

    # What is in the way of the next unit, or "". On "" with a model, the
    # reservation is held.
    def _obstacle(self, model, url, may_yield, questions):
        pressure = memory_pressure()
        if pressure is not None and pressure > self.max_pressure:
            if questions and self._lock is not None and is_loopback(urlsplit(url).hostname or ""):
                # Our own model may be the cause: do not keep it while waiting.
                _ollama(url, "/api/generate", {"model": model, "keep_alive": 0})
            return f"the machine is short of memory (pressure {pressure:.0f}%, limit {self.max_pressure:.0f}%)"
        if model is None:
            return self._memory_shortage(0, 0)
        if may_yield and self._search_is_recent():
            return INTERACTIVE_REASON
        if not self._reserve():
            return "another job is using a model"
        return self._make_room(_full_name(model), url, questions)

    # "" when `needed` bytes on top of the reserve fit in the memory that is
    # available plus what is about to be `freed`.
    def _memory_shortage(self, needed, freed):
        available = available_memory()
        needed += self.min_available
        if available is None or available + freed >= needed:
            return ""
        return f"memory too low: {available / MB:.0f} MB available, {needed / MB:.0f} MB needed"

    # Make sure `model` fits and is the only one of ours in memory. Models of
    # other programs are never touched. Another model of ours is unloaded only
    # when that makes enough room, so a search does not lose it for nothing.
    # With `questions`, room is also needed for the prompt cache, and `model`
    # itself is unloaded when its cache is due to be emptied or does not fit.
    def _make_room(self, model, url, questions):
        if not is_loopback(urlsplit(url).hostname or ""):
            return self._memory_shortage(0, 0)  # the model uses another machine's memory
        loaded = _model_sizes(url, "/api/ps")
        others = []
        freed = 0
        for name, size in loaded.items():
            if name in self.models and name != model:
                others.append(name)
                freed += size
        growth = QUESTION_GROWTH if questions else 0
        if model in loaded:
            needed = growth
            if questions and (self._questions_left == 0 or self._memory_shortage(needed, freed)):
                _ollama(url, "/api/generate", {"model": model, "keep_alive": 0})
                return f"unloading {model} to empty its prompt cache"
        else:
            needed = _model_sizes(url, "/api/tags").get(model, 0) * LOADED_SIZE_FACTOR + growth * QUESTIONS_PER_LOAD
            if questions:
                self._questions_left = QUESTIONS_PER_LOAD
        shortage = self._memory_shortage(needed, freed)
        if shortage or not others:
            return shortage
        for name in others:
            _ollama(url, "/api/generate", {"model": name, "keep_alive": 0})
        # Checked again after a moment: unloading takes time, and a model that
        # is answering a search stays until it has finished.
        return "unloading " + ", ".join(others)

    # Take the reservation shared by every Knowledge OS process, without
    # waiting. The kernel drops it when the process dies, however it dies.
    def _reserve(self):
        if self._lock is not None:
            return True
        self.data_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.data_dir / LOCK_NAME, "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        self._lock = handle
        return True

    # Whether any process embedded a query in the last QUIET_SECONDS.
    def _search_is_recent(self):
        try:
            age = time.time() - (self.data_dir / INTERACTIVE_NAME).stat().st_mtime
        except OSError:
            return False
        return 0 <= age < QUIET_SECONDS


# Lower this process's CPU priority to NICE. It cannot be raised again, so
# only processes that do nothing but background work call it.
def lower_priority():
    current = os.nice(0)
    if current < NICE:
        os.nice(NICE - current)
