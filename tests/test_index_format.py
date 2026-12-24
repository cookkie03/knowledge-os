"""The chunk settings recorded in the index (issue #24)."""

import json

import pytest

from knowledge_os import cli
from knowledge_os.ingest import index_format, pipeline
from knowledge_os.store.db import get_meta


@pytest.fixture
def rt(make_runtime, notes_dir):
    return make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')


# Run an ingest and return the lines it logged.
def ingest(rt, **options):
    lines = []
    pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lines.append, **options)
    return "\n".join(lines)


def test_the_first_ingest_records_the_format(rt):
    assert get_meta(rt["db"], "chunking") is None
    assert "cut into chunks" not in ingest(rt)
    assert json.loads(get_meta(rt["db"], "chunking")) == {
        "version": 1, "target_chars": 200, "max_chars": 400, "header": "none"}
    assert index_format.difference(rt["db"], rt["config"]) == ""


def test_a_change_is_reported_until_everything_is_read_again(rt):
    ingest(rt)
    before = get_meta(rt["db"], "chunking")
    rt["config"]["chunking"]["target_chars"] = 100
    assert "cut into chunks" in ingest(rt)
    assert "cut into chunks" in ingest(rt, force=True, limit=1)
    assert get_meta(rt["db"], "chunking") == before
    ingest(rt, force=True)
    assert json.loads(get_meta(rt["db"], "chunking"))["target_chars"] == 100
    assert "cut into chunks" not in ingest(rt)


def test_documents_of_another_source_keep_the_old_record(rt):
    ingest(rt)
    rt["db"].execute("INSERT INTO documents (source, uri, title, kind, fingerprint, content_hash, ingested_at) "
                     "VALUES ('gone', 'u', 't', 'file', 'f', 'h', '2026-01-01')")
    rt["config"]["chunking"]["target_chars"] = 100
    ingest(rt, force=True)
    assert json.loads(get_meta(rt["db"], "chunking"))["target_chars"] == 200


def test_an_empty_index_takes_the_new_settings(rt):
    index_format.record(rt["db"], rt["config"])
    rt["config"]["chunking"]["target_chars"] = 100
    assert "cut into chunks" not in ingest(rt)
    assert json.loads(get_meta(rt["db"], "chunking"))["target_chars"] == 100


def test_doctor_warns_about_other_settings(rt, tmp_path, capsys):
    ingest(rt)
    cli.main(["doctor"])
    assert "cut into chunks" not in capsys.readouterr().out
    path = tmp_path / "config.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("target_chars = 200", "target_chars = 150"), encoding="utf-8")
    cli.main(["doctor"])
    assert "warn the index was cut into chunks" in capsys.readouterr().out
