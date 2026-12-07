"""Worktrees: extra working copies of a package (git worktrees under jobs/worktrees/<name>), so several jobs can change
files at once, each in its own copy.

A worktree has no copy of inputs/ (data can be large): the checkout is sparse (``/*``, ``!/inputs/``) and ``inputs`` is a
symlink to the package's folder. Git must never see that symlink as a change: ``sparse.expectFilesOutsideOfPatterns``
keeps the inputs' skip-worktree bits set although their paths resolve through the symlink, and the worktree's own
excludes file (``core.excludesFile``, per worktree) lists ``/inputs``, so ``git add -A`` there never picks it up. Commits
made in a worktree therefore never touch inputs/. The settings live in the worktree's config.worktree, not the package's.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from . import gitrepo
from .package import Package

FOLDER = "jobs/worktrees"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()}")
    return r


def _path(pkg: Package, name: str) -> Path:
    if not _NAME.match(name):
        raise ValueError(f"bad worktree name {name!r}")
    return pkg.path(f"{FOLDER}/{name}")


def _global_excludes(pkg: Package) -> str:
    """The user's own excludes file: a per-worktree core.excludesFile replaces it, so its patterns are copied over."""
    r = subprocess.run(["git", "config", "--path", "core.excludesFile"], cwd=pkg.root, capture_output=True, text=True, timeout=120)
    p = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else Path.home() / ".config/git/ignore"
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def create(pkg: Package, name: str) -> Package:
    """A worktree of the package at HEAD (detached), without a copy of inputs/; a Package rooted there. If any step
    fails the half-made worktree is removed before the error is raised: a partly checked-out tree must never be taken
    for a claim's work (an apply would copy its missing files' absence into the package)."""
    wt = _path(pkg, name)
    gitrepo.ensure(pkg)
    wt.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _make(pkg, wt)
    except BaseException:
        try:
            remove(pkg, name)
        except Exception:  # the original error matters more
            pass
        raise


def _make(pkg: Package, wt: Path) -> Package:
    _git(pkg.root, "worktree", "add", "--no-checkout", "--detach", str(wt), "HEAD")
    _git(wt, "sparse-checkout", "set", "--no-cone", "/*", "!/inputs/")  # per worktree (extensions.worktreeConfig)
    _git(wt, "config", "--worktree", "sparse.expectFilesOutsideOfPatterns", "true")
    gitdir = Path(_git(wt, "rev-parse", "--absolute-git-dir").stdout.strip())
    excludes = gitdir / "exclude-worktree"
    excludes.write_text(_global_excludes(pkg).rstrip("\n") + "\n/inputs\n", encoding="utf-8")
    _git(wt, "config", "--worktree", "core.excludesFile", str(excludes))
    _git(wt, "checkout", "-q")
    (wt / "inputs").symlink_to(pkg.root.resolve() / "inputs", target_is_directory=True)
    return Package(pkg.id, wt)


def get(pkg: Package, name: str) -> Package | None:
    """The worktree of that name, if there is one: a Package rooted there."""
    wt = _path(pkg, name)
    return Package(pkg.id, wt) if (wt / ".git").exists() else None


def remove(pkg: Package, name: str) -> None:
    """Remove a worktree and its folder (whatever it holds); the package's inputs are left alone (only the link goes)."""
    wt = _path(pkg, name)
    subprocess.run(["git", "worktree", "remove", "--force", "--force", str(wt)], cwd=pkg.root, capture_output=True, timeout=120)
    if wt.is_symlink():
        wt.unlink()
    elif wt.exists():
        shutil.rmtree(wt)  # not registered with git (any more): rmtree unlinks symlinks inside, never follows them
    subprocess.run(["git", "worktree", "prune"], cwd=pkg.root, capture_output=True, timeout=120)


def prune(pkg: Package) -> list[str]:
    """Remove every worktree under jobs/worktrees (leftovers of runs that ended without cleaning up); their names."""
    d = pkg.path(FOLDER)
    names = sorted(p.name for p in d.iterdir() if _NAME.match(p.name)) if d.is_dir() else []
    for name in names:
        remove(pkg, name)
    subprocess.run(["git", "worktree", "prune"], cwd=pkg.root, capture_output=True, timeout=120)
    return names
