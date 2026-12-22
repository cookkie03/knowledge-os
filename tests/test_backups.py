"""The copy of a backup on another disk and the check of the newest one
(issue #29). A second disk is simulated: every test folder is on the same one."""

import os
import shutil
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from knowledge_os import backups, cli, maintenance
from knowledge_os.config import ConfigError, load_config
from knowledge_os.ingest import pipeline
from knowledge_os.store import jobs, runs

UNITS = Path(__file__).parent.parent / "deploy" / "systemd"


@pytest.fixture
def share(tmp_path, monkeypatch):
    """A folder that looks like a mounted share."""
    folder = tmp_path / "share"
    folder.mkdir()
    real = backups._filesystem
    monkeypatch.setattr(backups, "_filesystem", lambda path: -1 if Path(path) == folder else real(path))
    return folder


def _names(folder):
    return sorted(path.name for path in Path(folder).iterdir())


def _set_target(folder):
    with open(os.environ["KOS_CONFIG"], "a", encoding="utf-8") as handle:
        handle.write(f'\n[backup]\nkeep = 2\ntarget = "{folder}"\n')


def _indexed(make_runtime, notes_dir):
    rt = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    pipeline.run(rt["db"], rt["embedder"], rt["config"], log=lambda message: None)
    return rt


def test_backup_is_copied_to_the_target_and_rotated_there(runtime, share, capsys):
    _set_target(share)
    (share / "kos-notes.db").write_text("not ours")
    (share / "kos-20200101-000000.db").write_text("old")
    (share / "kos-20200102-000000.db").write_text("old")
    assert cli.main(["backup"]) == 0
    local, copy = capsys.readouterr().out.split()
    assert Path(copy).parent == share and Path(copy).read_bytes() == Path(local).read_bytes()
    assert Path(copy).stat().st_mode & 0o077 == 0
    assert _names(share) == ["kos-20200102-000000.db", Path(copy).name, "kos-notes.db"]
    assert "copied to the backup target" in jobs.list_jobs(runtime["db"])[0]["summary"]


def test_without_a_target_nothing_else_happens(runtime):
    path = maintenance.backup(runtime["db"], runtime["config"])
    assert backups.copy_to_target(runtime["config"], path) is None


def test_a_missing_share_fails_clearly_and_keeps_the_local_backup(runtime, tmp_path, capsys):
    missing = tmp_path / "not-mounted"
    _set_target(missing)
    assert cli.main(["backup"]) == 1
    output = capsys.readouterr()
    assert Path(output.out.strip()).is_file()
    assert "does not exist: is the share mounted?" in output.err
    assert not missing.exists()
    row = jobs.list_jobs(runtime["db"])[0]
    assert row["status"] == "failed" and "is the share mounted?" in row["error"]


def test_an_empty_mount_point_is_not_a_share(runtime, tmp_path, capsys):
    mount_point = tmp_path / "mount-point"
    mount_point.mkdir()
    _set_target(mount_point)
    assert cli.main(["backup"]) == 1
    assert "own disk: is the share mounted?" in capsys.readouterr().err
    assert _names(mount_point) == []


def test_a_copy_that_breaks_off_leaves_the_older_ones(runtime, share, monkeypatch):
    runtime["config"]["backup"].update(target=str(share), keep=1)
    path = maintenance.backup(runtime["db"], runtime["config"])
    (share / "kos-20200101-000000.db").write_text("old")

    def full_disk(source, target, size):
        target.write(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backups.shutil, "copyfileobj", full_disk)
    with pytest.raises(backups.BackupTargetError, match="No space left"):
        backups.copy_to_target(runtime["config"], path)
    assert _names(share) == ["kos-20200101-000000.db"]


def test_partial_files_of_killed_backups_are_removed_once_stale(runtime, share):
    runtime["config"]["backup"]["target"] = str(share)
    local = Path(runtime["config"]["data_dir"]) / "backups"
    local.mkdir()
    old = time.time() - 2 * backups.STALE_PARTIAL_SECONDS
    for folder in (local, share):
        for name in (".kos-old.partial", ".kos-running.partial"):
            (folder / name).write_text("x")
        os.utime(folder / ".kos-old.partial", (old, old))
    path = maintenance.backup(runtime["db"], runtime["config"])
    backups.copy_to_target(runtime["config"], path)
    assert _names(local) == [".kos-running.partial", path.name]
    assert _names(share) == [".kos-running.partial", path.name]


def test_check_of_the_newest_backup(make_runtime, notes_dir, tmp_path):
    rt = _indexed(make_runtime, notes_dir)
    db = rt["db"]
    live = runs.totals(db)
    folder = tmp_path / "data" / "backups"
    assert backups.check_newest(folder, live)[0] == "warn"  # none yet

    path = maintenance.backup(db, rt["config"])
    status, message = backups.check_newest(folder, live)
    assert status == "ok" and "3 documents" in message
    assert _names(folder) == [path.name]  # the check writes nothing

    # The live database has grown a lot since, or cannot be read at all.
    assert backups.check_newest(folder, {"documents": 100, "chunks": 400})[0] == "warn"
    assert backups.check_newest(folder, None)[0] == "ok"

    # The age comes from the name: a copied file has a new modification time.
    stamp = (datetime.now() - timedelta(hours=backups.WARN_HOURS + 1)).strftime("%Y%m%d-%H%M%S")
    old = path.rename(folder / f"kos-{stamp}.db")
    status, message = backups.check_newest(folder, live)
    assert status == "warn" and "older than 48 hours" in message

    # Damage, then an empty database, in a newer file.
    newer = folder / "kos-29990101-000000.db"
    shutil.copy(old, newer)
    with open(newer, "r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xff" * 8192)
    assert backups.check_newest(folder, live)[0] == "FAIL"
    newer.write_text("this is not a database")
    assert backups.check_newest(folder, live)[0] == "FAIL"
    shutil.copy(old, newer)
    emptied = sqlite3.connect(newer)
    emptied.execute("DELETE FROM documents")
    emptied.commit()
    emptied.close()
    status, message = backups.check_newest(folder, live)
    assert status == "FAIL" and "is empty" in message


def test_doctor_reports_both_places(make_runtime, notes_dir, share, capsys):
    rt = _indexed(make_runtime, notes_dir)
    cli.main(["doctor"])
    assert "warn backup: no backup in" in capsys.readouterr().out
    _set_target(share)
    assert cli.main(["backup"]) == 0
    capsys.readouterr()
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "ok   backup: " in out and f"ok   backup target: {share}" in out
    shutil.rmtree(share)
    assert cli.main(["doctor"]) == 1
    assert "FAIL backup target" in capsys.readouterr().out
    rt["db"].close()


def test_target_setting_is_checked(tmp_path):
    path = tmp_path / "config.toml"
    for value in ('"nas/backups"', "3", "true"):
        path.write_text(f"[backup]\ntarget = {value}\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="backup.target"):
            load_config(path)


def test_the_backup_does_not_wait_for_the_sync():
    sync = (UNITS / "kos-sync.service").read_text(encoding="utf-8")
    backup = (UNITS / "kos-backup.service").read_text(encoding="utf-8")
    assert "@KOS@ backup" not in sync and "ExecStart=@KOS@ backup" in backup
    assert "After=kos-sync" not in backup and "infinity" not in backup
    # install.sh installs every shipped unit and turns the timers on.
    script = (UNITS.parent.parent / "install.sh").read_text(encoding="utf-8")
    enabled = [line for line in script.splitlines() if "enable --now" in line][0]
    for unit in UNITS.iterdir():
        assert unit.name in script
        if unit.suffix == ".timer":
            assert unit.name in enabled
