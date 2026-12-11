"""Register Knowledge OS with agent clients (Claude Code, Codex).

- Claude Code: the MCP server is added at user scope with ``claude mcp add``
  and the hooks are merged into ``~/.claude/settings.json``;
- Codex: the MCP server is added with ``codex mcp add`` and the hooks are
  written to a marked block at the end of ``~/.codex/config.toml``.

The session-end hook (save the session) is always installed; the hooks that
inject context into sessions are opt-in.

Editing settings.json is done carefully because it holds the user's whole
Claude Code configuration: the file is parsed (a malformed file aborts the
install untouched), a timestamped backup is written, only entries whose
command runs ``<kos> hook`` are replaced, and the new file is written to a
temporary file and atomically renamed into place. config.toml gets the same
care: it must parse before and after the edit, only the text between our
markers is ever replaced, and a backup is kept.
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

SERVER_NAME = "knowledge-os"
# Hooks by event: (argument of `kos hook`, timeout in seconds). The capture
# hook is always installed; the context hooks only with `--context`. Codex
# caps a session-end hook at 3 seconds.
CAPTURE_HOOKS = {"claude-code": {"SessionEnd": ("session-end", 10)}, "codex": {"SessionEnd": ("session-end", 3)}}
CONTEXT_HOOKS = {"SessionStart": ("session-start", 10), "UserPromptSubmit": ("prompt", 15)}
ALL_EVENTS = ("SessionStart", "UserPromptSubmit", "SessionEnd")
CODEX_BEGIN = "# >>> knowledge-os hooks (managed by `kos install codex`)"
CODEX_END = "# <<< knowledge-os hooks"


class IntegrationError(RuntimeError):
    """Raised when a client cannot be configured."""


# Absolute path of the `kos` executable to register. Prefer the launcher on
# PATH as written, without resolving symlinks: install.sh points
# ~/.local/bin/kos at the project venv, so moving or reinstalling the project
# only re-points that link and every registration keeps working. Fall back to
# the script next to the running interpreter.
def kos_executable():
    found = shutil.which("kos")
    if found:
        return str(Path(found).absolute())
    candidate = Path(sys.executable).parent / "kos"
    if candidate.exists():
        return str(candidate)
    raise IntegrationError("cannot find the `kos` executable; install the package first (./install.sh)")


# Return the Claude settings.json path.
def claude_settings_path():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "settings.json"


# Whether our session-end hook appears in Claude Code's settings.json: None
# when the file does not exist, so `kos doctor` can skip the check.
def claude_hooks_installed():
    path = claude_settings_path()
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    return " hook session-end" in text and "kos" in text


# Whether our marked hooks block is in Codex's config.toml: None when the
# file does not exist.
def codex_hooks_installed():
    path = codex_config_path()
    if not path.exists():
        return None
    return CODEX_BEGIN in path.read_text(encoding="utf-8")


# Check whether a hook entry belongs to us.
def _is_our_hook(entry, kos):
    for hook in entry.get("hooks") or []:
        command = hook.get("command") or ""
        if command.startswith(kos + " hook ") or " knowledge_os hook " in command:
            return True
    return False


# The hooks to install for a client: the capture hook, plus the context hooks
# when asked. An empty dict removes all of ours.
def hooks_for(client, context=False):
    selected = dict(CAPTURE_HOOKS[client])
    if context:
        selected.update(CONTEXT_HOOKS)
    return selected


# Return a copy of `settings` where our hook entries are exactly `selected`
# ({event: (argument, timeout)}; empty removes them all). Entries of other
# tools are kept in their order.
def merge_hooks(settings, kos, selected):
    merged = json.loads(json.dumps(settings))
    hooks = merged.setdefault("hooks", {})
    for event in ALL_EVENTS:
        kept = []
        for entry in hooks.get(event) or []:
            if not _is_our_hook(entry, kos):
                kept.append(entry)
        if event in selected:
            argument, timeout = selected[event]
            kept.append({"hooks": [{"type": "command", "command": f"{kos} hook {argument}", "timeout": timeout}]})
        if kept:
            hooks[event] = kept
        elif event in hooks:
            del hooks[event]
    if not hooks:
        del merged["hooks"]
    return merged


# Write text atomically next to the target, keeping the original file mode.
def _write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as temp:
            temp.write(text)
        if path.exists():
            os.chmod(temp_name, path.stat().st_mode & 0o777)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise


# Install (`selected` hooks) or remove (empty `selected`) our hooks in settings.
def update_claude_hooks(selected, dry_run=False, settings_path=None):
    kos = kos_executable()
    path = Path(settings_path) if settings_path else claude_settings_path()
    settings = {}
    if path.exists():
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise IntegrationError(f"{path} is not valid JSON ({error}); fix it before installing hooks") from error
    merged = merge_hooks(settings, kos, selected)
    result = {"path": str(path), "changed": merged != settings, "backup": None, "installed": _our_hooks(merged, kos)}
    if dry_run or merged == settings:
        return result
    result["backup"] = _backup(path)
    _write_atomic(path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return result


# Copy `path` to a timestamped sibling and return the copy's path (None when
# there is nothing to back up).
def _backup(path):
    if not path.exists():
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    backup = path.with_name(f"{path.name}.bak-kos-{stamp}")
    shutil.copy2(path, backup)
    return str(backup)


# Return the Codex config.toml path.
def codex_config_path():
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "config.toml"


# Return `text` with our marked hooks block removed, then appended again with
# the `selected` hooks (none: removed). Array-of-tables entries may sit
# anywhere in a TOML file, so a block at the end adds our hooks next to the
# user's own without touching them.
def merge_codex_hooks(text, kos, selected):
    start = text.find(CODEX_BEGIN)
    if start != -1:
        end = text.find(CODEX_END, start)
        if end == -1:
            raise IntegrationError("the knowledge-os hooks block in config.toml has no end marker; fix it by hand")
        end = end + len(CODEX_END)
        if text[end:end + 1] == "\n":
            end = end + 1
        text = text[:start].rstrip("\n") + ("\n" if start else "") + text[end:]
    if not selected:
        return text
    lines = [CODEX_BEGIN]
    for event, (argument, timeout) in selected.items():
        lines.append(f"[[hooks.{event}]]")
        lines.append(f"[[hooks.{event}.hooks]]")
        lines.append('type = "command"')
        lines.append(f"command = {json.dumps(kos + ' hook ' + argument)}")
        lines.append(f"timeout = {timeout}")
    lines.append(CODEX_END)
    block = "\n".join(lines) + "\n"
    if text.strip():
        return text.rstrip("\n") + "\n\n" + block
    return block


# Install or remove our hooks in Codex's config.toml. The file must parse
# before the edit (we never rewrite a file we do not understand) and after it
# (a bug here must not leave Codex unable to start).
def update_codex_hooks(selected, dry_run=False, config_path=None):
    kos = kos_executable()
    path = Path(config_path) if config_path else codex_config_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise IntegrationError(f"{path} is not valid TOML ({error}); fix it before installing hooks") from error
    merged = merge_codex_hooks(text, kos, selected)
    tomllib.loads(merged)
    result = {"path": str(path), "changed": merged != text, "backup": None, "installed": CODEX_BEGIN in merged}
    if dry_run or merged == text:
        return result
    result["backup"] = _backup(path)
    _write_atomic(path, merged)
    result["note"] = "Codex runs new hooks only after you trust them: open codex and run /hooks"
    return result


# Our hook commands by event, as found in `settings` (for reporting).
def _our_hooks(settings, kos):
    found = {}
    for event, entries in (settings.get("hooks") or {}).items():
        for entry in entries:
            if _is_our_hook(entry, kos):
                found[event] = entry["hooks"][0]["command"]
    return found


# Run a subprocess command.
def _run(command):
    completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
    return completed.returncode, (completed.stdout + completed.stderr).strip()


# (Re-)register the MCP server with a client CLI. Removing first makes the
# operation idempotent and picks up a moved installation.
def register_mcp(client, install=True, dry_run=False):
    kos = kos_executable()
    if client == "claude-code":
        remove = ["claude", "mcp", "remove", "--scope", "user", SERVER_NAME]
        add = ["claude", "mcp", "add", "--scope", "user", SERVER_NAME, "--", kos, "mcp"]
    elif client == "codex":
        remove = ["codex", "mcp", "remove", SERVER_NAME]
        add = ["codex", "mcp", "add", SERVER_NAME, "--", kos, "mcp"]
    else:
        raise IntegrationError(f"unknown client {client!r}")
    if shutil.which(add[0]) is None:
        raise IntegrationError(f"the `{add[0]}` command is not installed")
    commands = [remove, add] if install else [remove]
    if dry_run:
        return {"client": client, "commands": commands}
    # Removing fails harmlessly when nothing was registered yet (a first
    # install), so it never stops the install; its outcome is still returned
    # so a real failure is visible in the command's output.
    removed_code, removed_output = _run(remove)
    if install:
        code, output = _run(add)
        if code != 0:
            raise IntegrationError(f"{' '.join(add[:4])} failed: {output}")
    return {"client": client, "commands": commands, "removed": {"code": removed_code, "output": removed_output}}


# Write the selected hooks into a client's configuration.
def _update_hooks(client, selected, dry_run):
    if client == "claude-code":
        return update_claude_hooks(selected, dry_run=dry_run)
    return update_codex_hooks(selected, dry_run=dry_run)


# Install the MCP server and hooks for a client: always the session capture,
# plus the context hooks with `context`.
def install(client, dry_run=False, hooks=True, context=False):
    result = {"mcp": register_mcp(client, install=True, dry_run=dry_run)}
    if hooks:
        result["hooks"] = _update_hooks(client, hooks_for(client, context), dry_run)
    return result


# Uninstall MCP server and hooks for a client.
def uninstall(client, dry_run=False):
    result = {"mcp": register_mcp(client, install=False, dry_run=dry_run)}
    result["hooks"] = _update_hooks(client, {}, dry_run)
    return result
