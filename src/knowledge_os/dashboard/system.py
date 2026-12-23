"""Thin wrappers around `systemctl --user` and `journalctl --user` for the dashboard.

Only the Knowledge OS units below are ever queried or started, every command is
an argument list (never a shell string) with a short timeout, and every
function degrades to "unavailable" instead of raising when systemd is missing
(macOS, containers, a session without a user manager). Tests replace these
functions with fakes, so the suite never runs the real commands.
"""

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from ..agents import integrations

# The units the dashboard knows about. Requests can only name these keys.
UNITS = {
    "sync": "kos-sync",
    "capture": "kos-capture",
    "backup": "kos-backup",
    "mcp": "kos-mcp",
    "dashboard": "kos-dashboard",
}

# The services a dashboard action may start (ADR 6).
STARTABLE = {"ingest": "kos-sync.service", "capture": "kos-capture.service",
             "backup": "kos-backup.service"}

TIMEOUT_SECONDS = 5

# Marks "argument not given" where None already means "skip the check".
_UNSET = object()


# True when a systemctl binary is on PATH.
def available():
    return shutil.which("systemctl") is not None


# Run a command and return the CompletedProcess, or None when the binary is
# missing or the command hangs. Output is decoded as text with replacement.
def _run(args):
    try:
        return subprocess.run(
            args, capture_output=True, text=True, errors="replace", timeout=TIMEOUT_SECONDS, check=False
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


# Convert systemd's microseconds since the epoch to an ISO 8601 UTC string.
# Zero or a missing value means "never" and gives None.
def _iso_from_usec(value):
    if not value:
        return None
    return datetime.fromtimestamp(int(value) / 1_000_000, tz=UTC).isoformat(timespec="seconds")


# Properties of one service: ActiveState, Result, LoadState, UnitFileState,
# ExecMainStatus.
# Returns None when systemd is unavailable.
def service_state(service):
    result = _run(["systemctl", "--user", "show", service,
                   "-p", "ActiveState", "-p", "Result", "-p", "LoadState", "-p", "UnitFileState", "-p", "ExecMainStatus"])
    if result is None or result.returncode != 0:
        return None
    state = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        state[key] = value
    return {
        "active_state": state.get("ActiveState", ""),
        "result": state.get("Result", ""),
        "installed": state.get("LoadState", "") == "loaded",
        "enabled": state.get("UnitFileState", "") in ("enabled", "enabled-runtime", "linked", "alias"),
        "exit_status": state.get("ExecMainStatus", ""),
    }


# Last and next trigger of the given timers, from `list-timers -o json`
# restricted to those names (so no other user timer is ever read).
# Returns {timer_name: {"last", "next"}} or None when unavailable.
def timer_times(timers):
    result = _run(["systemctl", "--user", "list-timers", "--all", "-o", "json", "--no-pager", *timers])
    if result is None or result.returncode != 0:
        return None
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None
    times = {}
    for entry in entries:
        name = entry.get("unit", "")
        if name in timers:
            times[name] = {"last": _iso_from_usec(entry.get("last")), "next": _iso_from_usec(entry.get("next"))}
    return times


# State of the sync, capture, backup and MCP units for the overview. Every value is
# None when systemd cannot be asked.
def unit_overview():
    timers = timer_times(["kos-sync.timer", "kos-capture.timer", "kos-backup.timer"]) or {}
    overview = {}
    for key in ("sync", "capture", "backup", "mcp"):
        name = UNITS[key]
        entry = {"unit": name, "service": service_state(name + ".service")}
        if key != "mcp":
            times = timers.get(name + ".timer", {})
            entry["last"] = times.get("last")
            entry["next"] = times.get("next")
        overview[key] = entry
    return overview


# Start a Knowledge OS service without waiting for it to finish.
# Returns (True, message) or (False, reason).
def start(service):
    if service not in STARTABLE.values():
        return False, f"{service} is not a service the dashboard may start"
    if not available():
        return False, "systemd is not available on this machine"
    result = _run(["systemctl", "--user", "start", "--no-block", service])
    if result is None:
        return False, "systemctl did not answer"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip() or f"systemctl exited with {result.returncode}"
    return True, f"started {service}"


# Stop a Knowledge OS service (cancelling the job it runs). Same rules and
# return value as start().
def stop(service):
    if service not in STARTABLE.values():
        return False, f"{service} is not a service the dashboard may stop"
    if not available():
        return False, "systemd is not available on this machine"
    result = _run(["systemctl", "--user", "stop", "--no-block", service])
    if result is None:
        return False, "systemctl did not answer"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip() or f"systemctl exited with {result.returncode}"
    return True, f"stopping {service}"


# The last `lines` journal lines of one of the known units, oldest first.
# Returns an empty list when journald is not available.
def journal(unit_key, lines):
    name = UNITS.get(unit_key)
    if name is None:
        return []
    result = _run(["journalctl", "--user", "-u", name + ".service", "-n", str(int(lines)),
                   "-o", "short-iso", "--no-pager", "-q"])
    if result is None or result.returncode != 0:
        return []
    return result.stdout.splitlines()


# The running `kos mcp` processes: one per open Claude Code or Codex session
# (stdio) plus the shared HTTP server. MCP clients are not observable
# otherwise: each stdio client starts its own server process. A process that
# started before the newest change to the package's code still runs the old
# code (Python loaded it at start) and needs its client to restart it.
# `code_changed_at` is a POSIX time, or None to skip that check. Only /proc
# is read; nothing is signalled. Linux only: elsewhere the list is empty.
def mcp_processes(proc_root="/proc", code_changed_at=_UNSET):
    if code_changed_at is _UNSET:
        code_changed_at = _code_changed_at()
    root = Path(proc_root)
    try:
        uptime = float((root / "uptime").read_text().split()[0])
        entries = list(root.iterdir())
    except (OSError, ValueError, IndexError):
        return []
    ticks = os.sysconf("SC_CLK_TCK")
    now = time.time()
    found = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            stat = (entry / "stat").read_text()
        except OSError:
            continue  # the process ended, or belongs to another user
        argv = [part.decode("utf-8", "replace") for part in argv if part]
        if not _is_kos_mcp(argv):
            continue
        # Field 22 of stat is the start time in clock ticks after boot. The
        # command name (field 2) may contain spaces, so count from its ")".
        fields = stat[stat.rindex(")") + 2:].split()
        started_ago = max(0, round(uptime - int(fields[19]) / ticks))
        transport = "stdio"
        if "--transport" in argv and argv.index("--transport") + 1 < len(argv):
            transport = argv[argv.index("--transport") + 1]
        older = code_changed_at is not None and now - started_ago < code_changed_at
        found.append({"pid": int(entry.name), "transport": transport, "started_seconds_ago": started_ago,
                      "older_than_code": older})
    found.sort(key=lambda process: process["pid"])
    return found


# Whether the Knowledge OS hooks are in each agent's settings, with the same
# checks as `kos doctor`. None means the agent has no settings file here, or the
# file cannot be read: the overview must still load.
def installed_hooks():
    checks = {"claude-code": integrations.claude_hooks_installed, "codex": integrations.codex_hooks_installed}
    found = {}
    for client, check in checks.items():
        try:
            found[client] = check()
        except (OSError, UnicodeDecodeError):
            found[client] = None
    return found


# True for the argument list of `kos mcp ...` or `python -m knowledge_os mcp ...`.
def _is_kos_mcp(argv):
    for index in range(len(argv) - 1):
        if os.path.basename(argv[index]) == "kos" and argv[index + 1] == "mcp":
            return True
        if argv[index] == "-m" and argv[index + 1] == "knowledge_os" and argv[index + 2:index + 3] == ["mcp"]:
            return True
    return False


# The newest modification time of the package's Python files: a process
# started before it runs older code.
def _code_changed_at():
    newest = 0.0
    for path in Path(__file__).resolve().parent.parent.rglob("*.py"):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest or None
