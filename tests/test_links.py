"""Explicit links between documents (issue #39): extraction at ingest,
storage, resolution, and cleanup on renames and deletions. All fixtures are
synthetic."""

import sqlite3

from knowledge_os.ingest import pipeline
from knowledge_os.ingest.links import extract_links
from knowledge_os.store import links
from knowledge_os.store.db import SCHEMA_VERSION, ensure_schema, get_meta


def _sources(folder):
    return f"""
[[sources]]
name = "vault"
type = "files"
paths = ["{folder}"]
"""


def _run(rt):
    return pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lambda line: None)


# A map {(from title, kind, target): target title or None} of every link.
def _resolved(db):
    titles = {}
    for row in db.execute("SELECT id, title FROM documents"):
        titles[row["id"]] = row["title"]
    result = {}
    for link in links.resolved_links(db):
        result[(titles[link["document_id"]], link["kind"], link["target"])] = titles.get(link["target_id"])
    return result


def _vault(tmp_path):
    folder = tmp_path / "vault"
    (folder / "projects").mkdir(parents=True)
    (folder / "index.md").write_text(
        "# Index\n\nSee [[Garden plan]] and [[projects/Bikes|the bikes]].\n"
        "Also [the plan](projects/garden%20plan.md#steps) and [[Missing note]].\n"
        "```\n[[Not a link]] inside code\n```\n"
        "`[[also code]]` and [web](https://example.com/page) and [up](../outside.md).\n",
        encoding="utf-8",
    )
    (folder / "projects" / "garden plan.md").write_text(
        "# Garden plan\n\nBack to [index](../index.md). Water daily.\n", encoding="utf-8")
    (folder / "projects" / "Bikes.md").write_text("# Bikes\n\nOil the chain.\n", encoding="utf-8")
    return folder


def test_extraction_rules_for_files():
    doc = {"uri": "/root/notes/a.md", "meta": {"path": "notes/a.md"},
           "text": "[[B]] [[c/D#h|alias]] ![[E.md]] [x](f.md) [y](../g.md?q=1) [z](../../escape.md) "
                   "[m](mailto:a@example.com) [abs](/etc/passwd) [frag](#top) [[..]] [[../up]]"}
    found = extract_links("files", doc)
    assert found == [
        {"kind": "wikilink", "target": "b"},
        {"kind": "wikilink", "target": "c/d"},
        {"kind": "wikilink", "target": "e"},
        {"kind": "markdown", "target": "/root/notes/f.md"},
        {"kind": "markdown", "target": "/root/g.md"},
    ]
    # Sources without explicit links, and files without a relative path.
    assert extract_links("chatgpt-export", {"uri": "x", "text": "[[B]]", "meta": {}}) == []
    assert extract_links("files", {"uri": "x", "text": "[[B]]", "meta": {}}) == []


def test_extraction_rules_for_notion():
    hex_a = "0123456789abcdef0123456789abcdef"
    dashed_b = "fedcba98-7654-3210-fedc-ba9876543210"
    doc = {"uri": "https://www.notion.so/Self-" + "1" * 32,
           "relations": [dashed_b, "not-an-id"],
           "text": f'<page url="https://app.notion.com/p/{hex_a}">Sub</page> '
                   f"[link](https://www.notion.so/Other-{hex_a}#{'2' * 32}) https://example.com/{'3' * 32}"}
    assert extract_links("notion", doc) == [
        {"kind": "notion", "target": dashed_b.replace("-", "")},
        {"kind": "notion", "target": hex_a},
    ]


def test_links_resolve_and_dangling_links_resolve_later(make_runtime, tmp_path):
    folder = _vault(tmp_path)
    rt = make_runtime(_sources(folder))
    _run(rt)
    resolved = _resolved(rt["db"])
    assert resolved[("Index", "wikilink", "garden plan")] == "Garden plan"
    assert resolved[("Index", "wikilink", "projects/bikes")] == "Bikes"
    assert resolved[("Index", "markdown", str(folder / "projects" / "garden plan.md"))] == "Garden plan"
    assert resolved[("Garden plan", "markdown", str(folder / "index.md"))] == "Index"
    assert resolved[("Index", "wikilink", "missing note")] is None
    targets = {key[2] for key in resolved}
    assert "not a link" not in targets and "also code" not in targets
    # The link that climbed out of the root and the web link are not stored.
    assert not any("outside" in target or "example.com" in target for target in targets)

    (folder / "Missing note.md").write_text("# Missing note\n\nNow it exists.\n", encoding="utf-8")
    _run(rt)
    assert _resolved(rt["db"])[("Index", "wikilink", "missing note")] == "Missing note"


def test_rename_leaves_old_links_dangling_and_new_links_resolve(make_runtime, tmp_path):
    folder = _vault(tmp_path)
    rt = make_runtime(_sources(folder))
    _run(rt)
    (folder / "projects" / "Bikes.md").rename(folder / "projects" / "Cycling.md")
    _run(rt)
    resolved = _resolved(rt["db"])
    assert resolved[("Index", "wikilink", "projects/bikes")] is None

    index = folder / "index.md"
    index.write_text(index.read_text(encoding="utf-8").replace("projects/Bikes", "Cycling"), encoding="utf-8")
    _run(rt)
    resolved = _resolved(rt["db"])
    assert resolved[("Index", "wikilink", "cycling")] == "Bikes"  # the title comes from the H1
    assert ("Index", "wikilink", "projects/bikes") not in resolved


def test_deleting_documents_or_a_source_removes_their_links(make_runtime, tmp_path):
    folder = _vault(tmp_path)
    rt = make_runtime(_sources(folder))
    _run(rt)
    (folder / "index.md").unlink()
    _run(rt)
    resolved = _resolved(rt["db"])
    assert not any(key[0] == "Index" for key in resolved)
    # The other file's link to the deleted index now dangles.
    assert resolved[("Garden plan", "markdown", str(folder / "index.md"))] is None

    rt["db"].execute("BEGIN IMMEDIATE")
    rt["db"].execute("DELETE FROM documents WHERE source = 'vault'")
    rt["db"].execute("COMMIT")
    assert rt["db"].execute("SELECT COUNT(*) FROM document_links").fetchone()[0] == 0


def test_editing_a_document_replaces_its_links(make_runtime, tmp_path):
    folder = _vault(tmp_path)
    rt = make_runtime(_sources(folder))
    _run(rt)
    (folder / "projects" / "garden plan.md").write_text("# Garden plan\n\nNo links any more.\n", encoding="utf-8")
    _run(rt)
    assert not any(key[0] == "Garden plan" for key in _resolved(rt["db"]))


def test_wikilink_ambiguity_picks_the_shortest_path(make_runtime, tmp_path):
    folder = tmp_path / "vault"
    (folder / "deep" / "er").mkdir(parents=True)
    (folder / "a.md").write_text("# A\n\n[[Note]]\n", encoding="utf-8")
    (folder / "deep" / "er" / "note.md").write_text("# Deep note\n\ntext\n", encoding="utf-8")
    (folder / "deep" / "Note.md").write_text("# Shallow note\n\ntext\n", encoding="utf-8")
    rt = make_runtime(_sources(folder))
    _run(rt)
    assert _resolved(rt["db"])[("A", "wikilink", "note")] == "Shallow note"


def test_an_older_database_gains_the_links_table(tmp_path):
    db = sqlite3.connect(str(tmp_path / "old.db"), isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT INTO meta VALUES ('schema_version', '2')")
    ensure_schema(db)
    assert int(get_meta(db, "schema_version")) == SCHEMA_VERSION == 5
    assert db.execute("SELECT COUNT(*) FROM document_links").fetchone()[0] == 0
