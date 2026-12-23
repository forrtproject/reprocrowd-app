"""Restoring an AI checkpoint retains the local audit trail and never restores private inputs."""
import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from reprocrowd import Workspace, cli, history, locks, package_provenance as provenance
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from test_automation import client, new_package, post, settle
from test_computational_automation import package

URL = "/v1/packages/pkg/provenance"


@pytest.fixture
def baseline(client, tmp_path):
    new_package(client, tmp_path, paper=False)
    pkg = Registry().get("pkg")
    provenance.begin_auto(pkg, full=True, resumes=False)
    pkg.path("analysis.py").write_bytes(b"original")
    pkg.path("ports").mkdir(exist_ok=True)
    pkg.path("ports/script.py").write_bytes(b"port")
    provenance.capture_baseline(pkg)
    return pkg


def assert_restored(pkg, base):
    state = provenance.get(pkg)
    assert state.mode == "pure_ai" and state.baseline == base
    assert state.edited_at is None and not state.reasons
    assert not state.can_restore_baseline and not state.restore_blockers
    components = {f.component for f in base.files}
    if base.input_hashes:
        components.add("inputs")
    for name, part in state.components.items():
        assert part.status == ("pure_ai" if name in components else "not_run")
        assert part.edited_at is None and not (part.reasons or part.changed_files or part.event_ids)
    manifest = {r.path: r.hash for r in pkg.load().resources}
    for f in base.files:
        assert pkg.path(f.path).read_bytes() == history.read_blob(pkg, f.blob)
        if f.path in manifest:
            assert manifest[f.path] == f.sha256
    assert not provenance.diff_from_baseline(pkg).by_component


def test_recreation(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", template="python", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    pkg = Registry().get("pkg")
    handle = Workspace().package("pkg")
    base = handle.provenance().baseline
    response = client.patch(url + "/targets/T003", json={"disabled": True},
                            headers={"Content-Type": "application/merge-patch+json"})
    assert response.is_success
    pkg.path("analysis.py").write_bytes(b"edited")
    pkg.path("extra.py").write_bytes(b"added")
    pkg.path("report.html").unlink()
    assert handle.provenance().mode == "edited_ai"
    diff = handle.provenance_diff()
    assert diff.baseline_id == base.id and diff.captured_at == base.captured_at
    assert diff.can_restore_baseline and not diff.restore_blockers
    assert diff.added == ["extra.py"] and diff.deleted == ["report.html"]
    assert diff.modified == ["analysis.py", "targets.json"]
    assert diff.by_component == {"code": ["analysis.py", "extra.py"], "extraction": ["targets.json"],
                                 "report": ["report.html"]}
    assert diff.events_since_baseline == handle.history(since_seq=base.event_seq).events
    assert {"targets_edited", "changed_outside_app"} <= {e.action for e in diff.events_since_baseline}
    assert client.get(URL + "/diff").json() == diff.model_dump(mode="json")
    edited = {p: pkg.path(p).read_bytes() for p in diff.modified + diff.added}
    result = client.post(URL + ":restore-baseline")
    assert result.is_success and result.json() == handle.provenance().model_dump(mode="json")
    assert_restored(pkg, base)
    assert not pkg.path("extra.py").exists()
    events = handle.provenance_diff().events_since_baseline
    assert events[:len(diff.events_since_baseline)] == diff.events_since_baseline
    last = events[-1]
    assert (last.action, last.actor, last.component) == ("baseline_restored", "person", "package")
    changes = {f.path: f for f in last.files}
    assert set(changes) == set(edited) | {"report.html"}
    for path, data in edited.items():
        assert history.read_blob(pkg, changes[path].before_blob) == data
    assert changes["extra.py"].after_sha256 is None and changes["report.html"].before_sha256 is None
    tracked = history._state(pkg)
    assert "extra.py" not in tracked and all(tracked[f.path] == f.sha256 for f in base.files)
    assert all(history.read_blob(pkg, h) is None for h in base.input_hashes.values())


def test_original_code(client, tmp_path):
    source = "import csv; row = next(csv.DictReader(open('data.csv')))\nvalue = row['y']\n" \
             "open('result.csv', 'w').write('n\\n' + value)\n"
    url, pkg = package(client, tmp_path, {"broken.py": source, "data.csv": "x\n512.4\n"}, paper=True)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    base = provenance.get(pkg).baseline
    for path, key in (("original_code.json", "mappings"), ("repairs.json", "patches")):
        data = pkg.read_json(path)
        assert data.pop(key)
        pkg.path(path).write_text(json.dumps(data | {key: []}), encoding="utf-8")
    pkg.path("ports").mkdir(exist_ok=True)
    pkg.path("ports/extra.py").write_bytes(b"extra")
    diff = provenance.diff_from_baseline(pkg)
    assert diff.added == ["ports/extra.py"] and diff.modified == ["original_code.json", "repairs.json"]
    assert Workspace().package("pkg").restore_pure_ai_baseline().mode == "pure_ai"
    assert_restored(pkg, base)
    assert not pkg.path("ports/extra.py").exists()


def test_repeat_and_cli(client, baseline, monkeypatch):
    pkg = baseline
    base = provenance.get(pkg).baseline
    monkeypatch.setattr(cli, "call", lambda method, path: client.request(method, "/v1" + path).json())

    def run(*args):
        result = CliRunner().invoke(cli.app, ["provenance", *args])
        assert result.exit_code == 0, result.exception
        return result.stdout

    assert base.id in run("pkg")
    assert json.loads(run("pkg", "--json"))["mode"] == "pure_ai"
    for i in range(2):
        pkg.path("analysis.py").write_text(f"edit {i}")
        assert "analysis.py" in run("diff", "pkg")
        assert json.loads(run("diff", "pkg", "--json"))["modified"] == ["analysis.py"]
        if i:
            assert json.loads(run("restore", "pkg", "--json"))["mode"] == "pure_ai"
        else:
            assert "Mode: pure_ai" in run("restore", "pkg")
        assert_restored(pkg, base)
        events = history.read_events(pkg)
        provenance.restore_baseline(pkg)
        assert history.read_events(pkg) == events
    assert sum(e.action == "baseline_restored" for e in events.events) == 2


def refused(pkg, code):
    with pytest.raises(ApiError) as error:
        provenance.restore_baseline(pkg)
    assert (error.value.status, error.value.code) == (409, code)
    return error.value.details


def test_missing(client, tmp_path):
    new_package(client, tmp_path, paper=False)
    for result in (client.get(URL + "/diff"), client.post(URL + ":restore-baseline")):
        assert result.status_code == 409 and result.json()["code"] == "baseline_missing"


@pytest.mark.parametrize("slot,code", [(locks.job_slot, "job_running"), (locks.automation_slot, "automation_running")])
def test_busy(baseline, slot, code):
    held = locks.hold(slot(baseline.root))
    assert held
    try:
        diff = provenance.diff_from_baseline(baseline)
        assert not diff.can_restore_baseline and diff.restore_blockers
        refused(baseline, code)
    finally:
        held.release()


def test_input_drift(client, baseline):
    pkg = baseline
    path = next(iter(provenance.get(pkg).baseline.input_hashes))
    pkg.path("analysis.py").write_bytes(b"edited")
    pkg.path(path).write_bytes(b"sensitive")
    pkg.path("inputs/new.py").write_bytes(b"private")
    expected = sorted([path, "inputs/new.py"])
    for remove in (False, True):
        if remove:
            pkg.path(path).unlink()
        diff = provenance.diff_from_baseline(pkg)
        assert not diff.can_restore_baseline and diff.input_mismatches == expected
        assert diff.by_component["inputs"] == expected
        assert not diff.added and not diff.deleted
        assert refused(pkg, "baseline_inputs_changed") == expected
        response = client.post(URL + ":restore-baseline")
        assert response.status_code == 409 and response.json()["details"] == expected
        assert pkg.path("analysis.py").read_bytes() == b"edited"
        assert pkg.path(path).exists() != remove
    for data in (b"sensitive", b"private"):
        assert history.read_blob(pkg, history._digest(data)) is None


@pytest.mark.parametrize("fault", ["missing", "corrupt", "mismatch", "oversize", "../outside.py", "/absolute.py",
                                   "C:/outside.py", "inputs/data.py", ".reprocrowd/history/evil.py", "jobs/evil.py"])
def test_corrupt_is_atomic(baseline, fault):
    pkg = baseline
    state = provenance.get(pkg)
    f = state.baseline.files[-1]
    blob = pkg.path(history._blob(f.blob))
    if fault == "missing":
        blob.unlink()
    elif fault == "corrupt":
        blob.write_bytes(b"broken")
    elif fault == "mismatch":
        f.blob = history.store_blob(pkg, b"wrong")
    elif fault == "oversize":
        state.restore_blockers.append(provenance._oversized(f.path))
    else:
        f.path = fault
        f.component = "code"
    provenance._save(pkg, state)
    outside = pkg.root.parent / "outside.py"
    outside.write_bytes(b"safe")
    pkg.path("analysis.py").write_bytes(b"edit")
    pkg.path("extra.py").write_bytes(b"addition")

    def snapshot():
        return {p: p.read_bytes() for p in pkg.root.rglob("*") if p.is_file()}

    before = snapshot()
    refused(pkg, "baseline_corrupt")
    assert snapshot() == before and outside.read_bytes() == b"safe"


@pytest.mark.parametrize("parent", [False, True])
def test_link_blocker(baseline, parent):
    pkg = baseline
    base = provenance.get(pkg).baseline
    outside = pkg.root.parent / "outside"
    outside.mkdir()
    target = outside / "script.py"
    target.write_bytes(b"do not touch")
    script = pkg.path("ports/script.py")
    script.unlink()
    link = script.parent if parent else script
    if parent:
        link.rmdir()
    if os.name == "nt" and parent:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True)
    else:
        try:
            link.symlink_to(outside if parent else target, target_is_directory=parent)
        except OSError as exc:
            pytest.skip(f"Cannot create symlink: {exc}")
    provenance.restore_baseline(pkg)
    assert target.read_bytes() == b"do not touch"
    assert not link.is_symlink() and not link.is_junction()
    assert_restored(pkg, base)


def test_added_products_and_private_files(baseline):
    pkg = baseline
    base = provenance.get(pkg).baseline
    added = ["comparison.json", "outputs/results.json", "report.html", "verdict.json"]
    private = ["fulltexts/a.py", "extractions/a.py", "figures/a.py", ".reprocrowd/a.py", "jobs/a.py",
               "llm-calls/a.py", "archive/a.py", "ports/paper.pdf", "outputs/other.py"]
    for path in added + private:
        pkg.path(path).parent.mkdir(exist_ok=True)
        pkg.path(path).write_bytes(path.encode())
    assert provenance.diff_from_baseline(pkg).added == added
    provenance.restore_baseline(pkg)
    assert_restored(pkg, base)
    assert all(not pkg.path(p).exists() for p in added)
    for path in private:
        assert pkg.path(path).read_bytes() == path.encode()
        assert history.read_blob(pkg, history._digest(path.encode())) is None


def test_case_folded_restore(baseline, monkeypatch):
    pkg = baseline
    monkeypatch.setattr(provenance.Stage, "key", staticmethod(str.casefold))
    renamed = pkg.path("ANALYSIS.py")
    pkg.path("analysis.py").rename(renamed)
    renamed.write_bytes(b"edited")
    diff = provenance.diff_from_baseline(pkg)
    assert diff.modified == ["ANALYSIS.py"] and not diff.added and not diff.deleted
    provenance.restore_baseline(pkg)
    assert not provenance.diff_from_baseline(pkg).by_component
    assert "analysis.py" not in history._state(pkg)
    assert [p.read_bytes() for p in pkg.root.iterdir() if p.name.casefold() == "analysis.py"] == [b"original"]


def test_directory_blocker(baseline):
    pkg = baseline
    path = pkg.path("analysis.py")
    path.unlink()
    path.mkdir()
    private = path / "paper.pdf"
    private.write_bytes(b"preserve")
    assert not provenance.diff_from_baseline(pkg).can_restore_baseline
    refused(pkg, "baseline_corrupt")
    assert private.read_bytes() == b"preserve"
    private.unlink()
    provenance.restore_baseline(pkg)
    assert path.read_bytes() == b"original"


def test_oversized_edit_is_hash_only(baseline, monkeypatch):
    pkg = baseline
    monkeypatch.setattr(history, "MAX_BLOB_BYTES", 4096)
    data = b"x" * 4097
    pkg.path("analysis.py").write_bytes(data)
    provenance.restore_baseline(pkg)
    change, = history.read_events(pkg).events[-1].files
    assert change.before_sha256 == history._digest(data) and change.before_blob is None
    assert history.read_blob(pkg, change.before_sha256) is None
