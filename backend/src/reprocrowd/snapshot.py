"""What a package folder holds, by content: snapshots, the files that changed between two of them, and backups kept
outside the package to undo what an agent may not change.

Independently of local history and without running git, a job hashes the package before and
after, and copies the files it must be able to put back to a temporary folder outside every project.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .package import Package, atomic_write

PREFIX = "reprocrowd-backup-"

#: Left out of snapshots. A leading "/" anchors an entry at the package folder (the app's bookkeeping, so an author
#: folder called archive/ or jobs/ inside inputs/ is still seen); others match a name at any depth (tool caches). A
#: trailing "/" matches only folders. An entry with a "/" inside is anchored too.
DEFAULT_IGNORE = ("/.reprocrowd/", "/jobs/", "/llm-calls/", "/archive/", "/.git/", ".snakemake/", "_targets/", "__pycache__/",
                  ".Rhistory", ".Rproj.user/", "/outputs/.steps/")


def _matches(parts: tuple[str, ...], is_dir: bool, pattern: str) -> bool:
    folder_only = pattern.endswith("/")
    body = pattern.strip("/")
    if folder_only and not is_dir:
        return False
    if pattern.startswith("/") or "/" in body:
        return "/".join(parts) == body
    return parts[-1] == body


def is_ignored(rel: str, ignore: Iterable[str] = DEFAULT_IGNORE, *, is_dir: bool = False) -> bool:
    """Whether ``rel`` (a relative POSIX path) or a folder above it is left out by ``ignore``."""
    parts = tuple(p for p in rel.split("/") if p)
    patterns = tuple(ignore)
    return any(_matches(parts[:i], is_dir or i < len(parts), pat) for i in range(1, len(parts) + 1) for pat in patterns)


def entry(p: Path) -> str | None:
    """What is at ``p``, never following a link: ``link:<target>``, ``sha256:<hex>``, ``special``, or None (a folder, or nothing)."""
    try:
        st = p.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return f"link:{os.readlink(p)}"
    if stat.S_ISREG(st.st_mode):
        try:
            return f"sha256:{_hash_file(p)}"
        except OSError:  # unreadable, or replaced meanwhile
            return "special"
    if stat.S_ISDIR(st.st_mode) and not _junction(p):
        return None
    return "special"


def _junction(p: Path) -> bool:
    return os.path.isjunction(p)


def _hash_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_tree(root: Path, *, ignore: tuple[str, ...] = DEFAULT_IGNORE, skip_top: tuple[str, ...] = ()) -> dict[str, str]:
    """Relative POSIX path → :func:`entry` of everything below ``root`` but folders; links are never followed. ``skip_top``:
    more top-level names left out."""
    out: dict[str, str] = {}
    if not root.is_dir() or root.is_symlink():
        return out
    skip = set(skip_top)
    for current, dirs, names in os.walk(root, followlinks=False):
        base = Path(current)
        here = base.relative_to(root).as_posix()
        prefix = "" if here == "." else f"{here}/"
        kept = []
        for name in sorted(dirs):
            rel = prefix + name
            p = base / name
            if (not prefix and name in skip) or is_ignored(rel, ignore, is_dir=True):
                continue
            if p.is_symlink() or _junction(p):  # os.walk lists a link to a folder among the folders
                out[rel] = entry(p) or "special"
            else:
                kept.append(name)
        dirs[:] = kept
        for name in names:
            rel = prefix + name
            if (not prefix and name in skip) or is_ignored(rel, ignore):
                continue
            value = entry(base / name)
            if value is not None:
                out[rel] = value
    return out


def diff_trees(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Sorted paths whose entry changed, was added or was deleted."""
    return sorted(rel for rel in before.keys() | after.keys() if before.get(rel) != after.get(rel))


def _hex(digest: str) -> str:
    return digest.removeprefix("sha256:").lower()


@dataclass
class Backup:
    """Copies of a package's files in a temporary folder outside every project, stored once per content (by SHA-256)."""

    root: Path
    files: dict[str, str] = field(default_factory=dict)  # relative path → hex digest of the copy

    @classmethod
    def create(cls, pkg: Package, paths: Iterable[str] = (), trees: Iterable[str] = ()) -> Backup:
        """Copy the regular files ``paths`` and every regular file below the folders ``trees`` (all relative to the package).
        Links, folders, special files and missing paths are left out: only regular files can be put back from a backup."""
        from .staging import _outside_projects, _owner

        backup = cls(Path(tempfile.mkdtemp(prefix=PREFIX)).resolve())
        try:
            _outside_projects(backup.root, pkg)
            _owner(backup.root).write_text(str(os.getpid()), encoding="utf-8")
            (backup.root / "blobs").mkdir()
            wanted = list(paths)
            for tree in trees:
                top = pkg.path(tree)
                if top.is_symlink() or _junction(top) or not top.is_dir():
                    continue
                for current, dirs, names in os.walk(top, followlinks=False):
                    dirs[:] = [d for d in dirs if not (Path(current, d).is_symlink() or _junction(Path(current, d)))]
                    wanted.extend((Path(current) / n).relative_to(pkg.root).as_posix() for n in names)
            for rel in dict.fromkeys(wanted):
                backup._add(pkg, rel)
            return backup
        except BaseException:
            backup.cleanup()
            raise

    def _add(self, pkg: Package, rel: str) -> None:
        p = pkg.path(rel)
        try:
            st = p.lstat()
        except OSError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        h = hashlib.sha256()
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".copy-")
        try:
            with os.fdopen(fd, "wb") as out, p.open("rb") as src:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    h.update(chunk)
                    out.write(chunk)
            blob = self.root / "blobs" / h.hexdigest()
            if blob.exists():
                os.unlink(tmp)
            else:
                os.replace(tmp, blob)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.files[rel] = h.hexdigest()

    def _blob(self, digest: str) -> bytes | None:
        hexd = _hex(digest)
        if len(hexd) != 64 or any(c not in "0123456789abcdef" for c in hexd):
            return None
        try:
            data = (self.root / "blobs" / hexd).read_bytes()
        except OSError:
            return None
        return data if hashlib.sha256(data).hexdigest() == hexd else None

    def read(self, rel: str) -> bytes | None:
        """The bytes ``rel`` had when the backup was made; None if it holds no copy."""
        digest = self.files.get(rel)
        return self._blob(digest) if digest else None

    def restore(self, pkg: Package, rel: str, expected_digest: str) -> bool:
        """Put back ``rel`` with the content ``expected_digest`` (``sha256:<hex>`` or ``<hex>``); False if the backup holds no
        such content. A link or a file where a folder above it should be is removed, and so is a folder where the file was."""
        data = self._blob(expected_digest)
        if data is None:
            return False
        p = pkg.path(rel)
        root = pkg.root
        for parent in reversed(p.parents):  # a file or a link where a folder was
            if parent.is_relative_to(root) and parent != root and (parent.is_symlink() or _junction(parent) or (parent.exists() and not parent.is_dir())):
                parent.unlink()
        if p.is_symlink() or _junction(p):
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        atomic_write(p, data)
        return True

    def preserve(self) -> None:
        """Retire a failed rollback's backup from the startup sweep and keep its path-to-blob index for recovery."""
        from .staging import _owner

        owner = _owner(self.root)
        self.root = self.root.rename(self.root.with_name("reprocrowd-recovery-" + self.root.name.removeprefix(PREFIX)))
        owner.unlink(missing_ok=True)
        (self.root / "files.json").write_text(json.dumps(self.files, indent=2), encoding="utf-8")

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        from .staging import _owner

        _owner(self.root).unlink(missing_ok=True)
