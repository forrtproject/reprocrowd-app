"""Tests for standalone Extraction package export, inspect, import, and downstream lineage."""
from __future__ import annotations

import json
import os
import zipfile

import pytest

from reprocrowd import extraction_archive, ro_crate, zip_inventory
from reprocrowd.package import Registry
from reprocrowd.schemas.common import Identifier
from reprocrowd.schemas.curation import Ref, Target
from reprocrowd.schemas.exports import Paper, ResultsSchema
from reprocrowd.schemas.extraction_package import ExtractionPackageMeta, UpstreamExtraction
from reprocrowd.schemas.paper import PaperEvidence, PaperPassage


def _setup_source_pkg(client, pkg: str):
    """Freeze targets + plan in a source package without running any analysis or report."""
    from test_zenodo import setup_frozen

    try:
        setup_frozen(client, pkg)
    except Exception:
        pass


def test_export_inspect_import_and_zenodo_lineage(client, pkg, tmp_path):
    from test_zenodo import ready

    # Source package with full extraction/targets/plan/results.
    ready(client, pkg)
    src = Registry().get(pkg)

    # Export standalone Extraction ZIP (with plan).
    r = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["has_analysis_plan"] is True
    assert info["target_count"] >= 1
    assert info["paper_access"] == "closed"
    ext_zip = src.path(info["path"])
    assert ext_zip.is_file()
    assert zip_inventory.check(ext_zip) == []

    with zipfile.ZipFile(ext_zip) as z:
        names = set(z.namelist())
        assert "extraction-package.json" in names
        assert "results_schema.json" in names
        assert "analysis_plan.json" in names
        assert "evidence/paper.json" in names
        assert "evidence/edit-provenance.json" in names
        assert "licenses.json" in names
        assert "ro-crate-metadata.json" in names
        assert "datapackage.json" in names
        # Must NOT contain raw paper text, curation histories, inputs, outputs, or reports
        assert not any(n.startswith(("fulltext/", "extractions/", "inputs/", "outputs/", ".reprocrowd/")) for n in names)
        assert "targets.json" not in names
        assert "actions.json" not in names
        assert "report.html" not in names

        meta = ExtractionPackageMeta.model_validate_json(z.read("extraction-package.json"))
        assert meta.package_kind == "extraction"
        crate = json.loads(z.read("ro-crate-metadata.json"))
        assert ro_crate.validate(crate, sorted(names)) == []

    # Export targets-only (no plan).
    r_no_plan = client.put(f"/v1/packages/{pkg}/extraction-archive", params={"include_plan": False})
    assert r_no_plan.status_code == 200, r_no_plan.text
    assert r_no_plan.json()["has_analysis_plan"] is False
    assert r_no_plan.json()["plan_step_count"] == 0
    with zipfile.ZipFile(src.path(r_no_plan.json()["path"])) as z:
        assert "analysis_plan.json" not in z.namelist()
        assert ro_crate.validate(json.loads(z.read("ro-crate-metadata.json")), z.namelist()) == []

    # Re-export with plan for import test.
    r = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r.status_code == 200
    summary = extraction_archive.inspect(ext_zip)
    assert summary["ro_crate_valid"] is True
    assert summary["target_count"] == info["target_count"]

    # Import into a fresh downstream package (no local extractions/*.json!).
    dst_dir = tmp_path / "downstream-pkg"
    dst_dir.mkdir()
    dst_id = "downstream-pkg"
    src_doi = src.load().reprocrowd.identifiers.get("doi") or (
        src.load().reprocrowd.identifier.value if src.load().reprocrowd.identifier and src.load().reprocrowd.identifier.scheme == "doi" else None
    )
    dst_pkg = Registry().create(dst_dir, Identifier(scheme="doi", value=src_doi or "10.1234/example"), track="recreation", pid=dst_id)

    r_imp = client.post(
        f"/v1/packages/{dst_id}/extraction:import",
        json={
            "zip_path": str(ext_zip),
            "source_doi": "10.5281/zenodo.9999999",
            "note": "Imported from extraction team",
        },
    )
    assert r_imp.status_code == 200, r_imp.text
    lineage = UpstreamExtraction.model_validate(r_imp.json())
    assert lineage.source_doi == "10.5281/zenodo.9999999"
    assert lineage.imported_targets == info["target_count"]
    assert dst_pkg.path("evidence/upstream-paper.json").is_file()
    assert dst_pkg.path("evidence/upstream-extraction.json").is_file()
    up_paper = PaperEvidence.model_validate_json(dst_pkg.path("evidence/upstream-paper.json").read_bytes())
    assert up_paper.access == "closed"
    assert all(p.quote is None for p in up_paper.passages)

    # Validation passes on downstream package even with NO local extractions/*.json!
    r_val = client.get(f"/v1/packages/{dst_id}/validation")
    assert r_val.status_code == 200, r_val.text
    assert r_val.json()["valid"] is True, r_val.json()

    # Refuses duplicate import without overwrite=true.
    r_dup = client.post(f"/v1/packages/{dst_id}/extraction:import", json={"zip_path": str(ext_zip)})
    assert r_dup.status_code == 409
    assert r_dup.json()["code"] == "targets_exist"

    # Refuses mismatched DOI.
    other_dir = tmp_path / "other-doi-pkg"
    other_dir.mkdir()
    Registry().create(other_dir, Identifier(scheme="doi", value="10.9999/different"), track="recreation", pid="other-doi-pkg")
    if src_doi:
        r_mis = client.post(f"/v1/packages/other-doi-pkg/extraction:import", json={"zip_path": str(ext_zip)})
        assert r_mis.status_code == 409
        assert r_mis.json()["code"] == "paper_doi_mismatch"

    # Rejects symlink archive path on POSIX.
    if os.name != "nt":
        link_path = tmp_path / "link-extraction.zip"
        link_path.symlink_to(ext_zip)
        r_sym = client.post(f"/v1/packages/{dst_id}/extraction:import", json={"zip_path": str(link_path), "overwrite": True})
        assert r_sym.status_code == 422
        assert r_sym.json()["code"] == "extraction_archive_invalid"


def test_downstream_zenodo_and_ro_crate_lineage(client, pkg):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from reprocrowd import ro_crate, zenodo
    from reprocrowd.schemas.manifest import ZenodoCreator
    from reprocrowd.schemas.paper import PaperEvidence

    p = Registry().get(pkg)
    upstream = {"source_doi": "10.5281/zenodo.9999999", "archive_sha256": "sha256:" + "c" * 64}
    fake_prepared = SimpleNamespace(
        m=p.load(),
        doi="10.1234/target",
        work={"title": "Target Study"},
        archive=SimpleNamespace(resources=[]),
        cmp=SimpleNamespace(summary={}, rows=[], settings=SimpleNamespace(rounding="reported"), policy="p", rounding_mode="half_even"),
        verdict=None,
        code_origin="coding_agent_job",
        template=None,
        attempts=None,
        authors=["Doe, Jane"],
        year=2026,
        venue="Journal",
        paper_license=None,
    )
    md = zenodo.metadata(
        fake_prepared,
        [ZenodoCreator(name="Doe, Jane", orcid="0000-0002-1825-0097")],
        "",
        [],
        None,
        upstream=upstream,
    )
    assert {"identifier": "10.5281/zenodo.9999999", "relation": "isDerivedFrom", "resource_type": "dataset", "scheme": "doi"} in md["related_identifiers"]

    from test_ro_crate import _sample_licenses, _sample_manifest

    manifest = _sample_manifest(with_input=False)
    crate = ro_crate.build_for_archive(
        manifest,
        licenses=_sample_licenses(manifest),
        paper=PaperEvidence(access="closed", pdf_status="no_licensed_pdf", passages=[]),
        upstream=upstream,
        published_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert by_id["./"]["isBasedOn"] == {"@id": "https://doi.org/10.5281/zenodo.9999999"}
    assert by_id["https://doi.org/10.5281/zenodo.9999999"]["@type"] == "Dataset"


def test_zenodo_extraction_metadata_uses_is_supplement_to():
    from datetime import datetime, timezone

    from reprocrowd import zenodo
    from reprocrowd.schemas.manifest import ZenodoCreator

    meta = ExtractionPackageMeta(
        created_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        paper=Paper(doi="10.1234/target", title="Target Study", identifiers={"doi": "10.1234/target"}),
        target_count=3,
        target_set_sha256="sha256:" + "a" * 64,
        has_analysis_plan=False,
        plan_step_count=0,
        paper_access="closed",
        pdf_status="no_licensed_pdf",
        annotated_passages=0,
    )
    md = zenodo.extraction_metadata(meta, {"title": "Target Study"}, [ZenodoCreator(name="Doe, Jane", orcid="0000-0002-1825-0097")])
    assert md["upload_type"] == "dataset"
    assert md["related_identifiers"] == [
        {"identifier": "10.1234/target", "relation": "isSupplementTo", "resource_type": "publication-article", "scheme": "doi"}
    ]
    assert "reproduction extraction" in md["keywords"]
    assert "ReproCrowd" in md["keywords"]


def test_export_refuses_when_targets_not_frozen(client, pkg):
    r = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r.status_code == 409
    assert r.json()["code"] == "targets_not_frozen"


def test_passage_evidence_uses_fallback_for_missing_extraction(tmp_path):
    from reprocrowd import paper_export
    from reprocrowd.extractions import Passages
    from reprocrowd.schemas.exports import AnalysisPlan

    class EmptyPassages:
        def item(self, extraction: str, item_id: str):
            return None

    target = Target(id="T001", type="number", description="Effect", expected=1.5, printed="1.5", refs=[Ref(extraction="ex-up", id="sec1.p1.s1")])
    fb = {("ex-up", "sec1.p1.s1"): PaperPassage(extraction="ex-up", id="sec1.p1.s1", kind="sentence", sha256="b" * 64, targets=["T001"])}
    rows, texts = paper_export.passage_evidence(EmptyPassages(), [target], AnalysisPlan(steps=[]), fallback=fb)
    assert len(rows) == 1
    assert rows[0].sha256 == "b" * 64
    assert texts == {}

    # Without fallback, still raises report_stale.
    with pytest.raises(Exception) as exc:
        paper_export.passage_evidence(EmptyPassages(), [target], AnalysisPlan(steps=[]))
    assert getattr(exc.value, "code", None) == "report_stale"
