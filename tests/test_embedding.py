"""Characterization tests for the Ollama embedding adapter, against a local fake HTTP server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import pytest

from knowledge_os import embedding
from knowledge_os.embedding import EmbeddingError, HashEmbedder, OllamaEmbedder, make_embedder


# Start a loopback HTTP server whose answers come from `responses`, a list of
# (status, body) consumed in order. Returns (url, requests, stop).
def _fake_ollama(responses):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            requests.append((self.command, self.path, json.loads(body) if body else None))
            status, payload = responses.pop(0)
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            declared = len(data) + 50 if status == "truncated" else len(data)
            status = 200 if status == "truncated" else status
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(declared))
            self.end_headers()
            self.wfile.write(data)

        do_GET = _answer
        do_POST = _answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()

    return f"http://127.0.0.1:{server.server_address[1]}", requests, stop


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(embedding.time, "sleep", lambda seconds: None)


def test_embed_documents_batches_truncates_and_normalizes():
    url, requests, stop = _fake_ollama([
        (200, {"embeddings": [[3.0, 4.0, 9.0], [0.0, 0.0, 1.0]]}),
        (200, {"embeddings": [[1.0, 0.0, 5.0]]}),
    ])
    try:
        embedder = OllamaEmbedder(url, "m", 2, batch_size=2)
        matrix = embedder.embed_documents(["a", "b", "c"])
    finally:
        stop()
    assert matrix.shape == (3, 2) and matrix.dtype == np.float32
    assert np.allclose(matrix[0], [0.6, 0.8])
    assert np.allclose(matrix[1], [0.0, 0.0])
    assert requests[0][1] == "/api/embed"
    assert requests[0][2]["input"] == ["a", "b"] and requests[0][2]["dimensions"] == 2
    assert requests[1][2]["input"] == ["c"]


def test_server_errors_are_retried_and_client_errors_are_final():
    url, requests, stop = _fake_ollama([(503, {"error": "loading"}), (200, {"embeddings": [[1.0, 0.0]]})])
    try:
        assert OllamaEmbedder(url, "m", 2).embed_documents(["a"]).shape == (1, 2)
    finally:
        stop()
    assert len(requests) == 2

    url, requests, stop = _fake_ollama([(400, {"error": "bad model"})])
    try:
        with pytest.raises(EmbeddingError, match="HTTP 400"):
            OllamaEmbedder(url, "m", 2).embed_documents(["a"])
    finally:
        stop()
    assert len(requests) == 1


def test_wrong_embedding_count_is_an_error():
    url, _requests, stop = _fake_ollama([(200, {"embeddings": []})])
    try:
        with pytest.raises(EmbeddingError, match="unexpected number"):
            OllamaEmbedder(url, "m", 2).embed_documents(["a"])
    finally:
        stop()


def test_query_uses_instruction_single_attempt_and_cache():
    url, requests, stop = _fake_ollama([(200, {"embeddings": [[0.0, 2.0]]})])
    try:
        embedder = OllamaEmbedder(url, "m", 2, query_instruction="Q: ")
        first = embedder.embed_query("hello")
        second = embedder.embed_query("hello")
    finally:
        stop()
    assert np.allclose(first, [0.0, 1.0]) and second is first
    assert len(requests) == 1 and requests[0][2]["input"] == ["Q: hello"]


def test_unreachable_ollama_and_model_listing():
    url, _requests, stop = _fake_ollama([(200, {"models": [{"name": "qwen3-embedding:0.6b"}]})])
    try:
        assert OllamaEmbedder(url, "m", 2).available_models() == ["qwen3-embedding:0.6b"]
    finally:
        stop()
    with pytest.raises(EmbeddingError, match="cannot reach Ollama"):
        OllamaEmbedder(url, "m", 2).embed_documents(["a"])


def test_make_embedder_providers():
    base = {"url": "http://127.0.0.1:1", "model": "m", "dimensions": 8}
    assert isinstance(make_embedder({"embedding": dict(base, provider="ollama")}), OllamaEmbedder)
    assert isinstance(make_embedder({"embedding": dict(base, provider="hash")}), HashEmbedder)
    with pytest.raises(EmbeddingError, match="unknown embedding provider"):
        make_embedder({"embedding": dict(base, provider="nope")})


def test_non_object_reply_is_an_embedding_error():
    # D10: a JSON reply that is not an object raised AttributeError.
    url, _requests, stop = _fake_ollama([(200, [1, 2, 3])])
    try:
        with pytest.raises(EmbeddingError, match="unexpected"):
            OllamaEmbedder(url, "m", 2).embed_query("x")
    finally:
        stop()


def test_truncated_reply_is_retried():
    # D10: a reply cut short (http.client.IncompleteRead) escaped the retry loop.
    url, requests, stop = _fake_ollama([("truncated", {"embeddings": [[1.0, 0.0]]}),
                                        (200, {"embeddings": [[1.0, 0.0]]})])
    try:
        assert OllamaEmbedder(url, "m", 2).embed_documents(["a"]).shape == (1, 2)
    finally:
        stop()
    assert len(requests) == 2
