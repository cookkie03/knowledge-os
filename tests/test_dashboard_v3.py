"""Dashboard v3 tests (docs/specs/dashboard-v3.md): jobs, backups and restore,
and source management through the HTTP API. A real server runs on an
ephemeral loopback port; systemd and subprocesses are fakes. Synthetic data."""

import test_dashboard
from knowledge_os.store import sources

# The v1 server fixtures, reused under their names so pytest finds them here.
dashboard = test_dashboard.dashboard
fake_system = test_dashboard.fake_system


def test_overview_lists_sources_from_the_database(dashboard, runtime):
    sources.create(runtime["db"], {"name": "papers", "type": "files", "paths": ["/tmp/x"]})
    status, body = dashboard.get("/api/sources")
    assert status == 200
    assert body["papers"]["type"] == "files"
