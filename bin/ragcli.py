#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover - exercised via monkeypatch in tests
    requests = None

import mcp_clients
from kb_registry import (
    INGEST_SCRIPT,
    MCP_SCRIPT,
    KB_ROOT,
    canonicalize_exclude_specs,
    ensure_kb_dirs,
    expand_exclude_specs,
    find_kb,
    global_env,
    load_registry,
    merged_runtime_env,
    normalize_exclude_specs_for_kb,
    next_port,
    split_exclude_specs,
    save_registry,
    storage_mode,
    write_kb_env,
)


LINUX_SYSTEMD_UNITS = (
    "lightrag-server@.service",
    "lightrag-watchdog@.service",
    "lightrag-mcp@.service",
    "obsidian-mcp-oauth-shim.service",
)
SYSTEMD_TEMPLATE_TOKENS = {
    "__REPO_ROOT__",
    "__ENGINE_PYTHON__",
    "__LIGHTRAG_SERVER_BIN__",
    "__HOME__",
    "__SHIM_WORKDIR__",
    "__SHIM_ENV_FILE__",
}


def _completed_process(args: list[str], returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _normalize_service_name(name: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise SystemExit("Nome servizio mancante.")
    if "." not in normalized:
        normalized = f"{normalized}.service"
    return normalized


def _systemd_user_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def _configured_public_kb(env: dict[str, str]) -> str | None:
    kb_name = env.get("PUBLIC_MCP_KB", "").strip()
    if not kb_name:
        return None
    try:
        registry = load_registry(env)
    except Exception:
        return None
    return kb_name if find_kb(registry, kb_name) else None


def _status_linux_units(env: dict[str, str] | None = None) -> list[str]:
    env = env or global_env()
    public_kb = _configured_public_kb(env)
    if public_kb:
        return [
            f"lightrag-server@{public_kb}.service",
            f"lightrag-watchdog@{public_kb}.service",
            f"lightrag-mcp@{public_kb}.service",
            "obsidian-mcp-oauth-shim.service",
        ]
    return list(LINUX_SYSTEMD_UNITS)


def _manageable_linux_units(env: dict[str, str] | None = None) -> list[str]:
    env = env or global_env()
    public_kb = _configured_public_kb(env)
    units = ["obsidian-mcp-oauth-shim.service"]
    if public_kb:
        units = [
            f"lightrag-server@{public_kb}.service",
            f"lightrag-watchdog@{public_kb}.service",
            f"lightrag-mcp@{public_kb}.service",
            *units,
        ]
    return units


def _unit_template_context(repo_root: Path, home: Path, env: dict[str, str]) -> dict[str, str]:
    shim_workdir = repo_root / "services" / "obsidian-mcp-oauth-shim"
    shim_env_file = shim_workdir / ".env"
    return {
        "__REPO_ROOT__": str(repo_root),
        "__ENGINE_PYTHON__": env["ENGINE_PYTHON"],
        "__LIGHTRAG_SERVER_BIN__": env["LIGHTRAG_SERVER_BIN"],
        "__HOME__": str(home),
        "__SHIM_WORKDIR__": str(shim_workdir),
        "__SHIM_ENV_FILE__": str(shim_env_file),
    }


def install_user_units(repo_root: Path, home: Path, env: dict[str, str] | None = None) -> list[Path]:
    env = env or global_env()
    systemd_dir = home / ".config" / "systemd" / "user"
    systemd_dir.mkdir(parents=True, exist_ok=True)
    context = _unit_template_context(repo_root, home, env)
    installed: list[Path] = []
    for name in LINUX_SYSTEMD_UNITS:
        src = repo_root / "systemd" / name
        text = src.read_text()
        for token, value in context.items():
            text = text.replace(token, value)
        dst = systemd_dir / name
        dst.write_text(text)
        installed.append(dst)
    return installed


def configure_tailscale_funnel(bind_host: str, bind_port: str, public_port: str) -> list[list[str]]:
    return [
        ["tailscale", "serve", "--bg", public_port, f"http://{bind_host}:{bind_port}"],
        ["tailscale", "funnel", "--bg", public_port],
    ]


def _systemctl_user(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["systemctl", "--user", *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return _completed_process(cmd, 127, stderr="systemctl non trovato")


def _journalctl_user(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["journalctl", "--user", *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return _completed_process(cmd, 127, stderr="journalctl non trovato")


def _template_unit_status(unit: str) -> dict[str, object]:
    unit_file = _systemd_user_dir() / unit
    installed = unit_file.is_file()
    return {
        "name": unit,
        "ok": installed,
        "details": "installed" if installed else "missing",
    }


def _service_status(unit: str) -> dict[str, object]:
    if unit.endswith("@.service"):
        return _template_unit_status(unit)
    result = _systemctl_user("is-active", unit)
    details = result.stdout.strip() or result.stderr.strip() or "unknown"
    return {
        "name": unit,
        "ok": result.returncode == 0 and details == "active",
        "details": details,
    }


def _funnel_status(env: dict[str, str]) -> dict[str, object]:
    public_url = env.get("SHIM_PUBLIC_URL", "").strip()
    if not public_url or "your-node.your-tailnet.ts.net" in public_url:
        return {
            "name": "shim_public_url",
            "ok": False,
            "details": public_url or "missing",
        }

    tailscale_bin = shutil.which("tailscale")
    if not tailscale_bin:
        return {"name": "funnel", "ok": False, "details": "tailscale non trovato"}

    result = subprocess.run([tailscale_bin, "funnel", "status"], capture_output=True, text=True)
    output = result.stdout.strip() or result.stderr.strip() or "unknown"
    public_port = env.get("TAILSCALE_FUNNEL_PORT", "8443")
    ok = result.returncode == 0 and (public_url in output or public_port in output)
    return {"name": "funnel", "ok": ok, "details": output}


def _doctor_report() -> list[dict[str, object]]:
    env = global_env()
    engine_python = Path(env["ENGINE_PYTHON"]).expanduser()
    server_bin = Path(env["LIGHTRAG_SERVER_BIN"]).expanduser()

    def _runtime_check(path: Path) -> dict[str, object]:
        if not path.is_file():
            return {"ok": False, "details": "missing"}
        if not os.access(path, os.X_OK):
            return {"ok": False, "details": f"not executable ({path})"}
        return {"ok": True, "details": str(path)}

    runtime = _runtime_check(engine_python)
    server = _runtime_check(server_bin)
    report = [
        {
            "name": "runtime",
            "ok": runtime["ok"],
            "details": runtime["details"],
        },
        {
            "name": "server",
            "ok": server["ok"],
            "details": server["details"],
        },
    ]
    for unit in _status_linux_units(env):
        report.append(_service_status(unit))
    report.append(_funnel_status(env))
    return report


def cmd_doctor(_: argparse.Namespace) -> None:
    report = _doctor_report()
    for item in report:
        print(f"{item['name']}: {item['details']}")
    if not all(bool(item["ok"]) for item in report):
        raise SystemExit(1)


def cmd_service(args: argparse.Namespace) -> None:
    handlers = {
        "status": cmd_service_status,
        "restart": cmd_service_restart,
        "logs": cmd_service_logs,
    }
    handlers[args.service_cmd](args)


def cmd_service_status(args: argparse.Namespace) -> None:
    units = [_normalize_service_name(args.name)] if getattr(args, "name", None) else _status_linux_units(global_env())
    for unit in units:
        status = _service_status(unit)
        print(f"{unit}: {status['details']}")


def cmd_service_restart(args: argparse.Namespace) -> None:
    units = [_normalize_service_name(args.name)] if getattr(args, "name", None) else _manageable_linux_units(global_env())
    for unit in units:
        result = _systemctl_user("restart", unit)
        if result.returncode != 0:
            raise SystemExit(result.stderr.strip() or f"restart fallito: {unit}")
        print(f"restarted {unit}")


def cmd_service_logs(args: argparse.Namespace) -> None:
    units = [_normalize_service_name(args.name)] if getattr(args, "name", None) else _manageable_linux_units(global_env())
    for unit in units:
        result = _journalctl_user("-n", "100", "--no-pager", "-u", unit)
        if len(units) > 1:
            print(f"== {unit} ==")
        output = result.stdout.strip() or result.stderr.strip()
        if output:
            print(output)
        if result.returncode != 0:
            raise SystemExit(result.returncode)


def cmd_service_install_units(_: argparse.Namespace) -> None:
    installed = install_user_units(Path(__file__).resolve().parent.parent, Path.home(), global_env())
    print(f"installed user units: {', '.join(path.name for path in installed)}")


def port_pid(port: int) -> str | None:
    result = subprocess.run(["lsof", "-ti", f"tcp:{port}"], capture_output=True, text=True)
    return result.stdout.strip() or None


def health(port: int) -> bool:
    if requests is None:
        return False
    try:
        return requests.get(f"http://127.0.0.1:{port}/health", timeout=2).ok
    except Exception:
        return False


def _ensure_runtime(env: dict[str, str]) -> tuple[Path, Path]:
    engine_python = Path(env["ENGINE_PYTHON"]).expanduser()
    server_bin = Path(env["LIGHTRAG_SERVER_BIN"]).expanduser()
    missing = [str(p) for p in (engine_python, server_bin) if not p.exists()]
    if missing:
        sys.exit(
            "Runtime condiviso non pronto:\n"
            + "\n".join(f"  - manca {item}" for item in missing)
            + "\nEsegui `./setup.sh` per installare LightRAG + Docling nel runtime unico."
        )
    return engine_python, server_bin


def _wait_for_health(port: int, timeout: float = 30.0) -> bool:
    started = time.time()
    while time.time() - started < timeout:
        if health(port):
            return True
        time.sleep(0.5)
    return False


def _wait_for_port_release(port: int, timeout: float = 10.0) -> bool:
    started = time.time()
    while time.time() - started < timeout:
        if not port_pid(port):
            return True
        time.sleep(0.5)
    return False


def _stop_server(kb: dict) -> bool:
    pid = port_pid(kb["port"])
    if not pid:
        return True
    for part in pid.split():
        subprocess.run(["kill", part], capture_output=True, text=True)
    if _wait_for_port_release(kb["port"]):
        return True
    pid = port_pid(kb["port"])
    if not pid:
        return True
    for part in pid.split():
        subprocess.run(["kill", "-9", part], capture_output=True, text=True)
    return _wait_for_port_release(kb["port"], timeout=3.0)


def _kb_server_state(kb: dict) -> str:
    if health(kb["port"]):
        return "up"
    if port_pid(kb["port"]):
        return "zombie"
    return "down"


def _deregister_all_mcp(kb: dict) -> list[str]:
    mcp_name = f"lightrag-{kb['name']}"
    warnings: list[str] = []
    for client, fn in mcp_clients.REMOVERS.items():
        try:
            rc = fn(mcp_name, Path(kb["source_dir"]))
        except Exception as exc:
            warnings.append(f"{client}: {exc}")
            continue
        if rc != 0:
            warnings.append(f"{client}: exit code {rc}")
    return warnings


def _safe_kb_delete_target(kb: dict) -> Path:
    data_dir = Path(kb["data_dir"]).resolve()
    source_data_dir = (Path(kb["source_dir"]).resolve() / ".lightrag").resolve()
    repo_data_dir = (KB_ROOT / kb["name"]).resolve()
    if data_dir == source_data_dir or data_dir == repo_data_dir:
        return data_dir
    sys.exit(
        f"Refuso di sicurezza: data_dir inattesa per '{kb['name']}': {data_dir}\n"
        f"Attesi solo:\n"
        f"  - {source_data_dir}\n"
        f"  - {repo_data_dir}"
    )


def cmd_add(args: argparse.Namespace) -> None:
    env = global_env()
    registry = load_registry(env)
    if find_kb(registry, args.name):
        sys.exit(f"KB '{args.name}' già esistente.")
    source_dir = Path(args.source_dir).expanduser().resolve()
    if not source_dir.is_dir():
        sys.exit(f"Cartella sorgente inesistente: {source_dir}")
    data_dir = source_dir / ".lightrag"
    kb = {
        "name": args.name,
        "source_dir": str(source_dir),
        "data_dir": str(data_dir),
        "derived_dir": str(data_dir / "derived"),
        "rag_storage": str(data_dir / "rag_storage"),
        "port": args.port or next_port(registry, env),
        "exclude": [],
    }
    ensure_kb_dirs(kb)
    write_kb_env(kb, env)
    registry["kbs"].append(kb)
    save_registry(registry)
    print(f"✓ KB '{args.name}' creata.")
    print(f"  source     : {kb['source_dir']}")
    print(f"  data dir   : {kb['data_dir']}")
    print(f"  rag_storage: {kb['rag_storage']}")
    print(f"  derived    : {kb['derived_dir']}")
    print(f"  porta      : {kb['port']}")
    print(f"\nProssimi passi:\n  ragcli start {args.name}\n  ragcli ingest {args.name}\n  ragcli mcp add {args.name}")


def cmd_list(_: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    if not registry["kbs"]:
        print("Nessuna KB. Crea con: ragcli add <name> <source_dir>")
        return
    print(f"{'NAME':<22}{'PORT':<7}{'MODE':<8}{'SERVER':<8}{'EXCL':<6}SOURCE")
    for kb in registry["kbs"]:
        print(
            f"{kb['name']:<22}{kb['port']:<7}{storage_mode(kb):<8}{_kb_server_state(kb):<8}"
            f"{len(kb.get('exclude', [])):<6}{kb['source_dir']}"
        )


def cmd_exclude_add(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    _canonicalize_kb_excludes(kb)
    patterns = kb.setdefault("exclude", [])
    added: list[str] = []
    input_specs, _ = canonicalize_exclude_specs(split_exclude_specs(args.pattern))
    for spec in input_specs:
        if spec in patterns or spec in added:
            continue
        patterns.append(spec)
        added.append(spec)
    _canonicalize_kb_excludes(kb)
    save_registry(registry)
    write_kb_env(kb)
    if added:
        display, _ = canonicalize_exclude_specs(added)
        print(f"✓ Esclusi da '{args.name}': {', '.join(display)}")
    else:
        print(f"Nessun nuovo pattern da aggiungere per '{args.name}'.")


def cmd_exclude_rm(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    _canonicalize_kb_excludes(kb)
    patterns = kb.get("exclude", [])
    removed: list[str] = []
    targets, _ = canonicalize_exclude_specs(split_exclude_specs(args.pattern))
    for spec in targets:
        if spec not in patterns:
            continue
        patterns.remove(spec)
        removed.append(spec)
    if not patterns:
        kb["exclude"] = []
    save_registry(registry)
    write_kb_env(kb)
    if removed:
        print(f"✓ Rimosse esclusioni da '{args.name}': {', '.join(removed)}")
    else:
        sys.exit(f"Nessun pattern rimosso da '{args.name}'.")


def cmd_exclude_ls(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    changed = _canonicalize_kb_excludes(kb)
    if changed:
        save_registry(registry)
    source_dir = Path(kb["source_dir"])
    data_dir = Path(kb["data_dir"])
    patterns = kb.get("exclude", [])
    if not patterns:
        print(f"Nessuna esclusione definita per '{args.name}'.")
        return

    display_patterns = expand_exclude_specs(patterns, source_dir, data_dir) if args.expanded else patterns
    title = "Esclusioni espanse" if args.expanded else "Esclusioni"
    print(f"{title} per '{args.name}':")
    for pattern in display_patterns:
        print(f"  - {pattern}")


def _canonicalize_kb_excludes(kb: dict) -> bool:
    canonical, changed = normalize_exclude_specs_for_kb(
        kb.get("exclude", []),
        Path(kb["source_dir"]),
    )
    kb["exclude"] = canonical
    return changed


def cmd_start(args: argparse.Namespace) -> None:
    env = global_env()
    registry = load_registry(env)
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    ensure_kb_dirs(kb)
    write_kb_env(kb, env)
    _, server_bin = _ensure_runtime(env)
    state = _kb_server_state(kb)
    if state == "up":
        print(f"'{args.name}' già attiva su :{kb['port']}")
        return
    if state == "zombie":
        sys.exit(
            f"Server '{args.name}' non healthy ma porta :{kb['port']} occupata. "
            f"Esegui `ragcli stop {args.name}` e poi rilancia `ragcli start {args.name}`."
        )
    log_path = Path(kb["data_dir"]) / "lightrag.log"
    with log_path.open("ab") as log_handle:
        subprocess.Popen(
            [
                str(server_bin),
                "--host",
                "127.0.0.1",
                "--port",
                str(kb["port"]),
                "--input-dir",
                kb["source_dir"],
                "--working-dir",
                kb["rag_storage"],
            ],
            cwd=kb["data_dir"],
            env=merged_runtime_env(kb, env),
            stdout=log_handle,
            stderr=log_handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    if not _wait_for_health(kb["port"]):
        sys.exit(
            f"Il server di '{args.name}' non è diventato healthy. "
            f"Controlla il log in {log_path}"
        )
    print(f"✓ Server '{args.name}' attivo su http://127.0.0.1:{kb['port']}")


def cmd_stop(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    state = _kb_server_state(kb)
    if state == "down":
        print(f"'{args.name}' già spenta.")
        return
    if not _stop_server(kb):
        sys.exit(
            f"Impossibile fermare '{args.name}' su :{kb['port']}. "
            f"Controlla manualmente il processo {port_pid(kb['port']) or '?'}."
        )
    print(f"✓ Server '{args.name}' fermato.")


def cmd_remove(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    state = _kb_server_state(kb)
    if state != "down":
        sys.exit(
            f"Fermare prima il server di '{args.name}' con `ragcli stop {args.name}`."
        )
    delete_target = _safe_kb_delete_target(kb)
    mcp_warnings = _deregister_all_mcp(kb)
    registry["kbs"] = [entry for entry in registry["kbs"] if entry["name"] != args.name]
    save_registry(registry)
    if delete_target.exists():
        shutil.rmtree(delete_target)
    print(f"✓ KB '{args.name}' rimossa.")
    print(f"  source preservata: {kb['source_dir']}")
    print(f"  stato eliminato   : {delete_target}")
    if mcp_warnings:
        print("\nAvvisi durante la pulizia MCP:")
        for warning in mcp_warnings:
            print(f"  - {warning}")


def cmd_ingest(args: argparse.Namespace) -> None:
    env = global_env()
    registry = load_registry(env)
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    engine_python, _ = _ensure_runtime(env)
    state = _kb_server_state(kb)
    if state == "down":
        sys.exit(
            f"Server '{args.name}' non attivo. Avvialo prima con `ragcli start {args.name}`."
        )
    if state == "zombie":
        sys.exit(
            f"Server '{args.name}' non healthy su :{kb['port']}. "
            f"Esegui `ragcli stop {args.name}`, poi `ragcli start {args.name}`, quindi riprova."
        )
    write_kb_env(kb, env)
    cmd = [str(engine_python), str(INGEST_SCRIPT), "--kb", args.name]
    if args.force:
        cmd.append("--force")
    sys.exit(subprocess.call(cmd, env=merged_runtime_env(kb, env)))


def cmd_move(args: argparse.Namespace) -> None:
    env = global_env()
    registry = load_registry(env)
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    if _kb_server_state(kb) != "down":
        sys.exit(
            f"Fermare prima il server di '{args.name}' con `ragcli stop {args.name}`."
        )
    current = Path(kb["data_dir"]).resolve()
    if storage_mode(kb) == "source":
        destination = (KB_ROOT / kb["name"]).resolve()
    else:
        destination = (Path(kb["source_dir"]) / ".lightrag").resolve()
    if current == destination:
        print(f"Nessuno spostamento necessario: già in {destination}")
        return
    if destination.exists() and any(destination.iterdir()):
        sys.exit(f"Destinazione non vuota: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if current.exists():
        shutil.move(str(current), str(destination))
    else:
        destination.mkdir(parents=True, exist_ok=True)
    kb["data_dir"] = str(destination)
    kb["derived_dir"] = str(destination / "derived")
    kb["rag_storage"] = str(destination / "rag_storage")
    ensure_kb_dirs(kb)
    write_kb_env(kb, env)
    save_registry(registry)
    print(f"✓ KB '{args.name}' spostata in {destination}")


def cmd_mcp_add(args: argparse.Namespace) -> None:
    env = global_env()
    registry = load_registry(env)
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    engine_python, _ = _ensure_runtime(env)
    mcp_name = f"lightrag-{args.name}"
    clients = list(mcp_clients.CLIENTS) if args.client == "all" else [args.client]
    rc = 0
    for client in clients:
        if len(clients) > 1:
            print(f"\n== {client} ==")
        fn = mcp_clients.CLIENTS[client]
        if fn(mcp_name, engine_python, MCP_SCRIPT, args.name, args.print_only, Path(kb["source_dir"])) != 0:
            rc = 1
    sys.exit(rc)


def cmd_mcp_rm(args: argparse.Namespace) -> None:
    registry = load_registry(global_env())
    kb = find_kb(registry, args.name)
    if not kb:
        sys.exit(f"KB '{args.name}' non trovata.")
    mcp_name = f"lightrag-{args.name}"
    clients = list(mcp_clients.REMOVERS) if args.client == "all" else [args.client]
    rc = 0
    for client in clients:
        if len(clients) > 1:
            print(f"\n== {client} ==")
        fn = mcp_clients.REMOVERS[client]
        try:
            if fn(mcp_name, Path(kb["source_dir"])) != 0:
                rc = 1
        except Exception as exc:
            print(f"Errore durante la de-registrazione da {client}: {exc}")
            rc = 1
    sys.exit(rc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ragcli",
        description="CLI minimale per gestire KB LightRAG WebUI-first con runtime condiviso.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    doctor = sub.add_parser("doctor", help="verifica runtime, config, servizi e publish")
    doctor.set_defaults(func=cmd_doctor)

    add = sub.add_parser("add", help="crea una KB puntando a una cartella sorgente")
    add.add_argument("name")
    add.add_argument("source_dir")
    add.add_argument("--port", type=int, help="porta del server LightRAG")
    add.set_defaults(func=cmd_add)

    list_cmd = sub.add_parser("list", help="elenca le KB registrate")
    list_cmd.set_defaults(func=cmd_list)

    ingest = sub.add_parser("ingest", help="sync incrementale della sorgente verso la KB già avviata")
    ingest.add_argument("name")
    ingest.add_argument("--force", action="store_true", help="rigenera derivati e riallinea forzatamente la KB")
    ingest.set_defaults(func=cmd_ingest)

    exclude_help = (
        "Pattern glob stile fnmatch.\n"
        "- usa / finale per indicare una cartella: 'agent/' prende la cartella top-level 'agent'; 'notes/agent/' prende quel path specifico\n"
        "- usa * per i file: '*.txt' prende tutti i file txt; 'agent*' prende agent.md, agentico.md, ecc.\n"
        "- usa '.*/' per dire 'tutte le cartelle top-level che iniziano con .' nella KB; l'espansione avviene live con 'ls --expanded' e durante ingest\n"
        "- puoi passare più pattern nella stessa istruzione, separati da spazi oppure con virgole o ';'\n"
        "- 'ls' mostra le regole salvate; 'ls --expanded' mostra l'espansione corrente delle cartelle\n"
        "- quota sempre i pattern per evitare l'espansione della shell\n"
        "Esempi:\n"
        "  ragcli exclude add second-brain '*.txt' 'agent*' 'agent/'\n"
        "  ragcli exclude add second-brain '.*/'\n"
        "  ragcli exclude add second-brain '.claude/' '.codex/' '.git/'\n"
        "  ragcli exclude ls second-brain --expanded\n"
    )
    exclude = sub.add_parser(
        "exclude",
        help="gestione pattern di esclusione",
        description=exclude_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    exclude_sub = exclude.add_subparsers(dest="exclude_cmd", required=True)
    ex_add = exclude_sub.add_parser(
        "add",
        help="aggiunge uno o più pattern di esclusione",
        description=exclude_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ex_add.add_argument("name")
    ex_add.add_argument("pattern", nargs="+")
    ex_add.set_defaults(func=cmd_exclude_add)
    ex_rm = exclude_sub.add_parser(
        "rm",
        help="rimuove uno o più pattern di esclusione",
        description=exclude_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ex_rm.add_argument("name")
    ex_rm.add_argument("pattern", nargs="+")
    ex_rm.set_defaults(func=cmd_exclude_rm)
    ex_ls = exclude_sub.add_parser(
        "ls",
        help="elenca i pattern di esclusione della KB",
        description=exclude_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ex_ls.add_argument("name")
    ex_ls.add_argument("--expanded", action="store_true", help="mostra l'espansione live delle cartelle escluse")
    ex_ls.set_defaults(func=cmd_exclude_ls)

    start = sub.add_parser("start", help="avvia il server di una KB")
    start.add_argument("name")
    start.set_defaults(func=cmd_start)

    stop = sub.add_parser("stop", help="ferma il server di una KB")
    stop.add_argument("name")
    stop.set_defaults(func=cmd_stop)

    remove = sub.add_parser("remove", help="elimina tutta la KB preservando solo i file sorgente")
    remove.add_argument("name")
    remove.set_defaults(func=cmd_remove)

    mcp = sub.add_parser("mcp", help="registra o rimuove l'MCP nei client supportati")
    mcp_sub = mcp.add_subparsers(dest="mcp_cmd", required=True)
    mcp_add = mcp_sub.add_parser("add", help="registra l'MCP della KB")
    mcp_add.add_argument("name")
    mcp_add.add_argument("--client", choices=list(mcp_clients.CLIENTS) + ["all"], default="claude-code")
    mcp_add.add_argument("--print-only", action="store_true")
    mcp_add.set_defaults(func=cmd_mcp_add)
    mcp_rm = mcp_sub.add_parser("rm", help="rimuove l'MCP della KB")
    mcp_rm.add_argument("name")
    mcp_rm.add_argument("--client", choices=list(mcp_clients.REMOVERS) + ["all"], default="claude-code")
    mcp_rm.set_defaults(func=cmd_mcp_rm)

    move = sub.add_parser("move", help="sposta la data_dir tra source path e repo locale")
    move.add_argument("name")
    move.set_defaults(func=cmd_move)

    service = sub.add_parser("service", help="gestione servizi Linux systemd --user")
    service_sub = service.add_subparsers(dest="service_cmd", required=True)
    service_status = service_sub.add_parser("status", help="mostra stato servizi")
    service_status.add_argument("name", nargs="?")
    service_status.set_defaults(func=cmd_service_status)
    service_restart = service_sub.add_parser("restart", help="riavvia un servizio")
    service_restart.add_argument("name", nargs="?")
    service_restart.set_defaults(func=cmd_service_restart)
    service_logs = service_sub.add_parser("logs", help="mostra log di un servizio")
    service_logs.add_argument("name", nargs="?")
    service_logs.set_defaults(func=cmd_service_logs)
    service_install = service_sub.add_parser("install-units", help="installa le unit systemd --user del repo")
    service_install.set_defaults(func=cmd_service_install_units)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
