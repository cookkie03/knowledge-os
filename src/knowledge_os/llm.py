"""The optional local model: one short question in, one checked JSON answer out (ADR 12).

Used only by nightly jobs, never by search, `remember` or `recall`. A provider
is any object with ``name``, ``ask(prompt, schema, timeout)``, ``cancel()`` and
``close()``;
``OllamaModel`` is the only real one, and tests pass a fake. The model name
and its options come from the configuration: nothing here is tuned for one
model. Callers ask narrow questions with small schemas, because small models
answer those better and every answer is a natural checkpoint.

An answer is checked here as well as constrained by the backend: a caller
never sees a value that does not match its schema.
"""

import http.client
import json
import socket
from urllib.parse import urlsplit


class ModelUnavailable(RuntimeError):
    """The model cannot be used now (not running, not installed): stop and try another night."""


class BadAnswer(RuntimeError):
    """One question got no usable answer (too slow, invalid): use the deterministic rule for it."""


# Check a value against the part of JSON Schema the jobs use: type, enum,
# properties, required, items, maxItems, minLength and maxLength. Unknown
# object keys are refused. Returns "" or what is wrong.
def problem(value, schema, where="answer"):
    kind = schema["type"]
    expected = {"object": dict, "array": list, "string": str, "boolean": bool}[kind]
    if not isinstance(value, expected):
        return f"{where} is not of type {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where} is not one of the allowed values"
    if kind == "string" and not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 10000):
        return f"{where} has a wrong length"
    if kind == "object":
        return _object_problem(value, schema, where)
    if kind == "array":
        if len(value) > schema.get("maxItems", 100):
            return f"{where} has too many items"
        for index, item in enumerate(value):
            found = problem(item, schema["items"], f"{where}[{index}]")
            if found:
                return found
    return ""


# `problem` for the keys of an object.
def _object_problem(value, schema, where):
    for key in schema.get("required", []):
        if key not in value:
            return f"{where}.{key} is missing"
    for key, item in value.items():
        if key not in schema["properties"]:
            return f"{where} has an unexpected key"
        found = problem(item, schema["properties"][key], f"{where}.{key}")
        if found:
            return found
    return ""


# Parse and check the text of an answer. The error never quotes the answer: it
# may contain private text and ends up in reports.
def parse_answer(text, schema):
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as error:
        raise BadAnswer("the answer is not JSON") from error
    found = problem(value, schema)
    if found:
        raise BadAnswer(found)
    return value


class OllamaModel:
    """Asks a model served by Ollama, with the answer constrained to a schema."""

    def __init__(self, url, name, think=False, options=None, keep_alive="5m"):
        self.url = url.rstrip("/")
        self.name = name
        self.think = think
        self.options = {"temperature": 0, **(options or {})}
        self.keep_alive = keep_alive
        self._connection = None
        self._cancelled = False

    # Ask one question and return the checked answer.
    def ask(self, prompt, schema, timeout):
        payload = {
            "model": self.name, "messages": [{"role": "user", "content": prompt}], "stream": False,
            "format": schema, "options": self.options, "keep_alive": self.keep_alive, "think": self.think,
        }
        reply = self._post("/api/chat", payload, timeout, cancellable=True)
        message = reply.get("message") if isinstance(reply, dict) else None
        if not isinstance(message, dict):
            raise BadAnswer("Ollama returned an unexpected reply")
        return parse_answer(message.get("content"), schema)

    # End the question in progress, from another thread, and refuse later ones.
    # Ollama stops generating when the connection closes.
    def cancel(self):
        self._cancelled = True
        connection = self._connection
        if connection is not None and connection.sock is not None:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # already closed

    # Unload the model now instead of after keep_alive, to give the memory
    # back. Failing to do so is harmless: Ollama unloads it later.
    def close(self):
        try:
            self._post("/api/generate", {"model": self.name, "keep_alive": 0}, 10)
        except (ModelUnavailable, BadAnswer):
            pass

    # POST one request. A slow answer is a problem of this question; a refused
    # connection or an HTTP error (model not installed, out of memory) is a
    # problem of the model.
    # The connection is kept while it is in use, so that `cancel` can close it.
    def _post(self, path, payload, timeout, cancellable=False):
        try:
            parts = urlsplit(self.url)
            port = parts.port
        except ValueError as error:
            raise ModelUnavailable(f"wrong address {self.url}: {error}") from error
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ModelUnavailable(f"wrong address {self.url}: it must start with http:// or https://")
        kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        try:
            connection = kind(parts.hostname, port, timeout=timeout)
            try:
                connection.connect()
                if cancellable:
                    self._connection = connection
                    if self._cancelled:  # cancelled before there was a connection to close
                        raise ModelUnavailable("the question was cancelled")
                connection.request("POST", parts.path + path, json.dumps(payload).encode("utf-8"),
                                   {"Content-Type": "application/json"})
                response = connection.getresponse()
                body = response.read()
            finally:
                self._connection = None
                connection.close()
        except TimeoutError as error:
            raise BadAnswer(f"no answer within {timeout:.0f} seconds") from error
        except (http.client.HTTPException, OSError) as error:
            raise ModelUnavailable(f"cannot use {self.name} at {self.url}: {error}") from error
        if response.status != 200:
            raise ModelUnavailable(f"Ollama HTTP {response.status}: {body.decode('utf-8', 'replace')[:200]}")
        try:
            return json.loads(body)
        except ValueError as error:  # not JSON, or not UTF-8
            raise BadAnswer("Ollama returned an unexpected reply") from error


# True when the configuration turns on model assistance for `task`
# ("conflicts", "facts" or "graph"): both switches are needed.
def enabled(config, task):
    return bool(config["llm"]["enabled"] and config["llm"][task])


# Build the provider the configuration describes.
def make_model(config):
    settings = config["llm"]
    return OllamaModel(settings["url"], settings["model"], think=settings["think"], options=settings["options"],
                       keep_alive=settings["keep_alive"])
