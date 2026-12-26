"""Tests for the outer interfaces: CLI, MCP server, hooks, client integrations."""

import asyncio
import io
import json
import tomllib

import pytest

from knowledge_os import cli, logfiles, maintenance, memory
from knowledge_os.agents import hooks, integrations
from knowledge_os.agents.mcp_server import build_server
from knowledge_os.cli import setup_commands
from knowledge_os.embedding import EmbeddingError
from knowledge_os.ingest.pipeline import index_document
from knowledge_os.store import runs
from knowledge_os.store.db import check_embedding_identity, get_meta


def _seed(rt):
    doc = {"uri": "garden", "title": "Garden", "kind": "note", "text": "tomatoes need sun and water", "meta": {}}
    index_document(rt["db"], rt["embedder"], rt["config"], "notes", doc, "f")
    memory.remember(rt["db"], rt["embedder"], rt["config"], "the user grows tomatoes on the balcony")


# ---------------------------------------------------------------------- CLI


def test_cli_end_to_end(make_runtime, notes_dir, capsys):
    make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    assert cli.main(["ingest", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["notes"]["added"] == 3

    assert cli.main(["search", "chain lubricate", "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert hits[0]["sources"][0]["title"] == "Bicycle maintenance"

    assert cli.main(["show", str(hits[0]["sources"][0]["document_id"])]) == 0
    assert "300 kilometres" in capsys.readouterr().out

    assert cli.main(["remember", "chain every 300 km", "--category", "bikes"]) == 0
    assert "created fact #1" in capsys.readouterr().out
    assert cli.main(["facts", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["category"] == "bikes"
    assert cli.main(["facts", "history", "1"]) == 0
    capsys.readouterr()

    assert cli.main(["status"]) == 0
    assert "notes" in capsys.readouterr().out
    assert cli.main(["duplicates", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["backup"]) == 0
    assert capsys.readouterr().out.strip().endswith(".db")


def test_cli_errors_are_one_line(make_runtime, capsys):
    make_runtime()
    assert cli.main(["ingest", "nope"]) == 1
    assert "error: no source named 'nope'" in capsys.readouterr().err
    assert cli.main(["facts", "confirm", "99"]) == 1


def test_cli_doctor_reports_failures(make_runtime, tmp_path, capsys):
    make_runtime(f'[[sources]]\nname = "gpt"\ntype = "chatgpt-export"\npath = "{tmp_path / "missing"}"\n')
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FAIL source gpt" in out
    assert "database" in out


# ---------------------------------------------------------------------- MCP


def _call(server, name, arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def test_mcp_tools(runtime):
    _seed(runtime)
    server = build_server(runtime)
    names = set()
    for tool in asyncio.run(server.list_tools()):
        names.add(tool.name)
    assert names == {"search", "get_document", "recall", "remember", "update_fact", "list_facts", "list_sources", "find_duplicates",
                     "get_knowledge_page"}

    found = _call(server, "search", {"query": "tomatoes sun"})
    assert found["hits"][0]["sources"][0]["title"] == "Garden"
    document_id = found["hits"][0]["sources"][0]["document_id"]
    document = _call(server, "get_document", {"document_id": document_id})
    assert document["text"] == "tomatoes need sun and water" and document["next_offset"] is None

    created = _call(server, "remember", {"text": "the balcony faces south"})
    assert created["fact"]["status"] == "candidate" and created["fact"]["origin"] == "agent"
    confirmed = _call(server, "update_fact", {"fact_id": created["fact"]["id"], "action": "confirm"})
    assert confirmed["status"] == "active"
    sources = _call(server, "list_sources", {})
    assert sources["sources"]["notes"]["documents"] == 1


# -------------------------------------------------------------------- hooks


def test_session_start_hook_outputs_facts(runtime, monkeypatch, capsys):
    _seed(runtime)
    payload = json.dumps({"hook_event_name": "SessionStart", "cwd": "/tmp", "source": "startup"})
    assert hooks.run_hook("session-start", io.StringIO(payload)) == 0
    output = json.loads(capsys.readouterr().out)
    context = output["hookSpecificOutput"]["additionalContext"]
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "balcony" in context and "search" in context


def test_prompt_hook_injects_only_relevant_items(runtime, capsys):
    _seed(runtime)
    relevant = json.dumps({"prompt": "how much sun do my tomatoes need on the balcony?", "cwd": "/tmp"})
    hooks.run_hook("prompt", io.StringIO(relevant))
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("<knowledge-os>") and "Garden" in context
    unrelated = json.dumps({"prompt": "zzzz qqqq xxxx wwww vvvv", "cwd": "/tmp"})
    hooks.run_hook("prompt", io.StringIO(unrelated))
    assert capsys.readouterr().out == ""
    short = json.dumps({"prompt": "/clear"})
    hooks.run_hook("prompt", io.StringIO(short))
    assert capsys.readouterr().out == ""


def test_hooks_fail_open(runtime, capsys, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(hooks, "prompt_context", broken)
    assert hooks.run_hook("prompt", io.StringIO('{"prompt": "a long enough prompt here"}')) == 0
    assert capsys.readouterr().out == ""
    log = (runtime["config"]["data_dir"] + "/hooks.log")
    assert "boom" in open(log).read()
    # A malformed payload is logged in the configured data directory (never
    # the user's real one) without its content.
    assert hooks.run_hook("prompt", io.StringIO("not json, secret words")) == 0
    assert hooks.run_hook("prompt", io.StringIO("[1, 2]")) == 0
    text = open(log).read()
    assert text.count("input is not a JSON object") == 2
    assert "secret words" not in text and "Traceback" not in text.split("boom")[-1]


def test_prompt_hook_falls_back_to_keywords_when_embedder_is_busy(runtime, capsys, monkeypatch):
    _seed(runtime)
    doc = {"uri": "server", "title": "Server notes", "kind": "note",
           "text": "The nightly job is configured in backup_job.toml next to the backups.", "meta": {}}
    index_document(runtime["db"], runtime["embedder"], runtime["config"], "notes", doc, "g")

    def busy(*args, **kwargs):
        raise EmbeddingError("cannot reach Ollama: timed out")

    monkeypatch.setattr(hooks.memory, "recall", busy)
    with_identifier = json.dumps({"prompt": "what do my notes say about backup_job.toml and backups?", "cwd": "/tmp"})
    assert hooks.run_hook("prompt", io.StringIO(with_identifier)) == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "Keyword matches" in context and "Server notes" in context
    plain_words = json.dumps({"prompt": "how much sun do my tomatoes need on the balcony?", "cwd": "/tmp"})
    assert hooks.run_hook("prompt", io.StringIO(plain_words)) == 0
    assert "Garden" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    only_short_words = json.dumps({"prompt": "is it on or off now? and you?", "cwd": "/tmp"})
    assert hooks.run_hook("prompt", io.StringIO(only_short_words)) == 0
    assert capsys.readouterr().out == ""
    log = open(runtime["config"]["data_dir"] + "/hooks.log").read()
    assert "used keyword fallback" in log


def test_session_end_spawns_detached_capture(make_runtime, monkeypatch):
    make_runtime('[[sources]]\nname = "claude-code"\ntype = "claude-code"\n')
    spawned = []

    class FakePopen:
        def __init__(self, command, **kwargs):
            spawned.append((command, kwargs))

    monkeypatch.setattr(hooks.subprocess, "Popen", FakePopen)
    hooks.run_hook("session-end", io.StringIO('{"transcript_path": "/tmp/session.jsonl"}'))
    command, kwargs = spawned[0]
    assert command[-2:] == ["capture", "/tmp/session.jsonl"]
    assert kwargs["start_new_session"] is True


# ------------------------------------------------------------- integrations


def test_merge_hooks_is_idempotent_and_preserves_others():
    other = {"hooks": [{"type": "command", "command": "other-tool notify"}]}
    settings = {"model": "x", "hooks": {"UserPromptSubmit": [other]}}
    full = integrations.hooks_for("claude-code", context=True)
    once = integrations.merge_hooks(settings, "/opt/kos", full)
    twice = integrations.merge_hooks(once, "/opt/kos", full)
    assert once == twice
    assert once["hooks"]["UserPromptSubmit"][0] == other
    assert once["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"] == "/opt/kos hook prompt"
    assert set(once["hooks"]) == {"SessionStart", "UserPromptSubmit", "SessionEnd"}
    # Re-installing without --context keeps only the capture hook.
    capture_only = integrations.merge_hooks(once, "/opt/kos", integrations.hooks_for("claude-code"))
    assert capture_only["hooks"]["UserPromptSubmit"] == [other]
    assert set(capture_only["hooks"]) == {"UserPromptSubmit", "SessionEnd"}
    removed = integrations.merge_hooks(once, "/opt/kos", {})
    assert removed == settings
    assert settings["hooks"]["UserPromptSubmit"] == [other]


def test_update_claude_hooks_backs_up_and_refuses_bad_json(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "kos_executable", lambda: "/opt/kos")
    path = tmp_path / "settings.json"
    path.write_text('{"theme": "dark"}')
    capture = integrations.hooks_for("claude-code")
    result = integrations.update_claude_hooks(capture, settings_path=path)
    assert result["changed"] and result["backup"]
    assert result["installed"] == {"SessionEnd": "/opt/kos hook session-end"}
    saved = json.loads(path.read_text())
    assert saved["theme"] == "dark" and "SessionEnd" in saved["hooks"]
    assert len(list(tmp_path.glob("settings.json.bak-kos-*"))) == 1
    assert not integrations.update_claude_hooks(capture, settings_path=path)["changed"]
    path.write_text("{broken")
    with pytest.raises(integrations.IntegrationError):
        integrations.update_claude_hooks(capture, settings_path=path)
    assert path.read_text() == "{broken"


def test_update_codex_hooks_keeps_user_hooks_and_round_trips(tmp_path, monkeypatch):
    monkeypatch.setattr(integrations, "kos_executable", lambda: "/opt/kos")
    path = tmp_path / "config.toml"
    original = 'model = "x"\n\n[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\ncommand = "guard"\n\n[hooks.state]\n'
    path.write_text(original)
    full = integrations.hooks_for("codex", context=True)
    result = integrations.update_codex_hooks(full, config_path=path)
    assert result["changed"] and result["backup"] and result["installed"]
    config = tomllib.loads(path.read_text())
    commands = []
    for entry in config["hooks"]["UserPromptSubmit"]:
        commands.append(entry["hooks"][0]["command"])
    assert commands == ["guard", "/opt/kos hook prompt"]
    assert config["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "/opt/kos hook session-start"
    assert config["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"] == 3
    assert not integrations.update_codex_hooks(full, config_path=path)["changed"]
    integrations.update_codex_hooks({}, config_path=path)
    assert path.read_text() == original
    path.write_text("[broken")
    with pytest.raises(integrations.IntegrationError):
        integrations.update_codex_hooks(full, config_path=path)
    assert path.read_text() == "[broken"


# -------------------------------------------------------------- maintenance


def test_duplicates_backup_and_reindex(runtime):
    db, emb, cfg = runtime["db"], runtime["embedder"], runtime["config"]
    text = "identical paragraph shared by two sources"
    for source in ("notes", "mail"):
        index_document(db, emb, cfg, source, {"uri": "x", "title": source, "kind": "note", "text": text, "meta": {}}, "f")
    index_document(db, emb, cfg, "notes", {"uri": "y", "title": "near", "kind": "note",
                                          "text": "identical paragraph shared by two sources!", "meta": {}}, "f")
    report = maintenance.duplicates(db, cfg, emb.dimensions, near=True, threshold=0.9)
    assert report["identical_documents"][0]["copies"] == 2
    assert len(report["shared_chunks"][0]["documents"]) == 2
    assert report["near_duplicates"]
    for _keep_round in range(3):
        maintenance.backup(db, cfg, keep=2)
    backups = list((runtime["config"]["data_dir"] and __import__("pathlib").Path(cfg["data_dir"]) / "backups").glob("kos-*.db"))
    assert 1 <= len(backups) <= 2
    check_embedding_identity(db, emb.model, emb.dimensions)
    from knowledge_os.embedding import HashEmbedder

    result = maintenance.reindex(db, HashEmbedder(dimensions=32, model="hash-small"), cfg, log=lambda message: None)
    assert result["chunks"] == runs.totals(db)["chunks"]
    assert get_meta(db, "embedding_model") == "hash-small"
    assert get_meta(db, "embedding_dimensions") == "32"


def test_http_transport_refuses_non_loopback_hosts():
    from knowledge_os.agents import mcp_server

    assert mcp_server.is_loopback("127.0.0.1") and mcp_server.is_loopback("::1")
    assert mcp_server.is_loopback("localhost")
    assert not mcp_server.is_loopback("0.0.0.0") and not mcp_server.is_loopback("192.168.1.10")
    with pytest.raises(ValueError):
        mcp_server.serve(transport="streamable-http", host="0.0.0.0")


def test_reindex_refuses_to_run_during_an_ingest(runtime):
    from knowledge_os.ingest.pipeline import IngestError, IngestLock

    lock = IngestLock(runtime["config"]["data_dir"])
    lock.acquire()
    try:
        with pytest.raises(IngestError):
            maintenance.reindex(runtime["db"], runtime["embedder"], runtime["config"], log=lambda message: None)
    finally:
        lock.release()


# ------------------------------------------------- CLI characterization


def test_cli_check_source_per_type(tmp_path, monkeypatch):
    present = tmp_path / "export.zip"
    present.write_text("x")
    assert setup_commands._check_source({"type": "jsonl", "path": str(present)}) == ("ok", str(present))
    assert setup_commands._check_source({"type": "chatgpt-export", "path": str(tmp_path / "no")})[0] == "FAIL"
    assert setup_commands._check_source({"type": "notion", "token_env": "SOME_ENV"}) == ("ok", "token available")
    status, detail = setup_commands._check_source({"type": "notion", "token_file": str(tmp_path / "missing")})
    assert status == "FAIL" and "missing" in detail
    status, detail = setup_commands._check_source({"type": "notion", "token_env": "X", "include_pages": ["Notes"]})
    assert status == "FAIL" and "include_pages" in detail
    monkeypatch.setattr(setup_commands.shutil, "which", lambda name: None)
    assert setup_commands._check_source({"type": "gdrive", "remote": "g:"}) == ("FAIL", "rclone is not installed")
    assert setup_commands._check_source({"type": "files"}) == ("ok", "configured")


def test_cli_doctor_reports_installed_client_hooks(make_runtime, tmp_path, monkeypatch, capsys):
    make_runtime()
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text('{"hooks": {"SessionEnd": [{"hooks": [{"command": "/x/kos hook session-end"}]}]}}')
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text("model = 'x'\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setattr(setup_commands, "make_embedder", lambda config: _hash_embedder())
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "ok   Claude Code hooks installed" in out
    assert "warn Codex hooks not installed" in out


def _hash_embedder():
    from knowledge_os.embedding import HashEmbedder

    return HashEmbedder(dimensions=64)


def test_cli_capture_show_and_fact_actions(make_runtime, capsys):
    make_runtime()
    assert cli.main(["capture"]) == 0
    assert cli.main(["show", "42"]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert cli.main(["remember", "uses uv", "--candidate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["fact"]["status"] == "candidate"
    assert cli.main(["facts", "confirm"]) == 2
    assert cli.main(["facts", "supersede", "1"]) == 2
    assert cli.main(["facts", "confirm", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "active"
    assert cli.main(["facts", "supersede", "1", "uses uv and ruff"]) == 0
    assert json.loads(capsys.readouterr().out)["superseded"]["status"] == "superseded"
    assert cli.main(["facts", "retire", "2", "obsolete"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "retired"
    assert cli.main(["recall", "uv", "--json"]) == 0
    assert cli.main(["dream"]) == 0
    assert cli.main(["status", "--json"]) == 0
    capsys.readouterr()


def test_cli_dispatch_closes_db_and_lists_commands(make_runtime, monkeypatch):
    make_runtime()
    closed = []
    real_open = cli.open_runtime

    def tracking_open():
        runtime = real_open()
        runtime["db"] = _ClosingDb(runtime["db"], closed)
        return runtime

    monkeypatch.setattr(cli, "open_runtime", tracking_open)
    assert cli.main(["status"]) == 0
    assert closed == [True]
    commands = set(cli.build_parser()._subparsers._group_actions[0].choices)
    assert commands == {"init", "doctor", "ingest", "capture", "status", "search", "show", "remember", "recall",
                        "facts", "pages", "dream", "review", "duplicates", "backup", "restore", "reindex", "mcp", "dashboard", "hook", "install", "uninstall"}


# A connection wrapper that records close() and delegates everything else.
class _ClosingDb:
    def __init__(self, db, closed):
        self._db = db
        self._closed = closed

    def close(self):
        self._closed.append(True)
        self._db.close()

    def __getattr__(self, name):
        return getattr(self._db, name)


def test_maintenance_empty_hash_is_hash_of_empty_text():
    from knowledge_os.text import content_hash

    assert maintenance._EMPTY_HASH == content_hash("")


def test_cli_capture_fails_when_a_session_source_fails(make_runtime, tmp_path, capsys):
    # D5: the capture timer must see a failing source in the exit status.
    make_runtime(f'[[sources]]\nname = "oc"\ntype = "opencode"\npath = "{tmp_path / "missing.db"}"\n')
    assert cli.main(["capture"]) == 1
    assert "oc: FAILED" in capsys.readouterr().err


def test_hook_with_broken_config_still_logs(tmp_path, monkeypatch, capsys):
    # D6: a malformed configuration made hooks fail with no trace anywhere.
    config_file = tmp_path / "config.toml"
    config_file.write_text("data_dir = [unclosed")
    monkeypatch.setenv("KOS_CONFIG", str(config_file))
    monkeypatch.setenv("KOS_DATA_DIR", str(tmp_path / "data"))
    assert hooks.run_hook("prompt", io.StringIO('{"prompt": "a long enough prompt here"}')) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "hook prompt failed" in (tmp_path / "data" / "hooks.log").read_text()
    assert "hook prompt failed" in captured.err


def test_cli_search_default_k_follows_the_configuration(make_runtime, notes_dir, capsys, tmp_path):
    # Without -k, kos search returned 8 hits whatever search.default_k said.
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    config_file = tmp_path / "config.toml"
    config_file.write_text(config_file.read_text().replace("[hooks]", "[search]\ndefault_k = 1\nmax_per_document = 3\n\n[hooks]"))
    assert cli.main(["ingest"]) == 0
    capsys.readouterr()
    assert cli.main(["search", "tomatoes chain backup", "--keyword", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["hits"]) == 1
    assert cli.main(["search", "tomatoes chain backup", "--keyword", "--json", "-k", "3"]) == 0
    assert len(json.loads(capsys.readouterr().out)["hits"]) == 3
    assert rt["config"]["search"]["default_k"] == 8


def test_backups_in_the_same_second_do_not_overwrite_and_keep_zero_keeps_all(runtime, monkeypatch):
    # D13: a second backup in the same second replaced the first, and
    # --keep 0 fell back to the configured count instead of keeping everything.
    import datetime as real_datetime
    import types

    class FrozenDatetime(real_datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(maintenance, "datetime", types.SimpleNamespace(datetime=FrozenDatetime,
                                                                       timedelta=real_datetime.timedelta))
    paths = set()
    for _ in range(3):
        paths.add(maintenance.backup(runtime["db"], runtime["config"], keep=0))
    assert len(paths) == 3
    folder = next(iter(paths)).parent
    names = sorted(path.name for path in folder.glob("kos-*.db"))
    assert names == ["kos-20260102-030405.db", "kos-20260102-030406.db", "kos-20260102-030407.db"]
    maintenance.backup(runtime["db"], runtime["config"], keep=2)
    assert len(list(folder.glob("kos-*.db"))) == 2


def test_hook_logs_rotate_instead_of_growing_forever(make_runtime, tmp_path, monkeypatch):
    # D14: hooks.log and capture.log grew without bound.
    rt = make_runtime('[[sources]]\nname = "cc"\ntype = "claude-code"\n')
    data_dir = tmp_path / "data"
    big = "x" * (logfiles.LOG_MAX_BYTES + 10)
    (data_dir / "hooks.log").write_text(big)
    (data_dir / "capture.log").write_text(big)
    hooks._log(rt["config"], "fresh line")
    assert (data_dir / "hooks.log.1").read_text() == big
    assert (data_dir / "hooks.log").read_text().endswith("fresh line\n")
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda *args, **kwargs: None)
    hooks.session_end(rt["config"], {"transcript_path": str(tmp_path / "t.jsonl")})
    assert (data_dir / "capture.log.1").read_text() == big
    assert (data_dir / "capture.log").stat().st_size == 0


def test_cli_mcp_command_starts_the_server(monkeypatch):
    # `kos mcp` imports the server lazily; a wrong import path only showed up
    # when the systemd unit started.
    from knowledge_os.agents import mcp_server

    started = []
    monkeypatch.setattr(mcp_server, "serve", lambda **kwargs: started.append(kwargs))
    assert cli.main(["mcp", "--transport", "streamable-http", "--port", "9999"]) == 0
    assert started == [{"transport": "streamable-http", "host": "127.0.0.1", "port": 9999, "path": "/mcp"}]


def test_hook_log_write_failure_is_reported_on_stderr(runtime, monkeypatch, capsys):
    # A hook that could not write hooks.log (disk full, permissions) lost the error silently.
    def refuse(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(hooks, "open", refuse, raising=False)
    hooks._log(runtime["config"], "something failed")
    assert "cannot write" in capsys.readouterr().err


def test_install_reports_the_outcome_of_removing_the_old_registration(monkeypatch):
    # The result of `claude mcp remove` was discarded, even when it failed for a real reason.
    replies = [(1, "No MCP server found with name: knowledge-os"), (0, "Added")]
    monkeypatch.setattr(integrations.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(integrations, "kos_executable", lambda: "/x/kos")
    monkeypatch.setattr(integrations, "_run", lambda command: replies.pop(0))
    result = integrations.register_mcp("claude-code")
    assert result["removed"] == {"code": 1, "output": "No MCP server found with name: knowledge-os"}


def _http_status(server, security, host):
    # Send one MCP initialize request through the real HTTP app with a given Host header.
    from starlette.testclient import TestClient

    app = server.streamable_http_app(transport_security=security)
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    with TestClient(app, base_url=f"http://{host}") as client:
        reply = client.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream"})
    return reply.status_code


def test_http_transport_accepts_only_loopback_and_allowed_host_names(runtime):
    # A proxy such as `tailscale serve` forwards the client's Host header, which the
    # loopback-only check rejected with 421. Names listed in mcp.allowed_hosts now pass.
    from knowledge_os.agents import mcp_server

    runtime["config"]["mcp"] = {"allowed_hosts": ["knowledge.example.ts.net"]}
    server = build_server(runtime)
    security = mcp_server.transport_security(runtime["config"])
    assert _http_status(server, security, "127.0.0.1:8743") == 200
    assert _http_status(server, security, "knowledge.example.ts.net") == 200
    assert _http_status(server, security, "evil.example.com") == 421


def test_allowed_hosts_must_be_plain_host_names(tmp_path):
    from knowledge_os.config import ConfigError, load_config

    for bad in ['"https://knowledge.example.ts.net"', '"*.example.ts.net"', '"host:443"', '42']:
        path = tmp_path / "config.toml"
        path.write_text(f"[mcp]\nallowed_hosts = [{bad}]\n")
        with pytest.raises(ConfigError):
            load_config(path)


def test_cli_capture_skips_a_program_that_is_not_installed_for_this_user(make_runtime, tmp_path, capsys):
    # A second account sharing the data directory has no OpenCode at all: its
    # captures must not fail for that. A full ingest still reports it.
    path = tmp_path / "not-installed" / "opencode.db"
    make_runtime(f'[[sources]]\nname = "oc"\ntype = "opencode"\npath = "{path}"\n')
    assert cli.main(["capture"]) == 0
    assert "oc: skipped" in capsys.readouterr().err
    assert cli.main(["ingest"]) == 1
    assert "oc: FAILED" in capsys.readouterr().err
