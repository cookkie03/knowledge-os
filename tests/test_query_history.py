"""Optional query history (ADR 14, docs/specs/dashboard-v4.md section 8).
Every query is synthetic."""

import datetime
import json
import os
import stat

import pytest

import test_dashboard
import test_dashboard_browse
from knowledge_os import cli, query_history
from knowledge_os.config import ConfigError, load_config

dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system
_seed = test_dashboard_browse._seed


def _enable(config, **settings):
    config["history"] = dict(query_history.DEFAULTS, enabled=True, **settings)
    return config


def _entries(config):
    path = query_history.history_path(config)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _record(config, query, hits=None, **extra):
    query_history.record(config, "cli", query, "semantic", hits if hits is not None else [], {}, 12.0, **extra)


# --- the switch -------------------------------------------------------------------

def test_history_is_off_by_default_and_records_nothing(runtime):
    config = runtime["config"]
    assert config["history"]["enabled"] is False
    _record(config, "a question about garden tools")
    assert not query_history.history_path(config).exists()


def test_bad_history_settings_are_refused(tmp_path):
    path = tmp_path / "config.toml"
    for text in ("[history]\nenabled = 'yes'\n", "[history]\ndays = 0\n", "[history]\nmax_mb = -1\n",
                 "[history]\nlow_score = 2\n", "[history]\nslow_ms = 0\n"):
        path.write_text(text)
        with pytest.raises(ConfigError):
            load_config(path)


# --- writing ------------------------------------------------------------------------

def test_a_recorded_query_is_scrubbed_and_readable_only_by_the_owner(runtime):
    config = _enable(runtime["config"])
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    _record(config, "why does deploy fail with " + token)
    path = query_history.history_path(config)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    entry = _entries(config)[0]
    assert token not in entry["query"] and "deploy" in entry["query"]
    assert entry["caller"] == "cli" and entry["hits"] == 0


def test_a_long_query_is_cut(runtime):
    config = _enable(runtime["config"])
    _record(config, "word " * 400)
    assert len(_entries(config)[0]["query"]) <= query_history.MAX_QUERY_CHARS


def test_entries_older_than_the_expiry_are_dropped(runtime):
    config = _enable(runtime["config"], days=7)
    old = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=8)).isoformat(timespec="seconds")
    path = query_history.history_path(config)
    path.write_text(json.dumps({"at": old, "caller": "cli", "query": "old question"}) + "\n")
    os.chmod(path, 0o600)
    _record(config, "new question")
    assert [entry["query"] for entry in _entries(config)] == ["new question"]


def test_the_file_stays_under_its_size_limit(runtime, monkeypatch):
    config = _enable(runtime["config"])
    monkeypatch.setattr(query_history, "max_bytes", lambda settings: 2000)
    for number in range(60):
        _record(config, f"synthetic question number {number}")
    size = query_history.history_path(config).stat().st_size
    assert 0 < size <= 2000
    assert _entries(config)[-1]["query"] == "synthetic question number 59"


def test_a_write_failure_never_breaks_a_search(runtime, monkeypatch):
    config = _enable(runtime["config"])

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(query_history, "_append", broken)
    _record(config, "question")  # no exception


# --- callers -------------------------------------------------------------------------

def test_cli_and_dashboard_searches_are_recorded_with_their_diagnostics(dashboard, runtime, capsys):
    config = _enable(runtime["config"])
    with open(os.environ["KOS_CONFIG"], "a") as handle:  # the CLI reads the file
        handle.write("\n[history]\nenabled = true\n")
    _seed(runtime)
    assert cli.main(["search", "chain lubricate"]) == 0
    assert dashboard.get("/api/search?q=basil&mode=keyword")[0] == 200
    entries = _entries(config)
    assert [entry["caller"] for entry in entries] == ["cli", "dashboard"]
    first = entries[0]
    assert first["mode"] == "semantic" and first["hits"] > 0 and first["top_score"] is not None
    assert first["slowest"]["name"] and first["total_ms"] >= first["slowest"]["ms"]
    assert entries[1]["mode"] == "keyword"


def test_queries_never_reach_the_ordinary_logs(dashboard, runtime, capfd):
    _enable(runtime["config"])
    _seed(runtime)
    assert dashboard.get("/api/search?q=uniquehistoryword")[0] == 200
    assert "uniquehistoryword" not in capfd.readouterr().err


# --- reading and deleting --------------------------------------------------------------

def test_problems_are_flagged(runtime):
    config = _enable(runtime["config"], low_score=0.5, slow_ms=1000)
    hit = {"chunk_id": 1, "score": 0.9, "sources": []}
    query_history.record(config, "cli", "fine", "semantic", [hit], {"dense_scores": {1: 0.9}}, 10.0)
    query_history.record(config, "cli", "nothing", "semantic", [], {}, 10.0)
    weak = {"chunk_id": 2, "score": 0.3, "sources": []}
    query_history.record(config, "cli", "weak", "semantic", [weak], {"dense_scores": {2: 0.3}}, 10.0)
    query_history.record(config, "dashboard", "down", "keyword", [hit], {}, 10.0, fallback=True)
    query_history.record(config, "cli", "slow", "semantic", [hit], {"dense_scores": {1: 0.9}}, 5000.0)
    view = query_history.read(config)
    flags = {entry["query"]: entry["problems"] for entry in view["entries"]}
    assert flags == {"fine": [], "nothing": ["no results"], "weak": ["low score"],
                     "down": ["keyword fallback"], "slow": ["slow"]}
    assert [entry["query"] for entry in view["entries"]][0] == "slow"  # newest first
    assert view["summary"]["problems"] == 4 and view["summary"]["total"] == 5
    only = query_history.read(config, problems_only=True)
    assert len(only["entries"]) == 4


def test_the_dashboard_shows_the_state_and_deletes_after_confirmation(dashboard, runtime):
    config = runtime["config"]
    body = dashboard.get("/api/history")[1]
    assert body["enabled"] is False and body["entries"] == []
    _enable(config)
    _record(config, "a question")
    body = dashboard.get("/api/history")[1]
    assert body["enabled"] is True and body["entries"][0]["query"] == "a question"
    assert dashboard.post("/api/history/delete", {})[0] == 400
    status, body = dashboard.post("/api/history/delete", {"confirm": "delete"})
    assert status == 200 and body["deleted"] == 1
    assert not query_history.history_path(config).exists()
