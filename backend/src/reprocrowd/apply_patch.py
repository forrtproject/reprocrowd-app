#!/usr/bin/env python3
"""Recreate the repaired copies of the authors' scripts that a ReproCrowd Track A run executed.

This file is shipped in the reproduction ZIP as repairs/apply_patch.py next to repairs/patch.json. It needs only Python 3.9+
and no network. It never changes the original files: it finds each original by its SHA-256 (paths are only hints), applies
the recorded byte edits, checks the result's SHA-256 and writes the repaired files into a new, empty folder at the paths
they had in the run's workspace. If any original is missing or is another version, or any result differs, nothing is written.

    python repairs/apply_patch.py --out staged                     # originals in the ZIP's inputs/
    python repairs/apply_patch.py --source path/to/deposit --out staged
    python repairs/apply_patch.py --source path/to/deposit --check  # verify only

The patch quotes no deleted text and no text the repairs left in place: each edit gives a byte offset and length in the
original and only the text inserted there. The ReproCrowd backend uses this same file to verify the patch before it builds a ZIP.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import unicodedata
from pathlib import Path, PurePosixPath

POLICY = "reprocrowd-repair-patch/1"
ENCODINGS = ("utf-8", "latin-1")


class PatchError(Exception):
    """The patch can't be applied as recorded; nothing was written."""


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def safe_relative(path: object) -> str:
    """A /-separated relative path that stays inside the folder it is relative to."""
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path or path.startswith(("/", "~")) or ":" in path:
        raise PatchError(f"unsafe path in the patch: {path!r}")
    parts = PurePosixPath(path).parts
    if any(p in ("", ".", "..") for p in parts) or "/".join(parts) != path:
        raise PatchError(f"unsafe path in the patch: {path!r}")
    return path


def splice(original: bytes, edits: list[dict], encoding: str) -> bytes:
    """The original with each edit's ``length`` bytes at ``offset`` replaced by its ``replacement`` text, encoded."""
    if encoding not in ENCODINGS:
        raise PatchError(f"unknown encoding {encoding!r}")
    out, at = [], 0
    for e in edits:
        if not isinstance(e, dict):
            raise PatchError("an edit isn't an object")
        offset, length, text = e.get("offset"), e.get("length"), e.get("replacement")
        if not (isinstance(offset, int) and isinstance(length, int) and isinstance(text, str)) or offset < at or length < 0:
            raise PatchError("the edits must be in order, without overlaps")
        if offset + length > len(original):
            raise PatchError(f"an edit ends past the end of the file ({offset + length} > {len(original)} bytes)")
        try:
            insert = text.encode(encoding)
        except UnicodeEncodeError as exc:
            raise PatchError(f"a replacement can't be written in {encoding}: {exc.reason}") from None
        out += [original[at:offset], insert]
        at = offset + length
    out.append(original[at:])
    return b"".join(out)


def _files(patch: dict) -> list[dict]:
    if not isinstance(patch, dict) or patch.get("policy") != POLICY:
        raise PatchError(f"not a {POLICY} patch")
    files = patch.get("files")
    if not isinstance(files, list) or patch.get("status") != "patched" or not files:
        raise PatchError("the patch isn't a list of patched files (status \"patched\")")
    staged = set()
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("edits"), list):
            raise PatchError("a file entry of the patch is damaged")
        dest = safe_relative(f.get("staged_path"))
        if _key(dest) in staged:
            raise PatchError(f"{dest} is patched twice")
        staged.add(_key(dest))
    folders = {"/".join(PurePosixPath(d).parts[:i]) for d in staged for i in range(1, len(PurePosixPath(d).parts))}
    if clash := sorted(staged & folders):
        raise PatchError(f"{clash[0]} is both a patched file and the folder of another")
    return files


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _named(root: Path, names: set) -> list:
    """The files below ``root`` with one of ``names``, in a stable order."""
    found = []
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        found += [Path(folder) / f for f in sorted(files) if _key(f) in names]  # as Windows and macOS compare names
    return found


def locate(entry: dict, sources: list[Path]) -> tuple[Path | None, list[str]]:
    """The original file of a patch entry: the first file with its hash, at a recorded path or anywhere below the sources
    with its name and size. Also what was found under the recorded paths instead (another version)."""
    want, size = entry.get("original_sha256"), entry.get("original_bytes")
    source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    hints = []
    for hint in (entry.get("path"), source.get("path"), entry.get("staged_path")):
        try:
            hints.append(safe_relative(hint))
        except PatchError:
            continue
    others = []
    for root in sources:
        for hint in hints:
            p = root / hint
            if _regular(p):
                got = _digest(p)
                if got == want:
                    return p, []
                others.append(f"{p} is {got}")
    names = {_key(PurePosixPath(h).name) for h in hints}  # literal names (no glob), the original's and the staged one
    for root in sources:
        for p in _named(root, names):
            if not _regular(p):
                continue
            if p.stat().st_size == size and _digest(p) == want:
                return p, []
            if not any(o.startswith(f"{p} ") for o in others):
                others.append(f"{p} is {_digest(p)}")
    return None, others


def replay(patch: dict, sources: list[Path]) -> dict[str, bytes]:
    """The repaired content of every patched file, by its path in the run's workspace. Raises PatchError, naming every
    problem, unless every original was found and every result has the recorded hash."""
    results, problems = {}, []
    for f in _files(patch):
        found, others = locate(f, sources)
        if found is None:
            seen = f" Found instead: {'; '.join(others)} (another version of the file)." if others else ""
            problems.append(f"{f['staged_path']}: no file with the original's hash {f.get('original_sha256')} under "
                            f"{', '.join(str(s) for s in sources)}.{seen}")
            continue
        out = splice(found.read_bytes(), f["edits"], f.get("encoding", "utf-8"))
        if sha256(out) != f.get("result_sha256") or len(out) != f.get("result_bytes"):
            problems.append(f"{f['staged_path']}: the result is {sha256(out)}, not the recorded {f.get('result_sha256')}")
            continue
        results[f["staged_path"]] = out
    if problems:
        raise PatchError("\n".join(problems))
    return results


def write(out: Path, results: dict[str, bytes]) -> list[Path]:
    """Write the repaired files into ``out``, a folder that must not exist yet or be empty. Never overwrites a file."""
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise PatchError(f"{out} must be a new or empty folder")
    out.mkdir(parents=True, exist_ok=True)
    root = Path(os.path.realpath(out))
    written = []
    for rel, data in sorted(results.items()):
        target = out.joinpath(*PurePosixPath(safe_relative(rel)).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not Path(os.path.realpath(target.parent)).is_relative_to(root):
            raise PatchError(f"{rel} would be written outside {out}")
        with target.open("xb") as fh:
            fh.write(data)
        written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--patch", type=Path, default=here / "patch.json", help="the patch (default: patch.json next to this script)")
    parser.add_argument("--source", type=Path, action="append",
                        help="folder holding the original files, e.g. the authors' deposit (repeatable; default: the folder above this "
                             "script, i.e. the unpacked ZIP with its inputs/)")
    parser.add_argument("--out", type=Path, help="new, empty folder for the repaired files")
    parser.add_argument("--check", action="store_true", help="verify only; write nothing")
    args = parser.parse_args(argv)
    if not args.check and args.out is None:
        parser.error("give --out (or --check)")
    try:
        patch = json.loads(args.patch.read_bytes())
        if not isinstance(patch, dict):
            raise PatchError(f"not a {POLICY} patch")
        if patch.get("status") == "none" and patch.get("policy") == POLICY and patch.get("files") == []:
            print("No repairs: the run executed the authors' files unchanged; there is nothing to apply.")
            return 0
        results = replay(patch, args.source or [here.parent])
        if args.check:
            print(f"OK: {len(results)} file(s) can be recreated exactly.")
            return 0
        for p in write(args.out, results):
            print(p)
    except (OSError, ValueError, PatchError) as exc:
        print(f"Not applied: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
