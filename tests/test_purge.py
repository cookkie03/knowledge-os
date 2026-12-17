"""Purging a removed source's documents (ADR 9.8). Synthetic data only."""

import shutil

import pytest

from knowledge_os import cli, purge
from knowledge_os.ingest.pipeline import IngestLock
from knowledge_os.store import jobs


def test_purge_deletes_one_sources_documents_and_orphan_chunks(make_runtime, notes_dir, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(notes_dir, copy)
    rt = make_runtime(f'[[sources]]\nname = "a"\ntype = "files"\npaths = ["{notes_dir}"]\n'
                      f'[[sources]]\nname = "b"\ntype = "files"\npaths = ["{copy}"]\n')
    assert cli.main(["ingest"]) == 0
    db = rt["db"]
    shared = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    result = purge.purge_source(db, rt["config"], "a")
    assert result["documents"] == 3
    assert db.execute("SELECT COUNT(*) FROM documents WHERE source = 'a'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM documents WHERE source = 'b'").fetchone()[0] == 3
    # Identical files share chunks: b still needs every one of them.
    assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == shared
    assert db.execute("SELECT COUNT(*) FROM source_runs WHERE source = 'a'").fetchone()[0] == 0
    purge.purge_source(db, rt["config"], "b")
    assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0


def test_purge_waits_for_no_ingest(runtime):
    lock = IngestLock(runtime["config"]["data_dir"])
    lock.acquire()
    try:
        with pytest.raises(purge.PurgeError, match="running"):
            purge.purge_source(runtime["db"], runtime["config"], "a")
    finally:
        lock.release()


def test_purge_entry_point_runs_as_a_job(runtime):
    assert purge.main(["gone"]) == 0
    row = jobs.list_jobs(runtime["db"], kind="purge")[0]
    assert (row["status"], row["args"], row["summary"]) == ("ok", ["gone"], "deleted 0 documents of gone")
    assert purge.main(["bad name!"]) == 1
