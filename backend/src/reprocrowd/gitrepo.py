"""The package folder as a git repository: commits before and after agent runs and pipeline runs, so every
change made by an agent can be inspected and undone. Optional: without git, jobs still run (with a note)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path

from . import sandbox
from .package import Package

GITIGNORE = ".reprocrowd/\njobs/\n/llm-calls/\narchive/\n.snakemake/\n_targets/\n__pycache__/\n.Rhistory\n.Rproj.user/\noutputs/.steps/\n"
#: Never committed, also in packages whose .gitignore is older: installed packages, and the records of model calls. A call may run beside
#: an agent, whose changes are read from the commits, and git can't add a file that is being replaced.
EXCLUDED = ("/.reprocrowd/", "/llm-calls/")
_ENSURED: dict[Path, tuple[int, int]] = {}
_ENSURED_LOCK = threading.Lock()
_MAX_ENSURED = 512


def available() -> bool:
    return shutil.which("git") is not None


# A package folder may come from someone else, .git included, and an agent may write to .git/config: git must not run any
# command named there (fsmonitor, hooks, a gpg program). Command-line -c wins over every config file; clean/smudge
# filters are switched off by ATTRIBUTES, as their names in .git/config are free.
SAFE_CONFIG = ("-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgSign=false",
               "-c", "tag.gpgSign=false", "-c", "core.attributesFile=" + os.devnull)
#: .git/info/attributes, which takes precedence over every .gitattributes in the tree.
ATTRIBUTES = "# written by ReproCrowd: no filter commands, no conversion of line ends (the authors' files are kept byte for byte)\n* -filter -text -ident -working-tree-encoding\n"


def _git(pkg: Package, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    # --git-dir/--work-tree: core.worktree (or core.bare) in .git/config can't point git at files outside the package.
    root = pkg.root.resolve()  # (relative to cwd=pkg.root, a relative root would be doubled)
    where = [f"--git-dir={root / '.git'}", f"--work-tree={root}"]
    return sandbox.run(["git", *where, *SAFE_CONFIG, *args], cwd=pkg.root, capture_output=True, text=True, env=env, timeout=120)


def only_current_inputs(pkg: Package, visible: set[Path]) -> bool:
    """Require every historical input to have the same path and bytes as a granted file."""
    if not available():
        return False
    root = pkg.root.resolve()
    try:
        history = _git(pkg, "log", "--all", "--reflog", "--no-renames", "--format=", "--raw", "--no-abbrev", "-z", "--", "inputs/")
    except (UnicodeDecodeError, OSError, subprocess.TimeoutExpired):
        return False
    if history.returncode:
        return False
    records = list(filter(None, history.stdout.split("\0")))
    if len(records) % 2:
        return False
    seen: dict[str, str] = {}
    for meta, name in zip(records[::2], records[1::2]):
        fields = meta.split()
        if len(fields) != 5 or root / name not in visible:
            return False
        if name not in seen:
            current = _git(pkg, "hash-object", "--no-filters", "--", name)
            if current.returncode:
                return False
            seen[name] = current.stdout.strip()
        if any(oid.strip("0") and oid != seen[name] for oid in fields[2:4]):
            return False
    return True


def _ensure_cached_ok(root: Path, dot: Path) -> bool:
    """Fast check that a previously ensured repo still has its plain .git dir, config, attributes, exclude and .gitignore."""
    try:
        dot_st = dot.lstat()
        if stat.S_ISLNK(dot_st.st_mode) or not stat.S_ISDIR(dot_st.st_mode):
            return False
        cfg_st = (dot / "config").lstat()
        if stat.S_ISLNK(cfg_st.st_mode) or not stat.S_ISREG(cfg_st.st_mode):
            return False
        with _ENSURED_LOCK:
            if _ENSURED.get(root) != (dot_st.st_ino, cfg_st.st_mtime_ns):
                return False
        info = dot / "info"
        if info.is_symlink() or not info.is_dir():
            return False
        attrs = info / "attributes"
        if attrs.is_symlink() or not attrs.is_file() or attrs.read_text(encoding="utf-8", errors="replace") != ATTRIBUTES:
            return False
        exclude = info / "exclude"
        if exclude.is_symlink() or not exclude.is_file() or not set(EXCLUDED).issubset(exclude.read_text(encoding="utf-8", errors="replace").splitlines()):
            return False
        return (root / ".gitignore").exists()
    except OSError:
        return False


def ensure(pkg: Package) -> None:
    root = pkg.root.resolve()
    dot = pkg.root / ".git"
    if _ensure_cached_ok(root, dot):
        return
    if not dot.exists() and not dot.is_symlink():
        _git(pkg, "init", "-q")
    elif dot.is_symlink() or not dot.is_dir():  # a "gitdir:" file or a link would point git at a config of anyone's choosing
        raise RuntimeError(f"{dot} is not a plain git directory; remove it to let ReproCrowd track changes with git")
    info = dot / "info"
    if info.is_symlink():
        info.unlink()
    info.mkdir(exist_ok=True)
    (info / "attributes").unlink(missing_ok=True)  # not through a symlink planted there
    (info / "attributes").write_text(ATTRIBUTES)
    exclude = info / "exclude"
    if exclude.is_symlink():
        exclude.unlink()
    listed = exclude.read_text(encoding="utf-8", errors="replace") if exclude.is_file() else ""
    if missing := [line for line in EXCLUDED if line not in listed.splitlines()]:
        exclude.unlink(missing_ok=True)  # never overwrite through a hard link
        prefix = f"{listed.rstrip('\r\n')}\n" if listed.strip() else ""
        exclude.write_text(prefix + "".join(f"{line}\n" for line in missing), encoding="utf-8")
    ignore = pkg.root / ".gitignore"
    if not ignore.exists():
        ignore.write_text(GITIGNORE)
    # A local identity only if none is configured globally.
    if _git(pkg, "config", "user.name").returncode != 0:
        _git(pkg, "config", "user.name", "ReproCrowd")
    if _git(pkg, "config", "user.email").returncode != 0:
        _git(pkg, "config", "user.email", "reprocrowd@localhost")
    # Only cache when the repo has local identity in .git/config so removing global identity later cannot break commits.
    has_local_identity = (
        _git(pkg, "config", "--local", "user.name").returncode == 0
        and _git(pkg, "config", "--local", "user.email").returncode == 0
    )
    if has_local_identity:
        try:
            dot_st = dot.lstat()
            cfg_st = (dot / "config").lstat()
            with _ENSURED_LOCK:
                if len(_ENSURED) >= _MAX_ENSURED:
                    _ENSURED.clear()
                _ENSURED[root] = (dot_st.st_ino, cfg_st.st_mtime_ns)
        except OSError:
            pass
    else:
        with _ENSURED_LOCK:
            _ENSURED.pop(root, None)


def head(pkg: Package) -> str | None:
    r = _git(pkg, "rev-parse", "--short", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def commit(pkg: Package, message: str, force: tuple[str, ...] = ()) -> str | None:
    """Commit everything; returns the new short hash, or None if nothing changed. ``force``: folders that are committed with the
    files .gitignore leaves out (an author folder called archive/, say)."""
    ensure(pkg)
    _git(pkg, "add", "-A")
    for rel in force:
        if pkg.path(rel).is_dir():
            # out of the index first: git keeps what it holds of an unchanged file, which may be a version it once converted
            _git(pkg, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", rel)
            _git(pkg, "add", "-A", "-f", "--", rel)
    if _git(pkg, "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv").returncode == 0:
        return None
    r = _git(pkg, "commit", "-q", "-m", message)
    if r.returncode != 0:
        raise RuntimeError(f"git commit failed: {r.stderr.strip()}")
    return head(pkg)


def full_head(pkg: Package) -> str | None:
    r = _git(pkg, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def blob(pkg: Package, commit: str, rel: str) -> bytes | None:
    """The bytes git holds of a file, without the conversions a checkout makes; None if it holds none."""
    root = pkg.root.resolve()
    r = sandbox.run(["git", f"--git-dir={root / '.git'}", *SAFE_CONFIG, "cat-file", "blob", f"{commit}:{rel}"], cwd=pkg.root, capture_output=True, timeout=600)
    return r.stdout if r.returncode == 0 else None


def changed_files(pkg: Package, a: str | None, b: str | None) -> list[str]:
    if not a or not b:
        return []
    r = _git(pkg, "diff", "--name-only", "--no-ext-diff", "--no-textconv", a, b)
    return [line for line in r.stdout.splitlines() if line]
