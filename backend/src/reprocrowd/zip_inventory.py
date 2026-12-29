"""Check a shareable ZIP offline: its manifest, licence inventory, input list and exclusion record describe exactly the
files it holds (#175). Needs nothing but the ZIP, so a reader of a Zenodo record or a pilot can run it too
(``rc check-zip FILE``).

- each member appears once, and none is a directory entry;
- every file but ``datapackage.json`` is a resource of ``datapackage.json``, once, with its size and SHA-256, and every
  resource is in the ZIP;
- ``licenses.json`` lists every file, ``datapackage.json`` included, once, and no other;
- ``inputs.json`` lists exactly the inputs the ZIP holds (the resources of kind ``input``);
- ``excluded-files.json`` (a copy that leaves files out) names files the ZIP doesn't hold, with size and SHA-256, without notes.

A malformed ZIP or inventory is reported as a problem, never raised.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from collections import Counter
from typing import IO, Any

MANIFEST = "datapackage.json"
LICENSES = "licenses.json"
INPUTS = "inputs.json"
EXCLUDED = "excluded-files.json"
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")  # used with fullmatch
# A crafted ZIP can make zipfile raise almost anything (bad CRC, truncated or unsupported compression, encryption, overflowing
# offsets, undecodable names): every failure to open or read is reported as a problem.
_READ_ERRORS = (Exception,)


def _sha256(z: zipfile.ZipFile, name: str) -> tuple[int, str]:
    """The member's real size (not the one its header claims) and SHA-256."""
    h, size = hashlib.sha256(), 0
    with z.open(name) as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return size, "sha256:" + h.hexdigest()


def _entries(z: zipfile.ZipFile, name: str, key: str, problems: list[str]) -> list[dict[str, Any]] | None:
    """The list ``key`` of the JSON object in member ``name``, keeping only entries with a string path; None if unreadable."""
    try:
        data = json.loads(z.read(name))
    except _READ_ERRORS as e:
        problems.append(f"{name} can't be read: {e}")
        return None
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        problems.append(f"{name} has no list of {key}")
        return None
    good = [e for e in items if isinstance(e, dict) and isinstance(e.get("path"), str)]
    if len(good) != len(items):
        problems.append(f"{name}: {len(items) - len(good)} of its {key} have no path")
    for p, n in sorted(Counter(e["path"] for e in good).items()):
        if n > 1:
            problems.append(f"{name} lists {p} {n} times")
    return good


def check(path: str | os.PathLike[str] | IO[bytes]) -> list[str]:
    """The ways the ZIP's inventories disagree with its contents (empty: they agree)."""
    problems: list[str] = []
    try:
        z = zipfile.ZipFile(path)
    except _READ_ERRORS as e:
        return [f"not a readable ZIP: {e}"]
    with z:
        infos = z.infolist()
        problems += [f"{n} is in the ZIP {c} times" for n, c in sorted(Counter(i.filename for i in infos).items()) if c > 1]
        problems += [f"{i.filename} is a directory entry" for i in infos if i.is_dir()]
        members = {i.filename: i for i in infos if not i.is_dir()}
        if MANIFEST not in members:
            return problems + [f"no {MANIFEST}"]
        resources = _entries(z, MANIFEST, "resources", problems)
        if resources is None:
            return problems
        listed = {r["path"]: r for r in resources}
        if MANIFEST in listed:
            problems.append(f"{MANIFEST} lists itself")
        for p, r in listed.items():
            if p == MANIFEST:
                continue
            if p not in members:
                problems.append(f"{MANIFEST} lists {p}, which isn't in the ZIP")
                continue
            size, digest = r.get("bytes"), r.get("hash")
            if not isinstance(size, int) or isinstance(size, bool):
                problems.append(f"{MANIFEST} gives no size for {p}")
            elif size != members[p].file_size:
                problems.append(f"{p}: {members[p].file_size} bytes, but {MANIFEST} says {size}")
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                problems.append(f"{MANIFEST} gives no SHA-256 for {p}")
                continue
            try:
                real_size, real_digest = _sha256(z, p)
            except _READ_ERRORS as e:
                problems.append(f"{p} can't be read: {e}")
                continue
            if real_digest != digest:
                problems.append(f"{p}: its SHA-256 isn't the one {MANIFEST} gives")
            if real_size != members[p].file_size:
                problems.append(f"{p}: holds {real_size} bytes, but its ZIP header says {members[p].file_size}")
        problems += [f"{p} is in the ZIP but not in {MANIFEST}" for p in sorted(set(members) - set(listed) - {MANIFEST})]

        if LICENSES not in members:
            problems.append(f"no {LICENSES}")
        elif (files := _entries(z, LICENSES, "files", problems)) is not None:
            licensed = {f["path"] for f in files}
            problems += [f"{LICENSES} doesn't list {p}" for p in sorted(set(members) - licensed)]
            problems += [f"{LICENSES} lists {p}, which isn't in the ZIP" for p in sorted(licensed - set(members))]
        inputs = {p for p, r in listed.items()  # a listed input the ZIP lacks is reported above
                  if p in members and isinstance(r.get("reprocrowd"), dict) and r["reprocrowd"].get("kind") == "input"}
        if INPUTS not in members:
            if inputs:
                problems.append(f"no {INPUTS} (archive holds {len(inputs)} input file(s))")
        elif (entries := _entries(z, INPUTS, "inputs", problems)) is not None:
            named = {e["path"] for e in entries}
            problems += [f"{INPUTS} lists {p}, which isn't in the ZIP" for p in sorted(named - set(members))]
            problems += [f"{INPUTS} lists {p}, which {MANIFEST} doesn't give as an input" for p in sorted((named & set(members)) - inputs)]
            problems += [f"{INPUTS} doesn't list the input {p}" for p in sorted(inputs - named)]
        if EXCLUDED in members and (left_out := _entries(z, EXCLUDED, "files", problems)) is not None:
            for f in left_out:
                p = f["path"]
                if p in members:
                    problems.append(f"{EXCLUDED} names {p} as left out, but the ZIP holds it")
                if not isinstance(f.get("hash"), str) or not _SHA256.fullmatch(f["hash"]):
                    problems.append(f"{EXCLUDED} gives no SHA-256 for {p}")
                if not isinstance(f.get("bytes"), int) or isinstance(f.get("bytes"), bool) or f["bytes"] < 0:
                    problems.append(f"{EXCLUDED} gives no size for {p}")
                if "note" in f:
                    problems.append(f"{EXCLUDED} carries the note of {p}")
    return problems
