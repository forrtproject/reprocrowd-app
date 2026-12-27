"""End-to-end offline lifecycle test for the shared paper extraction stage."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from reprocrowd import (
    Workspace,
    blinding,
    extraction_archive,
    extraction_stage,
    extractions,
    package_provenance,
    papers,
    passages,
    recreation,
    report,
    sandbox,
    staging,
)
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry, sha256_file
from reprocrowd.schemas.extraction_eval import (
    ExtractionReference,
    ReferenceClaim,
    ReferenceSameResultGroup,
    ReferenceTarget,
)
from test_extraction_stage import calls
from test_papers import FIXTURES, add_inputs, cell, client, py, sandboxed, spec, unmasked, writes  # noqa: F401


def test_full_extraction_stage_lifecycle_offline(client, tmp_path, monkeypatch, sandboxed, unmasked):  # noqa: F811
    """v2 create -> single parse -> extract -> edit & snapshot #2 -> evaluate -> Track A/B consume -> ZIP -> isolation."""
    ws = Workspace()
    root = tmp_path / "e2e-study"
    paper = ws.create_paper(root)

    # 1. paper.json v2 with extraction/, original_code/, recreation/
    pfile = json.loads((root / "paper.json").read_bytes())
    assert pfile["schema_version"] == "2"
    assert pfile["extraction"] == "extraction"
    assert set(pfile["packages"]) == {"original_code", "recreation"}
    ext_pkg = Registry().get(paper.extraction.package_id)
    assert ext_pkg.load().reprocrowd.track is None

    # 2. Single fulltext parse copied into all three packages with identical SHA-256
    parse_calls: list[Path] = []
    real_parse = extractions.parse

    def counted_parse(pkg, *args, **kwargs):
        parse_calls.append(pkg.root)
        return real_parse(pkg, *args, **kwargs)

    monkeypatch.setattr(extractions, "parse", counted_parse)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml", parse=True)
    assert parse_calls == [root.resolve() / "extraction"]
    ext_hash = ext_pkg.load().by_kind("extraction")[0].hash
    for track in papers.TRACKS:
        trk_pkg = Registry().get(paper.packages[track].id)
        trk_res = trk_pkg.load().by_kind("extraction")[0]
        assert trk_res.hash == ext_hash == f"sha256:{sha256_file(trk_pkg.path(trk_res.path))}"

    # 3. Run paper extraction (creates snapshot #1)
    ws.add_paper_input(root, FIXTURES / "data.csv")
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    ext_state = ws.run_paper(root, checks=["extraction"])["extraction"]
    assert ext_state["status"] == "completed"
    assert ext_state["outcome"]["extraction_snapshot"] == 1
    ext_handle = ws.package(ext_pkg.id)
    snap1 = ext_handle.snapshot(1)
    assert snap1.number == 1 and not snap1.has_person_edits
    assert len(snap1.targets) == 3

    # 4. Edit a target in <paper>/extraction/ and take snapshot #2 (snapshot #1 stays immutable)
    first_target = snap1.targets[0]
    edited_desc = f"{first_target.description} (curated)"
    patch_resp = client.patch(f"/v1/packages/{ext_pkg.id}/targets/{first_target.id}", json={"description": edited_desc})
    assert patch_resp.status_code == 200, patch_resp.text
    snap2 = ws.take_paper_snapshot(root)
    assert snap2.number == 2
    assert snap2.has_person_edits is True
    assert snap2.sha256 != snap1.sha256
    # Snapshot #1 remains immutable
    assert ext_handle.snapshot(1).targets[0].description == first_target.description
    assert ext_handle.snapshot(2).targets[0].description == edited_desc
    summary = ws.paper(root)
    assert summary.extraction.latest_snapshot == 2
    assert summary.extraction.latest_snapshot_sha256 == snap2.sha256
    assert summary.extraction.has_unsnapshotted_changes is False

    # 5. Evaluate snapshot #2 deterministically against an independently authored synthetic reference JSON
    # (Values match backend/tests/fixtures/scenario.jats.xml directly rather than mirroring snap2.targets.)
    ref = ExtractionReference(
        paper_id="e2e-syn",
        targets=[
            ReferenceTarget(id="IND-A", type="number", expected="512.40", unit="ms", refs=["sec3.p1.s1"]),
            ReferenceTarget(id="IND-B", type="number", expected="498.10", unit="ms", refs=["sec3.p1.s1"]),
            ReferenceTarget(id="IND-DIFF", type="number", expected="14.30", unit="ms", refs=["sec3.p1.s2"]),
        ],
    )
    ref_file = tmp_path / "external-ref.json"
    ref_file.write_text(ref.model_dump_json(indent=2), encoding="utf-8")
    monkeypatch.setattr(settings(), "allowed_roots", [tmp_path])
    prov_before = package_provenance.get(ext_pkg).mode
    ev = ext_handle.evaluate_extraction(ref_file, snapshot=2)
    assert ev.snapshot_number == 2
    assert ev.extraction_sha256 == snap2.sha256
    assert ev.targets.overall.reference == 3
    assert ev.targets.overall.matched >= 1
    assert ev.targets.overall.precision is not None
    assert ev.targets.overall.recall is not None
    assert ev.cost.calls >= 1
    assert package_provenance.get(ext_pkg).mode == prov_before

    # 6. Run Track A & Track B consuming snapshot #2 with zero duplicate target extraction
    review_states = ws.run_paper(root, mode="review_targets")
    assert set(review_states) == {"computational", "recreation"}
    assert all(s["problem"]["code"] == "targets_review" for s in review_states.values())

    track_a = Registry().get(paper.packages["original_code"].id)
    track_b = Registry().get(paper.packages["recreation"].id)
    for trk in (track_a, track_b):
        ref_rec = extraction_stage.snapshot_ref(trk)
        assert ref_rec is not None and ref_rec.snapshot_number == 2
        assert ref_rec.snapshot_sha256 == snap2.sha256
        assert ref_rec.has_person_edits is True
        assert [t.id for t in ws.package(trk.id).targets()] == [t.id for t in snap2.targets]
        assert ws.package(trk.id).targets()[0].description == edited_desc
        # Neither track ever re-runs passages, targets, or main-claims from the snapshot.
        trk_calls = set(calls(f"/v1/packages/{trk.id}"))
        assert not trk_calls.intersection({"passages", "targets", "main-claims"})
        if trk.id == track_a.id:
            assert "same-results" not in trk_calls
        else:
            # Track B catches up same-results because T001 was edited without re-running same-results in extraction/.
            assert "same-results" in trk_calls

    # Setup Track A + conflicting same-result link -> verify Inconsistent reporting and snapshot provenance in both reports
    add_inputs(client, track_a, tmp_path, {"a.py": writes(res__csv="n\n512.4\n")}, name="orig")
    setup = spec(author_root="inputs/orig", entrypoints=[py()], mappings=[cell(author="llm", confirmed_by="Tester")])
    assert client.put(f"/v1/packages/{track_a.id}/original-code", json=setup).status_code == 201
    link = {"action": "same", "members": [snap2.targets[0].id, snap2.targets[1].id]}
    assert client.post(f"/v1/packages/{track_a.id}/same-results/decisions", json=link).status_code == 200

    finished = ws.run_paper(root, allow_execution=True)
    assert all(s["status"] == "completed" for s in finished.values()), finished
    for trk in (track_a, track_b):
        report.recorded(trk)
        html = trk.path("report.html").read_text(encoding="utf-8")
        assert f"Extraction snapshot #2 (sha256: {report.shorthash(snap2.sha256)})" in html
    assert "Inconsistent reporting" in track_a.path("report.html").read_text(encoding="utf-8")

    # 7. Export standalone Extraction ZIP from <paper>/extraction/ and inspect contents
    freeze_resp = client.post(f"/v1/packages/{ext_pkg.id}/targets:freeze")
    assert freeze_resp.status_code == 200, freeze_resp.text
    zip_info = extraction_archive.export(ext_pkg, include_plan=False)
    zip_path = ext_pkg.path(zip_info.path)
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
    assert "results_schema.json" in names
    assert "ro-crate-metadata.json" in names
    assert not any(n.startswith("snapshots/") or n == "extraction_snapshot.json" for n in names)

    # 8. Verify Track B isolation (sandbox siblings, staging exclusion, blinding SENSITIVE)
    ext_folder = Path(paper.extraction_folder)
    (ext_folder / "private-note.txt").write_text("hidden", encoding="utf-8")
    assert ext_folder in recreation._paper_siblings(track_b.root)
    assert "extraction_snapshot.json" in blinding.SENSITIVE
    assert "snapshots" in blinding.SENSITIVE

    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    # Test the real blinding mask + staged workspace exclusion (bypassing the unmasked fixture stub).
    mask = blinding.masked(recreation.Access("staged", [], [ext_folder]), track_b)
    stage = staging.prepare(track_b, mask.hidden, mask.allowed)
    try:
        assert not list(stage.root.rglob("private-note.txt"))
        assert not list(stage.root.rglob("extraction_snapshot.json"))
        assert not list(stage.root.rglob("snapshots"))
    finally:
        staging.cleanup(stage)

    monkeypatch.setattr(staging.tempfile, "tempdir", str(ext_folder))
    with pytest.raises(ApiError) as ei:
        staging.empty(track_b)
    assert ei.value.code == "isolation_unavailable"


def test_real_recreation_access_hides_extraction_package(client, tmp_path, monkeypatch):  # noqa: F811
    """Exercise the real recreation.access() boundary (no unmasked fixture) for <paper>/extraction/."""
    ws = Workspace()
    root = tmp_path / "iso-study"
    paper = ws.create_paper(root)
    ext_folder = Path(paper.extraction_folder)
    track_b = Registry().get(paper.packages["recreation"].id)
    track_b.path("extraction_snapshot.json").write_text("{}", encoding="utf-8")
    track_b.path("snapshots").mkdir(exist_ok=True)
    monkeypatch.setattr(recreation.shutil, "which", lambda name: "/usr/bin/" + name)
    for plat, backend in (("linux", "linux_bwrap"), ("darwin", "macos_sandbox_exec")):
        cap = sandbox.SandboxCapability(plat, backend, True, True, "test")
        monkeypatch.setattr(sandbox, "probe_sandbox", lambda: cap)
        boundary = recreation.access(track_b)
        assert ext_folder in boundary.hidden
        masked = blinding.masked(boundary, track_b)
        assert track_b.path("extraction_snapshot.json") in masked.hidden
        assert track_b.path("snapshots") in masked.hidden
