"""Keeps the benchmark from hurting the machine it runs on, and measures memory.

The target machine has little free memory and other services, so a model is
loaded only when it fits with a margin, one at a time, and never while the
nightly sync is running.
"""

import contextlib
import datetime
import fcntl
import os
import threading
import time

LOCK_PATH = "/tmp/kos-bench.lock"
# Extra free memory that must remain once the model is loaded.
MARGIN_MB = 500
# Below this much available memory a running benchmark gives up.
FLOOR_MB = 300
# The nightly sync runs in this period (local time); nothing starts in it.
QUIET_START = datetime.time(2, 55)
QUIET_END = datetime.time(4, 35)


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


# Wait until `needed_mb` plus the margin is available and the nightly sync is
# not running. Raises NotEnoughMemory after `patience` seconds.
def wait_for_room(needed_mb, patience, poll=30):
    deadline = time.monotonic() + patience
    while True:
        free = available_mb()
        quiet = in_quiet_period(datetime.datetime.now())
        if free >= needed_mb + MARGIN_MB and not quiet:
            return free
        if time.monotonic() >= deadline:
            raise NotEnoughMemory(f"needs {needed_mb} MB plus {MARGIN_MB} MB, {free} MB available, quiet={quiet}")
        time.sleep(poll)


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


class MemoryWatch:
    """Samples the memory of new processes in a thread and remembers the peak.

    `find_pids` returns the processes to measure. `low` becomes True when the
    machine falls under FLOOR_MB, so that the caller can stop.
    """

    # Remember what to watch; sampling starts with the `with` block.
    def __init__(self, find_pids, interval=0.5):
        self.find_pids = find_pids
        self.interval = interval
        self.peak_mb = 0
        self.low = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    # Take samples until asked to stop.
    def _run(self):
        while not self._stop.wait(self.interval):
            used = 0
            for pid in self.find_pids():
                used += process_mb(pid)
            self.peak_mb = max(self.peak_mb, used)
            if available_mb() < FLOOR_MB:
                self.low = True

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        self._thread.join()
