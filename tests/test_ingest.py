import os

import pytest

from knowledge_os import cli
from knowledge_os.dashboard import views
from knowledge_os.ingest import pipeline
from knowledge_os.ingest.pipeline import IngestError, IngestLock
from knowledge_os.store import runs


def _sources(notes_dir):
    return f"""
[[sources]]
name = "notes"
type = "files"
paths = ["{notes_dir}"]
"""


class CountingEmbedder:
    """Wraps an embedder and counts how many texts it was asked to embed."""

    def __init__(self, inner):
        self.inner = inner
        self.model = inner.model
        self.dimensions = inner.dimensions
        self.calls = 0

    def embed_documents(self, texts):
        self.calls += len(texts)
        return self.inner.embed_documents(texts)

    def embed_query(self, text, timeout=None):
        return self.inner.embed_query(text)


def _run(rt, embedder=None, **kwargs):
    logs = []
    results = pipeline.run(rt["db"], embedder or rt["embedder"], rt["config"], log=logs.append, **kwargs)
    return results, logs


def test_first_run_indexes_everything_then_skips_unchanged(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    results, _ = _run(rt)
    assert results["notes"]["added"] == 3
    assert results["notes"]["failed"] == 0
    results, _ = _run(rt)
    assert results["notes"]["unchanged"] == 3
    assert results["notes"]["embedded_chunks"] == 0


def test_modification_reembeds_only_new_text(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    _run(rt)
    path = notes_dir / "garden.md"
    path.write_text(path.read_text() + "\n\nA brand new paragraph about compost and worms.\n")
    os.utime(path, ns=(1, 2_000_000_000_000_000_000))
    counting = CountingEmbedder(rt["embedder"])
    results, _ = _run(rt, embedder=counting)
    assert results["notes"]["updated"] == 1
    assert counting.calls == results["notes"]["embedded_chunks"]
    assert counting.calls <= 1


def test_rename_costs_zero_embeddings(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    _run(rt)
    (notes_dir / "bikes.md").rename(notes_dir / "bicycles.md")
    counting = CountingEmbedder(rt["embedder"])
    results, _ = _run(rt, embedder=counting)
    assert results["notes"]["added"] == 1
    assert results["notes"]["deleted"] == 1
    assert counting.calls == 0


def test_mass_delete_guard_blocks_then_allows(make_runtime, notes_dir):
    for index in range(3):
        (notes_dir / f"extra{index}.md").write_text(f"extra note number {index}\n")
    rt = make_runtime(_sources(notes_dir))
    _run(rt)
    for path in notes_dir.iterdir():
        path.unlink()
    results, _ = _run(rt)
    assert "would delete" in results["notes"]["error"]
    assert runs.totals(rt["db"])["documents"] == 6
    results, _ = _run(rt, allow_mass_delete=True)
    assert results["notes"]["deleted"] == 6


def test_unreadable_file_is_skipped_not_fatal(make_runtime, notes_dir):
    blocked = notes_dir / "blocked.md"
    blocked.write_text("cannot read me")
    blocked.chmod(0)
    try:
        rt = make_runtime(_sources(notes_dir))
        results, logs = _run(rt)
    finally:
        blocked.chmod(0o644)
    assert results["notes"]["added"] == 3
    assert results["notes"]["failed"] == 1
    assert any_line_mentions(logs, "blocked.md")


def any_line_mentions(lines, needle):
    for line in lines:
        if needle in line:
            return True
    return False


def test_secrets_never_reach_the_database(make_runtime, notes_dir):
    secret = "ghp_" + "Z" * 36
    (notes_dir / "creds.md").write_text(f"deploy token {secret}\nPassword: correcthorse99\n")
    rt = make_runtime(_sources(notes_dir))
    _run(rt)
    dump = []
    for row in rt["db"].execute("SELECT text FROM chunks"):
        dump.append(row["text"])
    everything = "\n".join(dump)
    assert secret not in everything
    assert "correcthorse99" not in everything
    assert "[REDACTED]" in everything


def test_failed_source_does_not_stop_others(make_runtime, notes_dir, tmp_path):
    rt = make_runtime(_sources(notes_dir) + f"""
[[sources]]
name = "missing"
type = "chatgpt-export"
path = "{tmp_path / 'nope'}"
""")
    results, _ = _run(rt)
    assert results["notes"]["added"] == 3
    assert "error" in results["missing"]
    summary = runs.source_summary(rt["db"])
    assert summary["missing"]["last_run"]["status"] == "failed"
    assert summary["notes"]["last_run"]["status"] == "ok"


def test_capture_only_sources_read_captured_in_cli_and_dashboard(make_runtime, notes_dir, capsys):
    rt = make_runtime(_sources(notes_dir))
    assert runs.source_summary(rt["db"]) == {}
    assert views.sources(rt["config"], rt["db"])["notes"]["state"] == "never run"
    _run(rt, targeted=True)
    summary = runs.source_summary(rt["db"])
    assert summary["notes"]["last_run"] is None
    assert summary["notes"]["state"] == "captured"
    assert views.sources(rt["config"], rt["db"])["notes"]["state"] == "captured"
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    line = ""
    for candidate in capsys.readouterr().out.splitlines():
        if candidate.strip().startswith("notes"):
            line = candidate
    assert " captured " in line
    _run(rt)
    assert runs.source_summary(rt["db"])["notes"]["state"] == "ok"

def test_unknown_source_name_is_an_error(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    with pytest.raises(IngestError):
        _run(rt, names=["typo"])


def test_lock_is_exclusive(tmp_path):
    first = IngestLock(tmp_path)
    first.acquire()
    second = IngestLock(tmp_path)
    with pytest.raises(IngestError):
        second.acquire()
    first.release()
    second.acquire()
    second.release()


def test_limit_skips_deletions(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    results, _ = _run(rt, limit=1)
    assert results["notes"]["added"] == 1
    assert results["notes"]["deleted"] == 0


def test_targeted_run_proceeds_while_a_full_run_holds_the_lock(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    full_run = IngestLock(rt["config"]["data_dir"])
    full_run.acquire()
    try:
        with pytest.raises(IngestError):
            _run(rt)
        results, _ = _run(rt, only=[str(notes_dir / "garden.md")])
        assert results["notes"]["added"] == 1
    finally:
        full_run.release()


def test_targeted_run_leaves_the_source_run_status_alone(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    runs.record_source_run(rt["db"], "notes", "running")
    before = dict(rt["db"].execute("SELECT * FROM source_runs WHERE source = 'notes'").fetchone())
    _run(rt, only=[str(notes_dir / "garden.md")])
    after = dict(rt["db"].execute("SELECT * FROM source_runs WHERE source = 'notes'").fetchone())
    assert after == before


def test_targeted_run_without_items_captures_every_change_under_the_lock(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir))
    full_run = IngestLock(rt["config"]["data_dir"])
    full_run.acquire()
    try:
        results, _ = _run(rt, targeted=True)
        assert results["notes"]["added"] >= 2
        (notes_dir / "garden.md").unlink()
        results, _ = _run(rt, targeted=True)
        assert results["notes"]["deleted"] == 0
    finally:
        full_run.release()

def test_archive_sources_keep_documents_whose_originals_vanished(make_runtime, notes_dir):
    rt = make_runtime(_sources(notes_dir) + "keep_missing = true\n")
    _run(rt)
    (notes_dir / "garden.md").unlink()
    results, _ = _run(rt)
    assert results["notes"]["deleted"] == 0
    assert rt["db"].execute("SELECT id FROM documents WHERE source = ? AND uri = ?", ("notes", str(notes_dir / "garden.md"))).fetchone() is not None


def test_archive_policy_defaults_by_source_type():
    from knowledge_os.ingest.sources import keeps_missing

    assert keeps_missing({"type": "claude-code"})
    assert keeps_missing({"type": "chatgpt-export"})
    assert not keeps_missing({"type": "files"})
    assert not keeps_missing({"type": "claude-code", "keep_missing": False})


# ------------------------------------------------- regression tests (Track B)


def _jsonl_source(path):
    return f'[[sources]]\nname = "records"\ntype = "jsonl"\npath = "{path}"\n'


def test_corrupted_jsonl_line_does_not_delete_its_document(make_runtime, tmp_path):
    # D1: a record whose line becomes unparsable must not vanish from the index.
    path = tmp_path / "records.jsonl"
    lines = []
    for index in range(10):
        lines.append(f'{{"id": "r{index}", "text": "record number {index} about topic {index}"}}')
    path.write_text("\n".join(lines) + "\n")
    rt = make_runtime(_jsonl_source(path))
    results, _ = _run(rt)
    assert results["records"]["added"] == 10
    lines[3] = lines[3][:-5]
    path.write_text("\n".join(lines) + "\n")
    results, logs = _run(rt)
    assert results["records"]["deleted"] == 0
    assert results["records"]["unreadable"] == 1
    assert any("line 4" in line for line in logs)
    assert any("deletions skipped" in line for line in logs)


def test_corrupted_archive_original_keeps_the_indexed_copy(make_runtime, tmp_path):
    # D2: a session transcript that becomes unreadable must not blank the good copy.
    folder = tmp_path / "sessions"
    folder.mkdir()
    transcript = folder / "s1.jsonl"
    lines = [
        '{"type": "user", "message": {"content": "How do I rotate the backup logs?"}}',
        '{"type": "assistant", "message": {"content": [{"type": "text", "text": "Use logrotate weekly."}]}}',
    ]
    transcript.write_text("\n".join(lines) + "\n")
    rt = make_runtime(f'[[sources]]\nname = "cc"\ntype = "claude-code"\npaths = ["{folder}/*.jsonl"]\n')
    results, _ = _run(rt)
    assert results["cc"]["added"] == 1
    transcript.write_text('{"type": "user", "mess')
    results, logs = _run(rt)
    assert results["cc"]["kept"] == 1 and results["cc"]["empty"] == 0
    assert any("kept the indexed copy" in line for line in logs)
    hits = rt["db"].execute("SELECT COUNT(*) FROM document_chunks").fetchone()[0]
    assert hits > 0


def test_chunk_collected_between_check_and_write_is_reembedded(runtime, monkeypatch):
    # D3: a full run's garbage collection may delete a chunk right after a
    # concurrent capture saw it as stored; the write must not fail for that.
    from knowledge_os.store import documents

    real = documents.existing_chunk_hashes
    calls = []

    def stale_first_answer(db, hashes):
        calls.append(1)
        if len(calls) == 1:
            return set(hashes)
        return real(db, hashes)

    monkeypatch.setattr(documents, "existing_chunk_hashes", stale_first_answer)
    doc = {"uri": "n1", "title": "N", "kind": "note", "text": "a fresh paragraph about kettles", "meta": {}}
    embedded = pipeline.index_document(runtime["db"], runtime["embedder"], runtime["config"], "notes", doc, "f1")
    assert embedded == 1 and len(calls) == 2


def test_oversized_files_are_reported_and_their_copy_kept(make_runtime, tmp_path):
    # D7: files above max_bytes were skipped silently, and a file that grew
    # past the limit had its indexed copy deleted as if the file were gone.
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "small.md").write_text("# Small\n\nshort note about kettles\n")
    (folder / "growing.md").write_text("# Growing\n\nstarts short\n")
    rt = make_runtime(f'[[sources]]\nname = "docs"\ntype = "files"\npaths = ["{folder}"]\nmax_bytes = 200\n')
    results, _ = _run(rt)
    assert results["docs"]["added"] == 2
    (folder / "growing.md").write_text("# Growing\n\n" + "much longer text " * 40)
    (folder / "huge.md").write_text("x " * 500)
    results, logs = _run(rt)
    assert results["docs"]["deleted"] == 0
    assert results["docs"]["unreadable"] == 2
    assert sum(1 for line in logs if "too large" in line) == 2


def test_large_document_announces_its_embedding_work(make_runtime, tmp_path, monkeypatch):
    # A document with many new chunks kept the sync silent for hours, so it
    # looked stuck. Its start is now logged with the source and chunk count only.
    folder = tmp_path / "docs"
    folder.mkdir()
    paragraphs = []
    for index in range(30):
        paragraphs.append(f"Paragraph {index} about kettle number {index} and its boiling time.")
    (folder / "big.md").write_text("\n\n".join(paragraphs))
    (folder / "small.md").write_text("one short note")
    rt = make_runtime(f'[[sources]]\nname = "docs"\ntype = "files"\npaths = ["{folder}"]\n')
    monkeypatch.setattr(pipeline, "LARGE_DOCUMENT_CHUNKS", 5)
    _results, logs = _run(rt)
    announced = [line for line in logs if "new chunks for one document" in line]
    assert len(announced) == 1
    assert announced[0].startswith("docs: embedding ") and "big" not in announced[0]
