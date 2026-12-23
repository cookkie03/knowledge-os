"""Keeps the benchmark from hurting the machine it runs on, and measures memory.

The target machine has little free memory and other services, so a model is
loaded only when the check of Knowledge OS for background work (ADR 13) lets
it, one at a time, and never while the nightly sync is running. A watch stops
the question in progress when memory runs short: an earlier version looked only
between questions, and a 4B model started with a small margin froze the machine.
"""

import contextlib
import copy
import datetime
import fcntl
import os
import signal
import subprocess
import threading
import time

from knowledge_os.background import Background, memory_pressure
from knowledge_os.config import DEFAULTS

LOCK_PATH = "/tmp/kos-bench.lock"
# A question in progress is stopped under this much available memory, or after
# this many seconds in a row above this memory pressure (percent).
FLOOR_MB = 1000
PRESSURE_LIMIT = 30
PRESSURE_SECONDS = 10
# The nightly sync runs in this period (local time); nothing starts in it.
QUIET_START = datetime.time(2, 55)
QUIET_END = datetime.time(6, 0)


class NotEnoughMemory(RuntimeError):
    """Raised when a model does not fit, or when memory runs low during a run."""


# Memory the kernel can hand out without swapping, in MB.
def available_mb(path="/proc/meminfo"):
    with open(path, encoding="ascii") as handle:
        for line in handle:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    raise RuntimeError("MemAvailable is missing from " + path)


# True during the nightly sync.
def in_quiet_period(now):
    return QUIET_START <= now.time() < QUIET_END


# Hold the machine-wide benchmark lock, waiting for other benchmarks to end.
@contextlib.contextmanager
def benchmark_lock(path=LOCK_PATH):
    with open(path, "a", encoding="ascii") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# True while the nightly sync service is working, for example when it is late.
def sync_is_running():
    state = subprocess.run(["systemctl", "--user", "is-active", "kos-sync.service"], capture_output=True, text=True,
                           check=False).stdout.strip()
    return state in ("active", "activating")


# The check Knowledge OS makes before background work. It gets its own data
# directory, so the benchmark never writes into the live one. For the same
# reason it cannot see when a live job is using the embedding model, so that
# model is left out of the configuration: the check would unload it each time.
def background_check(model, folder):
    config = copy.deepcopy(DEFAULTS)
    config["data_dir"] = str(folder)
    config["llm"]["model"] = model
    config["embedding"]["model"] = ""
    return Background(config)


# Wait up to `patience` seconds until the next question may start; raises
# NotEnoughMemory with the reason otherwise.
def wait_for_room(background, model, url, patience, poll=30):
    deadline = time.monotonic() + patience
    while in_quiet_period(datetime.datetime.now()) or sync_is_running():
        if time.monotonic() >= deadline:
            raise NotEnoughMemory("the nightly sync has precedence")
        time.sleep(poll)
    reason = background.may_continue(model, url, max_wait=max(0, deadline - time.monotonic()))
    if reason:
        raise NotEnoughMemory(reason)


# Memory held by one process in MB, counting what was swapped out: on a full
# machine the resident size alone would make a model look small.
def process_mb(pid):
    total = 0
    try:
        with open(f"/proc/{pid}/smaps_rollup", encoding="ascii") as handle:
            for line in handle:
                if line.startswith(("Pss:", "SwapPss:")):
                    total += int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return 0
    return total // 1024


# Process ids whose command line contains `text`: a model runner is recognised
# by its weights file, so other loaded models are not measured by mistake.
def pids_running(text):
    pids = set()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                command = handle.read().decode("utf-8", "replace")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if "llama-server" in command and text in command:
            pids.add(int(name))
    return pids


# Turn the signal of the watch into an exception in the main thread. It breaks
# a pending request, and Ollama stops generating when the connection closes.
def _stop_question(signum, frame):
    raise NotEnoughMemory("memory ran short during a question")


class MemoryWatch:
    """Samples the memory of some processes in a thread and remembers the peak.

    `find_pids` returns the processes to measure. When the machine runs short of
    memory, the main thread gets NotEnoughMemory, even inside a request.
    """

    # Remember what to watch; sampling starts with the `with` block.
    def __init__(self, find_pids, interval=0.5):
        self.find_pids = find_pids
        self.interval = interval
        self.peak_mb = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    # Take samples until asked to stop, or until memory runs short.
    def _run(self):
        strained_since = None
        while not self._stop.wait(self.interval):
            used = 0
            for pid in self.find_pids():
                used += process_mb(pid)
            self.peak_mb = max(self.peak_mb, used)
            if (memory_pressure() or 0) <= PRESSURE_LIMIT:
                strained_since = None
            elif strained_since is None:
                strained_since = time.monotonic()
            strained = strained_since is not None and time.monotonic() - strained_since >= PRESSURE_SECONDS
            if strained or available_mb() < FLOOR_MB:
                os.kill(os.getpid(), signal.SIGUSR1)
                return

    def __enter__(self):
        self._previous = signal.signal(signal.SIGUSR1, _stop_question)
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        self._thread.join()
        signal.signal(signal.SIGUSR1, self._previous)
