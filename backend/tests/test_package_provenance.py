"""Offline workflow attribution, including effects of requests that regenerate HTML."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import jsonschema
import pytest
import respx
from pydantic import ValidationError
from typer.testing import CliRunner

from reprocrowd import Workspace, automation, cli, history, package_provenance as provenance
from reprocrowd.package import Registry
from reprocrowd.schemas.export import json_schema_text
from test_api import mock_openalex
from test_automation import client, new_package, post, settle
from test_computational_automation import package


def test_recreation_consent_clients_and_edits(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    pkg = Registry().get("pkg")
    handle = Workspace().package("pkg")
    fresh = handle.provenance()
    assert fresh.mode == "custom" and fresh.components["inputs"].status == "custom"
    assert fresh.components["extraction"].status == "not_run"
    post(client, url, action="start", template="snakemake")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    paused = handle.provenance()
    assert paused.mode == "pure_ai" and paused.baseline and paused.components["run"].status == "pure_ai"  # attempts.json
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    handle.job(handle.jobs()[0].id)
    handle.discard_automation()
    state = handle.provenance()
    assert state.mode == "pure_ai" and not state.can_restore_baseline
    assert {c.status for c in state.components.values()} == {"pure_ai"}
    base = state.baseline
    assert base.id != paused.baseline.id and base.automation_id == paused.baseline.automation_id
    event = handle.history(since_seq=base.event_seq - 1).events[0]
    assert (event.action, event.actor, event.automation_id) == ("baseline_captured", "automation", base.automation_id)
    assert {"Snakefile", "targets.json", "comparison.json", "outputs/results.json", "report.html"} <= {f.path for f in base.files}
    for f in base.files:
        assert history.read_blob(pkg, f.blob) == pkg.path(f.path).read_bytes()
    assert base.input_hashes and all(history.read_blob(pkg, h) is None for h in base.input_hashes.values())
    result = client.get(url + "/provenance").json()
    assert result == state.model_dump(mode="json")
    monkeypatch.setattr(cli, "call", lambda method, path: client.request(method, "/v1" + path).json())
    runner = CliRunner()
    assert json.loads(runner.invoke(cli.app, ["provenance", "pkg", "--json"]).stdout) == result
    assert base.id in runner.invoke(cli.app, ["provenance", "pkg"]).stdout

    with respx.mock:
        mock_openalex()
        assert client.put(url + "/metadata", json={"identifier": "10.1371/journal.pbio.1002106"}).is_success
    assert client.put(url + "/report", json={}).is_success
    comparison = pkg.path("comparison.json").read_bytes()
    for path in ("/interpretation", "/archive"):
        response = client.put(url + path, json={})
        assert response.is_success, response.text
        assert handle.provenance().mode == "pure_ai"
    assert pkg.path("comparison.json").read_bytes() == comparison
    assert client.post(url + ":sync").is_success
    assert handle.provenance().mode == "pure_ai"
    assert client.patch(url + "/targets/T003", json={}).is_success
    assert handle.provenance().mode == "pure_ai"
    response = client.patch(url + "/targets/T003", json={"disabled": True}, headers={"Content-Type": "application/merge-patch+json"})
    assert response.is_success
    edited = handle.provenance()
    assert edited.mode == "edited_ai" and edited.can_restore_baseline and edited.baseline == base
    assert edited.reasons == ["changed_by_person"]
    assert edited.components["extraction"].changed_files == ["targets.json"]
    assert {k for k, c in edited.components.items() if c.status == "edited_ai"} == {"extraction"}


@pytest.mark.parametrize("source,product", [
    ({"syntax.sps": "DESCRIPTIVES VARIABLES=x."}, "ports/model.py"),
    ({"broken.py": "import csv; row = next(csv.DictReader(open('data.csv')))\nvalue = row['y']\n"
                   "open('result.csv', 'w').write('n\\n' + value)\n"}, "repairs.json"),
])
def test_original_code(client, tmp_path, source, product):
    url, pkg = package(client, tmp_path, source | {"data.csv": "x\n512.4\n"}, paper=True)
    post(client, url, action="start", allow_execution=True)
    result = settle(client, url)
    assert result["status"] == "completed", result
    state = provenance.get(pkg)
    assert state.mode == "pure_ai"
    assert {product, "original_code.json", "outputs/results.json", "verdict.json", "report.html"} <= {f.path for f in state.baseline.files}
    verdict = pkg.path("verdict.json").read_bytes()
    body = {"expected": client.get(url + "/verdict").json(), "reviewed_by": "Reviewer"}
    response = client.put(url + "/verdict/review", json=body)
    assert response.is_success, response.text
    if product == "repairs.json":
        response = client.put(url + "/descriptive", json={})
        assert response.is_success, response.text
    assert provenance.get(pkg).mode == "pure_ai"
    assert pkg.path("verdict.json").read_bytes() == verdict


@pytest.fixture
def baseline(client, tmp_path):
    new_package(client, tmp_path)
    pkg = Registry().get("pkg")
    provenance.begin_auto(pkg, full=True, resumes=False)
    pkg.path("Snakefile").write_bytes(b"print(1)")
    pkg.path("paper.PDF").write_bytes(b"private")
    provenance.capture_baseline(pkg)
    assert history.read_blob(pkg, history._digest(b"private")) is None
    return pkg


def test_start_waiting_for_package_allows_cancel(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path, paper=False)
    pkg = Registry().get("pkg")
    waiting = Event()
    locked = pkg.locked

    def observe_lock():
        waiting.set()
        return locked()

    monkeypatch.setattr(pkg, "locked", observe_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with locked():
            start = pool.submit(automation.submit, pkg, automation.AutomationRequest(action="start"))
            assert waiting.wait(5)
            # Fail without hanging if start already holds the lock cancel needs.
            assert not automation._lock.locked()
            assert automation.cancel(pkg) is None
        assert start.result().status == "running"
    assert settle(client, url)["status"] == "paused"


def test_component_shape(baseline):
    schema = json.loads(json_schema_text("package-provenance"))
    state = provenance.get(baseline)
    valid = state.model_dump(mode="json")
    jsonschema.validate(valid, schema)
    parts = valid["components"]
    for invalid in ({}, {k: v for k, v in parts.items() if k != "code"},
                    parts | {"extra": parts["run"]}, parts | {"code": parts["run"]}):
        data = valid | {"components": invalid}
        with pytest.raises(ValidationError):
            provenance.PackageProvenance.model_validate(data)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(data, schema)


def test_noop_setup_writes(client, baseline):
    url = "/v1/packages/pkg"
    manifest = baseline.load()
    fulltext = url + "/fulltexts/ft-scenario-jats"
    assert client.patch(fulltext, json={}).is_success
    assert provenance.get(baseline).mode == "pure_ai"
    assert client.patch(url + "/inputs/" + manifest.by_kind("input")[0].name, json={}).is_success
    extraction = manifest.by_kind("extraction")[0]
    assert client.put(url + "/extractions/" + extraction.name, json={"method": "parse", "fulltext": "ft-scenario-jats"}).is_success
    assert provenance.get(baseline).mode == "pure_ai"
    assert client.patch(fulltext, json={"document_role": "supplement"}).is_success
    assert provenance.get(baseline).components["inputs"].reasons == ["inputs_changed"]


def test_manual_and_review(client, tmp_path):
    url = new_package(client, tmp_path)
    handle = Workspace().package("pkg")
    handle.add_target(type="number", description="Count", expected="1", unreferenced=True, note="manual")
    assert handle.provenance().components["extraction"].status == "custom"
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    assert handle.provenance().mode == "custom"


def test_external_edit_and_guard(baseline):
    pkg = baseline
    guard = history.Guard(pkg)
    pkg.path("Snakefile").write_bytes(b"print(2)")
    state = provenance.get(pkg)
    assert state.reasons == ["changed_outside_app"] and state.can_restore_baseline
    assert state.components["code"].changed_files == ["Snakefile"]
    assert state.components["code"].status == "edited_ai"
    assert state.components["extraction"].status == "pure_ai"
    pkg.path("Snakefile").write_bytes(b"print(1)")
    for _ in range(2):
        provenance.record_person_change(pkg, ["run", "code"], "rerun_by_person", event_id="e")
    updated = provenance.get(pkg)
    assert updated.edited_at == state.edited_at and updated.components["run"].event_ids == ["e"]
    assert not updated.components["code"].changed_files
    assert updated.components["code"].reasons == ["changed_outside_app", "rerun_by_person"]
    assert not guard.changed(pkg)
    pkg.path(provenance.FILE).write_bytes(b"forged")
    assert guard.quarantine_if_changed(pkg, "test")
    assert not pkg.path(provenance.FILE).exists()
    assert next(pkg.path("jobs/test/rejected").glob("*/provenance.json")).read_bytes() == b"forged"


def test_restored_input_clears_persisted_drift(baseline):
    pkg = baseline
    path = next(iter(provenance.get(pkg).baseline.input_hashes))
    original = pkg.path(path).read_bytes()
    pkg.path(path).write_bytes(b"edited")
    state = provenance.get(pkg)
    assert state.restore_blockers == [f"Input changed: {path}"]
    assert not state.can_restore_baseline
    # A previously saved inspection can contain transient blockers.
    provenance._save(pkg, state)
    pkg.path(path).write_bytes(original)
    restored = provenance.get(pkg)
    assert restored.can_restore_baseline and not restored.restore_blockers
    assert restored.components["inputs"].status == "edited_ai"


def test_inputs_and_blobs(baseline):
    pkg = baseline
    base = provenance.get(pkg).baseline
    path = next(iter(base.input_hashes))
    data = pkg.path(path).read_bytes()
    pkg.path(path).unlink()
    state = provenance.get(pkg)
    assert state.components["inputs"].status == "edited_ai" and not state.can_restore_baseline
    assert any(path in b and "missing" in b for b in state.restore_blockers)
    pkg.path(path).write_bytes(b"other")
    assert not provenance.get(pkg).can_restore_baseline
    pkg.path(path).write_bytes(data)
    restored = provenance.get(pkg)
    assert restored.can_restore_baseline and not restored.restore_blockers
    assert not restored.components["inputs"].changed_files
    blob = pkg.path(history._blob(base.files[0].blob))
    blob.write_bytes(b"bad")
    assert not provenance.get(pkg).can_restore_baseline
    blob.unlink()
    assert base.files[0].path in provenance.get(pkg).restore_blockers[0]


def test_oversize(client, tmp_path, monkeypatch):
    new_package(client, tmp_path)
    pkg = Registry().get("pkg")
    provenance.begin_auto(pkg, full=True, resumes=False)
    monkeypatch.setattr(history, "MAX_BLOB_BYTES", 1024)
    pkg.path("Snakefile").write_bytes(b"x" * 1025)
    provenance.capture_baseline(pkg)
    provenance.begin_auto(pkg, full=False, resumes=False)
    state = provenance.get(pkg)
    assert state.reasons == ["review_requested"] and not state.can_restore_baseline
    assert "Snakefile" in state.restore_blockers[0]
    assert not pkg.path(history._blob(history._digest(b"x" * 1025))).exists()


@pytest.mark.parametrize("kind", ["codegen", "run"])
def test_manual_job(client, tmp_path, kind):
    url = new_package(client, tmp_path)
    post(client, url, action="start", template="snakemake", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    handle = Workspace().package("pkg")
    if kind == "run":
        job = handle.run()
    else:
        response = client.post(url + "/jobs", json={"type": kind, "blind": False})
        assert response.is_success, response.text
        job = handle.job(response.json()["id"])
    job.wait(timeout=60)
    state = handle.provenance()
    assert state.mode == "edited_ai"
    assert state.components["extraction"].status == "pure_ai"
    part = state.components["code" if kind == "codegen" else "run"]
    assert part.status == "edited_ai" and part.reasons == ["rerun_by_person"]


def test_new_input_and_library_edit(baseline, tmp_path):
    handle = Workspace().package("pkg")
    handle.add_target(type="number", description="Count", expected="1", unreferenced=True, note="manual")
    state = handle.provenance()
    assert state.components["extraction"].reasons == ["changed_by_person"]
    path = tmp_path / "extra.csv"
    path.write_text("x\n42\n")
    handle.add_input(path)
    state = handle.provenance()
    assert state.components["inputs"].reasons == ["inputs_changed"]
    assert not state.can_restore_baseline and any("extra.csv" in b and "added" in b for b in state.restore_blockers)


def test_paused_script_edit_survives_resume(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", template="snakemake")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    pkg = Registry().get("pkg")
    paused = provenance.get(pkg)
    script = pkg.path("Snakefile")
    edited_text = script.read_text(encoding="utf-8") + "# edited by hand\n"
    script.write_text(edited_text, encoding="utf-8")
    post(client, url, action="resume", allow_execution=True)
    settled = settle(client, url)  # the workflow neither runs nor overwrites code edited by hand
    assert (settled["status"], settled["problem"]["code"]) == ("paused", "script_modified")
    assert script.read_text(encoding="utf-8") == edited_text
    edited = provenance.get(pkg)
    assert edited.baseline == paused.baseline
    assert edited.components["code"].reasons == ["changed_outside_app"]
    assert edited.components["extraction"].status == "pure_ai"


def test_sync_and_rerun(client, baseline):
    pkg = baseline
    base = provenance.get(pkg).baseline
    pkg.path("helper.py").write_bytes(b"pass")
    assert client.post("/v1/packages/pkg:sync").is_success
    pkg.path("helper.py").unlink()
    state = provenance.get(pkg)
    assert state.mode == "edited_ai" and state.components["code"].reasons == ["changed_outside_app"]
    provenance.begin_auto(pkg, full=True, resumes=False)
    provenance.capture_baseline(pkg)
    state = provenance.get(pkg)
    assert state.baseline == base and "rerun_by_person" in state.reasons


def test_case_and_private_files(client, tmp_path, monkeypatch):
    new_package(client, tmp_path, data=False)
    pkg = Registry().get("pkg")
    provenance.begin_auto(pkg, full=True, resumes=False)
    for path in ("INPUTS/Private.py", "FIGURES/one.py", "FULLTEXTS/two.py", "EXTRACTIONS/three.py", "OUTPUTS/Results.JSON"):
        pkg.path(path).parent.mkdir(exist_ok=True)
        pkg.path(path).write_text(path)
    monkeypatch.setattr(provenance.Stage, "key", staticmethod(str.casefold))
    provenance.capture_baseline(pkg)
    base = provenance.get(pkg).baseline
    assert {p.casefold() for p in base.input_hashes} == {"inputs/private.py"}
    assert {f.path.casefold() for f in base.files} == {"targets.json", "actions.json", "outputs/results.json"}
    pkg.path("INPUTS/Private.py").rename(pkg.path("INPUTS/private.py"))
    assert provenance.get(pkg).mode == "pure_ai"


def test_report_settings_and_failed_requests(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", template="snakemake", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    handle = Workspace().package("pkg")
    assert not client.post(url + "/targets", json={}).is_success
    assert client.post(url + "/targets:freeze").is_success
    assert handle.provenance().mode == "pure_ai"
    assert client.put(url + "/report", json={"partial_units": 4}).is_success
    state = handle.provenance()
    assert state.components["report"].reasons == ["changed_by_person"]
    assert state.components["run"].status == "pure_ai"
