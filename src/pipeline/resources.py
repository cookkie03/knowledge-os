"""Memory guards for heavy child processes (Docling, ingestion workers).

Two independent protections live here:
1. A hard cap: the command is wrapped in a transient systemd scope with
   MemoryMax/MemoryHigh/MemorySwapMax, so a runaway process is killed by the
   kernel inside its own cgroup instead of exhausting the whole machine.
2. A soft gate: before starting a heavy job the caller waits until the system
   has enough free memory and low memory pressure (PSI).
Both degrade to "no protection" when the host cannot provide them (no systemd,
no /proc/pressure), so the pipeline still runs everywhere.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

# Accepted values for systemd memory properties: a byte count with an optional
# K/M/G/T suffix, or the word "infinity". Anything else is rejected so that a
# malformed setting can never inject extra arguments into the command line.
LIMIT_PATTERN = re.compile(r"^[0-9]+[KMGT]?$")

# Cached answer to "can this process create user scopes?"; probed once because
# the probe itself spawns a process.
_scope_cache: dict[str, bool] = {}


# Normalize one systemd memory limit. An empty value means "not set".
# Raises ValueError for anything that is not a plain size or "infinity".
def validate_limit(value, name):
    cleaned = str(value or "").strip()
    if cleaned == "":
        return ""
    if cleaned.lower() == "infinity":
        return "infinity"
    cleaned = cleaned.upper()
    if not LIMIT_PATTERN.match(cleaned):
        raise ValueError("Invalid {} value: {!r} (use e.g. 4G, 512M or infinity)".format(name, value))
    return cleaned


# Return True when `systemd-run --user --scope` works for this process.
# The result is cached for the process lifetime. Failure (no systemd, no user
# manager, no XDG_RUNTIME_DIR) is not an error: callers simply run unlimited.
def systemd_scope_available():
    if "value" in _scope_cache:
        return _scope_cache["value"]
    available = False
    if shutil.which("systemd-run") is not None and os.environ.get("XDG_RUNTIME_DIR"):
        probe = ["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=infinity", "true"]
        try:
            result = subprocess.run(probe, capture_output=True, timeout=10)
            available = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            available = False
    _scope_cache["value"] = available
    return available


# Wrap a command with memory limits and a lower CPU priority.
# MemorySwapMax is part of the contract: measured on this host, MemoryMax alone
# lets a process spill into zram/swap and survive, which turns an OOM into a
# machine-wide swap storm. With swap capped, the cgroup kills the process (SIGKILL).
# The command is passed through unchanged when no limit is configured or the
# scope cannot be created. Returns a new argv list.
def limited_command(cmd, memory_max="", memory_high="", swap_max="", nice=0):
    command = list(cmd)
    if nice and shutil.which("nice") is not None:
        command = ["nice", "-n", str(int(nice))] + command
    properties = []
    if memory_max:
        properties.append("MemoryMax=" + validate_limit(memory_max, "memory max"))
    if memory_high:
        properties.append("MemoryHigh=" + validate_limit(memory_high, "memory high"))
    if swap_max != "" and swap_max is not None:
        properties.append("MemorySwapMax=" + validate_limit(swap_max, "swap max"))
    if properties and systemd_scope_available():
        scope = ["systemd-run", "--user", "--scope", "--quiet"]
        for item in properties:
            scope.extend(["-p", item])
        command = scope + command
    return command


# Read MemAvailable in MiB from /proc/meminfo; None if unreadable.
def read_available_mb(path="/proc/meminfo"):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


# Read the 10-second "some" memory pressure percentage from PSI; None if the
# kernel does not expose it.
def read_memory_pressure(path="/proc/pressure/memory"):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("some "):
                    for part in line.split():
                        if part.startswith("avg10="):
                            return float(part.split("=", 1)[1])
    except (OSError, ValueError):
        return None
    return None


# Return a short reason string when memory is too tight to start heavy work,
# or "" when it is fine. Unknown readings never block: a missing metric must not
# stall ingestion forever.
def memory_shortage(min_available_mb, max_pressure):
    available = read_available_mb()
    if min_available_mb and available is not None and available < min_available_mb:
        return "only {} MiB available (need {})".format(available, min_available_mb)
    pressure = read_memory_pressure()
    if max_pressure and pressure is not None and pressure > max_pressure:
        return "memory pressure {:.1f}% (limit {})".format(pressure, max_pressure)
    return ""


# Wait until memory is available, polling every `poll` seconds for at most
# `max_wait` seconds. Returns "" when the system is ready, otherwise the last
# shortage reason so the caller can fail the file as retryable instead of
# starting a job that would likely be killed.
def wait_for_memory(min_available_mb, max_pressure, max_wait, poll=5.0):
    deadline = time.monotonic() + max_wait
    while True:
        reason = memory_shortage(min_available_mb, max_pressure)
        if reason == "":
            return ""
        if time.monotonic() >= deadline:
            return reason
        time.sleep(poll)
