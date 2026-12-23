"""Shared fixtures. Every test runs against a temporary data directory, a
temporary configuration file and the deterministic HashEmbedder, so the suite
needs no network, no Ollama and never touches the user's real data."""

import json

import pytest

from knowledge_os.config import load_config
from knowledge_os.embedding import HashEmbedder
from knowledge_os.runtime import attach_sources
from knowledge_os.store.db import open_store


def write_config(path, data_dir, sources_toml=""):
    path.write_text(
        f"""
data_dir = "{data_dir}"

[embedding]
provider = "hash"
model = "hash-test"
dimensions = 64

[chunking]
target_chars = 200
max_chars = 400

[hooks]
min_score = 0.3

# Tests never wait for the memory of the machine they run on.
[background]
min_available_mb = 0
max_memory_pressure = 100
rest = 0

[ingest]
mass_delete_min_documents = 4

{sources_toml}
""",
        encoding="utf-8",
    )


@pytest.fixture
def make_runtime(tmp_path, monkeypatch):
    """Factory: make_runtime(sources_toml) -> {"config", "db", "embedder"}."""
    opened = []

    def factory(sources_toml=""):
        config_file = tmp_path / "config.toml"
        write_config(config_file, tmp_path / "data", sources_toml)
        monkeypatch.setenv("KOS_CONFIG", str(config_file))
        monkeypatch.delenv("KOS_DATA_DIR", raising=False)
        # The agents' own settings of this machine must not reach a test.
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
        config = load_config()
        db = open_store(tmp_path / "data" / "kos.db")
        opened.append(db)
        attach_sources(config, db)
        return {"config": config, "db": db, "embedder": HashEmbedder(dimensions=64)}

    yield factory
    for db in opened:
        db.close()


@pytest.fixture
def runtime(make_runtime):
    return make_runtime()


@pytest.fixture
def notes_dir(tmp_path):
    """A small folder of synthetic Markdown notes."""
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "garden.md").write_text(
        "# Garden\n\nTomatoes need full sun and regular watering.\n\nBasil grows well next to tomatoes.\n",
        encoding="utf-8",
    )
    (folder / "bikes.md").write_text(
        "# Bicycle maintenance\n\nClean and lubricate the chain every 300 kilometres.\n", encoding="utf-8"
    )
    (folder / "server.txt").write_text(
        "The backup job writes to /srv/backups/nightly and rotates after seven days.\n", encoding="utf-8"
    )
    return folder


def chatgpt_conversation(conversation_id, title, turns, update_time=1700000000.0):
    """Build a ChatGPT export conversation with a linear message tree."""
    mapping = {"root": {"id": "root", "message": None, "parent": None, "children": []}}
    parent = "root"
    for index, (role, text) in enumerate(turns):
        node_id = f"{conversation_id}-{index}"
        mapping[node_id] = {
            "id": node_id,
            "parent": parent,
            "children": [],
            "message": {"author": {"role": role}, "content": {"content_type": "text", "parts": [text]}, "metadata": {}},
        }
        mapping[parent]["children"].append(node_id)
        parent = node_id
    return {
        "conversation_id": conversation_id,
        "title": title,
        "create_time": update_time - 100,
        "update_time": update_time,
        "current_node": parent,
        "mapping": mapping,
    }


def dump(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
