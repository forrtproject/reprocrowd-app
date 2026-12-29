"""All checks of a paper work from its one extraction."""
import json
from datetime import datetime, timedelta, timezone
from threading import Event, Thread

import pytest

from reprocrowd import Workspace, automation, cli, extraction_archive, extraction_stage, jobs, papers, report, shared_extraction
from reprocrowd.curation import Curation
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from reprocrowd.schemas.automation import AutomationState
from reprocrowd.schemas.jobs import Job
from test_automation import post, settle
from test_extraction_stage import calls
from test_papers import FIXTURES, add_inputs, cell, client, configure_track_a, py, rc, sandboxed, spec, target, unmasked, writes  # noqa: F401

A, B, EXT = "study-original-code", "study-recreation", "study-extraction"


@pytest.fixture
def study(client, tmp_path):  # noqa: F811
    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    ws.add_paper_input(root, FIXTURES / "data.csv")
    return ws, root


def url(pid):
    return f"/v1/packages/{pid}"


def shared(client, pid):  # noqa: F811
    r = client.get(url(pid) + "/extraction/shared")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_check_lists_the_papers_targets_and_refuses_to_change_them(client, study):  # noqa: F811
    ws, root = study
    assert shared(client, A) == {"extraction": EXT, "use": "unused", "rerun": False, "target_count": 0, "used_by": []}
    ws.extract_paper(root)
    for pid in (A, B):
        assert shared(client, pid)["use"] == "unused" and shared(client, pid)["target_count"] == 3
        for path in ("/targets", "/targets/T001", "/targets/runs", "/targets/runs/run1", "/targets/verbatim", "/same-results", "/main-claims", "/extraction"):
            assert client.get(url(pid) + path).json() == client.get(url(EXT) + path).json()
        assert [t.id for t in ws.package(pid).targets()] == ["T001", "T002", "T003"]
        assert not ws.package(pid)._pkg.path("extraction_snapshot.json").exists()  # reading takes nothing
        cited = {"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}
        for method, path, body in (
            ("POST", "/targets", target("1")), ("PATCH", "/targets/T001", {"disabled": True}), ("DELETE", "/targets/runs/run1", None),
            ("POST", "/targets/runs", {"extraction": "ex-scenario-jats"}), ("POST", "/targets:import", {"items": [target("1") | {"external_id": "x"}]}),
            ("POST", "/same-results", {}), ("POST", "/same-results/decisions", {"action": "same", "members": ["T001", "T002"]}),
            ("POST", "/main-claims", {}), ("POST", "/main-claims/items", {"quotes": [cited]}), ("POST", "/extraction", {}),
            ("POST", "/automation", {"action": "start", "mode": "extraction"}),
            ("POST", "/extraction/snapshots:apply", {"source_package": EXT, "number": 1}),
        ):
            r = client.request(method, url(pid) + path, json=body)
            assert r.status_code in (404, 409), (path, r.text)
            if r.status_code == 409:
                assert r.json()["code"] == "extraction_shared" and r.json()["extraction"] == EXT, (path, r.text)
        assert calls(url(pid)) == [] and shared(client, pid)["use"] == "unused"


def test_a_check_takes_the_extraction_when_it_builds_on_it(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    assert shared(client, EXT) == {"extraction": EXT, "use": None, "rerun": False, "target_count": 3, "used_by": []}
    action = {"kind": "analysis", "summary": "Compare", "produces": ["T001"], "unreferenced": True, "note": "by hand"}
    assert client.post(url(B) + "/actions", json=action).status_code == 201
    assert shared(client, B)["use"] == "current" and shared(client, A)["use"] == "unused"
    assert shared(client, EXT)["used_by"] == ["recreation"]
    ref = ws.package(B).snapshot_ref()
    assert ref.snapshot_number == 1 and ref.snapshot_sha256 == ws.paper_extraction(root).sha256
    assert client.post(url(A) + "/targets:freeze").status_code == 200
    assert shared(client, EXT)["used_by"] == ["computational", "recreation"]
    assert ws.package(A).snapshot_ref().snapshot_number == 1  # the same one

    # a change makes both out of date; nothing more is built on the old targets
    before = Registry().get(B).path("targets.json").read_bytes()
    assert client.patch(url(EXT) + "/targets/T001", params={"breaking": True}, json={"disabled": True}).status_code == 200
    assert shared(client, EXT)["used_by"] == [] and shared(client, A)["use"] == shared(client, B)["use"] == "outdated"
    for r in (client.post(url(B) + "/actions", json=action), client.put(url(B) + "/script", json={"template": "snakemake"}),
              client.post(url(B) + "/jobs", json={"type": "run"}), client.post(url(A) + "/targets:freeze")):
        assert r.status_code == 409 and r.json()["code"] == "extraction_outdated", r.text
    assert Registry().get(B).path("targets.json").read_bytes() == before
    # undone: what was made still holds
    assert client.patch(url(EXT) + "/targets/T001", json={"disabled": False}).status_code == 200
    assert shared(client, A)["use"] == shared(client, B)["use"] == "current"
    # changed for good
    assert client.patch(url(EXT) + "/targets/T001", params={"breaking": True}, json={"disabled": True}).status_code == 200
    assert client.post(url(B) + "/extraction:use").json()["snapshot_number"] == 2
    assert client.post(url(B) + "/extraction:use").json() is None
    assert [t.id for t in ws.package(B).targets()] == ["T002", "T003"] and len(ws.package(B).actions()) == 1
    assert shared(client, EXT)["used_by"] == ["recreation"] and shared(client, A)["use"] == "outdated"


def test_a_change_to_an_extraction_in_use_has_to_be_meant(client, study, rc, capsys):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    ext = ws.package(EXT)
    assert client.patch(url(EXT) + "/targets/T003", json={"disabled": True}).status_code == 200  # no check uses it yet
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    cited = {"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}
    before, made = ws.paper_extraction(root).sha256, calls(url(EXT))
    for method, path, body in (
        ("POST", "/targets", target("1")), ("PATCH", "/targets/T001", {"disabled": True}), ("DELETE", "/targets/T001", None),
        ("DELETE", "/targets/T003/edit", None), ("POST", "/targets/runs", {"extraction": "ex-scenario-jats"}),
        ("PATCH", "/targets/runs/run1", {"disabled": True}), ("DELETE", "/targets/runs/run1", None),
        ("POST", "/targets:import", {"items": [target("1") | {"external_id": "x"}]}), ("PATCH", "/target-bundles/B001", {"kind": "x"}),
        ("POST", "/same-results", {}), ("POST", "/same-results/decisions", {"action": "same", "members": ["T001", "T002"]}),
        ("POST", "/main-claims", {}), ("POST", "/main-claims/items", {"quotes": [cited]}), ("PUT", "/main-claims/items/C1", {"quotes": [cited]}),
        ("POST", "/main-claims/items/C1/remove", None), ("POST", "/main-claims/items/C1/restore", None), ("POST", "/extraction", {}),
        ("POST", "/automation", {"action": "start", "mode": "extraction"}), ("POST", "/extraction:import", {"zip_path": "x.zip"}),
        ("POST", "/extraction/snapshots:apply", {"source_package": EXT, "number": 1, "overwrite": True}),
    ):
        r = client.request(method, url(EXT) + path, json=body)
        assert r.status_code == 409 and r.json()["code"] == "extraction_in_use", (method, path, r.text)
        assert r.json()["used_by"] == ["recreation"] and "Recreation check uses" in r.json()["detail"]
    r = client.post("/v1/papers/extraction", params={"path": str(root)}, json={})
    assert r.status_code == 409 and r.json()["code"] == "extraction_in_use"
    for change in (lambda: ext.add_target(**target("1")), lambda: ext.edit_target("T001", disabled=True), lambda: ext.extract(),
                   lambda: ext.find_main_claims(), lambda: ext.automate(mode="extraction"), lambda: ws.extract_paper(root)):
        with pytest.raises(ApiError) as e:
            change()
        assert e.value.code == "extraction_in_use"
    assert ws.paper_extraction(root).sha256 == before and calls(url(EXT)) == made and shared(client, B)["use"] == "current"
    # what changes nothing in it stays free, and so does the check's own work
    assert client.post(url(EXT) + "/extraction/snapshots").status_code == 200
    assert client.post(url(EXT) + "/targets/runs:preview", json={"extraction": "ex-scenario-jats"}).status_code == 200
    assert client.post(url(B) + "/targets:freeze").status_code == 200

    refused = rc("target", "edit", EXT, "T001", "--disable")
    assert refused.exit_code == 1 and "extraction_in_use" in refused.output
    with pytest.raises(cli.ProblemExit):
        cli._check_response(r)
    assert "--breaking" in capsys.readouterr().err
    assert shared(client, B)["use"] == "current"
    assert rc("target", "edit", EXT, "T001", "--disable", "--breaking").exit_code == 0
    assert shared(client, B)["use"] == "outdated"
    assert rc("target", "edit", EXT, "T001", "--enable").exit_code == 0  # nothing left to put out of date; this undoes it
    assert shared(client, B)["use"] == "current"
    ext.edit_target("T001", breaking=True, disabled=True)
    assert shared(client, B)["use"] == "outdated"


def test_running_a_paper_keeps_an_extraction_that_checks_use(client, study, rc):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    made = calls(url(EXT))
    [result] = json.loads(rc("paper", "run", str(root), "--check", "extraction").stdout)
    assert result["extraction"]["status"] == "current"
    assert ws.run_paper(root, checks=["extraction"])["extraction"]["status"] == "current"
    assert calls(url(EXT)) == made and shared(client, B)["use"] == "current"


def test_changing_the_extraction_puts_a_finished_check_out_of_date(client, tmp_path, study, sandboxed, rc):  # noqa: F811
    ws, root = study
    path, pkg = configure_track_a(client, A, tmp_path)
    post(client, path, action="start", allow_execution=True)
    assert settle(client, path)["status"] == "completed"
    paper = ws.paper(root)
    assert paper.packages["original_code"].current and paper.checks["computational"].status == "completed"
    result = pkg.path("verdict.json").read_bytes()
    [t] = ws.package(EXT).targets()
    assert client.patch(url(EXT) + f"/targets/{t.id}", params={"breaking": True}, json={"description": "Mean reaction time"}).status_code == 200
    paper = ws.paper(root)
    assert not paper.packages["original_code"].current and paper.checks["computational"].status == "stale"
    assert "extraction changed" in paper.checks["computational"].detail
    assert pkg.path("verdict.json").read_bytes() == result  # kept, but not shared as if it still held
    with pytest.raises(ApiError) as e:
        report.write_archive(pkg)
    assert e.value.code == "extraction_outdated"
    assert json.loads(rc("extraction", "shared", A).stdout)["use"] == "outdated"
    assert rc("extraction", "use", A).exit_code == 0
    assert ws.paper(root).checks["computational"].status == "stale"  # until it ran again
    assert shared(client, A)["use"] == "current" and shared(client, A)["rerun"]
    post(client, path, action="start", allow_execution=True)
    ended = settle(client, path)
    assert ended["status"] in ("completed", "paused")
    assert ws.package(A).targets()[0].description == "Mean reaction time"
    assert shared(client, A)["rerun"] == (ended["status"] != "completed"), ended


def test_a_stopped_check_says_that_its_extraction_changed(client, study, unmasked):  # noqa: F811
    ws, root = study
    post(client, url(B), action="start")
    assert settle(client, url(B))["problem"]["code"] == "execution_consent_required"
    ws.select_checks(root, ["recreation"])
    assert ws.paper(root).checks["recreation"].status == "paused"
    edit = url(EXT) + "/targets/T003"
    assert client.patch(edit, params={"breaking": True}, json={"disabled": True}).status_code == 200
    check = ws.paper(root).checks["recreation"]
    assert check.status == "stale" and check.detail == shared_extraction.CHANGED
    assert client.patch(edit, json={"disabled": False}).status_code == 200
    assert ws.paper(root).checks["recreation"].status == "paused"


@pytest.mark.parametrize(("pid", "check"), [(A, "computational"), (B, "recreation")])
def test_an_outdated_check_leaves_no_failure_standing(client, study, pid, check):  # noqa: F811
    """Its stages, its row on the paper's page and Home agree: what failed with the earlier extraction is history."""
    ws, root = study
    ws.extract_paper(root)
    ws.select_checks(root, ["computational", "recreation"])
    assert client.post(url(pid) + "/targets:freeze").status_code == 200
    pkg = Registry().get(pid)

    def fail(name):
        at = datetime.now(timezone.utc)
        pkg.path(f"jobs/{name}").mkdir(parents=True)
        jobs.save(pkg, Job(id=name, type="run", status="failed", argv=["x"], created_at=at, finished_at=at + timedelta(seconds=1),
                           stdout=f"jobs/{name}/stdout.log", stderr=f"jobs/{name}/stderr.log", events_format="text"))
        state = AutomationState(mode="full", status="failed", stage="run", track=pkg.load().reprocrowd.track, started_at=at, updated_at=at)
        pkg.path("jobs/automation.json").write_text(state.model_dump_json())

    def seen():
        states = {s.stage: s.state for s in ws.package(pid).stages()}
        a = next(p for p in client.get("/v1/packages").json() if p["id"] == pid)["activity"]
        assert a["last_run"]["status"] == a["automation_status"] == "failed"  # recorded all the same
        assert a["last_run"]["outdated"] == a["last_job"]["outdated"] == a["automation_outdated"]
        assert states["run"] == ("outdated" if a["last_run"]["outdated"] else "failed")
        return ws.paper(root).checks[check].status, a["outdated"], a["last_run"]["outdated"]

    fail("job-1")
    assert seen() == ("failed", False, False)
    edit = url(EXT) + "/targets/T003"
    assert client.patch(edit, params={"breaking": True}, json={"disabled": True}).status_code == 200
    assert seen() == ("stale", True, True)
    assert client.patch(edit, json={"disabled": False}).status_code == 200  # undone: it is a failure of the current one again
    assert seen() == ("failed", False, False)
    assert client.patch(edit, params={"breaking": True}, json={"disabled": True}).status_code == 200
    # Taking the change doesn't bring the old failure back
    assert client.post(url(pid) + "/extraction:use").status_code == 200
    assert seen() == ("stale", True, True)
    ref = extraction_stage.snapshot_ref(pkg)
    assert pkg.path("jobs/job-1.json").is_file() and jobs.load(pkg, "job-1").created_at < ref.applied_at
    # but one with the new extraction counts
    fail("job-2")
    assert seen() == ("failed", True, False)


def test_reviewed_targets_go_into_the_check_without_a_warning(client, study, unmasked):  # noqa: F811
    ws, root = study
    post(client, url(B), action="start", mode="review_targets")
    assert settle(client, url(B))["problem"]["code"] == "targets_review"
    assert "targets" in calls(url(EXT)) and calls(url(B)) == []
    assert shared(client, B)["use"] == "current" and shared(client, EXT)["used_by"] == []  # nothing is built on them yet
    ws.select_checks(root, ["recreation"])
    assert client.patch(url(EXT) + "/targets/T003", json={"disabled": True}).status_code == 200
    assert ws.paper(root).checks["recreation"].status == "paused"  # it goes on with the reviewed ones
    post(client, url(B), action="resume")
    assert settle(client, url(B))["problem"]["code"] == "execution_consent_required"
    assert [t.id for t in ws.package(B).targets()] == ["T001", "T002"] and shared(client, EXT)["used_by"] == ["recreation"]


def test_both_checks_started_at_once_extract_once(client, study, unmasked):  # noqa: F811
    ws, root = study
    for pid in (A, B):
        post(client, url(pid), action="start", mode="review_targets")
    for pid in (A, B):
        assert settle(client, url(pid))["problem"]["code"] == "targets_review"
    assert calls(url(EXT)).count("targets") == 1 and not set(calls(url(A)) + calls(url(B)))
    assert ws.package(A).snapshot_ref().snapshot_sha256 == ws.package(B).snapshot_ref().snapshot_sha256


def test_a_running_extraction_is_waited_for_and_can_be_cancelled(study):
    ws, root = study
    source, pkg = Registry().get(EXT), Registry().get(B)
    from reprocrowd import locks

    slot = locks.hold(locks.automation_slot(source.root))
    stop, failed = Event(), []

    def wait():
        try:
            shared_extraction.ensure(pkg, extraction_stage.Options(), extraction_stage.Asking(cancel=stop))
        except ApiError as e:
            failed.append(e.code)

    t = Thread(target=wait)
    t.start()
    stop.set()
    t.join(10)
    slot.release()
    assert failed == ["llm_call_cancelled"] and Curation(source, "targets").load().llm_runs == []


def test_targets_from_before_the_extraction_was_shared_become_the_papers(client, study):  # noqa: F811
    ws, root = study
    path = root / "paper.json"
    v2 = path.read_text()
    path.write_text(json.dumps({k: v for k, v in json.loads(v2).items() if k != "extraction"} | {"schema_version": "1"}))
    assert shared(client, B) == {"extraction": None, "use": "own", "rerun": False, "target_count": 0, "used_by": []}
    ws.package(B).extract()
    ws.package(B).edit_target("T001", description="Checked by hand")
    path.write_text(v2)
    assert shared(client, B)["use"] == "own" and ws.package(B).targets()[0].description == "Checked by hand"
    assert ws.paper(root).checks["recreation"].status != "stale"
    # whichever check goes on first hands them over
    assert client.post(url(A) + "/extraction:use").json()["snapshot_number"] == 1
    assert {shared(client, pid)["use"] for pid in (A, B)} == {"current"}
    assert ws.paper_extraction(root).targets[0].description == "Checked by hand"


def test_the_text_of_a_check_reaches_the_extraction(client, tmp_path, unmasked):  # noqa: F811
    ws = Workspace()
    ws.create_paper(tmp_path / "study")
    check = ws.package(B)
    check.parse_fulltext(check.add_fulltext(FIXTURES / "scenario.jats.xml").name)
    check.add_input(FIXTURES / "data.csv")
    check.automate(mode="review_targets")
    assert check.wait_for_automation(30).problem.code == "targets_review"
    assert ws.package(EXT).targets() == check.targets() and check.snapshot_ref()


def test_an_extraction_zip_is_not_imported_into_a_check(study, monkeypatch, tmp_path):
    ws, root = study
    monkeypatch.setattr(extraction_archive, "_read_and_validate_zip", lambda path: (None,) * 7)
    with pytest.raises(ApiError) as e:
        extraction_archive.import_into(Registry().get(A), tmp_path / "x.zip")
    assert e.value.code == "extraction_shared"
    assert papers.extraction_for(Registry().get(EXT)) is None


def test_a_text_edited_by_hand_puts_the_checks_out_of_date(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    source = Registry().get(EXT)
    text = source.path(source.load().get("ex-scenario-jats").path)
    as_recorded = text.read_bytes()
    text.write_bytes(as_recorded + b" ")
    assert shared(client, B)["use"] == "outdated"
    r = client.post(url(B) + "/extraction:use")
    assert r.status_code == 409 and r.json()["code"] == "extraction_changed", r.text
    text.write_bytes(as_recorded)
    assert shared(client, B)["use"] == "current"


def test_results_do_not_count_while_the_extraction_cannot_be_read(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    Registry().get(EXT).path("targets.json").write_text("{")
    assert "can't be read" in papers._outdated(Registry().get(B))


def test_missing_unregistered_or_corrupt_extraction_is_unavailable(client, tmp_path, study, sandboxed):  # noqa: F811
    ws, root = study
    path, pkg = configure_track_a(client, A, tmp_path)
    post(client, path, action="start", allow_execution=True)
    assert settle(client, path)["status"] == "completed"
    report.write_archive(pkg)
    assert ws.paper(root).checks["computational"].status == "completed"
    ext_pkg = Registry().get(EXT)
    [t] = ws.package(EXT).targets()

    # 1. Unregister the extraction package (files remain on disk).
    Registry().remove(EXT)
    try:
        assert shared(client, A) == {"extraction": None, "use": "unavailable", "rerun": False, "target_count": 0, "used_by": []}
        assert shared(client, B)["use"] == "unavailable"
        r = client.patch(url(A) + f"/targets/{t.id}", json={"description": "Edited"})
        assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", r.text
        r = client.post(url(A) + "/extraction:use")
        assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", r.text
        r = client.put(url(A) + "/archive")
        assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", r.text
        for archive_url in (url(A) + "/archive/status", url(A) + "/archive"):
            r = client.get(archive_url)
            assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", (archive_url, r.text)
        paper = ws.paper(root)
        assert not paper.packages["original_code"].current
        assert paper.checks["computational"].status == "stale"
        assert paper.checks["recreation"].status == "stale"
    finally:
        Registry().create(ext_pkg.root, None, adopt=True, pid=EXT)

    # Re-registering restores the check (current again if extraction content is unchanged).
    assert shared(client, A)["use"] == "current"
    # Edit extraction while registered, unregister, verify re-registering restores "outdated".
    assert client.patch(url(EXT) + f"/targets/{t.id}", params={"breaking": True}, json={"description": "Changed"}).status_code == 200
    assert shared(client, A)["use"] == "outdated"
    Registry().remove(EXT)
    assert shared(client, A)["use"] == "unavailable"
    Registry().create(ext_pkg.root, None, adopt=True, pid=EXT)
    assert shared(client, A)["use"] == "outdated"

    # 2. Corrupt the extraction package's manifest.
    manifest_path = ext_pkg.path("datapackage.json")
    original_manifest = manifest_path.read_bytes()
    manifest_path.write_text("{corrupt", encoding="utf-8")
    try:
        assert shared(client, A)["use"] == "unavailable"
        r = client.patch(url(A) + f"/targets/{t.id}", json={"description": "Edited"})
        assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", r.text
        r = client.put(url(A) + "/archive")
        assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", r.text
        for archive_url in (url(A) + "/archive/status", url(A) + "/archive"):
            r = client.get(archive_url)
            assert r.status_code == 409 and r.json()["code"] == "extraction_unavailable", (archive_url, r.text)
        paper = ws.paper(root)
        assert not paper.packages["original_code"].current
        assert paper.checks["computational"].status == "stale"
    finally:
        manifest_path.write_bytes(original_manifest)
    assert shared(client, A)["use"] == "outdated"

    # 3. Genuine standalone package and v1 folder stay "own".
    standalone_dir = tmp_path / "standalone"
    standalone = ws.create(standalone_dir, track="recreation")
    assert shared(client, standalone.id)["use"] == "own"
    v1_path = root / "paper.json"
    v2_text = v1_path.read_text(encoding="utf-8")
    v1_data = {k: v for k, v in json.loads(v2_text).items() if k != "extraction"} | {"schema_version": "1"}
    v1_path.write_text(json.dumps(v1_data), encoding="utf-8")
    try:
        assert shared(client, A)["use"] == "own"
        assert shared(client, B)["use"] == "own"
    finally:
        v1_path.write_text(v2_text, encoding="utf-8")


def test_archive_download_and_status_refuse_outdated_extraction_and_changed_ai_settings(client, tmp_path, study, sandboxed, monkeypatch):  # noqa: F811
    from reprocrowd.config import settings

    ws, root = study
    ws.extract_paper(root)
    path, pkg = configure_track_a(client, A, tmp_path)
    post(client, path, action="start", allow_execution=True)
    assert settle(client, path)["status"] == "completed"
    assert client.put(url(A) + "/archive").status_code in (200, 201)
    assert client.get(url(A) + "/archive/status").status_code == 200
    assert client.get(url(A) + "/archive").status_code == 200

    t = ws.package(EXT).targets()[0]
    orig_desc = t.description
    assert client.patch(url(EXT) + f"/targets/{t.id}", params={"breaking": True}, json={"description": "Different description"}).status_code == 200
    for archive_url in (url(A) + "/archive/status", url(A) + "/archive"):
        r = client.get(archive_url)
        assert r.status_code == 409 and r.json()["code"] == "extraction_outdated", (archive_url, r.text)

    # Restore extraction -> archive status and download succeed again.
    assert client.patch(url(EXT) + f"/targets/{t.id}", json={"description": orig_desc}).status_code == 200
    assert client.get(url(A) + "/archive/status").status_code == 200
    assert client.get(url(A) + "/archive").status_code == 200

    # Change AI settings -> archive status and download refuse with ai_settings_changed.
    from test_automation import new_package

    rec_url = new_package(client, tmp_path / "rec_ai")
    post(client, rec_url, action="start", allow_execution=True)
    assert settle(client, rec_url)["status"] == "completed"
    assert client.put(rec_url + "/archive").status_code in (200, 201)
    assert client.get(rec_url + "/archive/status").status_code == 200
    assert client.get(rec_url + "/archive").status_code == 200
    cfg = settings()
    monkeypatch.setitem(cfg.llm_profiles, "other", cfg.llm_profiles[cfg.llm_default_profile].model_copy(update={"model": "other-1"}))
    r = client.patch(rec_url + "/ai-settings", params={"breaking": True}, json={"tasks": {"extraction": {"profile": "other"}}})
    assert r.status_code == 200, r.text
    for archive_url in (rec_url + "/archive/status", rec_url + "/archive"):
        r = client.get(archive_url)
        assert r.status_code == 409 and r.json()["code"] == "ai_settings_changed", (archive_url, r.text)


def test_an_extraction_pass_of_a_check_is_not_resumed(study):
    pkg, stamp = Registry().get(B), automation.now()
    automation._save(pkg, automation.AutomationState(mode="extraction", status="cancelled", stage="targets", started_at=stamp, updated_at=stamp))
    with pytest.raises(ApiError) as e:
        automation.submit(pkg, automation.AutomationRequest(action="resume"))
    assert e.value.code == "extraction_shared"


def test_a_change_that_is_meant_stays_so_after_the_question_to_run(monkeypatch):
    sent = []
    stamp = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr(
        cli, "call",
        lambda method, path, body=None, params=None: sent.append((body["action"], params)) or {"started_at": stamp, "updated_at": stamp},
    )
    monkeypatch.setattr(cli, "_auto_wait", lambda pkg, state, stop=None: state)
    answers = iter([True, False])
    monkeypatch.setattr(cli, "_consent_asked", lambda state: next(answers))
    cli._auto_drive("p", {"action": "start"}, breaking=True)
    assert [a for a, _ in sent] == ["start", "resume"] and sent[0][1] == sent[1][1] == cli._meant(True)


def test_shared_extraction_converges_with_renamed_fulltext_and_recovers_missing_ref(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    ext = ws.package(EXT)._pkg
    chk = ws.package(B)._pkg
    # Pre-seed the check with the same fulltext bytes under a different resource name.
    from reprocrowd.package import atomic_write

    src_ft = ext.load().by_kind("fulltext")[0]
    dst_rel = "fulltext/ft-existing-copy.xml"
    with chk.edit() as m:
        atomic_write(chk.path(dst_rel), ext.path(src_ft.path).read_bytes())
        chk.put(m, chk.describe("ft-existing-copy", dst_rel, type=src_ft.type, format=src_ft.format,
                                mediatype=src_ft.mediatype, meta=src_ft.reprocrowd.model_copy()))
    ref = shared_extraction.use(chk, update=True)
    assert ref is not None
    assert shared_extraction.state(chk) == "current"
    assert shared_extraction.use(chk, update=True) is None

    # Simulate interruption after saving targets and before writing extraction_snapshot.json.
    chk.path(extraction_stage.SNAPSHOT_REF_FILE).unlink()
    recovered = shared_extraction.use(chk, update=True)
    assert recovered is not None
    assert extraction_stage.snapshot_ref(chk) is not None


def test_invalid_script_does_not_take_shared_extraction(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    check = Registry().get(B)
    before = check.manifest_bytes(), check.path("targets.json").read_bytes()
    response = client.put(url(B) + "/script", json={})
    assert response.status_code == 422 and response.json()["code"] == "request_invalid"
    assert (check.manifest_bytes(), check.path("targets.json").read_bytes()) == before
    assert shared(client, B)["use"] == "unused" and ws.package(B).snapshot_ref() is None
