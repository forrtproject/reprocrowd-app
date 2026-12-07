"""Working copies: worktrees of a package without a copy of its inputs, and one running job per working copy."""
import os
import subprocess
from pathlib import Path

import pytest

from reprocrowd import gitrepo, jobs, worktrees
from reprocrowd.errors import ApiError
from reprocrowd.package import Package


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def pkg(tmp_path) -> Package:
    root = tmp_path / "pkg"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs" / "data.csv").write_bytes(b"x,y\n" + b"1,2\n" * (1024 * 1024 // 4))  # ~1 MB
    (root / "analysis.R").write_text("print(1)\n")
    p = Package("pkg-test", root)
    assert gitrepo.commit(p, "init")
    return p


def size_without_symlinks(root: Path) -> int:
    total = 0
    for d, dirs, files in os.walk(root):  # os.walk does not follow symlinked folders
        for f in files:
            fp = Path(d) / f
            if not fp.is_symlink():
                total += fp.stat().st_size
    return total


def test_worktree_has_no_inputs_copy(pkg):
    wt = worktrees.create(pkg, "w1")
    assert wt.root == pkg.root / "jobs" / "worktrees" / "w1"
    link = wt.root / "inputs"
    assert link.is_symlink() and link.resolve() == (pkg.root / "inputs").resolve()
    assert (link / "data.csv").stat().st_size > 1_000_000
    assert size_without_symlinks(wt.root) < 100_000
    assert git(wt.root, "status", "--porcelain") == ""
    assert (wt.root / "analysis.R").exists()


def test_worktree_commit_never_touches_inputs(pkg):
    wt = worktrees.create(pkg, "w1")
    (wt.root / "result.txt").write_text("42\n")
    assert gitrepo.commit(wt, "agent work")
    files = git(wt.root, "show", "--name-only", "--format=", "HEAD").split()
    assert files == ["result.txt"]
    assert git(wt.root, "status", "--porcelain") == ""
    assert git(wt.root, "ls-tree", "-r", "--name-only", "HEAD", "inputs/").split() == ["inputs/data.csv"]  # still tracked, unchanged


def _start(pkg, work=None, argv=("sleep", "1")):
    return jobs.start(pkg, jid=jobs.new_id(), type="run", argv=list(argv), stdin="", timeout_s=30, events_format="text",
                      profile=None, request={}, finish=lambda job: None, work=work)


def test_two_jobs_two_working_copies(pkg):
    wt = worktrees.create(pkg, "w1")
    a = _start(pkg)
    b = _start(pkg, wt)
    try:
        assert jobs.load(pkg, a.id).status == "running" and jobs.load(pkg, b.id).status == "running"
        assert jobs.active(pkg).id == a.id and jobs.active(pkg, wt).id == b.id
        assert {j.id for j in jobs.active_any(pkg)} == {a.id, b.id}
        with pytest.raises(ApiError) as e:
            _start(pkg, wt)
        assert (e.value.status, e.value.code) == (409, "job_running")
        with pytest.raises(ApiError) as e:
            jobs.ensure_idle(pkg, wt)
        assert (e.value.status, e.value.code) == (409, "job_running")
    finally:
        jobs.wait(pkg, a.id), jobs.wait(pkg, b.id)
    jobs.ensure_idle(pkg), jobs.ensure_idle(pkg, wt)
    assert jobs.active_any(pkg) == []


def test_job_record_under_package(pkg):
    wt = worktrees.create(pkg, "w1")
    job = _start(pkg, wt, argv=("/bin/sh", "-c", "pwd; touch made-here"))
    done = jobs.wait(pkg, job.id)
    assert done.status == "succeeded"
    assert (pkg.root / f"jobs/{job.id}.json").exists() and not (wt.root / "jobs").exists()
    assert done.workdir == "jobs/worktrees/w1"
    assert (wt.root / "made-here").exists() and not (pkg.root / "made-here").exists()
    assert Path((pkg.root / done.stdout).read_text().strip()).resolve() == wt.root.resolve()
    assert jobs.wait(pkg, _start(pkg, argv=("true",)).id).workdir is None


def test_prune_removes_leftovers(pkg):
    worktrees.create(pkg, "w1")
    worktrees.create(pkg, "w2")
    assert sorted(worktrees.prune(pkg)) == ["w1", "w2"]
    assert not (pkg.root / "jobs/worktrees/w1").exists() and not (pkg.root / "jobs/worktrees/w2").exists()
    assert len(git(pkg.root, "worktree", "list").splitlines()) == 1
    assert worktrees.prune(pkg) == []


def test_remove_one(pkg):
    worktrees.create(pkg, "w1")
    worktrees.create(pkg, "w2")
    worktrees.remove(pkg, "w1")
    assert not (pkg.root / "jobs/worktrees/w1").exists() and (pkg.root / "jobs/worktrees/w2").exists()
    assert (pkg.root / "inputs/data.csv").exists()  # removing the worktree leaves the package's inputs alone
    assert len(git(pkg.root, "worktree", "list").splitlines()) == 2


def test_commit_paths_only_those(pkg):
    (pkg.root / "a.txt").write_text("a\n")
    (pkg.root / "b.txt").write_text("b\n")
    gitrepo.commit(pkg, "base")
    (pkg.root / "a.txt").write_text("a2\n")
    (pkg.root / "b.txt").write_text("b2\n")
    assert gitrepo.commit_paths(pkg, "m", ["a.txt"])
    assert git(pkg.root, "show", "--name-only", "--format=", "HEAD").split() == ["a.txt"]
    assert git(pkg.root, "status", "--porcelain").split() == ["M", "b.txt"]
    assert gitrepo.commit_paths(pkg, "m", ["a.txt"]) is None


def test_commit_paths_deleted_and_new(pkg):
    (pkg.root / "analysis.R").unlink()
    (pkg.root / "new.txt").write_text("n\n")
    (pkg.root / "other.txt").write_text("o\n")
    assert gitrepo.commit_paths(pkg, "m", ["analysis.R", "new.txt"])
    assert sorted(git(pkg.root, "show", "--name-only", "--format=", "HEAD").split()) == ["analysis.R", "new.txt"]
    assert git(pkg.root, "status", "--porcelain").split() == ["??", "other.txt"]


def test_commit_paths_raises_on_git_failure(pkg):
    """A failing git (here: another process holds the index lock) is an error, never "nothing changed"."""
    (pkg.root / "a.txt").write_text("a\n")
    (pkg.root / ".git" / "index.lock").write_text("")
    with pytest.raises(RuntimeError, match="index.lock"):
        gitrepo.commit_paths(pkg, "m", ["a.txt"])


def test_commit_paths_skips_ignored_paths(pkg):
    """An ignored path among them is skipped (git add exits 1 for it); the others are still committed."""
    (pkg.root / "jobs").mkdir(exist_ok=True)
    (pkg.root / "jobs" / "x.log").write_text("x\n")  # jobs/ is in .gitignore
    (pkg.root / "a.txt").write_text("a\n")
    assert gitrepo.commit_paths(pkg, "m", ["a.txt", "jobs/x.log"])
    assert git(pkg.root, "show", "--name-only", "--format=", "HEAD").split() == ["a.txt"]


def test_failed_create_leaves_no_worktree(pkg, monkeypatch):
    """Review finding 4: a checkout that dies part-way leaves no half-made worktree behind."""
    real = worktrees._git

    def dying(cwd, *args):
        if args[0] == "checkout":
            raise RuntimeError("git checkout failed: killed")
        return real(cwd, *args)

    monkeypatch.setattr(worktrees, "_git", dying)
    with pytest.raises(RuntimeError, match="checkout"):
        worktrees.create(pkg, "w1")
    assert worktrees.get(pkg, "w1") is None and not (pkg.root / "jobs" / "worktrees" / "w1").exists()
    assert len([l for l in git(pkg.root, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]) == 1
