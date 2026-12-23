"""A folder of another computer, as last received by ingest/remote.py (ADR 17).

The received files live under ``<data_dir>/remotes/<source>/``:

- ``manifest.json``: what the folder held at the last complete sync;
- ``objects/``: the file contents, named by their SHA-256.

This adapter only reads them. A document's uri is
``<computer>:<folder>/<path>``, so every search result says where the text
came from. The fingerprint is the content hash.

Configuration keys:
- ``computer``: the name of the other computer;
- ``folder``: the folder there, learned at the first sync when left empty;
- ``extensions``, ``exclude``, ``max_bytes``: as in the folder adapter,
  applied when the files are received.
"""

import json
from pathlib import Path

from ...text import iso_from_epoch
from .. import convert
from . import files


# Folder holding everything received for one source.
def storage_path(config, name):
    return Path(config["data_dir"]) / "remotes" / name


# The last committed manifest, or None before the first complete sync.
def read_manifest(config, name):
    try:
        text = (storage_path(config, name) / "manifest.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return json.loads(text)


# Name of the folder itself: the last part of a path such as "~/Documents/notes".
def folder_name(folder):
    return folder.rstrip("/").rsplit("/", 1)[-1]


# Records taken out of an application database at commit time, one per line.
def _read_records(path):
    records = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            records.append(json.loads(line))
    return records


# List the files (or application records) of the last complete sync. Without a
# manifest nothing is known about the folder, which is reported as a problem
# without a uri so that the ingest deletes nothing.
def scan(source, config):
    manifest = read_manifest(config, source["name"])
    if manifest is None:
        return [{"problem": "nothing received yet; send the folder from the dashboard"}]
    objects = storage_path(config, source["name"]) / "objects"
    prefix = f"{manifest['computer']}:{folder_name(manifest['folder'])}/"
    origin = {"computer": manifest["computer"], "folder": manifest["folder"]}
    if manifest.get("records"):
        path = objects / manifest["records"]
        if not path.is_file():
            return [{"problem": "the received records are missing; send the folder again"}]
        refs = []
        for record in _read_records(path):
            refs.append({"uri": prefix + record["id"], "fingerprint": record["fingerprint"],
                         "record": record, "origin": origin})
        return refs
    refs = []
    for relative, entry in sorted(manifest["files"].items()):
        uri = prefix + relative
        if "problem" in entry:
            refs.append({"uri": uri, "problem": entry["problem"]})
            continue
        path = objects / entry["object"]
        if not path.is_file():
            refs.append({"uri": uri, "problem": "the received file is missing; send the folder again"})
            continue
        refs.append({"uri": uri, "fingerprint": entry["sha256"], "path": str(path), "relative": relative,
                     "mtime": entry["mtime"], "origin": origin})
    return refs


# Load one received file or record.
def load(source, ref):
    if "record" in ref:
        record = ref["record"]
        return {"uri": ref["uri"], "title": record["title"], "kind": record["kind"], "text": record["text"],
                "created_at": record["created_at"], "updated_at": record["updated_at"],
                "meta": dict(ref["origin"], path=record["id"])}
    text = convert.to_text(ref["path"])
    if not text.strip():
        return None
    return {
        "uri": ref["uri"],
        # The stored file is named by its hash: the title falls back to the
        # original name.
        "title": files.title_of(ref["relative"], text),
        "kind": convert.kind_for(ref["relative"]),
        "text": text,
        "created_at": None,
        "updated_at": iso_from_epoch(ref["mtime"]),
        "meta": dict(ref["origin"], path=ref["relative"]),
    }
