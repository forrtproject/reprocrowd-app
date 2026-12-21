"""Temporary workspaces for the Computational and Recreation checks.

A model call, the coding agent or an analysis run starts in a fresh temporary folder, outside every project, holding only
what the step may see: the package without its hidden paths (the inputs folder, .git, archive, jobs, llm-calls, nested
packages and, for the first attempt, the blinded originals), plus the selected inputs and blinded copies the boundary
allows. The real project is never the child's working folder. What the step may change comes back only after it is
checked (an allowlist, no links, names Windows can't confuse, files that didn't change in the project meanwhile); on any
violation nothing is copied. The folder is removed on success, cancellation or error.

This is not isolation: without an OS sandbox the child can still read any file the user can, if it looks for it.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .errors import conflict
from .package import Package, Registry

log = logging.getLogger(__name__)

PREFIX = "reprocrowd-stage-"
#: Never staged: bookkeeping, history, archives, and the manifest (it records where inputs came from on this computer).
NEVER = (".git", "archive", "jobs", "llm-calls", ".reprocrowd", "datapackage.json")
#: The most a step may copy back: per file, in all, and how many files.
MAX_FILE_BYTES = 200 * 1024**2
MAX_TOTAL_BYTES = 2 * 1024**3
MAX_FILES = 20_000
_WINDOWS_NAME = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d|conin\$|conout\$)\s*(\..*)?$", re.I)
_BAD_CHARS = set('\\<>"|?*:') | {chr(c) for c in range(32)} | {"\x7f", "\x85", "\u2028", "\u2029"}
#: Reparse points that stand for another path (symbolic links, junctions, mount points, WSL links) and app execution
#: aliases. Others (OneDrive placeholders, compressed or deduplicated files) are ordinary files and folders.
_NAME_SURROGATE = 0x20000000
_APPEXECLINK = 0x8000001B


class StagingRefused(Exception):
    """What a step left in its staged folder that may not come back; nothing was copied."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems[:20]) + (f"; and {len(problems) - 20} more" if len(problems) > 20 else ""))
        self.problems = problems


@dataclass
class Stage:
    root: Path
    #: path → sha256 of the project's file when it was staged (None or absent: the project had no such file)
    basis: dict[str, str | None] = field(default_factory=dict)
    #: path → sha256 of the staged copy, to see what the step changed
    staged: dict[str, str] = field(default_factory=dict)

    #: path → size of the staged copy (an unchanged file is never held against the limits)
    sizes: dict[str, int] = field(default_factory=dict)
    #: path → st_mtime_ns of the staged copy (pushed outside coarse-clock collision window when staged)
    mtimes: dict[str, int] = field(default_factory=dict)

    def key(self, rel: str) -> str:
        """Windows and macOS (by default) compare names without case: so does the basis."""
        return rel.lower() if sys.platform in ("win32", "darwin") else rel


def _is_link(path: Path, st: os.stat_result) -> bool:
    """A symbolic link, or (Windows) a junction, mount point or other reparse point that names another path."""
    tag = getattr(st, "st_reparse_tag", 0)
    return stat.S_ISLNK(st.st_mode) or os.path.isjunction(path) or bool(tag & _NAME_SURROGATE) or tag == _APPEXECLINK


def _copy_hashed(source: Path, target: Path) -> str:
    """Copy bytes (never a link) and hash them in one pass."""
    h = hashlib.sha256()
    with source.open("rb") as src, target.open("wb") as dst:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
            dst.write(chunk)
    return h.hexdigest()


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _outside_projects(root: Path, pkg: Package) -> None:
    from .recreation import _paper_siblings  # recreation imports this module's callers

    own = pkg.root.resolve()
    places = [p.root.resolve() for p in Registry().list()] + [own, *_paper_siblings(own)]
    for place in places:
        if root.is_relative_to(place) or place.is_relative_to(root):
            raise conflict("isolation_unavailable", "The temporary folder for a staged workspace is inside a project folder. "
                           "Set TMP (TEMP on Windows) to a folder outside your projects.")


def _plain_path(path: Path, root_dir: Path, *, folder: bool = False) -> bool:
    """Every folder between root_dir and path is a plain folder, not a link; path itself is a plain file or folder (with
    ``folder``, a folder)."""
    p = path
    while True:
        try:
            st = p.lstat()
        except OSError:  # gone, or a path through a file (NotADirectoryError)
            return False
        if _is_link(p, st) or ((p != path or folder) and not stat.S_ISDIR(st.st_mode)):
            return False
        if p == root_dir:
            return True
        if p.parent == p:
            return False
        p = p.parent


def empty(pkg: Package) -> Stage:
    """A tracked temporary folder outside every registered project. The caller must clean it up."""
    stage = Stage(Path(tempfile.mkdtemp(prefix=PREFIX)).resolve())
    try:
        _outside_projects(stage.root, pkg)
        _owner(stage.root).write_text(str(os.getpid()), encoding="utf-8")
        return stage
    except BaseException:
        cleanup(stage)
        raise


def prepare(pkg: Package, hidden: Iterable[Path], allowed: Iterable[Path], *, skip: Iterable[str] = (),
            track: bool = True, only_allowed: bool = False) -> Stage:
    """Copy what the step may see into a new folder outside every project. ``hidden``: absolute paths left out (with all
    they contain); ``allowed``: files copied even inside hidden paths (selected inputs, blinded copies); ``skip``: more
    package-relative paths left out of the copy for this step (an analysis run starts without old outputs), whose current
    files are still recorded so the step may replace them; ``track``: record hashes (needed only for copy_back). With only_allowed, start empty and copy just the named files."""
    root_dir = pkg.root.resolve()
    norm = os.path.normcase
    hidden_keys = {norm(str(Path(p).resolve())) for p in hidden}
    never_keys = {norm(str(root_dir / n)) for n in NEVER}
    skip_keys = {norm(str(root_dir / s)) for s in skip}
    stage = empty(pkg)
    try:
        # A step that brings nothing back (a model call) copies without the package lock: a moment's inconsistency costs
        # nothing, and other package operations needn't wait for the copy.
        with pkg.locked() if track else contextlib.nullcontext():
            for folder, dirs, names in (() if only_allowed else os.walk(root_dir, followlinks=False)):
                base = Path(folder)
                kept = []
                for name in dirs:
                    p = base / name
                    key = norm(str(p))
                    try:
                        link = _is_link(p, p.lstat())
                    except FileNotFoundError:  # removed meanwhile (only possible without the lock)
                        continue
                    if key in skip_keys and track and not link and key not in hidden_keys and key not in never_keys:
                        _record_skipped(stage, root_dir, p)
                    if not (link or key in hidden_keys or key in never_keys or key in skip_keys):
                        kept.append(name)
                dirs[:] = kept
                for name in names:
                    p = base / name
                    if base == root_dir and name.startswith(".datapackage.json."):
                        continue  # the manifest being saved (its temporary copy) never enters a stage
                    try:
                        st = p.lstat()
                    except FileNotFoundError:  # removed meanwhile (only possible without the lock)
                        continue
                    key = norm(str(p))
                    if key in skip_keys and track and stat.S_ISREG(st.st_mode) and not _is_link(p, st):
                        stage.basis[stage.key(p.relative_to(root_dir).as_posix())] = _sha(p)
                    if key in hidden_keys or key in never_keys or key in skip_keys or _is_link(p, st) or not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        _copy_in(stage, root_dir, p, track)
                    except FileNotFoundError:
                        if track:
                            raise
                        (stage.root / p.relative_to(root_dir)).unlink(missing_ok=True)
            for p in allowed:
                p = Path(p)
                st = p.lstat()
                if (_is_link(p, st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not _plain_path(p, root_dir)):
                    raise conflict("package_invalid", "Can only stage regular files inside the project.")
                _copy_in(stage, root_dir, p, track)
    except BaseException:
        cleanup(stage)
        raise
    return stage


def _record_skipped(stage: Stage, root_dir: Path, folder: Path) -> None:
    for sub, dirs, names in os.walk(folder, followlinks=False):
        base = Path(sub)
        dirs[:] = [d for d in dirs if not _is_link(base / d, (base / d).lstat())]
        for name in names:
            p = base / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode) and not _is_link(p, st):
                stage.basis[stage.key(p.relative_to(root_dir).as_posix())] = _sha(p)


def _copy_in(stage: Stage, root_dir: Path, source: Path, track: bool) -> None:
    rel = source.resolve().relative_to(root_dir).as_posix()
    target = stage.root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if track:
        digest = _copy_hashed(source, target)  # a copy, never a link: the step can't reach the original through it
        st = target.lstat()
        # Shift freshly written mtime 2s into the past so same-tick in-place overwrites always advance st_mtime_ns.
        if abs(time.time_ns() - st.st_mtime_ns) < 2_000_000_000:
            try:
                os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns - 2_000_000_000))
                st = target.lstat()
            except OSError:
                pass
        k = stage.key(rel)
        stage.basis[k] = stage.staged[k] = digest
        stage.sizes[k] = st.st_size
        stage.mtimes[k] = st.st_mtime_ns
    else:
        shutil.copyfile(source, target)


def clone(pkg: Package, src: Stage) -> Stage:
    """Create a second independent staged workspace from an already-verified Stage without re-reading the package."""
    dst = empty(pkg)
    try:
        shutil.copytree(src.root, dst.root, dirs_exist_ok=True, symlinks=False)
        dst.basis = dict(src.basis)
        dst.staged = dict(src.staged)
        dst.sizes = dict(src.sizes)
        dst.mtimes = dict(src.mtimes)
        return dst
    except BaseException:
        cleanup(dst)
        raise


def rebase(stage: Stage, pkg: Package, prefix: str) -> None:
    """After the project's files under ``prefix`` changed on purpose (run 1's outputs cleared before run 2), take their
    current state as the basis, and forget the staged copies there."""
    root_dir = pkg.root.resolve()
    start = stage.key(prefix.rstrip("/") + "/")
    for k in [k for k in stage.basis if k.startswith(start)]:
        del stage.basis[k]
    for k in [k for k in stage.staged if k.startswith(start)]:
        del stage.staged[k]
        stage.sizes.pop(k, None)
        stage.mtimes.pop(k, None)
    if _plain_path(root_dir / prefix, root_dir, folder=True):
        _record_skipped(stage, root_dir, root_dir / prefix)


def _bad_name(rel: str) -> str | None:
    for part in rel.split("/"):
        if any(c in _BAD_CHARS for c in part) or part != part.rstrip(". ") or _WINDOWS_NAME.match(part):
            return f"{rel}: a name Windows would read differently"
    return None


def _scan_staged(stage: Stage, may_change: Callable[[str], bool], *, only: str | None = None,
                 discard: Callable[[str], bool] = lambda rel: False) -> tuple[list[tuple[str, Path, str, int]], list[str]]:
    """Inspect a staged folder (or its ``only`` subfolder) and return ``(changed, problems)``."""
    start = stage.root / only if only else stage.root
    changed: list[tuple[str, Path, str, int]] = []
    problems: list[str] = []
    total = count = 0

    def fail(error: OSError) -> None:
        raise error

    try:
        try:
            start_st = start.lstat()
        except FileNotFoundError:
            start_st = None
        if start_st is not None:
            if _is_link(start, start_st) or not stat.S_ISDIR(start_st.st_mode):
                problems.append(f"{only}: not a plain folder")
            else:
                for folder, dirs, names in os.walk(start, followlinks=False, onerror=fail):
                    base = Path(folder)
                    kept = []
                    for name in dirs:
                        p = base / name
                        if _is_link(p, p.lstat()):
                            problems.append(f"{p.relative_to(stage.root).as_posix()}: a link")
                        else:
                            kept.append(name)
                    dirs[:] = kept
                    for name in names:
                        p = base / name
                        st = p.lstat()
                        rel = p.relative_to(stage.root).as_posix()
                        k = stage.key(rel)
                        if (k in stage.staged and stage.sizes.get(k) == st.st_size and stat.S_ISREG(st.st_mode)
                                and not _is_link(p, st) and st.st_nlink == 1
                                and (stage.mtimes.get(k) == st.st_mtime_ns or _sha(p) == stage.staged[k])):
                            continue  # unchanged: a large staged input never counts against the limits
                        if discard(rel):  # callers can report attempted changes without flagging unchanged files
                            continue
                        count += 1
                        if count > MAX_FILES:
                            problems.append(f"more than {MAX_FILES} new or changed files")
                            raise StopIteration
                        if _is_link(p, st) or st.st_nlink != 1:
                            problems.append(f"{rel}: a link")
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            problems.append(f"{rel}: not a regular file")
                            continue
                        if st.st_size > MAX_FILE_BYTES:
                            problems.append(f"{rel}: larger than {MAX_FILE_BYTES // 1024**2} MiB")
                            continue
                        digest = _sha(p)
                        if stage.staged.get(k) == digest:
                            continue
                        if (why := _bad_name(rel)) or not may_change(rel):
                            problems.append(why or f"{rel}: this step may not change it")
                            continue
                        total += st.st_size
                        changed.append((rel, p, digest, st.st_size))
                if total > MAX_TOTAL_BYTES:
                    problems.append(f"more than {MAX_TOTAL_BYTES // 1024**3} GiB in all")
    except StopIteration:
        pass
    except OSError as e:
        problems.append(f"the staged folder could not be read: {e}")
    return changed, problems


def check_staged(stage: Stage, may_change: Callable[[str], bool], *, only: str | None = None,
                 discard: Callable[[str], bool] = lambda rel: False) -> list[str]:
    """Validate what a step created or changed without copying anything into the project."""
    changed, problems = _scan_staged(stage, may_change, only=only, discard=discard)
    if problems:
        raise StagingRefused(problems)
    return [rel for rel, _, _, _ in changed]


def copy_back(stage: Stage, pkg: Package, may_change: Callable[[str], bool], *, only: str | None = None,
              discard: Callable[[str], bool] = lambda rel: False) -> list[str]:
    """Bring back what the step created or changed and ``may_change`` allows (``only``: look under this folder alone; the
    rest of the staged copy is scratch and discarded). Everything is checked, and copied next to its target, before any
    project file is replaced: a link or special file, a disallowed path, too much data, or a project file that changed
    since it was staged refuses the whole copy (StagingRefused), and no project file is touched. Deletions are not
    propagated. ``discard``: paths whose changes are dropped without refusing (git's own files)."""
    root_dir = pkg.root.resolve()
    changed, problems = _scan_staged(stage, may_change, only=only, discard=discard)
    temps: list[tuple[Path, Path]] = []
    done: list[tuple[Path, Path | None]] = []  # target, and where its earlier version waits
    with pkg.locked():
        try:
            if not problems:
                for rel, _, _, _ in changed:
                    target = root_dir / rel
                    parent = target.parent
                    while parent != root_dir:  # the nearest existing ancestor (lstat sees a broken junction too)
                        try:
                            parent.lstat()
                            break
                        except FileNotFoundError:
                            parent = parent.parent
                        except OSError:
                            break
                    if not _plain_path(parent, root_dir, folder=True) or not target.resolve().is_relative_to(root_dir):
                        problems.append(f"{rel}: outside the project, or under a link or a file")
                        continue
                    try:
                        st = target.lstat()
                    except FileNotFoundError:
                        st = None
                    except OSError:
                        problems.append(f"{rel}: outside the project, or under a link or a file")
                        continue
                    if st is not None and (_is_link(target, st) or not stat.S_ISREG(st.st_mode)):
                        problems.append(f"{rel}: not a regular file in the project")
                    elif (_sha(target) if st is not None else None) != stage.basis.get(stage.key(rel)):
                        problems.append(f"{rel}: changed in the project while the step ran")
            if not problems:
                for rel, p, digest, _ in changed:  # copies beside their targets first, checked against what was checked
                    target = root_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
                    os.close(fd)
                    temps.append((Path(tmp), target))
                    if _copy_hashed(p, Path(tmp)) != digest:
                        problems.append(f"{rel}: changed while it was being copied")
                        break
            if problems:
                raise StagingRefused(problems)
            try:
                for tmp, target in temps:
                    backup = None
                    if target.exists():
                        fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.old.")
                        os.close(fd)
                        backup = Path(name)
                        try:
                            os.replace(target, backup)
                        except OSError:
                            _discard(backup)  # the target stayed where it was
                            raise
                    done.append((target, backup))
                    os.replace(tmp, target)
            except OSError:
                for target, backup in reversed(done):  # put every replaced file back as it was
                    try:
                        if backup is not None:
                            os.replace(backup, target)
                        else:
                            target.unlink(missing_ok=True)
                    except OSError:
                        log.exception("could not restore %s", target)
                done.clear()
                raise
            temps.clear()
        except OSError as e:
            raise StagingRefused([*problems, f"copying into the project failed: {e}"]) from e
        finally:
            for tmp, _ in temps:
                _discard(tmp)
    # Committed: the earlier versions are no longer needed. Removing one can fail (a read-only file, a scanner holding it);
    # that never undoes the copy, and the dot-named leftover stays out of the manifest.
    for _, backup in done:
        if backup is not None:
            _discard(backup)
    for rel, _, digest, size in changed:
        k = stage.key(rel)
        stage.basis[k] = stage.staged[k] = digest
        stage.sizes[k] = size
        stage.mtimes.pop(k, None)
    return [rel for rel, _, _, _ in changed]


def _discard(path: Path) -> None:
    """Best effort: remove a temporary file, making it writable first if it must be (Windows)."""
    for _ in range(2):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            try:
                if not _is_link(path, path.lstat()):
                    os.chmod(path, stat.S_IRWXU)
            except OSError:
                break
    log.warning("could not remove the temporary file %s", path)


def remove(root: Path) -> None:
    """Remove a staged folder or part of it, read-only files and folders included. Permissions change only inside root,
    never through a link or junction."""
    inside = os.path.normcase(str(root))

    def writable(func, path, *_):
        try:
            for p in (os.path.dirname(path), path):
                q = os.path.normcase(str(p))
                if (q == inside or q.startswith(inside + os.sep)) and not _is_link(Path(p), os.lstat(p)):
                    os.chmod(p, stat.S_IRWXU)
            func(path)
        except OSError:
            pass

    for _ in range(5):  # a folder made readable on one pass is emptied on the next
        if not os.path.lexists(root):
            return
        shutil.rmtree(root, onexc=writable)


_remove = remove


def _owner(root: Path) -> Path:
    return root.with_name(root.name + ".owner")


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        from .sandbox import _win32

        w = _win32()
        handle = w.k.OpenProcess(0x1000 | 0x00100000, False, pid)  # query, synchronize
        if not handle:
            return w.ctypes.get_last_error() == 5  # access denied: running, under another account or elevated
        try:
            return w.k.WaitForSingleObject(handle, 0) == 0x102  # still running
        finally:
            w.k.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def cleanup(stage: Stage) -> None:
    """Remove the staged folder. A child that still holds a file (Windows) gets a few seconds; then it is left and logged
    (the next service start sweeps it)."""
    for _ in range(20):
        try:
            _remove(stage.root)
        except OSError:
            pass
        if not stage.root.exists():
            _owner(stage.root).unlink(missing_ok=True)
            return
        time.sleep(0.25)
    log.warning("could not remove the staged workspace %s", stage.root)


def sweep(older_than_s: float = 24 * 3600) -> None:
    """At service start: remove staged workspaces a stopped or crashed service left behind: those whose service is gone,
    and any older than a day (a recycled process id, or no owner record)."""
    now = time.time()
    for p in Path(tempfile.gettempdir()).glob(f"{PREFIX}*"):
        if p.name.endswith(".owner"):
            continue
        try:
            st = p.lstat()
            if not stat.S_ISDIR(st.st_mode) or _is_link(p, st):
                continue
            try:
                owner = int(_owner(p).read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                owner = None
            if now - st.st_mtime > older_than_s or (owner is not None and not _alive(owner)):
                _remove(p)
                if not p.exists():
                    _owner(p).unlink(missing_ok=True)
        except OSError:
            pass
