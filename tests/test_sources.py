import json
import os
import shutil
import sqlite3
import subprocess
import zipfile

import pytest

from conftest import chatgpt_conversation, dump
from knowledge_os.ingest import pipeline
from knowledge_os.ingest.pipeline import split_problems
from knowledge_os.ingest.sources import adapter_for, claude_code, codex, files, jsonl, notion, notion_api, opencode
from knowledge_os.ingest.sources.exports import ExportError, chatgpt_adapter, chatgpt_messages, claude_adapter

# ------------------------------------------------------------------ ChatGPT


def test_chatgpt_follows_current_branch_and_skips_hidden(tmp_path):
    conversation = chatgpt_conversation("c1", "Trip planning", [("user", "Where to go?"), ("assistant", "Try the mountains.")])
    # Add an abandoned branch and a hidden system message.
    conversation["mapping"]["alt"] = {
        "id": "alt", "parent": "c1-0", "children": [],
        "message": {"author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["Old answer"]}, "metadata": {}},
    }
    conversation["mapping"]["c1-0"]["message"]["metadata"] = {}
    conversation["mapping"]["root"]["message"] = {
        "author": {"role": "system"}, "content": {"content_type": "text", "parts": ["hidden"]},
        "metadata": {"is_visually_hidden_from_conversation": True},
    }
    messages = chatgpt_messages(conversation)
    texts = [message["text"] for message in messages]
    assert texts == ["Where to go?", "Try the mountains."]


def test_chatgpt_sharded_folder_and_zip(tmp_path):
    folder = tmp_path / "export"
    folder.mkdir()
    dump(folder / "conversations-000.json", [chatgpt_conversation("a", "First", [("user", "hello there")])])
    dump(folder / "conversations-001.json", [chatgpt_conversation("b", "Second", [("user", "general kenobi")])])
    refs = chatgpt_adapter.scan({"name": "gpt", "path": str(folder)}, {})
    assert sorted(ref["uri"] for ref in refs) == ["chatgpt:a", "chatgpt:b"]
    doc = chatgpt_adapter.load({}, refs[0])
    assert doc["kind"] == "conversation"
    assert doc["text"].startswith("# First")
    assert "**User:** hello there" in doc["text"]

    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.write(folder / "conversations-000.json", "conversations-000.json")
    refs = chatgpt_adapter.scan({"name": "gpt", "path": str(archive)}, {})
    assert [ref["uri"] for ref in refs] == ["chatgpt:a"]


def test_chatgpt_parent_cycle_does_not_hang():
    conversation = chatgpt_conversation("c", "Loop", [("user", "hi")])
    conversation["mapping"]["root"]["parent"] = "c-0"
    assert len(chatgpt_messages(conversation)) == 1


def test_chatgpt_fingerprint_changes_with_update(tmp_path):
    folder = tmp_path / "e"
    folder.mkdir()
    dump(folder / "conversations.json", [chatgpt_conversation("a", "T", [("user", "x")], update_time=1.0)])
    first = chatgpt_adapter.scan({"path": str(folder)}, {})[0]["fingerprint"]
    dump(folder / "conversations.json", [chatgpt_conversation("a", "T", [("user", "x")], update_time=2.0)])
    assert chatgpt_adapter.scan({"path": str(folder)}, {})[0]["fingerprint"] != first


# ------------------------------------------------------------------- Claude


def test_claude_export_conversations_projects_memory_design(tmp_path):
    root = tmp_path / "claude"
    (root / "conversations").mkdir(parents=True)
    (root / "projects" / "projects").mkdir(parents=True)
    (root / "memories" / "memories").mkdir(parents=True)
    (root / "design_chats" / "design_chats").mkdir(parents=True)
    dump(root / "conversations" / "conversations.json", [{
        "uuid": "u1", "name": "Recipe ideas", "created_at": "2025-01-01T00:00:00Z", "updated_at": "2025-01-02T00:00:00Z",
        "chat_messages": [
            {"sender": "human", "text": "", "content": [{"type": "text", "text": "Suggest a soup"}]},
            {"sender": "assistant", "text": "Minestrone is a good choice."},
        ],
    }])
    dump(root / "projects" / "projects" / "p1.json", {
        "uuid": "p1", "name": "Thesis", "description": "", "prompt_template": "Be concise.",
        "is_starter_project": False, "docs": [{"filename": "outline.md", "content": "Chapter one"}],
    })
    dump(root / "projects" / "projects" / "p2.json", {"uuid": "p2", "name": "Starter", "is_starter_project": True})
    dump(root / "memories" / "memories" / "m.json", {
        "account_uuid": "acc", "conversations_memory": "Likes short answers.",
        "project_memories": {"p1": "Works on a thesis."}, "memory_files": [{"path": "/areas/x.md", "content": "note"}],
    })
    dump(root / "design_chats" / "design_chats" / "d1.json", {
        "uuid": "d1", "title": "Logo", "messages": [{"role": "user", "content": {"content": "Make a logo"}}],
    })
    refs = claude_adapter.scan({"path": str(root)}, {})
    by_uri = {}
    for ref in refs:
        by_uri[ref["uri"]] = claude_adapter.load({}, ref)
    assert set(by_uri) == {"claude:u1", "claude-project:p1", "claude-design:d1", "claude-memory:acc",
                           "claude-memory:acc:project:p1", "claude-memory:acc:file:/areas/x.md"}
    assert "**User:** Suggest a soup" in by_uri["claude:u1"]["text"]
    assert "Be concise." in by_uri["claude-project:p1"]["text"]
    assert "Chapter one" in by_uri["claude-project:p1"]["text"]
    assert "Likes short answers." in by_uri["claude-memory:acc"]["text"]
    assert by_uri["claude-memory:acc:project:p1"]["title"] == "Claude memory: project Thesis"
    assert by_uri["claude-design:d1"]["text"].endswith("**User:** Make a logo")


# -------------------------------------------------------------------- files


def test_files_excludes_symlinks_and_hidden_trees(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "sub" / "keep.md").write_text("keep me")
    (root / ".git" / "config.md").write_text("no")
    (root / "node_modules" / "pkg" / "readme.md").write_text("no")
    (root / "image.png").write_bytes(b"\x89PNG")
    (root / "empty.md").write_text("")
    outside = tmp_path / "outside.md"
    outside.write_text("secret outside root")
    os.symlink(outside, root / "link.md")
    refs = files.scan({"paths": [str(root)]}, {})
    assert [ref["relative"] for ref in refs] == ["sub/keep.md"]


def test_files_glob_and_custom_exclude(tmp_path):
    for project in ("a", "b"):
        folder = tmp_path / "projects" / project / "memory"
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text(f"memory of {project}")
    refs = files.scan({"paths": [str(tmp_path / "projects" / "*" / "memory" / "*.md")], "exclude": ["b/*"]}, {})
    assert len(refs) == 1 and refs[0]["uri"].endswith("a/memory/notes.md")
    doc = files.load({}, refs[0])
    assert doc["kind"] == "note" and doc["title"] == "notes"


def test_files_title_from_heading_and_notebook(tmp_path):
    (tmp_path / "n.md").write_text("intro\n# Real Title\nbody")
    (tmp_path / "m.md").write_text("---\nname: uses-uv\ndescription: x\n---\n# Other\nbody")
    notebook = {"cells": [{"cell_type": "markdown", "source": ["# NB"]}, {"cell_type": "code", "source": "print(1)"}]}
    (tmp_path / "nb.ipynb").write_text(json.dumps(notebook))
    docs = {}
    for ref in files.scan({"paths": [str(tmp_path)]}, {}):
        docs[ref["relative"]] = files.load({}, ref)
    assert docs["n.md"]["title"] == "Real Title"
    assert docs["m.md"]["title"] == "uses-uv"
    assert "```python\nprint(1)\n```" in docs["nb.ipynb"]["text"]


def test_is_excluded_matches_prefixes():
    assert files.is_excluded("build/x/y.md", ["build"])
    assert files.is_excluded("a/.trash/x.md", files.DEFAULT_EXCLUDE)
    assert not files.is_excluded("docs/x.md", ["build"])


@pytest.mark.parametrize("folder", [".git", "venv", ".venv", "node_modules", "@eaDir", "#recycle"])
def test_technical_folders_are_never_scanned(tmp_path, folder):
    for place in (tmp_path / folder, tmp_path / "docs" / folder / "deep"):
        place.mkdir(parents=True)
        (place / "x.md").write_text("noise")
    (tmp_path / "docs" / "venv notes.md").write_text("kept")
    found = [ref["relative"] for ref in files.scan({"paths": [str(tmp_path)]}, {})]
    assert found == ["docs/venv notes.md"]


# -------------------------------------------------------------------- jsonl


def test_jsonl_field_mapping(tmp_path):
    path = tmp_path / "items.jsonl"
    lines = [
        {"id": 1, "date": "2024-05-01T10:00:00", "text": "Check this article", "web_title": "Great article",
         "transcript": "spoken words", "categoria": "tech", "urls": ["https://example.org/a"]},
        {"id": 2, "text": ""},
        "not json",
    ]
    with open(path, "w") as handle:
        for line in lines:
            handle.write((json.dumps(line) if isinstance(line, dict) else line) + "\n")
    source = {"name": "saved", "path": str(path), "title_fields": ["web_title"], "text_fields": ["text", "urls", "transcript"],
              "meta_fields": ["categoria"], "min_chars": 5}
    refs, problems = split_problems(jsonl.scan(source, {}))
    assert [ref["uri"] for ref in refs] == ["saved:1", "saved:2"]
    assert problems == [{"problem": "line 3 is not a JSON object"}]
    doc = jsonl.load(source, refs[0])
    assert doc["title"] == "Great article"
    assert doc["text"].startswith("Check this article\n\n## urls\n\nhttps://example.org/a")
    assert doc["meta"] == {"categoria": "tech"}
    assert doc["created_at"] == "2024-05-01T10:00:00"
    assert jsonl.load(source, refs[1]) is None


# -------------------------------------------------------------- claude-code


def test_claude_code_transcript_keeps_only_conversation(tmp_path):
    project = tmp_path / "projects" / "-home-user-app"
    project.mkdir(parents=True)
    entries = [
        {"type": "user", "cwd": "/home/user/app", "timestamp": "2026-01-01T10:00:00Z", "message": {"role": "user", "content": "Fix the login bug"}},
        {"type": "assistant", "timestamp": "2026-01-01T10:00:05Z", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "The session cookie was not renewed."},
            {"type": "tool_use", "name": "Bash", "input": {}}]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "output"}]}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
        {"type": "user", "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
        {"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": "subagent"}},
        {"type": "summary", "summary": "x"},
    ]
    with open(project / "abc123.jsonl", "w") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    source = {"name": "claude-code", "paths": [str(tmp_path / "projects" / "*" / "*.jsonl")]}
    refs = claude_code.scan(source, {})
    assert refs[0]["uri"] == "claude-code:abc123"
    doc = claude_code.load(source, refs[0])
    assert doc["kind"] == "transcript"
    assert doc["title"].startswith("app: Fix the login bug")
    assert "The session cookie was not renewed." in doc["text"]
    for unwanted in ("hmm", "output", "meta", "/clear", "subagent"):
        assert unwanted not in doc["text"]



# Write JSON Lines entries to a file.
def _write_jsonl(path, entries):
    with open(path, "w") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")


# Wrap a Codex response item message.
def _codex_message(role, kind, text):
    return {"type": "response_item", "timestamp": "2026-01-01T10:00:00Z",
            "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}


def test_codex_rollout_keeps_only_conversation_and_skips_subagents(tmp_path):
    folder = tmp_path / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True)
    _write_jsonl(folder / "rollout-a.jsonl", [
        {"type": "session_meta", "payload": {"cwd": "/home/user/app", "source": "cli", "thread_source": "user"}},
        _codex_message("developer", "input_text", "system rules"),
        _codex_message("user", "input_text", "<environment_context>cwd</environment_context>"),
        _codex_message("user", "input_text", "# AGENTS.md instructions for /home/user/app"),
        _codex_message("user", "input_text", "Add a retry to the uploader"),
        {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "shell"}},
        _codex_message("assistant", "output_text", "Retries now back off exponentially."),
    ])
    _write_jsonl(folder / "rollout-b.jsonl", [
        {"type": "session_meta", "payload": {"source": {"subagent": {"other": "guardian"}}, "thread_source": "guardian_review"}},
        _codex_message("user", "input_text", "review this"),
        _codex_message("assistant", "output_text", "approved"),
    ])
    source = {"name": "codex", "paths": [str(tmp_path / "sessions" / "**" / "rollout-*.jsonl")]}
    refs = {}
    for ref in codex.scan(source, {}):
        refs[ref["uri"]] = ref
    assert set(refs) == {"codex:rollout-a", "codex:rollout-b"}
    doc = codex.load(source, refs["codex:rollout-a"])
    assert doc["title"].startswith("app: Add a retry")
    assert "Retries now back off exponentially." in doc["text"]
    for unwanted in ("system rules", "environment_context", "AGENTS.md"):
        assert unwanted not in doc["text"]
    assert codex.load(source, refs["codex:rollout-b"]) is None


# Write a rollout with one question and one answer, compressed by zstd.
def _compressed_rollout(folder, name, question):
    plain = folder / f"{name}.jsonl"
    _write_jsonl(plain, [
        {"type": "session_meta", "payload": {"cwd": "/home/user/app", "source": "cli", "thread_source": "user"}},
        _codex_message("user", "input_text", question),
        _codex_message("assistant", "output_text", "Done."),
    ])
    subprocess.run(["zstd", "-q", "--rm", str(plain)], check=True)
    return folder / f"{name}.jsonl.zst"


needs_zstd = pytest.mark.skipif(shutil.which("zstd") is None, reason="needs the zstd program")


@needs_zstd
def test_codex_reads_compressed_rollouts_under_the_same_uri(tmp_path):
    _compressed_rollout(tmp_path, "rollout-old", "Rename the caf\u00e9 table")
    _compressed_rollout(tmp_path, "rollout-both", "Compressed copy")
    _write_jsonl(tmp_path / "rollout-both.jsonl", [_codex_message("user", "input_text", "Plain copy")])
    (tmp_path / "other.zst").write_bytes(b"x")
    for paths in ([str(tmp_path / "rollout-*.jsonl")], [str(tmp_path)]):
        source = {"name": "codex", "paths": paths}
        refs = {ref["uri"]: ref for ref in codex.scan(source, {})}
        assert set(refs) == {"codex:rollout-old", "codex:rollout-both"}
        assert refs["codex:rollout-both"]["path"].endswith(".jsonl")
        doc = codex.load(source, refs["codex:rollout-old"])
        assert "Rename the caf\u00e9 table" in doc["text"] and doc["uri"] == "codex:rollout-old"


@needs_zstd
def test_codex_damaged_compressed_rollout_is_an_error(tmp_path):
    path = _compressed_rollout(tmp_path, "rollout-cut", "word " * 200)
    path.write_bytes(path.read_bytes()[:-10])
    source = {"name": "codex", "paths": [str(tmp_path / "rollout-*.jsonl")]}
    with pytest.raises(ValueError, match="damaged"):
        codex.load(source, codex.scan(source, {})[0])


@needs_zstd
def test_codex_compression_keeps_the_document_and_embeds_nothing(make_runtime, tmp_path):
    folder = tmp_path / "sessions"
    folder.mkdir()
    compressed = _compressed_rollout(folder, "rollout-a", "Add a retry to the uploader")
    subprocess.run(["zstd", "-dq", "--rm", str(compressed)], check=True)
    rt = make_runtime(f'[[sources]]\nname = "cx"\ntype = "codex"\npaths = ["{folder}/rollout-*.jsonl"]\n')
    first = pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lambda message: None)["cx"]
    subprocess.run(["zstd", "-q", "--rm", str(folder / "rollout-a.jsonl")], check=True)
    second = pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lambda message: None)["cx"]
    assert first["added"] == 1 and first["embedded_chunks"] > 0
    assert (second["added"], second["updated"], second["embedded_chunks"]) == (0, 1, 0)


def test_codex_without_zstd_reports_compressed_rollouts_once(make_runtime, tmp_path, monkeypatch):
    folder = tmp_path / "sessions"
    folder.mkdir()
    for name in ("a", "b"):
        (folder / f"rollout-{name}.jsonl.zst").write_bytes(b"x")
    monkeypatch.setattr(codex.shutil, "which", lambda name: None)
    rt = make_runtime(f'[[sources]]\nname = "cx"\ntype = "codex"\npaths = ["{folder}/rollout-*.jsonl"]\n')
    for only in (None, ["codex:rollout-a"]):
        logs = []
        stats = pipeline.run(rt["db"], rt["embedder"], rt["config"], log=logs.append, targeted=only is not None,
                             only=only)["cx"]
        assert stats["added"] == 0
        if only is None:
            assert stats["unreadable"] == 1
            assert any("2 compressed rollouts need the zstd program" in line for line in logs)


def test_opencode_reads_sessions_read_only(tmp_path):
    path = tmp_path / "opencode.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE session_v2 (id TEXT, parent_id TEXT, directory TEXT, title TEXT, time_created INT, time_updated INT);
        CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, data TEXT);
        CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INT, type TEXT, data TEXT);
    """)
    db.execute("INSERT INTO session_v2 VALUES ('s1', NULL, '/home/user/app', 'Uploader retries', 1767261600000, 1767261700000)")
    db.execute("INSERT INTO session_v2 VALUES ('s2', 's1', '/home/user/app', 'subagent', 1, 2)")
    rows = [
        ("m1", "s1", "user", 0, json.dumps({"text": "Add a retry to the uploader"})),
        ("m2", "s1", "assistant", 1, json.dumps({"content": [{"type": "reasoning", "text": "thinking"}]})),
        ("m3", "s1", "synthetic", 2, json.dumps({"text": "synthetic note"})),
    ]
    db.executemany("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)", rows)
    db.execute("INSERT INTO session_part VALUES ('m2', 's1', 0, 'text', ?)", (json.dumps({"text": "Retries now back off."}),))
    db.execute("INSERT INTO session_part VALUES ('m2', 's1', 1, 'tool', ?)", (json.dumps({"tool": "bash"}),))
    db.commit()
    db.close()
    source = {"name": "opencode", "path": str(path)}
    refs = opencode.scan(source, {})
    assert [ref["uri"] for ref in refs] == ["opencode:s1"]
    assert refs[0]["fingerprint"] == "1767261700000"
    doc = opencode.load(source, refs[0])
    assert doc["title"] == "app: Uploader retries"
    assert "Retries now back off." in doc["text"]
    for unwanted in ("thinking", "synthetic note", "bash"):
        assert unwanted not in doc["text"]
    assert doc["created_at"].startswith("2026-01-01")
    with pytest.raises(FileNotFoundError):
        opencode.scan({"name": "opencode", "path": str(tmp_path / "missing.db")}, {})

# ------------------------------------------------------------------- notion


def test_notion_property_rendering():
    assert notion.property_text({"type": "select", "select": {"name": "Done"}}) == "Done"
    assert notion.property_text({"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]}) == "a, b"
    assert notion.property_text({"type": "date", "date": {"start": "2024-01-01", "end": None}}) == "2024-01-01"
    assert notion.property_text({"type": "checkbox", "checkbox": True}) == "yes"
    assert notion.property_text({"type": "rich_text", "rich_text": []}) == ""


def test_notion_missing_token_is_clear_error(tmp_path):
    with pytest.raises(notion.NotionError, match="token"):
        notion.scan({"name": "n", "token_file": str(tmp_path / "missing")}, {})


def test_unknown_source_type():
    from knowledge_os.ingest.sources import SourceError

    with pytest.raises(SourceError):
        adapter_for({"name": "x", "type": "nope"})


def test_gdrive_command_uses_ordered_filters(tmp_path):
    from knowledge_os.ingest.sources import gdrive

    source = {"name": "drive", "remote": "gdrive:", "exclude": ["Archive", "*.tmp"], "extensions": ["md", "pdf"]}
    command = gdrive.rclone_command(source, {"data_dir": str(tmp_path)})
    assert "--include" not in command and "--exclude" not in command
    filters = []
    for index, value in enumerate(command):
        if value == "--filter":
            filters.append(command[index + 1])
    assert filters[0] == "- .git/**"
    assert "- Archive/**" in filters and "- *.tmp" in filters
    assert filters[-2:] == ["+ *.{md,pdf}", "- *"]
    assert command[3] == str(tmp_path / "mirrors" / "drive")


def test_session_scans_default_size_cap_and_uri_prefix(tmp_path):
    transcript = tmp_path / "abc.jsonl"
    transcript.write_text('{"type": "user"}\n')
    for module, prefix in ((claude_code, "claude-code:"), (codex, "codex:")):
        refs = module.scan({"paths": [str(tmp_path / "*.jsonl")]}, {})
        assert [ref["uri"] for ref in refs] == [prefix + "abc"]
        refs, problems = split_problems(module.scan({"paths": [str(tmp_path / "*.jsonl")], "max_bytes": 5}, {}))
        assert refs == [] and [problem["uri"] for problem in problems] == [prefix + "abc"]


def test_gdrive_scan_uses_remote_prefix(tmp_path):
    from knowledge_os.ingest.sources import gdrive

    mirror = tmp_path / "mirror"
    (mirror / "Notes").mkdir(parents=True)
    (mirror / "Notes" / "a.md").write_text("# A\n\ntext")
    refs = gdrive.scan({"name": "d", "remote": "gdrive:Work", "mirror": str(mirror)}, {"data_dir": str(tmp_path)})
    assert [ref["uri"] for ref in refs] == ["gdrive:Work/Notes/a.md"]
    refs = gdrive.scan({"name": "d", "remote": "gdrive:", "mirror": str(mirror)}, {"data_dir": str(tmp_path)})
    assert [ref["uri"] for ref in refs] == ["gdrive:Notes/a.md"]
    assert gdrive.load({}, refs[0])["title"] == "A"


def test_malformed_export_is_a_clear_error_or_a_reported_problem(tmp_path):
    # D9: a non-list conversations file or a non-object entry crashed the whole
    # source with an AttributeError.
    folder = tmp_path / "export"
    folder.mkdir()
    dump(folder / "conversations.json", {"not": "a list"})
    with pytest.raises(ExportError, match="JSON list"):
        chatgpt_adapter.scan({"path": str(folder)}, {})
    dump(folder / "conversations.json", ["garbage", chatgpt_conversation("c1", "Kettles", [("user", "hi")])])
    refs, problems = split_problems(chatgpt_adapter.scan({"path": str(folder)}, {}))
    assert [ref["uri"] for ref in refs] == ["chatgpt:c1"]
    assert problems == [{"problem": "entry 1 of a conversations file is not a JSON object"}]
    refs, problems = split_problems(claude_adapter.scan({"path": str(folder)}, {}))
    assert refs == [] and len(problems) == 1


class _FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self, *args):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_notion_call_survives_date_retry_after_and_bad_json(monkeypatch):
    # D11: a Retry-After given as an HTTP date crashed with ValueError, and a
    # reply that is not JSON escaped as a raw JSONDecodeError.
    import email.message
    import urllib.error

    headers = email.message.Message()
    headers["Retry-After"] = "Wed, 21 Oct 2026 07:28:00 GMT"
    replies = [urllib.error.HTTPError("u", 429, "slow down", headers, None), _FakeResponse(b'{"ok": true}')]
    sleeps = []

    def fake_urlopen(request, timeout):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(notion_api.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(notion_api.time, "sleep", sleeps.append)
    assert notion_api.call("t", "GET", "/x") == {"ok": True}
    assert sleeps and max(sleeps) <= 60
    replies.append(_FakeResponse(b"<html>gateway</html>"))
    with pytest.raises(notion.NotionError, match="not valid JSON"):
        notion_api.call("t", "GET", "/x")


# ----------------------------------------------- what the services remember


def claude_memory_export(root, cards, summary="Talked about soup."):
    (root / "memories" / "acc").mkdir(parents=True, exist_ok=True)
    dump(root / "conversations.json", [
        {"uuid": "u1", "name": "Soup", "summary": summary, "chat_messages": [{"sender": "human", "text": "Soup?"}]},
        {"uuid": "u2", "name": "Bread", "summary": "", "chat_messages": [{"sender": "human", "text": "Bread?"}]},
    ])
    dump(root / "memories" / "acc.json", {"account_uuid": "acc", "conversations_memory": "Likes short answers."})
    dump(root / "memories" / "acc" / "memory_files.json", {"account_uuid": "acc", "memory_files": cards})


def load_all(adapter, path):
    return {ref["uri"]: adapter.load({}, ref) for ref in adapter.scan({"path": str(path)}, {})}


def test_claude_memory_is_one_dated_document_per_card_without_people(tmp_path):
    claude_memory_export(tmp_path, [
        {"path": "/topics/cooking.md", "content": "Cooks soup.", "updated_at": "2025-03-04T00:00:00Z"},
        {"path": "/people/someone.md", "content": "A friend.", "updated_at": "2025-03-04T00:00:00Z"},
        {"path": "/projects/p9/people/other.md", "content": "A colleague."},
        {"path": "/topics/empty.md", "content": ""},
    ])
    docs = load_all(claude_adapter, tmp_path)
    memory = {uri for uri, doc in docs.items() if doc["kind"] == "memory"}
    assert memory == {"claude-memory:acc", "claude-memory:acc:file:/topics/cooking.md"}
    card = docs["claude-memory:acc:file:/topics/cooking.md"]
    assert card["title"] == "Claude memory: topics/cooking.md"
    assert card["updated_at"] == "2025-03-04T00:00:00Z"
    assert card["meta"] == {"service": "claude", "path": "/topics/cooking.md"}


def test_claude_summary_is_labelled_inside_its_conversation(tmp_path):
    claude_memory_export(tmp_path, [])
    docs = load_all(claude_adapter, tmp_path)
    assert docs["claude:u1"]["text"] == (
        "# Soup\n\n## Summary written by Claude\n\nTalked about soup.\n\n## Conversation\n\n**User:** Soup?")
    assert docs["claude:u2"]["text"] == "# Bread\n\n**User:** Bread?"


def test_claude_reimport_changes_only_what_changed(tmp_path):
    cards = [{"path": "/a.md", "content": "one"}, {"path": "/b.md", "content": "two"}]

    def fingerprints():
        return {ref["uri"]: ref["fingerprint"] for ref in claude_adapter.scan({"path": str(tmp_path)}, {})}

    claude_memory_export(tmp_path, cards)
    first = fingerprints()
    assert fingerprints() == first
    cards[1]["content"] = "three"
    claude_memory_export(tmp_path, cards, summary="Talked about stew.")
    changed = {uri for uri, value in fingerprints().items() if first[uri] != value}
    assert changed == {"claude-memory:acc:file:/b.md", "claude:u1"}


def test_chatgpt_reads_pasted_memory_next_to_the_export(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    dump(export / "conversations.json", [])
    assert load_all(chatgpt_adapter, export) == {}
    (tmp_path / "chatgpt-memory.md").write_text("Prefers metric units.\n", encoding="utf-8")
    (tmp_path / "chatgpt-instructions.md").write_text("  \n", encoding="utf-8")
    docs = load_all(chatgpt_adapter, export)
    assert list(docs) == ["chatgpt-memory:pasted"]
    doc = docs["chatgpt-memory:pasted"]
    assert doc["kind"] == "memory"
    assert doc["updated_at"]
    assert doc["text"].endswith("Prefers metric units.")


def test_chatgpt_pasted_symlink_is_not_followed(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    dump(export / "conversations.json", [])
    (tmp_path / "elsewhere.txt").write_text("private", encoding="utf-8")
    os.symlink(tmp_path / "elsewhere.txt", tmp_path / "chatgpt-memory.md")
    assert load_all(chatgpt_adapter, export) == {}


def _cite(conversation, node, cited_type, snippet, when, deleted=False):
    message = conversation["mapping"][node]["message"]
    message["create_time"] = when
    message.setdefault("metadata", {}).setdefault("conversation_context_citation_metadata", []).append(
        {"deleted": deleted, "citation": {"conversation_context_type": cited_type, "snippet": snippet}}
    )


def test_chatgpt_cited_memory_and_instructions_become_one_document_each(tmp_path):
    first = chatgpt_conversation("a", "First", [("user", "q"), ("assistant", "a")])
    second = chatgpt_conversation("b", "Second", [("user", "q"), ("assistant", "a")])
    _cite(first, "a-1", "general_memory", "Prefers metric units.", 1_700_000_000.0)
    _cite(second, "b-1", "general_memory", " Prefers metric units. ", 1_800_000_000.0)
    _cite(second, "b-1", "user_instructions", "Answer briefly.", 1_800_000_000.0)
    _cite(second, "b-1", "past_conversation", "An old chat.", 1_800_000_000.0)
    _cite(second, "b-1", None, "Another old chat.", 1_800_000_000.0)
    _cite(second, "b-1", "general_memory", "Removed by the user.", 1_800_000_000.0, deleted=True)
    export = tmp_path / "chatgpt.zip"
    with zipfile.ZipFile(export, "w") as handle:
        handle.writestr("conversations.json", json.dumps([first, second]))
    docs = load_all(chatgpt_adapter, export)
    cited = [doc for uri, doc in docs.items() if ":cited:" in uri]
    assert sorted(doc["kind"] for doc in cited) == ["instructions", "memory"]
    memory = next(doc for doc in cited if doc["kind"] == "memory")
    assert memory["meta"]["service"] == "chatgpt"
    assert memory["updated_at"].startswith("2027-01-15")
    assert "Prefers metric units." in memory["text"]
    assert "not the complete list" in memory["text"]
    assert "Prefers" not in memory["title"]
    assert load_all(chatgpt_adapter, export) == docs


def test_chatgpt_pasted_instructions_keep_kind_and_file_date(tmp_path):
    export = tmp_path / "chatgpt.zip"
    with zipfile.ZipFile(export, "w") as handle:
        handle.writestr("conversations.json", "[]")
    pasted = tmp_path / "chatgpt-instructions.md"
    pasted.write_text("Answer briefly.\n", encoding="utf-8")
    os.utime(pasted, (1_800_000_000, 1_800_000_000))
    doc = load_all(chatgpt_adapter, export)["chatgpt-instructions:pasted"]
    assert doc["kind"] == "instructions"
    assert doc["meta"]["service"] == "chatgpt"
    assert doc["updated_at"].startswith("2027-01-15")


# The files the user fills by hand: name -> (uri, kind, title, service).
PASTED = {
    "claude-memory.md": ("claude-memory:pasted", "memory", "Claude memory (copied by hand, full version)", "claude"),
    "claude-preferences.md": (
        "claude-instructions:pasted", "instructions", "Claude personal instructions (copied by hand)", "claude"),
    "claude-style.md": ("claude-style:pasted", "instructions", "Claude writing style (copied by hand)", "claude"),
    "chatgpt-memory.md": (
        "chatgpt-memory:pasted", "memory", "ChatGPT memory (copied by hand, full version)", "chatgpt"),
    "chatgpt-instructions.md": (
        "chatgpt-instructions:pasted", "instructions", "ChatGPT custom instructions (copied by hand, full version)",
        "chatgpt"),
    "chatgpt-projects.md": (
        "chatgpt-projects:pasted", "instructions", "ChatGPT project instructions (copied by hand)", "chatgpt"),
    "chatgpt-gpts.md": (
        "chatgpt-gpts:pasted", "instructions", "ChatGPT custom GPT instructions (copied by hand)", "chatgpt"),
}


# Two empty exports in one folder, as in a shared imports folder.
def empty_exports(folder):
    paths = {}
    for service in ("chatgpt", "claude"):
        paths[service] = folder / f"{service}.zip"
        with zipfile.ZipFile(paths[service], "w") as handle:
            handle.writestr("conversations.json", "[]")
    return paths


def test_each_export_reads_only_its_own_pasted_files(tmp_path):
    exports = empty_exports(tmp_path)
    for filename in PASTED:
        (tmp_path / filename).write_text(f"Synthetic text of {filename}.\n", encoding="utf-8")
        os.utime(tmp_path / filename, (1_800_000_000, 1_800_000_000))
    for service, adapter in (("chatgpt", chatgpt_adapter), ("claude", claude_adapter)):
        docs = load_all(adapter, exports[service])
        expected = {uri: (filename, kind, title) for filename, (uri, kind, title, owner) in PASTED.items()
                    if owner == service}
        assert sorted(docs) == sorted(expected)
        for uri, (filename, kind, title) in expected.items():
            assert docs[uri]["kind"] == kind
            assert docs[uri]["title"] == title
            assert docs[uri]["meta"] == {"service": service}
            assert docs[uri]["updated_at"].startswith("2027-01-15")
            assert docs[uri]["text"] == f"# {title}\n\nSynthetic text of {filename}."


def test_claude_pasted_files_that_are_missing_blank_linked_or_too_big(tmp_path):
    export = empty_exports(tmp_path)["claude"]
    assert load_all(claude_adapter, export) == {}
    (tmp_path / "claude-memory.md").write_text(" \n\n", encoding="utf-8")
    (tmp_path / "elsewhere.txt").write_text("synthetic", encoding="utf-8")
    os.symlink(tmp_path / "elsewhere.txt", tmp_path / "claude-preferences.md")
    assert claude_adapter.scan({"path": str(export)}, {}) == []
    (tmp_path / "claude-style.md").write_text("a" * (1024 * 1024 + 1), encoding="utf-8")
    refs = claude_adapter.scan({"path": str(export)}, {})
    assert [ref["uri"] for ref in refs] == ["claude-style:pasted"]
    assert "larger than" in refs[0]["problem"]


def test_pasted_files_are_indexed_once_scrubbed_and_make_no_facts(tmp_path, make_runtime):
    exports = empty_exports(tmp_path)
    for filename in PASTED:
        (tmp_path / filename).write_text(f"I always prefer {filename}.\n", encoding="utf-8")
    # A made-up token, built here so that no scanner reads it as a real one.
    token = "ghp_" + "a1B2c3D4e5" * 4
    (tmp_path / "claude-preferences.md").write_text(f"Use the token {token} for builds.\n", encoding="utf-8")
    rt = make_runtime(f"""
[[sources]]
name = "claude"
type = "claude-export"
path = "{exports['claude']}"

[[sources]]
name = "chatgpt"
type = "chatgpt-export"
path = "{exports['chatgpt']}"
""")

    def run():
        report = pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lambda message: None)
        return {name: (stats["added"], stats["updated"]) for name, stats in report["sources"].items()}

    assert run() == {"claude": (3, 0), "chatgpt": (4, 0)}
    assert run() == {"claude": (0, 0), "chatgpt": (0, 0)}
    (tmp_path / "claude-memory.md").write_text("I now prefer something else.\n", encoding="utf-8")
    assert run() == {"claude": (0, 1), "chatgpt": (0, 0)}
    stored = "".join(row[0] for row in rt["db"].execute("SELECT text FROM chunks"))
    assert "for builds" in stored and token not in stored
    assert rt["db"].execute("SELECT count(*) FROM facts").fetchone()[0] == 0
    assert rt["db"].execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
