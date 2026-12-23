"""Background work on a small machine (ADR 13). Memory, pressure and time are
simulated: nothing here uses up real memory or waits for real."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from knowledge_os import background, cli, maintenance
from knowledge_os.background import MB, Background, Postponed
from knowledge_os.config import ConfigError, load_config
from knowledge_os.dashboard import jobs as dashboard_jobs
from knowledge_os.embedding import BACKGROUND_BATCH, HashEmbedder, OllamaEmbedder
from knowledge_os.ingest import pipeline
from knowledge_os.store import jobs, runs
from knowledge_os.store.db import get_meta, run_in_transaction, set_meta

EMBEDDER = "embed:1"
MODEL = "chat:1"


class Machine:
    """A simulated machine: its memory, its clock and its Ollama server."""

    def __init__(self, monkeypatch, tmp_path):
        self.available = 4000 * MB
        self.pressure = 0.0
        self.now = 0.0
        self.sleeps = []
        self.on_sleep = lambda: None
        self.reasons = []
        self.loaded = {}
        self.installed = {EMBEDDER: 600 * MB, MODEL: 3000 * MB}
        self.unloaded = []
        monkeypatch.setattr(background, "available_memory", lambda: self.available)
        monkeypatch.setattr(background, "memory_pressure", lambda: self.pressure)
        monkeypatch.setattr(background, "_ollama", self._ollama)
        self.config = {
            "data_dir": str(tmp_path), "embedding": {"model": EMBEDDER}, "llm": {"model": MODEL},
            "background": {"min_available_mb": 1000, "max_memory_pressure": 20, "rest": 0.5},
        }

    def _ollama(self, url, path, payload=None, timeout=10):
        if path == "/api/generate":
            assert payload["keep_alive"] == 0
            self.unloaded.append(payload["model"])
            self.available += self.loaded.pop(payload["model"])
            return {}
        sizes = self.loaded if path == "/api/ps" else self.installed
        return {"models": [{"name": name, "size": size} for name, size in sizes.items()]}

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        # Jobs may wait without limit, and simulated time passes at once: without
        # this, a mistake in a test would keep it running forever.
        assert self.now < 86400, f"waited a whole day: {self.reasons[-1:]}"
        self.on_sleep()

    def background(self, **kwargs):
        return Background(self.config, report=self.reasons.append, clock=lambda: self.now, sleep=self.sleep, **kwargs)


URL = "http://127.0.0.1:1"


@pytest.fixture
def machine(monkeypatch, tmp_path):
    return Machine(monkeypatch, tmp_path)


def test_low_memory_makes_work_wait_and_then_go_on(machine):
    machine.available = 300 * MB

    def free_memory_later():
        if len(machine.sleeps) == 8:
            machine.available = 1500 * MB

    machine.on_sleep = free_memory_later
    with machine.background().step():
        pass
    assert machine.sleeps == [2, 4, 8, 16, 32, 60, 60, 60]
    assert machine.reasons[0] == "memory too low: 300 MB available, 1000 MB needed"
    assert machine.reasons[-1] == ""


def test_memory_pressure_makes_work_wait(machine):
    machine.pressure = 45.0
    machine.on_sleep = lambda: setattr(machine, "pressure", 1.0)
    with machine.background().step(EMBEDDER, URL):
        pass
    assert "pressure 45%" in machine.reasons[0] and len(machine.sleeps) == 1


def test_a_limited_wait_ends_as_postponed(machine):
    machine.available = 0
    ran = []
    with pytest.raises(Postponed, match="memory too low"):
        with machine.background(max_wait=100).step():
            ran.append(True)
    assert not ran and 100 <= machine.now < 200


def test_a_unit_is_followed_by_a_rest(machine):
    with machine.background().step():
        machine.now += 10
    assert machine.sleeps == [5]


def test_an_unloaded_model_needs_room_for_itself(machine):
    # 1000 MB of reserve, 1.3 times the file, and what its prompt cache will add.
    machine.available = 5800 * MB
    assert "5900 MB needed" in machine.background().may_continue(MODEL, URL, max_wait=0)
    machine.available = 5900 * MB
    assert machine.background().may_continue(MODEL, URL, max_wait=0) == ""


def test_only_one_of_our_models_is_loaded_at_a_time(machine):
    machine.loaded = {EMBEDDER: 1200 * MB, "someone-else:1": 900 * MB}
    machine.available = 5000 * MB
    room = machine.background()
    assert room.may_continue(MODEL, URL) == ""
    assert machine.unloaded == [EMBEDDER]
    assert machine.reasons == [f"unloading {EMBEDDER}", ""]
    assert "someone-else:1" in machine.loaded
    # A search loads the embedder again: it leaves before the next question.
    machine.loaded = {MODEL: 3900 * MB, EMBEDDER: 1200 * MB}
    assert room.may_continue(MODEL, URL) == ""
    assert machine.unloaded == [EMBEDDER, EMBEDDER]


# A machine whose model server keeps every prompt: each question takes memory
# that only unloading the model gives back. Returns `ask`, which plays one question.
def _growing_model(machine, per_question):
    grown = [0]
    unload = machine._ollama

    def ollama(url, path, payload=None, timeout=10):
        if path == "/api/generate" and payload["model"] == MODEL:
            machine.available += grown[0]
            grown[0] = 0
            if MODEL not in machine.loaded:
                return {}
        return unload(url, path, payload, timeout)

    def ask():
        if MODEL not in machine.loaded:
            machine.loaded[MODEL] = 3900 * MB
            machine.available -= 3900 * MB
        grown[0] += per_question
        machine.available -= per_question
        return grown[0]

    background._ollama = ollama  # undone by the monkeypatch of the fixture
    return ask


def test_a_model_is_unloaded_before_its_prompt_cache_grows_too_large(machine):
    machine.available = 7000 * MB
    ask = _growing_model(machine, 105 * MB)
    room = machine.background()
    most = 0
    for _question in range(50):
        assert room.may_continue(MODEL, URL) == ""
        most = max(most, ask())
    assert most == background.QUESTIONS_PER_LOAD * 105 * MB
    assert machine.unloaded == [MODEL] * 6
    assert f"unloading {MODEL} to empty its prompt cache" in machine.reasons


def test_a_model_that_grows_faster_is_unloaded_when_memory_drops(machine):
    machine.available = 6000 * MB
    ask = _growing_model(machine, 500 * MB)
    room = machine.background()
    for _question in range(10):
        assert room.may_continue(MODEL, URL) == ""
        ask()
        assert machine.available >= 600 * MB
    assert len(machine.unloaded) == 4


def test_a_model_found_loaded_starts_with_an_empty_cache(machine):
    machine.loaded = {MODEL: 3900 * MB}
    machine.available = 3000 * MB
    room = machine.background()
    assert room.may_continue(MODEL, URL) == ""
    assert machine.unloaded == [MODEL]
    room.close()  # or the step below would wait for the reservation
    # The embedder keeps no prompts, so it is not unloaded for this.
    machine.loaded = {EMBEDDER: 1200 * MB}
    with machine.background().step(EMBEDDER, URL):
        pass
    assert machine.unloaded == [MODEL]


def test_the_model_is_given_back_while_waiting_under_pressure(machine):
    machine.available = 7000 * MB
    ask = _growing_model(machine, 105 * MB)
    room = machine.background()
    assert room.may_continue(MODEL, URL) == ""
    ask()
    machine.pressure = 60
    assert "pressure 60%" in room.may_continue(MODEL, URL, max_wait=100)
    assert machine.unloaded == [MODEL]


def test_watch_stops_a_question_when_memory_runs_short(machine):
    stopped = threading.Event()
    machine.available = 900 * MB  # under the reserve, but enough to finish a question
    with machine.background().watch(stopped.set) as watch:
        assert not stopped.wait(1.2)
        machine.available = 600 * MB
        assert stopped.wait(10)
    assert watch.reason == "memory ran short during a question: 600 MB available"


def test_watch_ignores_a_short_peak_of_pressure(machine):
    watch = background.MemoryWatch(lambda: None, 700 * MB, 30, clock=lambda: machine.now)
    machine.pressure = 80
    assert watch.shortage() == ""
    machine.now += 9
    assert watch.shortage() == ""
    machine.pressure = 5
    assert watch.shortage() == ""
    machine.pressure = 80
    machine.now += 9
    assert watch.shortage() == ""
    machine.now += 10
    assert "pressure 80%" in watch.shortage()


def test_the_embedder_stays_loaded_when_unloading_it_is_not_enough(machine):
    machine.loaded = {EMBEDDER: 1200 * MB}
    machine.available = 2000 * MB
    assert "memory too low" in machine.background().may_continue(MODEL, URL, max_wait=0)
    assert machine.unloaded == []


def test_searches_go_first_but_cannot_stop_the_work(machine, monkeypatch):
    background.note_interactive(machine.config["data_dir"])
    monkeypatch.setattr(background, "QUIET_SECONDS", 3600)
    with machine.background().step(EMBEDDER, URL):
        pass
    assert set(machine.reasons) == {background.INTERACTIVE_REASON, ""}
    assert sum(machine.sleeps) == background.MAX_YIELD
    # Work that loads no model does not compete with a search.
    machine.sleeps.clear()
    machine.background().wait_for_room()
    assert machine.sleeps == []


def test_a_model_is_reserved_until_released(machine):
    machine.available = 6000 * MB
    first = machine.background()
    second = machine.background()
    assert first.may_continue(MODEL, URL) == ""
    assert second.may_continue(EMBEDDER, URL, max_wait=0) == "another job is using a model"
    first.close()
    machine.loaded = {}
    assert second.may_continue(EMBEDDER, URL, max_wait=0) == ""
    second.close()
    # While a step rests, others may take their turn.
    held = []

    def probe():
        held.append(second.may_continue(EMBEDDER, URL, max_wait=0))
        second.close()

    machine.on_sleep = probe
    with first.step(EMBEDDER, URL):
        machine.now += 4
    assert held[0] == ""


def test_a_killed_process_frees_its_reservation(machine, tmp_path):
    script = textwrap.dedent("""
        import fcntl, sys, time
        handle = open(sys.argv[1], "a")
        fcntl.flock(handle, fcntl.LOCK_EX)
        print("held", flush=True)
        time.sleep(60)
    """)
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path / background.LOCK_NAME)],
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "held"
    assert machine.background().may_continue(EMBEDDER, URL, max_wait=0) == "another job is using a model"
    process.kill()
    process.wait(timeout=10)
    assert machine.background().may_continue(EMBEDDER, URL, max_wait=0) == ""


def test_readings_of_this_machine_are_plausible_or_unknown():
    available = background.available_memory()
    pressure = background.memory_pressure()
    assert available is None or available > 0
    assert pressure is None or 0 <= pressure <= 100


def test_unknown_readings_do_not_block(machine, monkeypatch):
    monkeypatch.setattr(background, "available_memory", lambda: None)
    monkeypatch.setattr(background, "memory_pressure", lambda: None)
    assert machine.background().may_continue(EMBEDDER, URL, max_wait=0) == ""


def test_background_embedding_uses_one_model_in_small_requests(machine):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((body["model"], len(body["input"])))
            data = json.dumps({"embeddings": [[1.0, 0.0]] * len(body["input"])}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        embedder = OllamaEmbedder(f"http://127.0.0.1:{server.server_address[1]}", EMBEDDER, 2, batch_size=8,
                                  status_dir=machine.config["data_dir"])
        embedder.background = machine.background()
        assert embedder.embed_documents(["a", "b", "c", "d", "e"]).shape == (5, 2)
        assert requests == [(EMBEDDER, BACKGROUND_BATCH), (EMBEDDER, BACKGROUND_BATCH), (EMBEDDER, 1)]
        embedder.embed_query("a search")
        assert machine.background()._search_is_recent()
    finally:
        server.shutdown()
        server.server_close()


def test_a_waiting_job_shows_why(runtime, capsys):
    from knowledge_os.jobrun import tracked

    db = runtime["db"]
    with tracked(db, "ingest", []) as job:
        job.progress("notes: indexing", 3, 9)
        before = dashboard_jobs.fingerprint(db)
        job.waiting("memory too low: 300 MB available, 1000 MB needed")
        assert dashboard_jobs.fingerprint(db) != before
        shown = dashboard_jobs.snapshot(db)["running"][0]
        assert shown["waiting"].startswith("memory too low") and (shown["done"], shown["total"]) == (3, 9)
        assert cli.main(["status"]) == 0
        assert "ingest: waiting: memory too low: 300 MB available, 1000 MB needed 3/9" in capsys.readouterr().out
        job.waiting("")
        row = jobs.get(db, job.id)
        assert (row["stage"], row["waiting"]) == ("notes: indexing", "")
    assert jobs.list_jobs(db)[0]["status"] == "ok"


def test_a_capture_started_by_a_hook_gives_up_and_says_so(make_runtime, notes_dir, monkeypatch, capsys):
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    monkeypatch.setenv("KOS_JOB_ORIGIN", "hook")
    monkeypatch.setattr(background, "lower_priority", lambda: None)
    monkeypatch.setattr(background, "memory_pressure", lambda: 101.0)
    monkeypatch.setattr(cli, "HOOK_MAX_WAIT", 0)
    assert cli.main(["capture", "--source", "notes"]) == cli.POSTPONED_STATUS
    assert "postponed" in capsys.readouterr().err
    row = jobs.list_jobs(rt["db"])[0]
    assert row["status"] == "cancelled" and row["error"].startswith("postponed: the machine is short of memory")
    assert runs.totals(rt["db"])["documents"] == 0


def test_dream_asks_for_room_before_using_the_model(make_runtime, monkeypatch):
    asked = []

    def dream(db, config, dimensions, progress=None, may_continue=None, watch=None):
        asked.append(may_continue())
        assert watch(lambda: None).shortage() == ""
        return {"promoted": [], "superseded": [], "review": [], "model": {"status": "stopped"}}

    make_runtime()
    monkeypatch.setattr(cli.commands.dreaming, "dream", dream)
    monkeypatch.setattr(Background, "may_continue", lambda self, model, url: "memory too low")
    assert cli.main(["dream"]) == 0
    assert asked == ["memory too low"]


# Runs an ingest whose embedder kills its own process, the way the kernel
# would, when it is asked for the text number `sys.argv[1]`.
KILLED_INGEST = """
import os, signal, sys
from knowledge_os.embedding import HashEmbedder
from knowledge_os.ingest import pipeline
from knowledge_os.jobrun import tracked
from knowledge_os.runtime import open_runtime

class Fatal(HashEmbedder):
    seen = 0
    def embed_documents(self, texts):
        self.seen += len(texts)
        if self.seen > int(sys.argv[1]):
            os.kill(os.getpid(), signal.SIGKILL)
        return super().embed_documents(texts)

runtime = open_runtime()
with tracked(runtime["db"], "ingest", []) as job:
    pipeline.run(runtime["db"], Fatal(64), runtime["config"], progress=job.progress)
"""


class Counting(HashEmbedder):
    texts = 0

    def embed_documents(self, texts):
        self.texts += len(texts)
        return super().embed_documents(texts)


def test_a_killed_ingest_goes_on_inside_a_long_document(make_runtime, tmp_path, monkeypatch):
    folder = tmp_path / "long"
    folder.mkdir()
    (folder / "a.md").write_text("A short note about tomatoes.\n", encoding="utf-8")
    paragraphs = [f"Paragraph {number}. " + f"word{number} " * 20 for number in range(200)]
    (folder / "b.md").write_text("\n\n".join(paragraphs), encoding="utf-8")
    # Two sources: finishing the first again must not throw the checkpoint away.
    rt = make_runtime(f'[[sources]]\nname = "first"\ntype = "files"\npaths = ["{folder}/a.md"]\n'
                      f'[[sources]]\nname = "second"\ntype = "files"\npaths = ["{folder}/b.md"]\n')
    process = subprocess.run([sys.executable, "-c", KILLED_INGEST, "100"], env=dict(os.environ),
                             capture_output=True, timeout=60)
    assert process.returncode == -signal.SIGKILL, process.stderr
    db = rt["db"]
    assert jobs.list_jobs(db)[0]["status"] == "lost"
    assert runs.totals(db)["documents"] == 1
    saved = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert saved == 1 + 3 * pipeline.CHECKPOINT_CHUNKS

    embedder = Counting(64)
    results = pipeline.run(db, embedder, rt["config"], log=lambda message: None)
    total = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert results["first"]["unchanged"] == 1 and results["second"]["added"] == 1
    assert runs.totals(db)["documents"] == 2
    assert embedder.texts == total - saved
    # Nothing is left over, and a third run has nothing to do.
    orphans = "SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT chunk_id FROM document_chunks)"
    assert db.execute(orphans).fetchone()[0] == 0
    pipeline.run(db, embedder, rt["config"], log=lambda message: None)
    assert embedder.texts == total - saved


def test_an_interrupted_reindex_continues_unless_the_index_changed(make_runtime, tmp_path, monkeypatch):
    folder = tmp_path / "long"
    folder.mkdir()
    text = "\n\n".join(f"Paragraph {number}. " + f"word{number} " * 20 for number in range(300))
    (folder / "a.md").write_text(text, encoding="utf-8")
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{folder}"]\n')
    db = rt["db"]
    pipeline.run(db, rt["embedder"], rt["config"], log=lambda message: None)
    total = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert total > 200

    class Interrupted(Counting):
        def embed_documents(self, texts):
            if self.texts >= 128:
                raise KeyboardInterrupt
            return super().embed_documents(texts)

    def interrupt():
        with pytest.raises(KeyboardInterrupt):
            maintenance.reindex(db, Interrupted(32, "small"), rt["config"], log=lambda message: None)

    interrupt()
    embedder = Counting(32, "small")
    maintenance.reindex(db, embedder, rt["config"], log=lambda message: None)
    assert embedder.texts == total - 128
    assert get_meta(db, "embedding_model") == "small" and get_meta(db, "reindex_checkpoint") is None
    sizes = db.execute("SELECT DISTINCT LENGTH(vector) FROM chunks").fetchall()
    assert [row[0] for row in sizes] == [32 * 4]

    interrupt()
    run_in_transaction(db, lambda db: set_meta(db, "generation", str(int(get_meta(db, "generation")) + 1)))
    embedder = Counting(32, "small")
    maintenance.reindex(db, embedder, rt["config"], log=lambda message: None)
    assert embedder.texts == total


def test_background_settings_are_checked(tmp_path):
    path = tmp_path / "config.toml"
    for value in ('"low"', "-1", "true", "nan", "inf"):
        path.write_text(f"[background]\nmin_available_mb = {value}\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="background.min_available_mb"):
            load_config(path)


def _unit(name):
    settings = {}
    path = Path(__file__).parent.parent / "deploy" / "systemd" / name
    for line in path.read_text(encoding="utf-8").splitlines():
        key, found, value = line.partition("=")
        if found and not line.startswith("#"):
            settings[key] = value
    return settings


def test_unit_limits_slow_a_job_down_before_they_kill_it():
    sizes = {"M": 1, "G": 1024}
    for name in ("kos-sync.service", "kos-capture.service", "kos-backup.service", "kos-dashboard.service"):
        unit = _unit(name)
        high, limit = unit["MemoryHigh"], unit["MemoryMax"]
        assert int(high[:-1]) * sizes[high[-1]] < int(limit[:-1]) * sizes[limit[-1]]
    assert _unit("kos-sync.service")["OOMPolicy"] == "continue"
    assert _unit("kos-sync.service")["CPUQuota"] == "100%"
    # Searches must stay fast.
    assert "CPUQuota" not in _unit("kos-mcp.service") and "MemoryHigh" not in _unit("kos-mcp.service")
