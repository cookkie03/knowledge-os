"""Per-role model endpoints: resolution, secrets, probes, retry and dimension guard.

Every role that calls a model (llm, embedding, rerank, vision, transcription,
dreaming) is configured by four settings: binding (ollama | openai), host, model
and the NAME of an environment variable holding the API key. The key itself is
never stored in a tracked file; it is resolved only when a KB .env is generated.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

ROLES = ("llm", "embedding", "rerank", "vision", "transcription", "dreaming")
BINDINGS = ("ollama", "openai")

# Roles that fall back to another role when they have no settings of their own.
ROLE_FALLBACK = {"vision": "llm", "dreaming": "llm"}

# Raised-for-the-caller marker text used when a provider reports no credit left.
CREDIT_MARKERS = ("insufficient", "credit", "balance", "quota", "payment required")


# Build the settings of one role from the global env (and an optional per-KB
# override dict). Per-role keys are <ROLE>_BINDING/_HOST/_MODEL/_API_KEY_ENV.
# Legacy keys (LLM_PROVIDER, OLLAMA_HOST, LLM_MODEL, OPENROUTER_*) are the
# fallback, so an old global.env keeps working unchanged.
def role_settings(role: str, env: dict[str, str], override: dict | None = None) -> dict:
    if role not in ROLES:
        raise ValueError(f"Unknown model role: {role!r}")
    prefix = role.upper()
    provider = env.get("LLM_PROVIDER", "ollama")
    ollama_host = env.get("OLLAMA_HOST", "http://localhost:11434")
    settings = {"role": role, "binding": "", "host": "", "model": "", "api_key_env": "", "dim": ""}
    if role in ("llm", "embedding"):
        if provider == "openrouter":
            settings["binding"] = "openai"
            settings["host"] = env.get("OPENROUTER_HOST", "")
            settings["api_key_env"] = "OPENROUTER_API_KEY"
            if role == "llm":
                settings["model"] = env.get("OPENROUTER_LLM_MODEL", "")
            else:
                settings["model"] = env.get("OPENROUTER_EMBEDDING_MODEL", "")
                settings["dim"] = env.get("OPENROUTER_EMBEDDING_DIM", "")
        else:
            settings["binding"] = "ollama"
            settings["host"] = ollama_host
            if role == "llm":
                settings["model"] = env.get("LLM_MODEL", "")
            else:
                settings["model"] = env.get("EMBEDDING_MODEL", "")
                settings["dim"] = env.get("EMBEDDING_DIM", "")
    elif role == "rerank":
        settings["binding"] = env.get("RERANK_BINDING", "null")
    else:
        # vision, transcription, dreaming: unset means "use the llm role".
        settings["binding"] = ""

    # Explicit per-role globals win over the legacy fallback.
    for field, suffix in (("binding", "BINDING"), ("host", "HOST"), ("model", "MODEL"),
                          ("api_key_env", "API_KEY_ENV"), ("dim", "DIM")):
        value = env.get(f"{prefix}_{suffix}", "")
        if value:
            settings[field] = value
    # Per-KB override has the last word.
    for field, value in (override or {}).items():
        if field in settings and value not in (None, ""):
            settings[field] = str(value)

    if not settings["binding"] and role in ROLE_FALLBACK:
        base = role_settings(ROLE_FALLBACK[role], env, None)
        keep_model = settings["model"]
        settings.update({k: base[k] for k in ("binding", "host", "api_key_env")})
        settings["model"] = keep_model or base["model"]
        settings["inherited_from"] = ROLE_FALLBACK[role]
    if settings["binding"] == "openai" and not settings["api_key_env"] and settings["host"]:
        settings["api_key_env"] = f"{prefix}_API_KEY"
    return settings


# Settings of every role, in ROLES order.
def all_role_settings(env: dict[str, str], overrides: dict | None = None) -> list[dict]:
    result = []
    for role in ROLES:
        result.append(role_settings(role, env, (overrides or {}).get(role)))
    return result


# Read the first usable KEY=value line named `name` from a secrets file.
# A file with several lines for the same key (seen in ~/.omniroute/.env) yields
# the LAST one, which is also the one shells and dotenv libraries keep.
def _read_secret_file(path: str, name: str) -> str:
    resolved = Path(os.path.abspath(os.path.expanduser(path)))
    if not resolved.is_file():
        return ""
    # A secrets file readable by other users is refused: keys must stay private.
    if resolved.stat().st_mode & 0o077:
        raise ValueError(f"Secrets file {resolved} must have mode 600.")
    value = ""
    for line in resolved.read_text().splitlines():
        line = line.strip()
        if line.startswith(f"{name}="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
    return value


# Resolve the API key of a role at generation time. Order: the process
# environment, then the file named by <ENV_NAME>_FILE or MODEL_SECRETS_FILE.
# Returns "" when no key is configured (a local Ollama needs none).
def resolve_api_key(settings: dict, env: dict[str, str]) -> str:
    name = settings.get("api_key_env", "")
    if not name:
        return ""
    value = os.environ.get(name, "")
    if value:
        return value
    # Legacy: a key kept in the untracked config/global.env.
    value = env.get(name, "")
    if value and not value.startswith("your-"):
        return value
    secrets_file = env.get(f"{name}_FILE", "") or env.get("MODEL_SECRETS_FILE", "")
    if secrets_file:
        return _read_secret_file(secrets_file, name)
    return ""


# True when the response text says the provider has no credit left.
def is_credit_error(status: int, body: str) -> bool:
    text = body.lower()
    if status == 402:
        return True
    for marker in CREDIT_MARKERS:
        if marker in text and status in (400, 401, 403, 429):
            return True
    return False


# Send one JSON POST with retry and backoff on 429 and 5xx. Returns the decoded
# JSON. Raises CreditExhaustedError when credits are gone (never retried, the
# caller must not mark documents failed forever) and RuntimeError otherwise.
class CreditExhaustedError(RuntimeError):
    pass


def post_json(url: str, payload: dict, api_key: str = "", timeout: float = 60.0,
              retries: int = 3, backoff: float = 1.0, sleep=time.sleep) -> dict:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last_error = ""
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            if is_credit_error(exc.code, body):
                raise CreditExhaustedError(f"Credits exhausted at {url}: {body}")
            last_error = f"HTTP {exc.code}: {body}"
            # Only rate limits and server errors are transient.
            if exc.code != 429 and exc.code < 500:
                raise RuntimeError(last_error)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"connection error: {exc}"
        if attempt < retries:
            sleep(backoff * (2 ** attempt))
    raise RuntimeError(f"{url} failed after {retries + 1} attempts: {last_error}")


# Join a host and a path without doubling slashes.
def _url(host: str, path: str) -> str:
    return host.rstrip("/") + path


# Probe one role. Returns {"role", "ok", "details", "dim"}; never raises.
# llm/vision/dreaming: one-token chat call. embedding: one-text embedding call,
# reporting the returned dimension. rerank/transcription: not probed.
def probe_role(settings: dict, env: dict[str, str], timeout: float = 30.0) -> dict:
    role = settings["role"]
    result = {"role": role, "ok": False, "details": "", "dim": None}
    binding = settings["binding"]
    if binding in ("", "null", "none"):
        result["ok"] = True
        result["details"] = "disabled"
        return result
    if role in ("rerank", "transcription"):
        result["ok"] = True
        result["details"] = "not probed"
        return result
    try:
        api_key = resolve_api_key(settings, env)
        if settings["binding"] == "openai" and settings.get("api_key_env") and not api_key:
            result["details"] = f"API key not found (env {settings['api_key_env']})"
            return result
        if role == "embedding":
            if binding == "ollama":
                answer = post_json(_url(settings["host"], "/api/embed"),
                                   {"model": settings["model"], "input": ["ping"]}, timeout=timeout, retries=1)
                vector = answer["embeddings"][0]
            else:
                answer = post_json(_url(settings["host"], "/embeddings"),
                                   {"model": settings["model"], "input": ["ping"]}, api_key, timeout, retries=1)
                vector = answer["data"][0]["embedding"]
            result["dim"] = len(vector)
            result["ok"] = True
            result["details"] = f"embedding ok, dim={len(vector)}"
        else:
            if binding == "ollama":
                post_json(_url(settings["host"], "/api/chat"),
                          {"model": settings["model"], "stream": False, "think": False,
                           "messages": [{"role": "user", "content": "hi"}],
                           "options": {"num_predict": 1}}, timeout=timeout, retries=1)
            else:
                post_json(_url(settings["host"], "/chat/completions"),
                          {"model": settings["model"], "max_tokens": 1,
                           "messages": [{"role": "user", "content": "hi"}]}, api_key, timeout, retries=1)
            result["ok"] = True
            result["details"] = "chat ok"
    except CreditExhaustedError as exc:
        result["details"] = f"credits exhausted: {exc}"
    except (RuntimeError, KeyError, IndexError, ValueError) as exc:
        result["details"] = str(exc)[:300]
    return result


# One-line description of a role's effective endpoint (no secrets).
def describe_role(settings: dict) -> str:
    if settings["binding"] in ("", "null", "none"):
        return "disabled"
    key = settings.get("api_key_env") or "none"
    text = f"{settings['binding']} {settings['host']} model={settings['model']} key_env={key}"
    if settings.get("dim"):
        text += f" dim={settings['dim']}"
    return text


# Read the embedding dimension stored by the vector store of a KB, or None when
# the KB has no vectors yet. LightRAG's nano vector DB keeps it in a JSON header.
def stored_vector_dim(rag_storage: str) -> int | None:
    base = Path(os.path.abspath(rag_storage))
    for name in ("vdb_chunks.json", "vdb_entities.json", "vdb_relationships.json"):
        path = base / name
        if not path.is_file():
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        dim = data.get("embedding_dim")
        if dim:
            return int(dim)
    return None


# Refuse an embedding configuration that does not match the KB's vectors.
# Invariant: one KB uses exactly one embedding model and dimension; mixing two
# would silently corrupt retrieval. `record` is the KB's stored embedding
# identity ({"model", "dim"}) or empty for a KB with no vectors yet.
# Raises ValueError with a rebuild hint on mismatch.
def check_embedding_guard(kb: dict, settings: dict, record: dict | None = None) -> None:
    dim = str(settings.get("dim", "")).strip()
    model = settings.get("model", "")
    stored_dim = stored_vector_dim(kb["rag_storage"])
    if stored_dim is not None and dim and int(dim) != stored_dim:
        raise ValueError(
            f"KB '{kb['name']}' has vectors of dimension {stored_dim} but the embedding role is "
            f"configured with {model} (dim {dim}). A rebuild is needed: re-create the KB index "
            f"or switch back to the original embedding model. Never mix embedding models in one KB."
        )
    recorded = record or {}
    if recorded.get("model") and (recorded["model"] != model or str(recorded.get("dim", "")) != dim):
        if stored_dim is not None:
            raise ValueError(
                f"KB '{kb['name']}' was indexed with embedding model {recorded['model']} "
                f"(dim {recorded.get('dim')}) but is now configured with {model} (dim {dim}). "
                f"A rebuild is needed before changing the embedding model."
            )
