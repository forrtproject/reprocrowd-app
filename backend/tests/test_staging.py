"""Staged Track B workspaces (no OS sandbox): what is staged, what may come back, and that the folder goes away."""
import os
import sys
import time

import pytest
from pathlib import Path

from reprocrowd import staging
from reprocrowd.errors import ApiError
from reprocrowd.config import AgentProfile, settings
from test_jobs import ready_package, wait
from test_recreation_access import staged_dirs, unconfined


def _package(client, pkg):
    from reprocrowd.package import Registry

    ready_package(client, pkg)
    return Registry().get(pkg)


def test_what_is_staged_and_where(client, pkg, tmp_path):
    package = _package(client, pkg)
    root = package.root.resolve()
    (root / "inputs/secret.R").write_text("original analysis")
    (root / "notes.txt").write_text("mine")
    stage = staging.prepare(package, [root / "inputs"], [root / "inputs/data.csv"], skip=["outputs"])
    try:
        names = {p.relative_to(stage.root).as_posix() for p in stage.root.rglob("*") if p.is_file()}
        assert "inputs/data.csv" in names and "notes.txt" in names
        assert not {"inputs/secret.R", "datapackage.json"} & names and not any(n.startswith((".git/", "jobs/", ".reprocrowd/")) for n in names)
        assert not stage.root.is_relative_to(root) and stage.root.name.startswith(staging.PREFIX)
    finally:
        staging.cleanup(stage)
    assert not stage.root.exists()
    log = root / ".reprocrowd/history/events.jsonl"
    assert log.is_file()
    with pytest.raises(ApiError, match="Local package state"):
        staging.prepare(package, [], [log], only_allowed=True)


def test_copy_back_checks_everything_before_writing_anything(client, pkg):
    package = _package(client, pkg)
    root = package.root.resolve()
    (root / "analysis.R").write_text("before")
    stage = staging.prepare(package, [root / "inputs"], [])
    try:
        (stage.root / "analysis.R").write_text("after")       # allowed
        (stage.root / "targets.json").write_text("{}")        # protected
        with pytest.raises(staging.StagingRefused) as refused:
            staging.copy_back(stage, package, lambda rel: rel != "targets.json")
        assert any("targets.json" in p for p in refused.value.problems)
        assert (root / "analysis.R").read_text() == "before"  # nothing written
        (stage.root / "targets.json").unlink()
        assert staging.copy_back(stage, package, lambda rel: True) == ["analysis.R"]
        assert (root / "analysis.R").read_text() == "after"
    finally:
        staging.cleanup(stage)


@pytest.mark.parametrize("name", ["aux.txt", "evil:stream"])
def test_names_windows_would_misread_are_refused(client, pkg, name):
    package = _package(client, pkg)
    stage = staging.prepare(package, [package.root / "inputs"], [])
    try:
        try:
            (stage.root / name).write_text("x")
        except OSError:
            pytest.skip("this file system refuses the name itself")
        if not (stage.root / name).exists() or name not in os.listdir(stage.root):
            pytest.skip("this file system changes the name")
        with pytest.raises(staging.StagingRefused, match="Windows"):
            staging.copy_back(stage, package, lambda rel: True)
    finally:
        staging.cleanup(stage)


def test_links_and_project_edits_meanwhile_are_refused(client, pkg, tmp_path):
    package = _package(client, pkg)
    root = package.root.resolve()
    (root / "analysis.R").write_text("before")
    outside = tmp_path / "outside.txt"
    outside.write_text("host file")
    stage = staging.prepare(package, [root / "inputs"], [])
    try:
        (stage.root / "out.txt").symlink_to(outside)
        with pytest.raises(staging.StagingRefused, match="a link"):
            staging.copy_back(stage, package, lambda rel: True)
        (stage.root / "out.txt").unlink()
        (stage.root / "analysis.R").write_text("agent")
        (root / "analysis.R").write_text("person")  # edited in the project while the step ran
        with pytest.raises(staging.StagingRefused, match="changed in the project"):
            staging.copy_back(stage, package, lambda rel: True)
        assert (root / "analysis.R").read_text() == "person"
    finally:
        staging.cleanup(stage)


def test_the_temporary_folder_must_be_outside_every_project(client, pkg, monkeypatch):
    package = _package(client, pkg)
    monkeypatch.setattr(staging.tempfile, "mkdtemp", lambda prefix: str((package.root / "tmp-inside").mkdir() or package.root / "tmp-inside"))

    with pytest.raises(ApiError, match="inside a project"):
        staging.prepare(package, [package.root / "inputs"], [])
    assert not (package.root / "tmp-inside").exists()


def _agent(monkeypatch, script):
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(
        argv=[sys.executable, "-c", script, "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text"))


def test_an_agent_that_writes_into_inputs_changes_nothing(client, pkg, monkeypatch):
    package = _package(client, pkg)
    root = package.root.resolve()
    unconfined(monkeypatch)
    _agent(monkeypatch, "from pathlib import Path\nPath('inputs/data.csv').write_text('tampered')\nPath('_targets.R').write_text('new code')\n")
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert job["status"] == "failed" and "inputs/data.csv" in job["error"]
    assert (root / "inputs/data.csv").read_text() != "tampered" and (root / "_targets.R").read_text() != "new code"
    assert staged_dirs() == []


def test_a_cancelled_staged_job_copies_nothing_and_cleans_up(client, pkg, monkeypatch):
    package = _package(client, pkg)
    root = package.root.resolve()
    unconfined(monkeypatch)
    _agent(monkeypatch, "import time\nfrom pathlib import Path\nPath('_targets.R').write_text('half done')\nPath('started').write_text('1')\ntime.sleep(60)\n")
    jid = client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"]
    end = time.monotonic() + 30
    while not any((d / "started").exists() for d in staged_dirs()) and time.monotonic() < end:
        time.sleep(0.1)
    assert client.delete(f"/v1/packages/{pkg}/jobs/{jid}").status_code == 202
    job = wait(client, pkg, jid)
    assert job["status"] == "cancelled" and (root / "_targets.R").read_text() != "half done"
    assert staged_dirs() == []


def test_sweep_removes_old_leftovers_and_those_of_a_stopped_service(tmp_path, monkeypatch):
    monkeypatch.setattr(staging.tempfile, "gettempdir", lambda: str(tmp_path))
    old, new, orphan, mine = (tmp_path / f"{staging.PREFIX}{n}" for n in ("old", "new", "orphan", "mine"))
    for d in (old, new, orphan, mine):
        d.mkdir()
    os.utime(old, (time.time() - 2 * 86400,) * 2)
    monkeypatch.setattr(staging, "_alive", lambda pid: pid == os.getpid())
    staging._owner(orphan).write_text("999999")       # its service is gone
    staging._owner(mine).write_text(str(os.getpid()))  # still running
    staging.sweep()
    assert not old.exists() and not orphan.exists() and not staging._owner(orphan).exists()
    assert new.exists() and mine.exists()


def test_a_failed_replace_puts_every_earlier_file_back(client, pkg, monkeypatch):
    package = _package(client, pkg)
    root = package.root.resolve()
    (root / "a.R").write_text("a before")
    (root / "b.R").write_text("b before")
    stage = staging.prepare(package, [root / "inputs"], [])
    try:
        (stage.root / "a.R").write_text("a after")
        (stage.root / "b.R").write_text("b after")
        (stage.root / "c.R").write_text("new")
        real, calls = os.replace, []

        def flaky(src, dst):  # the third new file to go in fails, after two were replaced
            if ".old." not in Path(dst).name and ".old." not in Path(src).name:
                calls.append(dst)
                if len(calls) == 3:
                    raise OSError("disk full")
            return real(src, dst)

        monkeypatch.setattr(staging.os, "replace", flaky)
        with pytest.raises(staging.StagingRefused, match="disk full"):
            staging.copy_back(stage, package, lambda rel: True)
        monkeypatch.setattr(staging.os, "replace", real)
        assert (root / "a.R").read_text() == "a before" and (root / "b.R").read_text() == "b before"
        assert len(calls) == 3 and not (root / "c.R").exists() and not [p for p in root.iterdir() if ".old." in p.name or p.name.startswith(".a.R")]
    finally:
        staging.cleanup(stage)


def test_a_hard_link_in_the_staged_folder_is_refused(client, pkg, tmp_path):
    package = _package(client, pkg)
    stage = staging.prepare(package, [package.root / "inputs"], [])
    try:
        outside = tmp_path / "outside.txt"
        outside.write_text("host")
        try:
            os.link(outside, stage.root / "linked.txt")
        except OSError as e:
            pytest.skip(str(e))
        with pytest.raises(staging.StagingRefused, match="a link"):
            staging.copy_back(stage, package, lambda rel: True)
    finally:
        staging.cleanup(stage)


def test_only_reparse_points_that_name_another_path_count_as_links(tmp_path):
    """OneDrive placeholders, compressed and deduplicated files are ordinary files; junctions and symlinks are not."""
    from types import SimpleNamespace

    p = tmp_path / "f"
    p.write_text("x")
    regular = os.lstat(p).st_mode
    for tag, link in ((0, False), (0x9000601A, False), (0x80000017, False), (0x80000013, False),   # cloud, WOF, dedup
                      (0xA0000003, True), (0xA000000C, True), (0x8000001B, True)):               # junction, symlink, app alias
        assert staging._is_link(p, SimpleNamespace(st_mode=regular, st_reparse_tag=tag)) is link, hex(tag)


def test_same_size_preserved_mtime_overwrite_detected_by_check_staged_and_copy_back(client, pkg):
    """P1 #6: staging always verifies SHA-256 content digests, catching same-size overwrites with preserved mtime."""
    package = _package(client, pkg)
    root = package.root.resolve()
    (root / "a.R").write_text("aaaa")
    stage = staging.prepare(package, [root / "inputs"], [root / "inputs/data.csv"])
    try:
        staged_a = stage.root / "a.R"
        st_a = staged_a.lstat()
        staged_a.write_text("bbbb")
        os.utime(staged_a, ns=(st_a.st_atime_ns, st_a.st_mtime_ns))
        assert staging.check_staged(stage, lambda rel: not rel.startswith("inputs/")) == ["a.R"]
        assert staging.copy_back(stage, package, lambda rel: not rel.startswith("inputs/")) == ["a.R"]
        assert (root / "a.R").read_text() == "bbbb"

        # Disallowed file overwritten with identical size and preserved mtime is refused, not skipped.
        staged_input = stage.root / "inputs/data.csv"
        st_in = staged_input.lstat()
        orig = staged_input.read_bytes()
        tampered = bytes([orig[0] ^ 0x01]) + orig[1:]
        assert len(tampered) == len(orig)
        staged_input.write_bytes(tampered)
        os.utime(staged_input, ns=(st_in.st_atime_ns, st_in.st_mtime_ns))
        with pytest.raises(staging.StagingRefused, match="inputs/data.csv"):
            staging.check_staged(stage, lambda rel: not rel.startswith("inputs/"))
        with pytest.raises(staging.StagingRefused, match="inputs/data.csv"):
            staging.copy_back(stage, package, lambda rel: not rel.startswith("inputs/"))
    finally:
        staging.cleanup(stage)


def test_a_blinded_agents_readme_is_dropped_not_refused(client, pkg, monkeypatch):
    """The blinded first attempt can't see README.md (it may quote the paper's results); an agent that writes its own keeps
    its code, and the project's README stays."""
    from test_attempts import package_with_targets

    root = package_with_targets(client, pkg)
    unconfined(monkeypatch)
    before = (root / "README.md").read_text()
    _agent(monkeypatch, "from pathlib import Path\nPath('README.md').write_text('mine')\nPath('analysis.py').write_text('new code')\n")
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert job["status"] == "succeeded" and job["request"]["blind"] == "unverified", job
    assert (root / "analysis.py").read_text() == "new code" and (root / "README.md").read_text() == before


def test_darwin_case_preserved_history(client, pkg, monkeypatch):
    package = _package(client, pkg)
    root = package.root.resolve()
    folder = root / ".REPROCROWD"
    (root / ".reprocrowd").rename(folder)
    monkeypatch.setattr(sys, "platform", "darwin")
    stage = staging.prepare(package, [], [])
    try:
        assert not (stage.root / folder.name).exists()
    finally:
        staging.cleanup(stage)
    with pytest.raises(ApiError, match="Local package state"):
        staging.prepare(package, [], [folder / "history/events.jsonl"], only_allowed=True)


def test_refuse_non_directory_bookkeeping(client, pkg):
    from reprocrowd import recreation

    package = _package(client, pkg)
    folder = package.root / ".reprocrowd"
    folder.rename(package.root / "saved")
    folder.write_bytes(b"private")
    with pytest.raises(ApiError, match="bookkeeping"):
        recreation.access(package)
