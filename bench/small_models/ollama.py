"""Minimal client for the local Ollama service, standard library only."""

import base64
import json
import urllib.error
import urllib.request

URL = "http://127.0.0.1:11434"


class OllamaError(RuntimeError):
    """Raised when Ollama is unreachable or refuses a request."""


# Send one request and return the decoded reply. `payload` None means GET.
def call(path, payload=None, timeout=1800):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(URL + path, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise OllamaError(f"HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as error:
        raise OllamaError(str(error)) from error


# Installed models: name -> size on disk in MB.
def installed():
    sizes = {}
    for entry in call("/api/tags")["models"]:
        sizes[entry["name"]] = entry["size"] // (1024 * 1024)
    return sizes


# What a model can do, for example "completion", "vision" or "decision".
def capabilities(model):
    return call("/api/show", {"model": model}).get("capabilities", [])


# File that holds the weights of a model, as named by its Modelfile.
def weights_file(model):
    for line in call("/api/show", {"model": model})["modelfile"].splitlines():
        if line.startswith("FROM /"):
            return line.split(" ", 1)[1].strip()
    raise OllamaError(f"no weights file listed for {model}")


# Options that make a run repeatable. The penalties are reset because some
# models ship with defaults meant for chat, which damage structured output.
def options(num_ctx, num_predict):
    return {"temperature": 0, "seed": 7, "num_ctx": num_ctx, "num_predict": num_predict,
            "presence_penalty": 0, "repeat_penalty": 1.0}


# Read a file as the base64 text Ollama expects.
def encode_file(path):
    with open(path, "rb") as handle:
        return base64.b64encode(handle.read()).decode("ascii")


# Ask a generative model about files (images, or one recording). Text-only
# questions go through knowledge_os.llm instead. Returns the text and whether
# the model stopped by itself (not cut off).
def chat(model, prompt, files=(), num_ctx=4096, num_predict=600, thinking=False):
    message = {"role": "user", "content": prompt, "images": [encode_file(path) for path in files]}
    payload = {"model": model, "messages": [message], "stream": False, "keep_alive": "10m",
               "options": options(num_ctx, num_predict)}
    if thinking:
        # The model can reason before answering; the benchmark keeps that off.
        payload["think"] = False
    reply = call("/api/chat", payload)
    return reply["message"]["content"], reply.get("done_reason") == "stop"


# Ask a decision model closed questions about `state`; returns its answers.
def decide(model, state, questions, files=()):
    payload = {"model": model, "state": state, "questions": questions, "keep_alive": "10m"}
    if files:
        payload["images"] = [encode_file(path) for path in files]
    return call("/v1/systemone", payload)["answers"]


# Remove a model from memory.
def unload(model):
    call("/api/generate", {"model": model, "keep_alive": 0})
