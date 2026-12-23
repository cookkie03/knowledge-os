"""Dashboard v4 tests (docs/specs/dashboard-v4.md): search diagnostics and the
MCP process list. Everything is synthetic; nothing a test searches for may
end up on disk."""

import os

import test_dashboard
import test_dashboard_browse
from knowledge_os import search as search_module
from knowledge_os.dashboard import system

dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system
_seed = test_dashboard_browse._seed
BIKES = test_dashboard_browse.BIKES


# --- search diagnostics ---------------------------------------------------------

def test_a_semantic_search_reports_its_stages_scores_and_provenance(dashboard, runtime):
    ids = _seed(runtime)
    status, body = dashboard.get("/api/search?q=chain+lubricate&k=3")
    assert status == 200
    diagnostics = body["diagnostics"]
    assert diagnostics["mode"] == "semantic" and diagnostics["fallback"] is False
    names = [stage["name"] for stage in diagnostics["stages"]]
    assert names == ["filter", "embed query", "load index", "nearest", "identifier boost", "title boost", "build hits"]
    for stage in diagnostics["stages"]:
        assert stage["ms"] >= 0
    assert diagnostics["total_ms"] >= max(stage["ms"] for stage in diagnostics["stages"])
    assert diagnostics["candidates"] == 3 * 4 + 10
    assert diagnostics["searched_chunks"] == 4  # the chat shares a chunk with the garden note
    assert len(diagnostics["hits"]) == len(body["hits"])
    first = diagnostics["hits"][0]
    assert first["rank"] == 1 and first["chunk_id"] == body["hits"][0]["chunk_id"]
    assert first["boosted"] is False and first["dense_score"] == body["hits"][0]["score"]
    assert first["documents"] == 1
    assert body["hits"][0]["sources"][0]["document_id"] == ids["bikes"]


def test_an_identifier_in_the_query_shows_which_hits_it_boosted(dashboard, runtime):
    test_dashboard_browse._add_document(runtime, "notes", "notes/err.md", "Errors",
                                        ["The build failed with code ERR4242 on the runner."])
    _seed(runtime)
    status, body = dashboard.get("/api/search?q=what+is+ERR4242")
    diagnostics = body["diagnostics"]
    assert diagnostics["identifiers"] == ["ERR4242"]
    boosted = [hit for hit in diagnostics["hits"] if hit["boosted"]]
    assert len(boosted) == 1
    assert boosted[0]["rank"] == 1
    assert body["hits"][0]["score"] > boosted[0]["dense_score"]


def test_a_keyword_search_and_a_fallback_report_their_own_stages(dashboard, runtime):
    _seed(runtime)
    body = dashboard.get("/api/search?q=lubricate&mode=keyword")[1]
    assert [stage["name"] for stage in body["diagnostics"]["stages"]] == ["filter", "keyword match", "build hits"]
    assert body["diagnostics"]["hits"][0]["dense_score"] is None
    dashboard.httpd.embedder = test_dashboard_browse.DownEmbedder
    body = dashboard.get("/api/search?q=lubricate")[1]
    assert body["diagnostics"]["fallback"] is True and body["diagnostics"]["mode"] == "keyword"
    assert body["diagnostics"]["stages"][0]["name"] == "embed query (failed)"


def test_filters_report_how_many_chunks_were_searched(dashboard, runtime):
    _seed(runtime)
    body = dashboard.get("/api/search?q=basil&source=chats")[1]
    assert body["diagnostics"]["searched_chunks"] == 1


def test_search_without_a_trace_returns_the_same_hits(runtime):
    _seed(runtime)
    plain = search_module.search(runtime["db"], runtime["embedder"], runtime["config"], "basil tomatoes")
    trace = {}
    traced = search_module.search(runtime["db"], runtime["embedder"], runtime["config"], "basil tomatoes",
                                  trace=trace)
    assert plain == traced
    assert trace["stages"]


def test_diagnostics_write_nothing_to_disk(dashboard, runtime):
    _seed(runtime)
    assert dashboard.get("/api/search?q=uniquesearchword")[0] == 200
    for folder, _dirs, files in os.walk(runtime["config"]["data_dir"]):
        for name in files:
            path = os.path.join(folder, name)
            with open(path, "rb") as handle:
                assert b"uniquesearchword" not in handle.read(), path


# --- MCP processes ----------------------------------------------------------------

def _fake_process(proc, pid, argv, start_ticks):
    folder = proc / str(pid)
    folder.mkdir()
    (folder / "cmdline").write_bytes(b"\0".join(part.encode() for part in argv) + b"\0")
    fields = ["S"] + ["0"] * 18 + [str(start_ticks)] + ["0"] * 5
    (folder / "stat").write_text(f"{pid} (python) " + " ".join(fields) + "\n")


def test_mcp_processes_are_listed_with_their_transport(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("1000.0 0.0\n")
    _fake_process(proc, 11, ["/venv/bin/python", "/home/u/.local/bin/kos", "mcp"], 100 * 100)
    _fake_process(proc, 12, ["/venv/bin/python", "/home/u/.local/bin/kos", "mcp", "--transport",
                             "streamable-http", "--port", "8743"], 900 * 100)
    _fake_process(proc, 13, ["/venv/bin/python", "/home/u/.local/bin/kos", "dashboard"], 100)
    _fake_process(proc, 14, ["vim", "notes-about-kos-mcp.txt"], 100)
    listed = system.mcp_processes(proc_root=str(proc), code_changed_at=None)
    assert [(entry["pid"], entry["transport"]) for entry in listed] == [(11, "stdio"), (12, "streamable-http")]
    assert listed[0]["started_seconds_ago"] == 900 and listed[1]["started_seconds_ago"] == 100


def test_an_mcp_process_older_than_the_code_is_flagged(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("1000.0 0.0\n")
    _fake_process(proc, 11, ["python", "kos", "mcp"], 100 * 100)
    _fake_process(proc, 12, ["python", "kos", "mcp"], 900 * 100)
    import time
    changed = time.time() - 500
    listed = system.mcp_processes(proc_root=str(proc), code_changed_at=changed)
    assert [entry["older_than_code"] for entry in listed] == [True, False]


def test_the_overview_lists_mcp_processes(dashboard, monkeypatch):
    monkeypatch.setattr(system, "mcp_processes", lambda: [{"pid": 7, "transport": "stdio",
                                                          "started_seconds_ago": 5, "older_than_code": False}])
    body = dashboard.get("/api/overview")[1]
    assert body["health"]["mcp_processes"][0]["pid"] == 7


def test_the_overview_says_which_agents_have_the_hooks(dashboard, monkeypatch, tmp_path):
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    installed = lambda: dashboard.get("/api/overview")[1]["health"]["hooks"]["installed"]  # noqa: E731
    # No settings file: the agent is not used on this computer.
    assert installed() == {"claude-code": None, "codex": None}
    (claude / "settings.json").write_text('{"hooks": {"SessionEnd": [{"hooks": [{"command": "/x/kos hook session-end"}]}]}}')
    (codex / "config.toml").write_text("# nothing of ours\n")
    assert installed() == {"claude-code": True, "codex": False}
    # A file that cannot be read as text must not break the overview.
    (claude / "settings.json").write_bytes(b"\xff\xfe\xff")
    assert installed()["claude-code"] is None
