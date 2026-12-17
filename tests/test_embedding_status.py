"""Tests for the shared record of query-embedding outcomes and for how the
dashboard shows it. Everything is offline: the Ollama adapter is pointed at a
closed local port or has its HTTP call replaced, and the dashboard runs on an
ephemeral loopback port. All data is synthetic."""

import os
from datetime import UTC, datetime, timedelta

import pytest

import test_dashboard
import test_dashboard_browse
from knowledge_os import embedding_status
from knowledge_os.dashboard import views
from knowledge_os.embedding import EmbeddingError, OllamaEmbedder

dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system


def test_nothing_recorded_reads_as_unknown(tmp_path):
    summary = embedding_status.summarize(embedding_status.read(tmp_path))
    assert summary["state"] == "unknown"
    assert summary["stale"] is True


def test_a_failure_after_a_success_reads_as_failing_and_a_success_clears_it(tmp_path, monkeypatch):
    clock = [datetime(2026, 1, 1, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(embedding_status, "_now", lambda: clock[0])
    embedding_status.record(tmp_path, ok=True, seconds=0.25)
    clock[0] += timedelta(minutes=1)
    embedding_status.record(tmp_path, ok=False, error="timed out")
    clock[0] += timedelta(minutes=1)
    embedding_status.record(tmp_path, ok=False, error="timed out again")
    summary = embedding_status.summarize(embedding_status.read(tmp_path), now=clock[0])
    assert summary["state"] == "failing"
    assert summary["failures_in_row"] == 2
    assert summary["last_error"] == "timed out again"
    assert summary["stale"] is False
    clock[0] += timedelta(minutes=1)
    embedding_status.record(tmp_path, ok=True, seconds=0.5)
    summary = embedding_status.summarize(embedding_status.read(tmp_path), now=clock[0] + timedelta(hours=1))
    assert summary["state"] == "ok"
    assert summary["failures_in_row"] == 0
    assert summary["last_ok_seconds"] == 0.5
    assert summary["stale"] is True


def test_a_corrupt_file_reads_as_unknown(tmp_path):
    (tmp_path / embedding_status.STATUS_FILE).write_text("{not json", encoding="utf-8")
    assert embedding_status.read(tmp_path) == {}
    (tmp_path / embedding_status.STATUS_FILE).write_text("[1, 2]", encoding="utf-8")
    assert embedding_status.read(tmp_path) == {}


def test_recording_into_a_read_only_folder_never_raises(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    os.chmod(folder, 0o500)
    try:
        embedding_status.record(folder, ok=False, error="timed out")
    finally:
        os.chmod(folder, 0o700)
    embedding_status.record(None, ok=True)


def test_long_error_texts_are_shortened(tmp_path):
    embedding_status.record(tmp_path, ok=False, error="x" * 5000)
    assert len(embedding_status.read(tmp_path)["last_error"]) == embedding_status.MAX_ERROR_CHARS


def test_the_ollama_adapter_records_each_query_outcome(tmp_path, monkeypatch):
    # Port 1 on the loopback address is closed, so the request fails at once.
    embedder = OllamaEmbedder("http://127.0.0.1:1", "test-model", 4, query_timeout=2, status_dir=tmp_path)
    with pytest.raises(EmbeddingError):
        embedder.embed_query("first question")
    assert embedding_status.summarize(embedding_status.read(tmp_path))["state"] == "failing"

    monkeypatch.setattr(embedder, "_post", lambda texts, timeout, attempts=4: [[1.0, 0.0, 0.0, 0.0]])
    embedder.embed_query("second question")
    summary = embedding_status.summarize(embedding_status.read(tmp_path))
    assert summary["state"] == "ok"
    assert summary["failures_in_row"] == 0


class RecordingDownEmbedder:
    """A stopped embedder that records its failures like the Ollama adapter."""

    dimensions = 64

    def __init__(self, data_dir):
        self.data_dir = data_dir

    def embed_query(self, text):
        embedding_status.record(self.data_dir, ok=False, error="cannot reach the embedding server")
        raise EmbeddingError("cannot reach the embedding server")


def test_the_dashboard_shows_failing_query_embeddings(dashboard, runtime):
    config = runtime["config"]
    status, state = dashboard.get("/api/embedding")
    assert status == 200
    assert state["queries"]["state"] == "unknown"

    embedding_status.record(config["data_dir"], ok=False, error="timed out")
    status, state = dashboard.get("/api/embedding")
    assert state["level"] == "warn"
    assert "keywords only" in state["message"]
    status, overview = dashboard.get("/api/overview")
    assert overview["health"]["embedder"]["queries"]["state"] == "failing"
    assert any("query embeddings are failing" in reason for reason in overview["status"]["reasons"])
    assert views._embedding_fingerprint(config)[0] == "failing"


def test_a_fallback_search_is_flagged(dashboard, runtime):
    test_dashboard_browse._seed(runtime)
    dashboard.httpd.embedder = test_dashboard_browse.DownEmbedder
    status, body = dashboard.get("/api/search?q=lubricate")
    assert status == 200
    assert body["fallback"] is True
    assert body["mode"] == "keyword"
    status, body = dashboard.get("/api/search?q=lubricate&mode=keyword")
    assert body["fallback"] is False


def test_the_embedding_test_button_records_the_outcome(dashboard, runtime):
    data_dir = runtime["config"]["data_dir"]
    dashboard.httpd.embedder = lambda: RecordingDownEmbedder(data_dir)
    status, state = dashboard.post("/api/embedding/test")
    assert status == 200
    assert state["queries"]["state"] == "failing"
    assert state["level"] == "warn"
    # Like every POST, the test needs the CSRF token.
    status, _ = dashboard.post("/api/embedding/test", headers={"X-KOS-CSRF": "wrong"})
    assert status == 403
