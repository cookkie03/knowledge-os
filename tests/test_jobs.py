"""The jobs table (ADR 7): store functions, the job recorder, and the CLI
commands that run inside it. Synthetic data, temporary data dirs."""

import os
import signal
import subprocess
import sys
import textwrap

import pytest

from knowledge_os import cli, jobrun
from knowledge_os.store import jobs

DEAD_PID = 2 ** 22 + 12345  # above the default pid_max, so never a live process


def test_a_job_moves_from_running_to_its_end_state(runtime):
    db = runtime["db"]
    job_id = jobs.start(db, "ingest", ["notes"], "cli", os.getpid())
    jobs.progress(db, job_id, "notes: indexing", 3, 10)
    row = jobs.get(db, job_id)
    assert (row["status"], row["stage"], row["done"], row["total"], row["args"]) == (
        "running", "notes: indexing", 3, 10, ["notes"])
    jobs.finish(db, job_id, "failed", summary="1 source failed", error="token ghp_" + "A" * 36 + " refused")
    row = jobs.get(db, job_id)
    assert row["status"] == "failed" and row["finished_at"]
    assert "ghp_" not in row["error"]


def test_a_running_job_whose_process_is_gone_is_lost(runtime):
    db = runtime["db"]
    ghost = jobs.start(db, "reindex", [], "dashboard", DEAD_PID)
    alive = jobs.start(db, "backup", [], "cli", os.getpid())
    listed = {row["id"]: row["status"] for row in jobs.list_jobs(db)}
    assert listed == {ghost: "lost", alive: "running"}
    assert jobs.running(db, "reindex") is None
    assert jobs.running(db, "backup")["id"] == alive
    jobs.start(db, "dream", [], "cli", os.getpid())
    assert db.execute("SELECT status FROM jobs WHERE id = ?", (ghost,)).fetchone()["status"] == "lost"


def test_old_jobs_are_pruned_when_a_job_starts(runtime, monkeypatch):
    db = runtime["db"]
    monkeypatch.setattr(jobs, "KEEP_JOBS", 5)
    for _ in range(8):
        jobs.finish(db, jobs.start(db, "capture", [], "hook", os.getpid()), "ok")
    assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 5


def test_list_filters_by_status_and_kind(runtime):
    db = runtime["db"]
    jobs.finish(db, jobs.start(db, "backup", [], "cli", os.getpid()), "ok")
    jobs.finish(db, jobs.start(db, "ingest", [], "cli", os.getpid()), "failed")
    assert [row["kind"] for row in jobs.list_jobs(db, status="failed")] == ["ingest"]
    assert [row["kind"] for row in jobs.list_jobs(db, kind="backup")] == ["backup"]
    with pytest.raises(ValueError):
        jobs.list_jobs(db, status="sleeping")


# --- the recorder ----------------------------------------------------------------

def test_tracked_records_success_failure_and_origin(runtime, monkeypatch):
    db = runtime["db"]
    monkeypatch.setenv("KOS_JOB_ORIGIN", "systemd")
    with jobrun.tracked(db, "backup", []) as job:
        job.summary = "wrote backup"
    row = jobs.list_jobs(db)[0]
    assert (row["status"], row["origin"], row["summary"]) == ("ok", "systemd", "wrote backup")
    with pytest.raises(RuntimeError):
        with jobrun.tracked(db, "dream", []):
            raise RuntimeError("synthetic failure")
    row = jobs.list_jobs(db)[0]
    assert (row["status"], row["error"]) == ("failed", "synthetic failure")
    monkeypatch.setenv("KOS_JOB_ORIGIN", "somewhere")
    with jobrun.tracked(db, "dream", []):
        pass
    assert jobs.list_jobs(db)[0]["origin"] == "cli"


def test_sigterm_inside_a_job_ends_it_as_cancelled(runtime):
    db = runtime["db"]
    with pytest.raises(KeyboardInterrupt):
        with jobrun.tracked(db, "reindex", []):
            os.kill(os.getpid(), signal.SIGTERM)
    assert jobs.list_jobs(db)[0]["status"] == "cancelled"
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_progress_is_throttled_and_never_written_inside_a_transaction(runtime, monkeypatch):
    db = runtime["db"]
    clock = [100.0]
    monkeypatch.setattr(jobrun.time, "monotonic", lambda: clock[0])
    with jobrun.tracked(db, "ingest", []) as job:
        job_id = job.id
        job.progress("notes: indexing", 1, 10)
        job.progress("notes: indexing", 2, 10)
        assert jobs.get(db, job_id)["done"] == 1
        clock[0] += 2
        db.execute("BEGIN IMMEDIATE")
        job.progress("notes: indexing", 3, 10)
        db.execute("COMMIT")
        assert jobs.get(db, job_id)["done"] == 1
        job.progress("notes: indexing", 4, 10)
        assert jobs.get(db, job_id)["done"] == 4


# --- CLI commands as jobs --------------------------------------------------------

def test_cli_ingest_is_recorded_with_progress(make_runtime, notes_dir):
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    assert cli.main(["ingest", "notes"]) == 0
    row = jobs.list_jobs(rt["db"])[0]
    assert (row["kind"], row["status"], row["args"]) == ("ingest", "ok", ["notes"])
    assert row["total"] == row["done"] > 0
    assert cli.main(["ingest", "nothing-here"]) == 1
    assert jobs.list_jobs(rt["db"])[0]["status"] == "failed"


def test_a_job_process_killed_with_sigterm_is_cancelled(make_runtime):
    rt = make_runtime()
    script = textwrap.dedent("""
        import sys, time
        from knowledge_os.jobrun import tracked
        from knowledge_os.runtime import open_runtime
        runtime = open_runtime()
        with tracked(runtime["db"], "reindex", []):
            print("ready", flush=True)
            time.sleep(30)
    """)
    env = dict(os.environ, KOS_JOB_ORIGIN="dashboard")
    process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, env=env)
    assert process.stdout.readline().strip() == "ready"
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=10)
    row = jobs.list_jobs(rt["db"])[0]
    assert (row["status"], row["origin"]) == ("cancelled", "dashboard")


def test_cli_reindex_reports_chunk_progress(make_runtime, notes_dir):
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    assert cli.main(["ingest"]) == 0
    chunks = rt["db"].execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert cli.main(["reindex"]) == 0
    row = jobs.list_jobs(rt["db"], kind="reindex")[0]
    assert (row["status"], row["done"], row["total"]) == ("ok", chunks, chunks)
    assert row["stage"] == "re-embedding chunks"


def test_session_end_hook_marks_its_capture_as_a_hook_job(make_runtime, monkeypatch):
    import io

    from knowledge_os.agents import hooks

    make_runtime('[[sources]]\nname = "cc"\ntype = "claude-code"\n')
    seen = []
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda command, **kwargs: seen.append(kwargs.get("env")))
    hooks.run_hook("session-end", io.StringIO('{"transcript_path": "/tmp/session.jsonl"}'))
    assert seen[0]["KOS_JOB_ORIGIN"] == "hook"


def test_shipped_units_mark_their_jobs_as_systemd():
    from pathlib import Path

    units = Path(__file__).parent.parent / "deploy" / "systemd"
    for name in ("kos-sync.service", "kos-capture.service", "kos-backup.service"):
        assert "Environment=KOS_JOB_ORIGIN=systemd" in (units / name).read_text(encoding="utf-8")
