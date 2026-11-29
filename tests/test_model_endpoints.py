"""Per-role model endpoints: config rendering, secrets, probe, retry, dimension guard."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tools import kb as kb_module
from tools import models
from pipeline.indexer import is_transient_failure


# Fake OpenAI-compatible server. `script` is a list of (status, body) answers
# consumed one per request; when empty it answers a normal 200.
class _Handler(BaseHTTPRequestHandler):
    script = []
    seen = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Handler.seen.append((self.path, self.headers.get("Authorization"), body))
        if _Handler.script:
            status, payload = _Handler.script.pop(0)
        elif self.path.endswith("/embeddings"):
            status, payload = 200, {"data": [{"embedding": [0.1] * 8}]}
        else:
            status, payload = 200, {"choices": [{"message": {"content": "x"}}]}
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Handler.script = []
    _Handler.seen = []
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}/v1"
    httpd.shutdown()


def _env(host, **extra):
    env = {
        "ENGINE_PYTHON": "py", "LIGHTRAG_SERVER_BIN": "srv", "DOCLING_PYTHON": "py",
        "DOCLING_LANG": "en", "DOCLING_TIMEOUT": "1", "RERANK_BINDING": "null",
        "LLM_TIMEOUT": "1", "TIMEOUT": "1", "MAX_ASYNC": "1", "EMBEDDING_TIMEOUT": "1",
        "SUMMARY_LANGUAGE": "en", "MAX_GLEANING": "1", "CHUNK_SIZE": "1", "CHUNK_OVERLAP_SIZE": "1",
        "COSINE_THRESHOLD": "0.2", "OLLAMA_HOST": "http://localhost:11434", "LLM_MODEL": "m",
        "EMBEDDING_MODEL": "e", "EMBEDDING_DIM": "8", "OLLAMA_LLM_NUM_CTX": "1",
        "OLLAMA_LLM_NUM_PREDICT": "1", "OLLAMA_EMBEDDING_NUM_CTX": "1",
        "LLM_BINDING": "openai", "LLM_HOST": host, "LLM_MODEL": "free",
        "LLM_API_KEY_ENV": "TEST_MODEL_KEY",
    }
    env.update(extra)
    return env


def _kb(tmp_path):
    kb = {"name": "t", "source_dir": str(tmp_path / "s"), "data_dir": str(tmp_path / "d"),
          "derived_dir": str(tmp_path / "d" / "derived"), "rag_storage": str(tmp_path / "d" / "rag"),
          "port": 9999, "models": {}, "embedding": {"model": "e", "dim": "8"}}
    return kb


def test_per_role_rendering_keeps_key_out_of_tracked_files(tmp_path, server, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TEST_MODEL_KEY", "sk-secret")
    path = kb_module.write_kb_env(_kb(tmp_path), _env(server))
    text = path.read_text()
    assert "LLM_BINDING=openai" in text and f"LLM_BINDING_HOST={server}" in text
    assert "EMBEDDING_BINDING=ollama" in text
    assert "LLM_BINDING_API_KEY=sk-secret" in text
    assert os.stat(path).st_mode & 0o077 == 0
    # The tracked example and the settings dict never contain the key itself.
    example = open(os.path.join(os.path.dirname(__file__), "..", "config", "global.env.example")).read()
    assert "sk-secret" not in example
    assert "sk-secret" not in json.dumps(models.role_settings("llm", _env(server)))


def test_secrets_file_must_be_private(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_MODEL_KEY", raising=False)
    secrets = tmp_path / "keys.env"
    secrets.write_text("TEST_MODEL_KEY=old\nTEST_MODEL_KEY=new\n")
    secrets.chmod(0o644)
    settings = {"api_key_env": "TEST_MODEL_KEY"}
    with pytest.raises(ValueError):
        models.resolve_api_key(settings, {"MODEL_SECRETS_FILE": str(secrets)})
    secrets.chmod(0o600)
    assert models.resolve_api_key(settings, {"MODEL_SECRETS_FILE": str(secrets)}) == "new"


def test_vision_and_dreaming_inherit_llm(server):
    settings = models.role_settings("vision", _env(server))
    assert settings["binding"] == "openai" and settings["host"] == server


def test_probe_chat_and_embedding_dimension(server, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "k")
    env = _env(server, EMBEDDING_BINDING="openai", EMBEDDING_HOST=server,
               EMBEDDING_API_KEY_ENV="TEST_MODEL_KEY")
    chat = models.probe_role(models.role_settings("llm", env), env)
    emb = models.probe_role(models.role_settings("embedding", env), env)
    assert chat["ok"] and emb["ok"] and emb["dim"] == 8
    assert _Handler.seen[0][1] == "Bearer k"


def test_retry_on_429_then_success(server):
    _Handler.script = [(429, {"error": "slow down"}), (200, {"ok": True})]
    sleeps = []
    answer = models.post_json(server + "/chat/completions", {}, sleep=sleeps.append)
    assert answer == {"ok": True} and sleeps == [1.0]


def test_credit_exhausted_is_not_retried(server):
    _Handler.script = [(402, {"error": "insufficient credit"})]
    with pytest.raises(models.CreditExhaustedError):
        models.post_json(server + "/chat/completions", {}, sleep=lambda s: None)
    assert len(_Handler.seen) == 1


def test_dimension_guard_refuses_mismatch(tmp_path):
    kb = _kb(tmp_path)
    os.makedirs(kb["rag_storage"])
    with open(os.path.join(kb["rag_storage"], "vdb_chunks.json"), "w") as handle:
        json.dump({"embedding_dim": 1024, "data": [], "matrix": ""}, handle)
    with pytest.raises(ValueError, match="rebuild"):
        models.check_embedding_guard(kb, {"model": "other", "dim": "2560"}, kb["embedding"])
    models.check_embedding_guard(kb, {"model": "e", "dim": "1024"}, {"model": "e", "dim": "1024"})


def test_transient_failure_classification():
    assert is_transient_failure("HTTP 429 rate limit")
    assert is_transient_failure("insufficient credit")
    assert not is_transient_failure("empty document")
