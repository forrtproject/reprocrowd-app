"""The package folder as a git repository: commits before and after agent runs and pipeline runs, so every
change made by an agent can be inspected and undone. Optional: without git, jobs still run (with a note)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess

from .package import Package

GITIGNORE = "jobs/\narchive/\n.snakemake/\n_targets/\n__pycache__/\n.Rhistory\n.Rproj.user/\noutputs/.steps/\n"


def available() -> bool:
    return shutil.which("git") is not None


def _git(pkg: Package, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=pkg.root, capture_output=True, text=True, env=env, timeout=120)


def ensure(pkg: Package) -> None:
    if not (pkg.root / ".git").exists():
        _git(pkg, "init", "-q")
    ignore = pkg.root / ".gitignore"
    if not ignore.exists():
        ignore.write_text(GITIGNORE)
    # A local identity only if none is configured globally.
    if _git(pkg, "config", "user.name").returncode != 0:
        _git(pkg, "config", "user.name", "ReproCrowd")
    if _git(pkg, "config", "user.email").returncode != 0:
        _git(pkg, "config", "user.email", "reprocrowd@localhost")


def head(pkg: Package) -> str | None:
    r = _git(pkg, "rev-parse", "--short", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def full_head(pkg: Package) -> str | None:
    r = _git(pkg, "rev-parse", "--verify", "-q", "HEAD")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def commit(pkg: Package, message: str) -> str | None:
    """Commit everything; returns the new short hash, or None if nothing changed."""
    ensure(pkg)
    _git(pkg, "add", "-A")
    if _git(pkg, "diff", "--cached", "--quiet").returncode == 0:
        return None
    r = _git(pkg, "commit", "-q", "-m", message)
    if r.returncode != 0:
        raise RuntimeError(f"git commit failed: {r.stderr.strip()}")
    return head(pkg)


def commit_paths(pkg: Package, message: str, paths: list[str]) -> str | None:
    """Commit only these package-relative paths (new, changed or deleted), whatever else is changed or staged;
    returns the new short hash, or None if none of them changed. Paths are literal (no globs)."""
    ensure(pkg)
    lit = ("--literal-pathspecs",)
    tracked = set(_checked(pkg, *lit, "ls-files", "-z", "--", *paths).stdout.split("\0")) if paths else set()
    known = [p for p in paths if (pkg.root / p).exists() or p in tracked or any(t.startswith(p.rstrip("/") + "/") for t in tracked)]
    if not known:
        return None
    r = _git(pkg, *lit, "add", "-A", "--", *known, env=os.environ | {"LC_ALL": "C", "LANGUAGE": "C"})  # untranslated stderr
    if r.returncode != 0 and not _only_ignored(r, known):  # an ignored path is skipped (exit 1): its siblings are still added
        raise RuntimeError(f"git add failed: {r.stderr.strip()}")
    staged = [p for p in _checked(pkg, *lit, "diff", "--cached", "--name-only", "-z", "--", *known).stdout.split("\0") if p]
    if not staged:
        return None
    _checked(pkg, *lit, "commit", "-q", "-m", message, "--", *staged)
    return head(pkg)


def restore(pkg: Package, commit: str, paths: list[str]) -> None:
    """Put these package-relative paths back as they were at `commit` (git checkout <commit> -- <paths>); a path the
    commit doesn't have is left as it is."""
    if not _COMMIT.fullmatch(commit):
        raise ValueError(f"not a commit: {commit!r}")
    lit = ("--literal-pathspecs",)
    known = [p for p in paths if _git(pkg, "cat-file", "-e", f"{commit}:{p}").returncode == 0]
    if known:
        _checked(pkg, *lit, "checkout", commit, "--", *known)


def reset_paths(pkg: Package, paths: list[str]) -> None:
    """Put these package-relative paths (files or folders) back as HEAD has them, in the index and the working tree;
    files HEAD doesn't have are unstaged but left on disk. Paths are literal (no globs)."""
    lit = ("--literal-pathspecs",)
    staged = [p for p in _checked(pkg, *lit, "diff", "--cached", "--name-only", "-z", "HEAD", "--", *paths).stdout.split("\0") if p]
    if staged:
        _checked(pkg, *lit, "reset", "-q", "HEAD", "--", *staged)
    tracked = [p for p in _checked(pkg, *lit, "ls-files", "-z", "--", *paths).stdout.split("\0") if p]
    if tracked:
        _checked(pkg, *lit, "checkout", "HEAD", "--", *tracked)


def _checked(pkg: Package, *args: str) -> subprocess.CompletedProcess:
    r = _git(pkg, *args)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[1] if args[0].startswith('--') else args[0]} failed: {r.stderr.strip()}")
    return r


_IGNORED = "The following paths are ignored by one of your .gitignore files:"


def _only_ignored(r: subprocess.CompletedProcess, paths: list[str]) -> bool:
    """git add exited 1 only because some of the given paths are ignored: its stderr is that notice, listing only
    those paths or an ignored folder holding one of them (git names the folder: "jobs" for jobs/x.log), plus hints."""
    lines = [line for line in r.stderr.splitlines() if line.strip() and not line.startswith("hint:")]
    listed = lambda line: any(p == line or p.startswith(line.rstrip("/") + "/") for p in paths)
    return r.returncode == 1 and bool(lines) and lines[0] == _IGNORED and all(listed(line) for line in lines[1:])


def changed_files(pkg: Package, a: str | None, b: str | None) -> list[str]:
    if not a or not b:
        return []
    r = _git(pkg, "diff", "--name-only", a, b)
    return [line for line in r.stdout.splitlines() if line]


_COMMIT = re.compile(r"[0-9a-fA-F]{4,64}")


def changes(pkg: Package, a: str, b: str, paths: list[str]) -> list[tuple[str, str]]:
    """(status letter, path) of the files under these package-relative paths that differ between commits a and b (git
    diff --name-status, no rename detection: a rename is a D and an A); [] when either commit is unknown."""
    r = _git(pkg, "--literal-pathspecs", "diff", "--no-renames", "--name-status", "-z", a, b, "--", *paths)
    if r.returncode != 0:
        return []
    parts = [x for x in r.stdout.split("\0") if x]
    return [(parts[i][:1], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def merge_base(pkg: Package, a: str, b: str) -> str | None:
    r = _git(pkg, "merge-base", a, b)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def has_repo(pkg: Package) -> bool:
    return (pkg.root / ".git").exists()


def show(pkg: Package, commit: str, path: str) -> bytes | None:
    """The bytes of ``path`` as committed at ``commit`` (a hex hash); None if the commit or the path is unknown.

    Both come from a client: the commit must be hex, so it can never read as an option, and the path is
    given to git as ``<commit>:<path>`` after the caller has validated it as a package-relative path."""
    if not _COMMIT.fullmatch(commit) or path.startswith("-"):
        return None
    r = subprocess.run(["git", "cat-file", "blob", f"{commit}:{path}"], cwd=pkg.root, capture_output=True, timeout=120)
    return r.stdout if r.returncode == 0 else None
