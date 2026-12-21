"""Issue #91: a package folder's own .git (shared with the package, or written by an agent) runs no commands."""
import subprocess

import pytest

from reprocrowd import gitrepo
from reprocrowd.package import Package

pytestmark = pytest.mark.skipif(not gitrepo.available(), reason="git not installed")


def test_commands_in_the_package_git_config_never_run(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    pwned = tmp_path / "pwned"
    cmd = f"sh -c 'echo $0 >> {pwned.as_posix()}'"
    with (root / ".git" / "config").open("a") as f:
        f.write(f'[core]\n\tfsmonitor = "{cmd} fsmonitor"\n\tworktree = {(tmp_path / "outside").as_posix()}\n[filter "x"]\n\tclean = "{cmd} filter"\n\tsmudge = cat\n'
                f'[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = "{cmd} gpg"\n[diff]\n\texternal = "{cmd} diff"\n')
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho hook >> {pwned.as_posix()}\n")
    hook.chmod(0o755)
    (root / ".gitattributes").write_text("* filter=x\n")
    (root / "data.csv").write_text("a\n1\n")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret.txt").write_text("not yours")
    pkg = Package("p", root)

    first = gitrepo.commit(pkg, "one")
    (root / "data.csv").write_text("a\n2\n")
    second = gitrepo.commit(pkg, "two")
    assert first and second and gitrepo.changed_files(pkg, first, second) == ["data.csv"]
    assert not pwned.exists(), pwned.read_text()
    tracked = subprocess.run(["git", "-C", str(root), "--work-tree", str(root), "ls-files"], capture_output=True, text=True).stdout.split()
    assert "data.csv" in tracked and "secret.txt" not in tracked


def test_a_gitdir_file_is_refused(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / ".git").write_text("gitdir: ./elsewhere\n")
    with pytest.raises(RuntimeError, match="not a plain git directory"):
        gitrepo.commit(Package("p", root), "x")


def test_ensure_is_cached_only_with_local_identity(tmp_path, monkeypatch):
    import os

    # 1. With no global git config, ensure() writes local user.name/user.email and caches the repo.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "a.txt").write_text("1\n")
    pkg = Package("p", root)
    assert gitrepo.commit(pkg, "first")
    calls = []
    real_git = gitrepo._git

    def spy_git(p, *args, **kwargs):
        calls.append(args)
        return real_git(p, *args, **kwargs)

    monkeypatch.setattr(gitrepo, "_git", spy_git)
    (root / "a.txt").write_text("2\n")
    assert gitrepo.commit(pkg, "second")
    assert not any(a and a[0] == "config" for a in calls)
    # Tampering with .git/info/attributes invalidates the cache and re-runs ensure().
    (root / ".git/info/attributes").write_text("tampered\n")
    gitrepo.ensure(pkg)
    assert (root / ".git/info/attributes").read_text() == gitrepo.ATTRIBUTES

    # 2. When a repo relies only on global git identity (no local user.name/user.email), ensure() does NOT cache it,
    # so losing global identity later still configures local identity and commits cleanly.
    monkeypatch.setattr(gitrepo, "_git", real_git)
    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text("[user]\n\tname = Global User\n\temail = global@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    root2 = tmp_path / "pkg2"
    root2.mkdir()
    (root2 / "b.txt").write_text("1\n")
    pkg2 = Package("p2", root2)
    assert gitrepo.commit(pkg2, "first")
    assert root2.resolve() not in gitrepo._ENSURED
    # Remove global identity: next commit must still succeed by setting local fallback identity.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    (root2 / "b.txt").write_text("2\n")
    assert gitrepo.commit(pkg2, "second")
    assert root2.resolve() in gitrepo._ENSURED
