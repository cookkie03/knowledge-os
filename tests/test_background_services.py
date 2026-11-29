"""Background ingestion and server supervision: systemd mode, detached fallback, exit codes, units."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import pipeline.resources as resources
import ragcli
import tools.ingest as ingest_tools
import tools.kb as kb_tools
from tools import services

REPO = Path(__file__).resolve().parents[1]
UNIT_DIR = REPO / "deploy" / "systemd"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_tools, "REGISTRY", tmp_path / "registry.yaml")
    monkeypatch.setattr(kb_tools, "KB_ROOT", tmp_path / "kbroot")
    monkeypatch.setattr(kb_tools, "write_kb_env", lambda kb, env=None: None)
    env = {"BASE_PORT": "9700", "ENGINE_PYTHON": "/usr/bin/python3"}
    source = tmp_path / "src"
    source.mkdir()
    kb_tools.add_kb("notes", str(source), port=1, env=env)
    return {"env": env}


# --- start_background --------------------------------------------------------

def test_start_background_uses_the_systemd_unit_when_available(sandbox, monkeypatch):
    calls = []
    monkeypatch.setattr(services, "unit_usable", lambda template, name: True)
    monkeypatch.setattr(services, "unit_is_active", lambda unit: False)
    monkeypatch.setattr(services, "start_unit", lambda unit, block=False: calls.append((unit, block)) or {"ok": True, "error": ""})
    monkeypatch.setattr(ingest_tools, "spawn_detached_job", lambda *a, **k: pytest.fail("must not spawn"))
    result = ingest_tools.start_background("notes", env=sandbox["env"])
    assert result["mode"] == "systemd" and result["pid"] is None
    assert result["unit"] == "lightrag-ingest@notes.service" and result["already_running"] is False
    # Non-blocking: adapters must return at once.
    assert calls == [("lightrag-ingest@notes.service", False)]


def test_start_background_reports_an_already_running_unit(sandbox, monkeypatch):
    monkeypatch.setattr(services, "unit_usable", lambda template, name: True)
    monkeypatch.setattr(services, "unit_is_active", lambda unit: True)
    monkeypatch.setattr(services, "start_unit", lambda unit, block=False: {"ok": True, "error": ""})
    assert ingest_tools.start_background("notes", env=sandbox["env"])["already_running"] is True


def test_start_background_falls_back_when_systemd_refuses(sandbox, monkeypatch):
    monkeypatch.setattr(services, "unit_usable", lambda template, name: True)
    monkeypatch.setattr(services, "unit_is_active", lambda unit: False)
    monkeypatch.setattr(services, "start_unit", lambda unit, block=False: {"ok": False, "error": "boom"})
    monkeypatch.setattr(ingest_tools, "spawn_detached_job", lambda cmd, cwd, log, env=None: 77)
    result = ingest_tools.start_background("notes", env=sandbox["env"])
    assert result["mode"] == "detached" and result["pid"] == 77


def test_detached_fallback_is_wrapped_in_a_memory_scope(sandbox, monkeypatch):
    recorded = []
    monkeypatch.setattr(services, "unit_usable", lambda template, name: False)
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: True)
    monkeypatch.setattr(ingest_tools, "spawn_detached_job", lambda cmd, cwd, log, env=None: recorded.append(cmd) or 5)
    env = dict(sandbox["env"], INGEST_MEMORY_MAX="2G", INGEST_SWAP_MAX="0")
    ingest_tools.start_background("notes", env=env)
    command = recorded[0]
    assert command[:3] == ["systemd-run", "--user", "--scope"]
    assert "MemoryMax=2G" in command and command[-2:] == ["_worker_run", "notes"]


# --- unit helpers ------------------------------------------------------------

def test_kb_unit_rejects_names_that_are_not_plain_instance_names():
    assert services.kb_unit("server", "main-kb") == "lightrag-server@main-kb.service"
    for bad in ("", "a b", "a/b", "x;y", "a@b"):
        with pytest.raises(ValueError):
            services.kb_unit("ingest", bad)


def test_unit_usable_needs_the_installed_template_and_a_reachable_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(services, "_systemd_user_dir", lambda: tmp_path)
    monkeypatch.setattr(services, "systemctl_user", lambda *a: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert services.unit_usable("lightrag-ingest@.service", "notes") is False
    (tmp_path / "lightrag-ingest@.service").write_text("x")
    assert services.unit_usable("lightrag-ingest@.service", "notes") is True
    assert services.unit_usable("lightrag-ingest@.service", "bad name") is False
    monkeypatch.setattr(services, "systemctl_user", lambda *a: SimpleNamespace(returncode=1, stdout="", stderr="no bus"))
    assert services.unit_usable("lightrag-ingest@.service", "notes") is False


def test_start_unit_is_non_blocking_by_default(monkeypatch):
    seen = []
    monkeypatch.setattr(services, "systemctl_user", lambda *a: seen.append(a) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    services.start_unit("lightrag-ingest@notes.service")
    services.start_unit("lightrag-server@notes.service", block=True)
    assert seen[0] == ("start", "--no-block", "lightrag-ingest@notes.service")
    assert seen[1] == ("start", "lightrag-server@notes.service")


def test_set_ingest_timer_enables_the_timer_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(services, "_systemd_user_dir", lambda: tmp_path)
    (tmp_path / "lightrag-ingest@.timer").write_text("x")
    seen = []
    monkeypatch.setattr(services, "systemctl_user", lambda *a: seen.append(a) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    result = services.set_ingest_timer("notes", True)
    assert result["ok"] and result["unit"] == "lightrag-ingest@notes.timer"
    assert ("enable", "--now", "lightrag-ingest@notes.timer") in seen


def test_set_ingest_timer_explains_missing_units(tmp_path, monkeypatch):
    monkeypatch.setattr(services, "_systemd_user_dir", lambda: tmp_path)
    result = services.set_ingest_timer("notes", True)
    assert result["ok"] is False and "install-units" in result["error"]


# --- worker exit codes -------------------------------------------------------

@pytest.mark.parametrize("status,code", [("locked", 75), ("server_down", 69), ("error", 1)])
def test_worker_exit_codes_distinguish_expected_conditions(monkeypatch, status, code):
    monkeypatch.setattr(ragcli.ingest_tools, "run", lambda name, **kw: {"kb": name, "status": status})
    with pytest.raises(SystemExit) as info:
        ragcli.cmd_worker_run(SimpleNamespace(name="notes"))
    assert info.value.code == code


def test_worker_exits_cleanly_on_ok(monkeypatch):
    monkeypatch.setattr(ragcli.ingest_tools, "run", lambda name, **kw: {"kb": name, "status": "ok"})
    ragcli.cmd_worker_run(SimpleNamespace(name="notes"))


# --- server start/stop through systemd --------------------------------------

def test_stop_server_goes_through_systemd_first(monkeypatch):
    stopped = []
    monkeypatch.setattr(services, "unit_usable", lambda template, name: True)
    monkeypatch.setattr(services, "unit_is_active", lambda unit: True)
    monkeypatch.setattr(services, "stop_unit", lambda unit: stopped.append(unit) or {"ok": True, "error": ""})
    monkeypatch.setattr(ragcli, "port_pid", lambda port: None)
    assert ragcli._stop_server({"name": "notes", "port": 1}) is True
    assert stopped == ["lightrag-server@notes.service"]


def test_cmd_start_prefers_the_systemd_unit(monkeypatch, capsys, tmp_path):
    kb = {"name": "notes", "port": 1, "source_dir": str(tmp_path), "data_dir": str(tmp_path)}
    started = []
    monkeypatch.setattr(ragcli, "global_env", lambda: {})
    monkeypatch.setattr(ragcli, "load_registry", lambda env: {"kbs": [kb]})
    monkeypatch.setattr(ragcli, "ensure_kb_dirs", lambda kb: None)
    monkeypatch.setattr(ragcli, "write_kb_env", lambda kb, env=None: None)
    monkeypatch.setattr(ragcli, "_ensure_runtime", lambda env: (None, None))
    monkeypatch.setattr(ragcli, "_kb_server_state", lambda kb: "down")
    monkeypatch.setattr(ragcli, "_wait_for_health", lambda port, timeout=30.0: True)
    monkeypatch.setattr(services, "unit_usable", lambda template, name: True)
    monkeypatch.setattr(services, "start_unit", lambda unit, block=False: started.append((unit, block)) or {"ok": True, "error": ""})
    monkeypatch.setattr(ragcli.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn a plain process"))
    ragcli.cmd_start(SimpleNamespace(name="notes"))
    assert started == [("lightrag-server@notes.service", True)]
    assert "lightrag-server@notes.service" in capsys.readouterr().out


def test_service_parser_accepts_ingest_timer():
    args = ragcli.build_parser().parse_args(["service", "ingest-timer", "notes", "on"])
    assert args.service_cmd == "ingest-timer" and args.state == "on" and args.name == "notes"


# --- shipped unit files ------------------------------------------------------

def unit_text(name: str) -> str:
    return (UNIT_DIR / name).read_text()


def test_ingest_unit_exit_codes_match_the_worker():
    text = unit_text("lightrag-ingest@.service")
    assert f"SuccessExitStatus={ragcli.EXIT_LOCKED}" in text
    assert f"RestartPreventExitStatus={ragcli.EXIT_SERVER_DOWN} {ragcli.EXIT_LOCKED}" in text
    assert "_worker_run %i" in text and "Type=oneshot" in text
    assert re.search(r"^MemoryMax=\S+", text, re.M) and "MemorySwapMax=0" in text


def test_ingest_timer_never_overlaps_a_running_pass():
    text = unit_text("lightrag-ingest@.timer")
    assert "OnUnitInactiveSec=" in text and "Unit=lightrag-ingest@%i.service" in text


def test_server_unit_is_capped_and_restarts():
    text = unit_text("lightrag-server@.service")
    assert "MemoryMax=" in text and "Restart=on-failure" in text


def test_watchdog_checks_http_health_not_just_unit_state():
    text = unit_text("lightrag-watchdog@.service")
    assert "/health" in text and "Requires=" not in text


def test_install_user_units_installs_the_ingest_units_and_fills_tokens(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {"ENGINE_PYTHON": "/venv/bin/python", "LIGHTRAG_SERVER_BIN": "/venv/bin/lightrag-server"}
    installed = services.install_user_units(REPO, home, env=env)
    names = sorted(path.name for path in installed)
    assert "lightrag-ingest@.service" in names and "lightrag-ingest@.timer" in names
    target = home / ".config" / "systemd" / "user"
    for path in target.iterdir():
        assert "__" not in path.read_text().replace("__init__", ""), path.name
    assert "/venv/bin/python" in (target / "lightrag-ingest@.service").read_text()
    assert "/venv/bin/lightrag-server" in (target / "lightrag-server@.service").read_text()
