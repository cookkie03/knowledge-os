"""Files written atomically must stay usable by the other account that shares
the data directory. Temporary files are born private (0600, 0700); under a
default ACL that empties the mask, so the other user is locked out."""

import io
import os
import stat

import pytest

from knowledge_os import dreaming, embedding_status
from knowledge_os.dashboard import sources as dashboard_sources
from knowledge_os.shared_files import share
from knowledge_os.store import vectors


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# The group bits of a folder are its ACL mask, when it has an ACL.
def shared_folder(tmp_path, bits):
    folder = tmp_path / "data"
    folder.mkdir(exist_ok=True)
    os.chmod(folder, bits)
    return folder


@pytest.mark.parametrize("folder_bits, file_bits, subfolder_bits", [
    (0o775, 0o660, 0o770),
    (0o750, 0o640, 0o750),
    (0o700, 0o600, 0o700),
])
def test_share_follows_the_folder_and_never_lets_others_in(tmp_path, folder_bits, file_bits, subfolder_bits):
    folder = shared_folder(tmp_path, folder_bits)
    (folder / "file").write_text("x")
    (folder / "sub").mkdir()
    os.chmod(folder / "file", 0o604)
    share(folder / "file")
    share(folder / "sub")
    assert mode(folder / "file") == file_bits
    assert mode(folder / "sub") == subfolder_bits


def test_the_published_index_is_shared(make_runtime, notes_dir):
    runtime = make_runtime(f'[[sources]]\nname = "notes"\ntype = "files"\npaths = ["{notes_dir}"]\n')
    data = runtime["config"]["data_dir"]
    os.chmod(data, 0o775)
    index = os.path.join(data, "index")
    os.makedirs(index, exist_ok=True)
    os.chmod(index, 0o775)
    vectors.refresh(runtime["db"], data, 64)
    current = os.path.join(index, "CURRENT")
    with open(current, encoding="utf-8") as file:
        generation = os.path.join(index, file.read().strip())
    assert mode(current) == 0o660
    assert mode(generation) == 0o770
    assert mode(os.path.join(generation, "ids.npy")) == 0o660
    assert mode(os.path.join(generation, "vectors.npy")) == 0o660


def test_the_embedding_status_is_shared(tmp_path):
    folder = shared_folder(tmp_path, 0o775)
    embedding_status.record(folder, ok=True, seconds=0.1)
    assert mode(folder / embedding_status.STATUS_FILE) == 0o660


def test_a_dream_report_is_shared(tmp_path):
    folder = shared_folder(tmp_path, 0o775)
    dreaming._write_report(folder / "dream-1.json", {})
    assert mode(folder / "dream-1.json") == 0o660


def test_an_uploaded_export_is_shared(make_runtime):
    runtime = make_runtime('[[sources]]\nname = "export"\ntype = "chatgpt-export"\npath = "unused.zip"\n')
    config = runtime["config"]
    os.makedirs(os.path.join(config["data_dir"], "imports"), exist_ok=True)
    os.chmod(os.path.join(config["data_dir"], "imports"), 0o775)
    dashboard_sources.upload(config, "export", "export.zip", io.BytesIO(b"PK"), 2)
    assert mode(os.path.join(config["data_dir"], "imports", "export.zip")) == 0o660
