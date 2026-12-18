"""Check a shareable ZIP offline: its manifest, licence inventory, input list and exclusion record describe exactly the
files it holds (#175). Needs nothing but the ZIP, so a reader of a Zenodo record or a pilot can run it too
(``rc check-zip FILE``).

- every file but ``datapackage.json`` is a resource of ``datapackage.json``, with its size and SHA-256, and every resource
  is in the ZIP;
- ``licenses.json`` lists every file, ``datapackage.json`` included, and no other;
- ``inputs.json`` lists only inputs the ZIP holds;
- ``excluded-files.json`` (a copy that leaves files out) names files the ZIP doesn't hold, by hash, without notes.
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import IO

MANIFEST = "datapackage.json"
LICENSES = "licenses.json"
INPUTS = "inputs.json"
EXCLUDED = "excluded-files.json"


def _sha256(z: zipfile.ZipFile, name: str) -> str:
    h = hashlib.sha256()
    with z.open(name) as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check(path: Path | IO[bytes]) -> list[str]:
    """The ways the ZIP's inventories disagree with its contents (empty: they agree)."""
    problems: list[str] = []
    try:
        z = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as e:
        return [f"not a readable ZIP: {e}"]
    with z:
        members = {i.filename: i for i in z.infolist() if not i.is_dir()}
        try:
            manifest = json.loads(z.read(MANIFEST))
        except (KeyError, ValueError) as e:
            return [f"no readable {MANIFEST}: {e}"]
        listed: dict[str, dict] = {}
        for r in manifest.get("resources") or []:
            p = r.get("path")
            listed[p] = r
            if p not in members:
                problems.append(f"{MANIFEST} lists {p}, which isn't in the ZIP")
                continue
            if r.get("bytes") is not None and r["bytes"] != members[p].file_size:
                problems.append(f"{p}: {members[p].file_size} bytes, but {MANIFEST} says {r['bytes']}")
            if r.get("hash") and r["hash"] != f"sha256:{_sha256(z, p)}":
                problems.append(f"{p}: its SHA-256 isn't the one {MANIFEST} gives")
        for p in sorted(set(members) - set(listed) - {MANIFEST}):
            problems.append(f"{p} is in the ZIP but not in {MANIFEST}")
        try:
            licensed = {f.get("path") for f in json.loads(z.read(LICENSES)).get("files") or []}
        except (KeyError, ValueError) as e:
            problems.append(f"no readable {LICENSES}: {e}")
        else:
            problems += [f"{LICENSES} doesn't list {p}" for p in sorted(set(members) - licensed)]
            problems += [f"{LICENSES} lists {p}, which isn't in the ZIP" for p in sorted(licensed - set(members))]
        if INPUTS in members:
            try:
                entries = json.loads(z.read(INPUTS)).get("inputs") or []
            except ValueError as e:
                problems.append(f"{INPUTS} can't be read: {e}")
            else:
                problems += [f"{INPUTS} lists {e.get('path')}, which isn't in the ZIP" for e in entries if e.get("path") not in members]
        if EXCLUDED in members:
            try:
                left_out = json.loads(z.read(EXCLUDED)).get("files") or []
            except ValueError as e:
                problems.append(f"{EXCLUDED} can't be read: {e}")
            else:
                for f in left_out:
                    if f.get("path") in members:
                        problems.append(f"{EXCLUDED} names {f.get('path')} as left out, but the ZIP holds it")
                    if not str(f.get("hash") or "").startswith("sha256:"):
                        problems.append(f"{EXCLUDED} gives no SHA-256 for {f.get('path')}")
                    if "note" in f:
                        problems.append(f"{EXCLUDED} carries the note of {f.get('path')}")
    return problems
