"""Settings description and validation of every source type (ADR 9.4)."""

import pytest

from knowledge_os.ingest import source_types
from knowledge_os.ingest.sources import ADAPTERS


def test_every_adapter_type_is_described_and_its_defaults_validate():
    described = [entry["type"] for entry in source_types.describe()]
    assert sorted(described) == sorted(ADAPTERS)
    for entry in source_types.describe():
        defaults = {}
        for field in entry["fields"]:
            if "default" in field:
                defaults[field["name"]] = field["default"]
            elif field["required"]:
                samples = {"paths": ["/tmp/x"], "remote": "gdrive:Folder"}
                defaults[field["name"]] = samples.get(field["kind"], "/tmp/x")
        assert source_types.validate(entry["type"], defaults) == defaults


def test_validation_reports_each_bad_field():
    with pytest.raises(source_types.SettingsError) as caught:
        source_types.validate("files", {"paths": [], "max_bytes": -1, "extensions": "md", "colour": "red",
                                        "keep_missing": "yes"})
    errors = caught.value.errors
    assert set(errors) == {"paths", "max_bytes", "extensions", "colour", "keep_missing"}
    with pytest.raises(source_types.SettingsError):
        source_types.validate("teleport", {})
    with pytest.raises(source_types.SettingsError) as caught:
        source_types.validate("jsonl", {"path": "", "min_chars": True})
    assert set(caught.value.errors) == {"path", "min_chars"}


def test_valid_settings_are_kept_and_strings_trimmed():
    cleaned = source_types.validate("files", {"paths": [" ~/notes ", "/srv/docs"], "extensions": [".md"],
                                              "max_bytes": 1000, "keep_missing": True})
    assert cleaned == {"paths": ["~/notes", "/srv/docs"], "extensions": [".md"], "max_bytes": 1000,
                       "keep_missing": True}
    assert source_types.validate("notion", {"token_file": "~/.config/knowledge-os/secrets/work"}) == {
        "token_file": "~/.config/knowledge-os/secrets/work"}


def test_secret_fields_are_marked_so_the_page_never_shows_them():
    notion = [entry for entry in source_types.describe() if entry["type"] == "notion"][0]
    kinds = {field["name"]: field["kind"] for field in notion["fields"]}
    assert kinds["token_file"] == "secret"
    assert source_types.secret_fields("notion") == ["token_file"]
    assert source_types.secret_fields("files") == []


def test_a_drive_remote_can_never_look_like_an_option():
    for remote in ("--config=/x", "-v", "gdrive", "", ":local:"):
        with pytest.raises(source_types.SettingsError):
            source_types.validate("gdrive", {"remote": remote})
    assert source_types.validate("gdrive", {"remote": " my drive:Work/2026 "})["remote"] == "my drive:Work/2026"
