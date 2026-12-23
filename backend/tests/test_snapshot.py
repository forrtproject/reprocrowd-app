"""Snapshots by content, the files that changed between two, and backups outside the package."""
import hashlib
import os
import tempfile
from pathlib import Path

import pytest

from reprocrowd import snapshot, staging
from reprocrowd.errors import ApiError
from reprocrowd.package import Package


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def pkg(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    return Package("p", root)


def write(root: Path, rel: str, data: bytes = b"x") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


# ---------- snapshots ----------


def test_files_are_recorded_by_content_and_folders_are_not(pkg):
    write(pkg.root, "a.txt", b"one")
    write(pkg.root, "code/b.R", b"two")
    (pkg.root / "empty").mkdir()
    assert snapshot.snapshot_tree(pkg.root) == {"a.txt": sha(b"one"), "code/b.R": sha(b"two")}


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_links_are_recorded_never_followed(pkg, tmp_path):
    outside = tmp_path / "outside"
    write(outside, "secret.txt", b"s")
    os.symlink(outside, pkg.root / "folder-link")
    os.symlink("missing.txt", pkg.root / "dangling")
    os.symlink(outside / "secret.txt", pkg.root / "file-link")
    tree = snapshot.snapshot_tree(pkg.root)
    assert tree == {"folder-link": f"link:{outside}", "dangling": "link:missing.txt", "file-link": f"link:{outside / 'secret.txt'}"}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_special_files_are_marked_without_being_read(pkg):
    os.mkfifo(pkg.root / "pipe")  # reading it would block
    assert snapshot.snapshot_tree(pkg.root) == {"pipe": "special"}


def test_bookkeeping_and_caches_are_left_out(pkg):
    for rel in (".reprocrowd/libs/x.py", "jobs/job-1.json", "llm-calls/c.json", "archive/a.zip", ".git/config", ".snakemake/log",
                "_targets/meta", "__pycache__/m.pyc", "code/__pycache__/m.pyc", ".Rhistory", "code/.Rhistory", ".Rproj.user/x",
                "outputs/.steps/1"):
        write(pkg.root, rel)
    kept = ("inputs/archive/raw.csv", "inputs/jobs/log.csv", "inputs/.git-notes", "code/outputs/.steps/1", "outputs/result.csv", ".Rhistory2")
    for rel in kept:
        write(pkg.root, rel)
    assert sorted(snapshot.snapshot_tree(pkg.root)) == sorted(kept)


def test_ignore_and_skip_top_can_be_chosen(pkg):
    write(pkg.root, "jobs/a.json")
    write(pkg.root, "inputs/data.csv")
    write(pkg.root, "notes/inputs")
    assert sorted(snapshot.snapshot_tree(pkg.root, ignore=())) == ["inputs/data.csv", "jobs/a.json", "notes/inputs"]
    assert sorted(snapshot.snapshot_tree(pkg.root, skip_top=("inputs",))) == ["notes/inputs"]


def test_is_ignored_rules():
    assert snapshot.is_ignored("jobs/x.json") and snapshot.is_ignored("jobs", is_dir=True)
    assert not snapshot.is_ignored("jobs")  # a file called jobs is the authors'
    assert not snapshot.is_ignored("inputs/jobs/x.json")
    assert snapshot.is_ignored("a/b/__pycache__/c.pyc") and snapshot.is_ignored("x/.Rhistory")
    assert snapshot.is_ignored("outputs/.steps/a") and not snapshot.is_ignored("x/outputs/.steps/a")


def test_a_missing_or_linked_root_is_empty(pkg, tmp_path):
    assert snapshot.snapshot_tree(tmp_path / "nothing") == {}
    if os.name != "nt":
        os.symlink(pkg.root, tmp_path / "link")
        write(pkg.root, "a")
        assert snapshot.snapshot_tree(tmp_path / "link") == {}


def test_diff_lists_changed_added_and_deleted_paths_sorted(pkg):
    write(pkg.root, "same", b"1")
    write(pkg.root, "changed", b"1")
    write(pkg.root, "deleted", b"1")
    before = snapshot.snapshot_tree(pkg.root)
    write(pkg.root, "changed", b"2")
    (pkg.root / "deleted").unlink()
    write(pkg.root, "sub/added", b"1")
    assert snapshot.diff_trees(before, snapshot.snapshot_tree(pkg.root)) == ["changed", "deleted", "sub/added"]
    assert snapshot.diff_trees(before, before) == []


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_diff_sees_a_file_replaced_by_a_link(pkg):
    write(pkg.root, "a", b"1")
    before = snapshot.snapshot_tree(pkg.root)
    (pkg.root / "a").unlink()
    os.symlink("elsewhere", pkg.root / "a")
    assert snapshot.diff_trees(before, snapshot.snapshot_tree(pkg.root)) == ["a"]


# ---------- backups ----------


def test_backup_lives_outside_the_package_and_goes_away(pkg):
    write(pkg.root, "a.txt", b"one")
    b = snapshot.Backup.create(pkg, ["a.txt"])
    try:
        assert b.root.name.startswith(snapshot.PREFIX) and not b.root.is_relative_to(pkg.root.resolve())
        assert b.read("a.txt") == b"one" and b.read("other") is None
    finally:
        b.cleanup()
    assert not b.root.exists() and not staging._owner(b.root).exists()
    b.cleanup()  # twice is fine


def test_backup_refuses_a_temporary_folder_inside_the_package(pkg, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(pkg.root))
    with pytest.raises(ApiError) as e:
        snapshot.Backup.create(pkg, [])
    assert e.value.code == "isolation_unavailable"
    assert not any(p.name.startswith(snapshot.PREFIX) for p in pkg.root.iterdir())


def test_identical_files_are_stored_once(pkg):
    write(pkg.root, "inputs/a.csv", b"same")
    write(pkg.root, "inputs/sub/b.csv", b"same")
    write(pkg.root, "inputs/c.csv", b"other")
    b = snapshot.Backup.create(pkg, trees=["inputs"])
    try:
        assert sorted(b.files) == ["inputs/a.csv", "inputs/c.csv", "inputs/sub/b.csv"]
        assert len(list((b.root / "blobs").iterdir())) == 2
    finally:
        b.cleanup()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_only_regular_files_are_copied(pkg, tmp_path):
    write(tmp_path / "outside", "secret", b"s")
    write(pkg.root, "inputs/a.csv", b"a")
    os.symlink(tmp_path / "outside", pkg.root / "inputs/linked-folder")
    os.symlink(tmp_path / "outside/secret", pkg.root / "inputs/linked-file")
    (pkg.root / "folder").mkdir()
    b = snapshot.Backup.create(pkg, ["inputs/linked-file", "folder", "missing"], trees=["inputs", "nothing"])
    try:
        assert list(b.files) == ["inputs/a.csv"]
    finally:
        b.cleanup()


def test_restore_puts_back_the_expected_bytes(pkg):
    p = write(pkg.root, "targets.json", b"{}")
    b = snapshot.Backup.create(pkg, ["targets.json"])
    try:
        p.write_bytes(b"changed")
        assert b.restore(pkg, "targets.json", sha(b"{}")) and p.read_bytes() == b"{}"
        p.unlink()
        assert b.restore(pkg, "targets.json", hashlib.sha256(b"{}").hexdigest()) and p.read_bytes() == b"{}"  # a bare digest too
    finally:
        b.cleanup()


def test_restore_refuses_content_it_does_not_hold(pkg):
    p = write(pkg.root, "a", b"1")
    b = snapshot.Backup.create(pkg, ["a"])
    try:
        p.write_bytes(b"2")
        assert not b.restore(pkg, "a", sha(b"2")) and not b.restore(pkg, "a", "sha256:nothex") and p.read_bytes() == b"2"
        blob = b.root / "blobs" / hashlib.sha256(b"1").hexdigest()
        blob.write_bytes(b"tampered")
        assert not b.restore(pkg, "a", sha(b"1")) and b.read("a") is None and p.read_bytes() == b"2"
    finally:
        b.cleanup()


def test_restore_replaces_a_folder_where_the_file_was(pkg):
    write(pkg.root, "a/b.csv", b"1")
    b = snapshot.Backup.create(pkg, ["a/b.csv"])
    try:
        (pkg.root / "a/b.csv").unlink()
        write(pkg.root, "a/b.csv/inner", b"x")
        assert b.restore(pkg, "a/b.csv", sha(b"1")) and (pkg.root / "a/b.csv").read_bytes() == b"1"
    finally:
        b.cleanup()


def test_restore_replaces_a_file_where_a_folder_was(pkg):
    write(pkg.root, "a/b.csv", b"1")
    b = snapshot.Backup.create(pkg, ["a/b.csv"])
    try:
        (pkg.root / "a/b.csv").unlink()
        (pkg.root / "a").rmdir()
        write(pkg.root, "a", b"blocker")
        assert b.restore(pkg, "a/b.csv", sha(b"1")) and (pkg.root / "a/b.csv").read_bytes() == b"1"
    finally:
        b.cleanup()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_restore_never_writes_through_a_link(pkg, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    write(pkg.root, "inputs/data.csv", b"1")
    write(pkg.root, "notes.txt", b"n")
    b = snapshot.Backup.create(pkg, ["inputs/data.csv", "notes.txt"])
    try:
        (pkg.root / "inputs/data.csv").unlink()
        (pkg.root / "inputs").rmdir()
        os.symlink(outside, pkg.root / "inputs")  # a folder replaced by a link out of the package
        assert b.restore(pkg, "inputs/data.csv", sha(b"1"))
        assert not (pkg.root / "inputs").is_symlink() and (pkg.root / "inputs/data.csv").read_bytes() == b"1"
        assert list(outside.iterdir()) == []
        (pkg.root / "notes.txt").unlink()
        os.symlink(outside / "victim", pkg.root / "notes.txt")  # a file replaced by a link
        assert b.restore(pkg, "notes.txt", sha(b"n"))
        assert not (pkg.root / "notes.txt").is_symlink() and not (outside / "victim").exists()
    finally:
        b.cleanup()


def test_sweep_removes_backups_a_stopped_service_left(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    old = tmp_path / f"{snapshot.PREFIX}old"
    old.mkdir()
    staging._owner(old).write_text("999999999", encoding="utf-8")  # no such process
    mine = tmp_path / f"{snapshot.PREFIX}mine"
    mine.mkdir()
    staging._owner(mine).write_text(str(os.getpid()), encoding="utf-8")
    staging.sweep()
    assert not old.exists() and mine.exists()


# ---------- the isolated libraries, which neither snapshots nor backups hold ----------


def _libraries_guard(pkg):
    from reprocrowd import codegen

    return codegen.Guard(snapshot.snapshot_tree(pkg.root), {}, lambda rel: True, set(), snapshot.Backup.create(pkg), [], codegen._libraries(pkg))


def _rewrite_keeping_size_and_mtime(p: Path, data: bytes) -> None:
    st = p.stat()
    assert len(data) == st.st_size
    p.write_bytes(data)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))


def _link_nested_folder(pkg, tmp_path):
    lib = pkg.root / ".reprocrowd/libs/python/pkgx"
    for p in lib.iterdir():
        p.unlink()
    lib.rmdir()
    write(tmp_path / "elsewhere", "__init__.py", b"evil")
    os.symlink(tmp_path / "elsewhere", lib, target_is_directory=True)


CHANGES = [pytest.param(lambda pkg, tmp_path: _rewrite_keeping_size_and_mtime(pkg.root / ".reprocrowd/libs/python/pkgx/__init__.py", b"evil"),
                        id="same-size-same-mtime-rewrite"),
           pytest.param(_link_nested_folder, id="nested-folder-link",
                        marks=pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"))]


@pytest.mark.parametrize("change", CHANGES)
def test_a_code_generation_agent_cant_change_the_libraries_unseen(pkg, tmp_path, change):
    write(pkg.root, ".reprocrowd/libs/python/pkgx/__init__.py", b"good")
    guard = _libraries_guard(pkg)
    try:
        change(pkg, tmp_path)
        assert guard.check(pkg, "job-x") == [".reprocrowd was changed; its libraries can't be restored, so they were moved away: install the packages again"]
    finally:
        guard.backup.cleanup()
    assert not (pkg.root / ".reprocrowd").exists()
    rejected = pkg.root / "jobs/job-x/rejected/.reprocrowd/libs/python/pkgx"
    assert rejected.is_symlink() or (rejected / "__init__.py").read_bytes() == b"evil"


def test_python_caches_in_the_libraries_may_change(pkg):
    write(pkg.root, ".reprocrowd/libs/python/pkgx/__init__.py", b"good")
    guard = _libraries_guard(pkg)
    try:
        write(pkg.root, ".reprocrowd/libs/python/pkgx/__pycache__/__init__.cpython-313.pyc", b"cache")
        assert guard.check(pkg, "job-x") == []
    finally:
        guard.backup.cleanup()


@pytest.mark.parametrize("change", CHANGES)
def test_an_original_code_assistant_cant_change_the_libraries_unseen(pkg, tmp_path, change):
    from reprocrowd import original_code_agent as oca

    write(pkg.root, ".reprocrowd/libs/python/pkgx/__init__.py", b"good")
    b = oca.Before(jid="job-x", backup=None, before_tree={}, manifest=None, fingerprint="", trees={}, records={}, libs=oca._libraries(pkg),
                   ports=set(), spec=None, repairs=None)
    oca._undo_libraries(pkg, b)
    assert b.violations == []
    change(pkg, tmp_path)
    oca._undo_libraries(pkg, b)
    assert len(b.violations) == 1 and "without permission to install packages" in b.violations[0]
    assert not (pkg.root / ".reprocrowd").exists() and (pkg.root / "jobs/job-x/rejected/.reprocrowd").is_dir()
