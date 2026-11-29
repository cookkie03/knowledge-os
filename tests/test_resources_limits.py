"""Memory protection for heavy child processes: limits, gate, OOM handling and light retry."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import pipeline.parsers as parsers
import pipeline.resources as resources
from pipeline.parsers import (
    InsufficientMemoryError,
    LinuxConfigurationError,
    ParserOOMError,
    build_docling_visual_code,
    get_linux_docling_config,
    light_docling_config,
    parse_visual_document,
    run_docling_subprocess,
)


# --- validate_limit ----------------------------------------------------------

def test_validate_limit_accepts_sizes_and_rejects_injection():
    assert resources.validate_limit("4g", "x") == "4G"
    assert resources.validate_limit(" 512M ", "x") == "512M"
    assert resources.validate_limit("Infinity", "x") == "infinity"
    assert resources.validate_limit("", "x") == ""
    assert resources.validate_limit("0", "x") == "0"
    for bad in ("4G; rm -rf /", "-1", "4 G", "1.5G", "MemoryMax=1G"):
        with pytest.raises(ValueError):
            resources.validate_limit(bad, "x")


# --- limited_command ---------------------------------------------------------

def test_limited_command_wraps_in_scope_when_available(monkeypatch):
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: True)
    command = resources.limited_command(["python", "-c", "pass"], memory_max="4G", memory_high="3G",
                                        swap_max="0", nice=10)
    assert command[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert "MemoryMax=4G" in command and "MemoryHigh=3G" in command and "MemorySwapMax=0" in command
    assert command[-3:] == ["python", "-c", "pass"]
    assert "nice" in command


def test_limited_command_degrades_without_systemd(monkeypatch):
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: False)
    command = resources.limited_command(["python", "x"], memory_max="4G")
    assert command == ["python", "x"]


def test_limited_command_without_limits_is_unchanged(monkeypatch):
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: True)
    assert resources.limited_command(["a", "b"]) == ["a", "b"]


def test_limited_command_rejects_bad_limit(monkeypatch):
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: True)
    with pytest.raises(ValueError):
        resources.limited_command(["a"], memory_max="4G --property=x")


# --- memory gate -------------------------------------------------------------

def test_memory_shortage_reports_low_memory_and_pressure(monkeypatch):
    monkeypatch.setattr(resources, "read_available_mb", lambda: 500)
    monkeypatch.setattr(resources, "read_memory_pressure", lambda: 5.0)
    assert "500 MiB" in resources.memory_shortage(1500, 40)
    monkeypatch.setattr(resources, "read_available_mb", lambda: 4000)
    monkeypatch.setattr(resources, "read_memory_pressure", lambda: 80.0)
    assert "pressure" in resources.memory_shortage(1500, 40)
    monkeypatch.setattr(resources, "read_memory_pressure", lambda: 1.0)
    assert resources.memory_shortage(1500, 40) == ""


def test_unknown_readings_never_block(monkeypatch):
    monkeypatch.setattr(resources, "read_available_mb", lambda: None)
    monkeypatch.setattr(resources, "read_memory_pressure", lambda: None)
    assert resources.memory_shortage(1500, 40) == ""


def test_proc_readers_parse_files(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nMemAvailable:    2097152 kB\n")
    pressure = tmp_path / "pressure"
    pressure.write_text("some avg10=12.50 avg60=1.00 avg300=0.00 total=1\nfull avg10=3.00 avg60=0 avg300=0 total=1\n")
    assert resources.read_available_mb(str(meminfo)) == 2048
    assert resources.read_memory_pressure(str(pressure)) == 12.5
    assert resources.read_available_mb(str(tmp_path / "missing")) is None
    assert resources.read_memory_pressure(str(tmp_path / "missing")) is None


def test_wait_for_memory_gives_up_after_deadline(monkeypatch):
    monkeypatch.setattr(resources, "memory_shortage", lambda *_: "tight")
    monkeypatch.setattr(resources.time, "sleep", lambda _s: None)
    assert resources.wait_for_memory(1500, 40, max_wait=0, poll=0) == "tight"


def test_wait_for_memory_returns_when_memory_frees_up(monkeypatch):
    answers = iter(["tight", "tight", ""])
    monkeypatch.setattr(resources, "memory_shortage", lambda *_: next(answers))
    monkeypatch.setattr(resources.time, "sleep", lambda _s: None)
    assert resources.wait_for_memory(1500, 40, max_wait=60, poll=0) == ""


# --- run_docling_subprocess --------------------------------------------------

LIMITS = {"memory_max": "", "memory_high": "", "swap_max": "", "nice": 0,
          "min_available_mb": 0, "max_pressure": 0, "memory_wait": 0}


def test_sigkilled_child_becomes_oom_error():
    code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
    with pytest.raises(ParserOOMError, match="ran out of memory"):
        run_docling_subprocess(sys.executable, code, timeout=30, label="probe")


def test_ordinary_failure_is_not_oom():
    with pytest.raises(parsers.ParserError) as info:
        run_docling_subprocess(sys.executable, "import sys; sys.exit(3)", timeout=30, label="x")
    assert not isinstance(info.value, ParserOOMError)


def test_limits_path_runs_and_returns_stdout(monkeypatch):
    monkeypatch.setattr(resources, "systemd_scope_available", lambda: False)
    out = run_docling_subprocess(sys.executable, "print('ok')", timeout=30, label="x", limits=LIMITS)
    assert out.strip() == "ok"


def test_gate_blocks_the_child_when_memory_stays_short(monkeypatch):
    started = []
    monkeypatch.setattr(parsers, "wait_for_memory", lambda *_a, **_k: "only 10 MiB available")
    monkeypatch.setattr(parsers.subprocess, "run", lambda *a, **k: started.append(a))
    with pytest.raises(InsufficientMemoryError, match="only 10 MiB"):
        run_docling_subprocess(sys.executable, "print(1)", timeout=30, label="x", limits=LIMITS)
    assert started == []


# --- config ------------------------------------------------------------------

def test_config_exposes_limits_and_threads():
    cfg = get_linux_docling_config({"DOCLING_PLATFORM": "linux", "DOCLING_NUM_THREADS": "2",
                                    "DOCLING_MEMORY_MAX": "6g", "DOCLING_SWAP_MAX": "0"})
    assert cfg["num_threads"] == 2 and cfg["memory_max"] == "6G" and cfg["swap_max"] == "0"
    assert cfg["light"] is False and cfg["table_mode"] == "ACCURATE"


def test_config_rejects_bad_memory_and_table_mode():
    with pytest.raises(ValueError):
        get_linux_docling_config({"DOCLING_PLATFORM": "linux", "DOCLING_MEMORY_MAX": "lots"})
    with pytest.raises(LinuxConfigurationError):
        get_linux_docling_config({"DOCLING_PLATFORM": "linux", "DOCLING_TABLE_MODE": "x); import os"})


def test_visual_code_uses_configured_threads_and_table_mode(tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    cfg = get_linux_docling_config({"DOCLING_PLATFORM": "linux", "DOCLING_NUM_THREADS": "3"})
    assert "num_threads=3" in build_docling_visual_code(pdf, cfg, force_full_page=False)
    light = light_docling_config(cfg)
    code = build_docling_visual_code(pdf, light, force_full_page=False)
    assert "TableFormerMode.FAST" in code and "images_scale = 1.0" in code
    assert "do_formula_enrichment = False" in code and "do_code_enrichment = False" in code


# --- OOM retry in the visual parser -----------------------------------------

def make_pdf(tmp_path: Path) -> Path:
    pdf = tmp_path / "big.pdf"
    pdf.write_bytes(b"%PDF-1.4 dummy")
    return pdf


def test_visual_parse_retries_once_in_light_mode_after_oom(tmp_path):
    calls = []

    def runner(python_bin, code, timeout, label):
        calls.append(code)
        if "probe" in label:
            return "readable text " * 20
        if len(calls) == 2:
            raise ParserOOMError("killed")
        return "# converted"

    parsed = parse_visual_document(make_pdf(tmp_path), env={"DOCLING_PLATFORM": "linux"}, runner=runner)
    assert parsed["text_content"] == "# converted"
    assert parsed["metadata"]["light_mode"] is True
    # probe, failed heavy attempt, then probe and conversion again in light mode
    assert len(calls) == 4 and "TableFormerMode.FAST" in calls[-1]


def test_visual_parse_gives_up_when_light_mode_also_ooms(tmp_path):
    def runner(python_bin, code, timeout, label):
        if "probe" in label:
            return "readable text " * 20
        raise ParserOOMError("killed")

    with pytest.raises(ParserOOMError):
        parse_visual_document(make_pdf(tmp_path), env={"DOCLING_PLATFORM": "linux"}, runner=runner)


def test_visual_parse_does_not_retry_other_errors(tmp_path):
    calls = []

    def runner(python_bin, code, timeout, label):
        calls.append(label)
        if "probe" in label:
            return "readable text " * 20
        raise parsers.ParserError("boom")

    with pytest.raises(parsers.ParserError, match="boom"):
        parse_visual_document(make_pdf(tmp_path), env={"DOCLING_PLATFORM": "linux"}, runner=runner)
    assert len(calls) == 2


def test_normal_parse_is_not_marked_light(tmp_path):
    def runner(python_bin, code, timeout, label):
        return "readable text " * 20 if "probe" in label else "# fine"

    parsed = parse_visual_document(make_pdf(tmp_path), env={"DOCLING_PLATFORM": "linux"}, runner=runner)
    assert parsed["metadata"]["light_mode"] is False
