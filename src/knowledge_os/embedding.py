"""Text embedding: the Ollama adapter used in production and a deterministic offline adapter.

The seam has two adapters: ``OllamaEmbedder`` (production) and
``HashEmbedder`` (deterministic, offline; used by tests and by `--offline`
smoke runs). Both expose the same interface:

- ``model`` and ``dimensions``: the embedding identity stored with the index;
- ``embed_documents(texts)`` -> float32 matrix (len(texts), dimensions);
- ``embed_query(text)`` -> float32 vector (dimensions,).

Every returned vector is L2-normalized, so a dot product is the cosine
similarity. Vectors are truncated to ``dimensions`` before normalizing, which
is how Matryoshka-trained models such as qwen3-embedding are meant to be used.
"""

import hashlib
import http.client
import json
import time
import urllib.error
import urllib.request

import numpy as np

from . import embedding_status
from .background import note_interactive

# Background work sends few texts per request, because a search that arrives
# meanwhile has to wait for the request in progress.
BACKGROUND_BATCH = 2
# It also outlasts a restart of Ollama: 12 attempts wait about 6 minutes.
BACKGROUND_ATTEMPTS = 12
MAX_RETRY_DELAY = 60


class EmbeddingError(RuntimeError):
    """Raised when the embedding backend is unreachable or answers badly."""


# Truncate rows to `dimensions` and L2-normalize them. A zero row (which a
# broken backend can return) stays zero rather than producing NaNs.
def normalize_rows(matrix, dimensions):
    matrix = np.asarray(matrix, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] < dimensions:
        raise EmbeddingError(f"expected vectors with at least {dimensions} dimensions, got shape {matrix.shape}")
    matrix = matrix[:, :dimensions]
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return np.ascontiguousarray(matrix / norms, dtype=np.float32)


class OllamaEmbedder:
    """Embeds text through Ollama's /api/embed endpoint, in batches."""

    # Configure the Ollama embedder.
    def __init__(self, url, model, dimensions, query_instruction="", batch_size=16, timeout=300,
                 keep_alive="30m", query_timeout=30, status_dir=None):
        self.url = url.rstrip("/")
        self.model = model
        self.dimensions = int(dimensions)
        self.query_instruction = query_instruction
        self.batch_size = max(1, int(batch_size))
        self.timeout = timeout
        self.keep_alive = keep_alive
        # Interactive callers (hooks) may lower this to fit their own budget.
        self.query_timeout = query_timeout
        self._last_query = None
        # Data directory where each query's outcome is recorded for the
        # dashboard (see embedding_status); None records nothing.
        self.status_dir = status_dir
        # A background.Background when this process does background work; then
        # every request waits for room and is followed by a rest (ADR 13).
        self.background = None

    # POST one batch. Transient failures (connection reset, 5xx while the model
    # loads) are retried with backoff; a 4xx means a bad request and is final.
    def _post(self, texts, timeout, attempts=4):
        payload = {
            "model": self.model,
            "input": texts,
            "dimensions": self.dimensions,
            "truncate": True,
            "keep_alive": self.keep_alive,
        }
        body = json.dumps(payload).encode("utf-8")
        last_error = None
        for attempt in range(attempts):
            request = urllib.request.Request(
                self.url + "/api/embed", data=body, headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    data = json.load(response)
                if not isinstance(data, dict):
                    raise EmbeddingError("Ollama returned an unexpected reply (not a JSON object)")
                vectors = data.get("embeddings")
                if not isinstance(vectors, list) or len(vectors) != len(texts):
                    raise EmbeddingError("Ollama returned an unexpected number of embeddings")
                return vectors
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", "replace")[:300]
                last_error = EmbeddingError(f"Ollama HTTP {error.code}: {detail}")
                if error.code < 500:
                    raise last_error from error
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError,
                    json.JSONDecodeError) as error:
                # HTTPException covers a reply cut short (IncompleteRead).
                last_error = EmbeddingError(f"cannot reach Ollama at {self.url}: {error}")
            if attempt + 1 < attempts:
                time.sleep(min(2 ** attempt, MAX_RETRY_DELAY))
        raise last_error

    # Embed a list of documents into vectors.
    def embed_documents(self, texts):
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        rows = []
        if self.background is None:
            for start in range(0, len(texts), self.batch_size):
                rows.extend(self._post(texts[start:start + self.batch_size], self.timeout))
            return normalize_rows(rows, self.dimensions)
        size = min(self.batch_size, BACKGROUND_BATCH)
        for start in range(0, len(texts), size):
            with self.background.step(self.model, self.url):
                rows.extend(self._post(texts[start:start + size], self.timeout, attempts=BACKGROUND_ATTEMPTS))
        return normalize_rows(rows, self.dimensions)

    # Queries get the model's instruction prefix; documents do not. A query is
    # tried once with a short timeout, so an interactive caller fails fast
    # instead of queueing behind a long ingest batch. The last query vector is
    # kept, because one request often searches facts and passages with the
    # same text.
    def embed_query(self, text):
        if self._last_query is not None and self._last_query[0] == text:
            return self._last_query[1]
        started = time.monotonic()
        note_interactive(self.status_dir)
        try:
            rows = self._post([self.query_instruction + text], self.query_timeout, attempts=1)
            vector = normalize_rows(rows, self.dimensions)[0]
        except EmbeddingError as error:
            embedding_status.record(self.status_dir, ok=False, error=error)
            raise
        embedding_status.record(self.status_dir, ok=True, seconds=time.monotonic() - started)
        self._last_query = (text, vector)
        return vector

    # List the models Ollama has installed; used by `kos doctor`.
    def available_models(self):
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=5) as response:
                data = json.load(response)
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as error:
            raise EmbeddingError(f"cannot reach Ollama at {self.url}: {error}") from error
        names = []
        for entry in data.get("models", []):
            names.append(entry.get("name", ""))
        return names


class HashEmbedder:
    """Deterministic bag-of-words embedder with no external dependency.

    Each lowercase word is hashed to a signed position, so texts sharing words
    get similar vectors. It is good enough to exercise ranking logic in tests
    and is never used for real retrieval.
    """

    # Configure the hash-based test embedder.
    def __init__(self, dimensions=64, model="hash-test"):
        self.model = model
        self.dimensions = int(dimensions)
        self.query_timeout = None
        self.background = None

    # Compute a hash vector for text.
    def _vector(self, text):
        vector = np.zeros(self.dimensions, dtype=np.float32)
        for word in text.lower().split():
            word = word.strip(".,;:!?()[]{}\"'")
            if not word:
                continue
            digest = hashlib.sha256(word.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "little") % self.dimensions
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign
        return vector

    # Embed a list of documents into vectors.
    def embed_documents(self, texts):
        rows = []
        for text in texts:
            rows.append(self._vector(text))
        if not rows:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        return normalize_rows(np.stack(rows), self.dimensions)

    # Embed a single query into a vector.
    def embed_query(self, text):
        return normalize_rows(self._vector(text)[None, :], self.dimensions)[0]


# Build the embedder described by the configuration.
def make_embedder(config):
    settings = config["embedding"]
    provider = settings.get("provider", "ollama")
    if provider == "ollama":
        return OllamaEmbedder(
            url=settings["url"],
            model=settings["model"],
            dimensions=settings["dimensions"],
            query_instruction=settings.get("query_instruction", ""),
            batch_size=settings.get("batch_size", 16),
            timeout=settings.get("timeout", 300),
            keep_alive=settings.get("keep_alive", "30m"),
            query_timeout=settings.get("query_timeout", 30),
            status_dir=config.get("data_dir"),
        )
    if provider == "hash":
        return HashEmbedder(dimensions=settings["dimensions"])
    raise EmbeddingError(f"unknown embedding provider {provider!r}")
