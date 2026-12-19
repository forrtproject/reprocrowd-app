"""Staged Track B workspaces, where no OS sandbox can mask the project (Windows, or a broken sandbox).

A model call, the coding agent or an analysis run starts in a fresh temporary folder, outside every project, holding only
what the step may see: the package without its hidden paths (the inputs folder, .git, archive, jobs, llm-calls, nested
packages and, for the first attempt, the blinded originals), plus the selected inputs and blinded copies the boundary
allows. The real project is never the child's working folder. What the step may change comes back only after it is
checked (an allowlist, no links, names Windows can't confuse, files that didn't change in the project meanwhile); on any
violation nothing is copied. The folder is removed on success, cancellation or error.

This is not isolation: without an OS sandbox the child can still read any file the user can, if it looks for it.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .errors import conflict
from .package import Package, Registry, atomic_write

log = logging.getLogger(__name__)

PREFIX = "reprocrowd-stage-"
#: Never staged: bookkeeping, history, archives, and the manifest (it records where inputs came from on this computer).
NEVER = (".git", "archive", "jobs", "llm-calls", ".reprocrowd", "datapackage.json")
#: The most a step may copy back in one file.
MAX_FILE_BYTES = 200 * 1024**2
_WINDOWS_NAME = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$", re.I)


class StagingRefused(Exception):
    """What a step left in its staged folder that may not come back; nothing was copied."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Stage:
    root: Path
    #: path → sha256 of the project's file when it was staged (None: the project had no such file)
    basis: dict[str, str | None] = field(default_factory=dict)
    #: path → sha256 of the staged copy, to see what the step changed
    staged: dict[str, str] = field(default_factory=dict)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_link(path: Path, st: os.stat_result) -> bool:
    """A symbolic link, or (Windows) a junction or any other reparse point."""
    return stat.S_ISLNK(st.st_mode) or os.path.isjunction(path) or bool(getattr(st, "st_reparse_tag", 0))


def _outside_projects(root: Path) -> None:
    for place in (p.root.resolve() for p in Registry().list()):
        if root.is_relative_to(place) or place.is_relative_to(root):
            raise conflict("isolation_unavailable", "The temporary folder for a staged workspace is inside a project folder. "
                           "Set TMP (TEMP on Windows) to a folder outside your projects.")


def prepare(pkg: Package, hidden: Iterable[Path], allowed: Iterable[Path], *, skip: Iterable[str] = ()) -> Stage:
    """Copy what the step may see into a new folder outside every project. ``hidden``: absolute paths left out (with all
    they contain); ``allowed``: files copied even inside hidden paths (selected inputs, blinded copies); ``skip``: more
    package-relative paths left out for this step (an analysis run starts without old outputs)."""
    root_dir = pkg.root.resolve()
    hidden = [Path(p).resolve() for p in hidden]
    never = [root_dir / n for n in NEVER] + [root_dir / s for s in skip]
    stage = Stage(Path(tempfile.mkdtemp(prefix=PREFIX)).resolve())
    try:
        _outside_projects(stage.root)
        with pkg.locked():
            for folder, dirs, names in os.walk(root_dir, followlinks=False):
                base = Path(folder)
                keep = []
                for name in dirs:
                    p = base / name
                    if not (_is_link(p, p.lstat()) or p in hidden or p in never):
                        keep.append(name)
                dirs[:] = keep
                for name in names:
                    p = base / name
                    st = p.lstat()
                    if p in hidden or p in never or _is_link(p, st) or not stat.S_ISREG(st.st_mode):
                        continue
                    _copy_in(stage, root_dir, p)
            for p in allowed:
                p = Path(p)
                st = p.lstat()
                if _is_link(p, st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not p.resolve().is_relative_to(root_dir):
                    raise conflict("package_invalid", "Track B can only stage regular files inside the project.")
                _copy_in(stage, root_dir, p)
    except BaseException:
        cleanup(stage)
        raise
    return stage


def _copy_in(stage: Stage, root_dir: Path, source: Path) -> None:
    rel = source.resolve().relative_to(root_dir).as_posix()
    target = stage.root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)  # a copy, never a link: the step can't reach the original through it
    stage.basis[rel] = stage.staged[rel] = _sha(target)


def _bad_name(rel: str) -> str | None:
    for part in rel.split("/"):
        if ":" in part or part != part.rstrip(". ") or _WINDOWS_NAME.match(part) or any(ord(c) < 32 for c in part):
            return f"{rel}: a name Windows would read differently"
    return None


def copy_back(stage: Stage, pkg: Package, may_change: Callable[[str], bool]) -> list[str]:
    """Bring back what the step created or changed and ``may_change`` allows. Everything is checked before anything is
    written: a link or special file, a disallowed path, an oversized file, or a project file that changed since it was
    staged refuses the whole copy (StagingRefused), so no project file is touched. Deleted files are not propagated."""
    root_dir = pkg.root.resolve()
    changed: list[tuple[str, Path, str]] = []
    problems: list[str] = []

    def fail(error: OSError) -> None:
        raise error

    try:
        for folder, dirs, names in os.walk(stage.root, followlinks=False, onerror=fail):
            base = Path(folder)
            for name in [*dirs, *names]:
                p = base / name
                st = p.lstat()
                rel = p.relative_to(stage.root).as_posix()
                if _is_link(p, st):
                    problems.append(f"{rel}: a link")
                elif name in names and not stat.S_ISREG(st.st_mode):
                    problems.append(f"{rel}: not a regular file")
            dirs[:] = [d for d in dirs if not _is_link(base / d, (base / d).lstat())]
            for name in names:
                p = base / name
                st = p.lstat()
                if _is_link(p, st) or not stat.S_ISREG(st.st_mode):
                    continue
                rel = p.relative_to(stage.root).as_posix()
                digest = _sha(p)
                if stage.staged.get(rel) == digest:
                    continue
                if (why := _bad_name(rel)) or not may_change(rel):
                    problems.append(why or f"{rel}: this step may not change it")
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    problems.append(f"{rel}: larger than {MAX_FILE_BYTES // 1024**2} MiB")
                    continue
                changed.append((rel, p, digest))
    except OSError as e:
        problems.append(f"the staged folder could not be read: {e}")
    with pkg.locked():
        for rel, _, _ in changed:
            target = root_dir / rel
            if not target.resolve().is_relative_to(root_dir) or any(_is_link(q, q.lstat()) for q in _ancestors(target, root_dir)):
                problems.append(f"{rel}: outside the project")
                continue
            current = _sha(target) if target.is_file() else None
            if target.exists() and not target.is_file():
                problems.append(f"{rel}: not a regular file in the project")
            elif current != stage.basis.get(rel):
                problems.append(f"{rel}: changed in the project while the step ran")
        if problems:
            raise StagingRefused(problems)
        for rel, p, _ in changed:
            atomic_write(root_dir / rel, p.read_bytes())
    return [rel for rel, _, _ in changed]


def _ancestors(target: Path, root_dir: Path) -> list[Path]:
    out, p = [], target
    while p != root_dir and p.parent != p:
        if p.exists() or p.is_symlink():
            out.append(p)
        p = p.parent
    return out


def cleanup(stage: Stage) -> None:
    """Remove the staged folder. A child that still holds a file (Windows) gets a few seconds; then it is left and logged."""
    for _ in range(20):
        shutil.rmtree(stage.root, ignore_errors=True)
        if not stage.root.exists():
            return
        time.sleep(0.25)
    log.warning("could not remove the staged workspace %s", stage.root)


def sweep(older_than_s: float = 24 * 3600) -> None:
    """At service start: remove staged workspaces a stopped service left behind."""
    now = time.time()
    for p in Path(tempfile.gettempdir()).glob(f"{PREFIX}*"):
        try:
            if p.is_dir() and not p.is_symlink() and now - p.stat().st_mtime > older_than_s:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
