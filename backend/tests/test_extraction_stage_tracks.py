"""Offline paper extraction and downstream execution workflows."""
import json
from threading import Event

import pytest

from reprocrowd import Workspace, automation, extraction_stage, paper_export, papers, passages, report
from reprocrowd.errors import ApiError, conflict
from reprocrowd.package import Registry
from test_extraction_stage import calls
from test_papers import FIXTURES, add_inputs, cell, client, py, rc, sandboxed, spec, unmasked, writes  # noqa: F401


@pytest.fixture
def study(client, tmp_path):
    ws = Workspace()
    root = tmp_path / "study"
    paper = ws.create_paper(root)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    return ws, root, ws.package(paper.extraction.package_id)


def test_extraction_stages_and_outcome(study, monkeypatch):
    ws, root, source = study
    stages = []
    save = automation._save

    def observe(pkg, state):
        stages.append(state.stage)
        save(pkg, state)

    monkeypatch.setattr(automation, "_save", observe)
    state = ws.run_paper(root, checks=["extraction"])["extraction"]
    assert stages == ["prerequisites", "passages", "targets", "same_results", "main_claims", "snapshot", "done"]
    assert state["mode"] == "extraction" and state["status"] == "completed"
    snap = source.snapshot(1)
    assert state["outcome"]["extraction_snapshot"] == 1
    assert state["outcome"]["extraction_sha256"] == snap.sha256
    assert state["outcome"]["target_count"] == len(snap.targets) == 3
    assert ws.paper(root).selected == ["computational", "recreation"]


def test_cancel_then_resume_after_targets(study, monkeypatch):
    ws, root, source = study
    started = Event()

    def stop(pkg, ask, **kwargs):
        started.set()
        assert ask.cancel.wait(10)
        raise conflict("llm_call_cancelled", "Cancelled")

    with monkeypatch.context() as patch:
        patch.setattr(extraction_stage, "link_same_results", stop)
        source.automate(mode="extraction")
        assert started.wait(10)
        source.cancel_automation()
        assert source.wait_for_automation(timeout=10).status == "cancelled"
    assert source.targets() and not source.snapshots()
    source.automate("resume")
    assert source.wait_for_automation(timeout=20).status == "completed"
    assert calls("/v1/packages/study-extraction") == ["targets", "same-results", "main-claims"]


def test_recipe_and_upstream(client, study):
    ws, root, source = study
    dst = Registry().get("study-original-code")
    url = f"/v1/packages/{dst.id}/extraction/upstream"

    def status():
        response = client.get(url)
        assert response.status_code == 200
        assert response.json() == ws.package(dst.id).upstream_extraction().model_dump(mode="json")
        return response.json()

    assert not status()["newer_available"]
    assert papers.apply_latest_snapshot(dst) is None
    source.extract()
    snap = source.take_snapshot()
    before = status()
    assert before["newer_available"] and before["applied"] is None
    assert before["paper_extraction_package"] == "study-extraction"
    assert papers.apply_latest_snapshot(dst, recipe="targets/linen-lantern") is None
    ref = papers.apply_latest_snapshot(dst, recipe=snap.calls[0].recipe)
    assert ref.snapshot_number == 1 and not status()["newer_available"]
    source.take_snapshot(force=True)
    after = status()
    assert after["latest_snapshot"]["number"] == 2 and after["newer_available"]
    assert after["applied"]["snapshot_number"] == 1
    assert papers.apply_latest_snapshot(dst) is None


def test_shared_snapshot_and_reports(client, study, monkeypatch, tmp_path, sandboxed, unmasked):
    ws, root, source = study
    ws.add_paper_input(root, FIXTURES / "data.csv")
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    states = ws.run_paper(root, mode="review_targets")
    assert set(states) == {"computational", "recreation"}
    assert all(s["problem"]["code"] == "targets_review" for s in states.values()), states
    snap = source.snapshot(1)
    assert calls("/v1/packages/study-extraction") == ["passages", "targets", "same-results", "main-claims"]
    for track in papers.TRACKS:
        handle = ws.package(ws.paper(root).packages[track].id)
        assert handle.snapshot_ref().snapshot_number == 1
        assert [t.id for t in handle.targets()] == ["T001", "T002", "T003"]
        assert handle.extraction().sha256 == snap.sha256
    a = Registry().get("study-original-code")
    url = f"/v1/packages/{a.id}"
    add_inputs(client, a, tmp_path, {"a.py": writes(res__csv="n\n512.4\n")}, name="orig")
    setup = spec(author_root="inputs/orig", entrypoints=[py()], mappings=[cell(author="llm", confirmed_by="Tester")])
    assert client.put(url + "/original-code", json=setup).status_code == 201
    link = {"action": "same", "members": ["T001", "T002"]}
    assert client.post(url + "/same-results/decisions", json=link).status_code == 200
    finished = ws.run_paper(root, allow_execution=True)
    assert all(s["status"] == "completed" for s in finished.values()), finished
    for track in papers.TRACKS:
        pkg = Registry().get(ws.paper(root).packages[track].id)
        report.recorded(pkg)
        html = pkg.path("report.html").read_text()
        assert f"Extraction snapshot #1 (sha256: {report.shorthash(snap.sha256)})" in html
        assert not set(calls(f"/v1/packages/{pkg.id}")).intersection({"targets", "same-results", "main-claims", "passages"})
    assert "Inconsistent reporting" in a.path("report.html").read_text()
    assert "actions" in calls("/v1/packages/study-recreation")
    assert client.post(url + "/same-results/decisions", json=link | {"action": "undo"}).status_code == 200
    with pytest.raises(ApiError, match="contradict"):
        report.write_archive(a)


def test_cli_extraction_then_full_recreation(study, rc, unmasked):
    ws, root, source = study
    ws.add_paper_input(root, FIXTURES / "data.csv")
    result = rc("paper", "run", str(root), "--check", "extraction")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["extraction"]["outcome"]["extraction_snapshot"] == 1
    result = rc("paper", "run", str(root), "--check", "recreation")
    assert result.exit_code == 3, result.output
    assert json.loads(result.stdout)[0]["recreation"]["problem"]["code"] == "execution_consent_required"
    assert ws.package("study-recreation").snapshot_ref().snapshot_number == 1


def test_stopped_extraction_prevents_tracks(client, tmp_path, rc):
    ws = Workspace()
    root = tmp_path / "study"
    paper = ws.create_paper(root)
    paused = ws.run_paper(root)
    assert list(paused) == ["extraction"] and paused["extraction"]["status"] == "paused"
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    failed = ws.run_paper(root, llm_profile="fail")
    assert list(failed) == ["extraction"] and failed["extraction"]["status"] == "failed"
    result = rc("paper", "run", str(root), "--llm-profile", "fail")
    assert result.exit_code == 1 and json.loads(result.stdout)[0]["extraction"]["status"] == "failed"
    assert all(ws.package(p.id).automation() is None for p in paper.packages.values())


def test_snapshot_tracks_still_require_text_preflight(study, monkeypatch):
    ws, root, source = study
    ws.add_paper_input(root, FIXTURES / "data.csv")

    def block(pkg, **kwargs):
        assert extraction_stage.snapshot_ref(pkg)
        raise conflict("paper_scan_failed", "Cannot check the wording.")

    monkeypatch.setattr(paper_export, "require_workflow_text", block)
    result = ws.run_paper(root, checks=["extraction", "computational", "recreation"])
    assert result["extraction"]["status"] == "completed"
    for kind in ("computational", "recreation"):
        assert result[kind]["problem"]["code"] == "paper_scan_failed", result
        assert result[kind]["stage"] == "targets"


def test_v1_uses_sibling(study):
    ws, root, source = study
    path = root / "paper.json"
    old = json.loads(path.read_text())
    old.pop("extraction")
    path.write_text(json.dumps(old | {"schema_version": "1"}))
    ws.package("study-recreation").extract()
    result = ws.run_paper(root, checks=["computational"], mode="review_targets")
    assert result["computational"]["problem"]["code"] == "targets_review"
    a = ws.package("study-original-code")
    assert a.targets() and a.snapshot_ref() is None and not calls("/v1/packages/study-original-code")
