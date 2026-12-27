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


def _as_legacy_crate(crate: dict) -> dict:
    """The crate in the shape exported before Process Run Crate 0.5: bare RO-Crate context, license strings, property values
    nested in their parent, prefixed digests, integer sizes and raw file paths as @ids."""
    from urllib.parse import unquote

    by_id = {n["@id"]: n for n in crate["@graph"]}
    contextual = {n["@id"] for n in crate["@graph"] if n.get("@type") in ("PropertyValue", "CreativeWork") and n["@id"] != ro_crate.FILE}
    graph = []
    for node in crate["@graph"]:
        if node["@id"] in contextual:
            continue
        node = {k: v for k, v in node.items() if not (k == "name" and node.get("@type") == "File")}
        node["@id"] = unquote(node["@id"])
        if isinstance(node.get("license"), dict):
            node["license"] = node["license"]["@id"]
        if "additionalProperty" in node:
            refs = node["additionalProperty"] if isinstance(node["additionalProperty"], list) else [node["additionalProperty"]]
            node["additionalProperty"] = [{k: v for k, v in by_id[r["@id"]].items() if k != "@id"} for r in refs]
        if "hasPart" in node:
            node["hasPart"] = [{"@id": unquote(r["@id"])} for r in node["hasPart"]]
        if "sha256" in node:
            node["sha256"] = "sha256:" + node["sha256"]
        if "contentSize" in node:
            node["contentSize"] = int(node["contentSize"])
        graph.append(node)
    return {"@context": ro_crate.LEGACY_CONTEXT, "@graph": graph}


def test_legacy_ro_crate_extraction_zip_stays_importable(client, pkg, tmp_path, monkeypatch):
    from test_zenodo import ready

    from reprocrowd import publication_archive

    ready(client, pkg)
    src = Registry().get(pkg)
    build = publication_archive._build_licensed_crate
    monkeypatch.setattr(publication_archive, "_build_licensed_crate", lambda *a, **kw: _as_legacy_crate(build(*a, **kw)))
    r = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r.status_code == 200, r.text
    monkeypatch.setattr(publication_archive, "_build_licensed_crate", build)
    ext_zip = src.path(r.json()["path"])
    with zipfile.ZipFile(ext_zip) as z:
        crate = json.loads(z.read("ro-crate-metadata.json"))
    assert crate["@context"] == ro_crate.LEGACY_CONTEXT
    assert isinstance(next(n for n in crate["@graph"] if n["@id"] == "./")["additionalProperty"], list)

    assert extraction_archive.inspect(ext_zip)["ro_crate_valid"] is True
    doi = src.load().reprocrowd.identifier.value
    dst_dir = tmp_path / "legacy-downstream"
    dst_dir.mkdir()
    Registry().create(dst_dir, Identifier(scheme="doi", value=doi), track="recreation", pid="legacy-downstream")
    r_imp = client.post("/v1/packages/legacy-downstream/extraction:import", json={"zip_path": str(ext_zip)})
    assert r_imp.status_code == 200, r_imp.text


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
    from reprocrowd.schemas.exports import AnalysisPlan

    class EmptyPassages:
        def item(self, extraction: str, item_id: str):
            return None

    target = Target(id="T001", type="number", description="Effect", expected=1.5, printed="1.5", refs=[Ref(extraction="ex-up", id="sec1.p1.s1")])
    fb = {("ex-up", "sec1.p1.s1"): PaperPassage(extraction="ex-up", id="sec1.p1.s1", kind="sentence", sha256="b" * 64, targets=["T001"])}
    rows, texts = paper_export.passage_evidence(EmptyPassages(), [target], AnalysisPlan(steps=[]), fallback=fb)
    assert len(rows) == 1
    assert rows[0].sha256 == "b" * 64
    assert texts == {("ex-up", "sec1.p1.s1"): ""}

    # Without fallback, still raises report_stale.
    with pytest.raises(Exception) as exc:
        paper_export.passage_evidence(EmptyPassages(), [target], AnalysisPlan(steps=[]))
    assert getattr(exc.value, "code", None) == "report_stale"


def test_upstream_extraction_validators():
    from datetime import datetime, timezone

    from pydantic import ValidationError

    base = {
        "imported_at": datetime(2026, 6, 1, tzinfo=timezone.utc),
        "archive_sha256": "sha256:" + "a" * 64,
        "manifest_sha256": "sha256:" + "b" * 64,
        "results_schema_sha256": "sha256:" + "c" * 64,
        "target_set_sha256": "sha256:" + "d" * 64,
        "imported_targets": 1,
    }
    # Malformed DOI raises ValidationError (not ApiError).
    with pytest.raises(ValidationError):
        UpstreamExtraction(**base, source_doi="not-a-doi")
    # Nonzero plan steps without analysis_plan_sha256 rejected.
    with pytest.raises(ValidationError):
        UpstreamExtraction(**base, analysis_plan_sha256=None, imported_plan_steps=2)


def test_overwrite_with_targets_only_removes_stale_plan(client, pkg, tmp_path):
    from test_zenodo import ready

    ready(client, pkg)
    src = Registry().get(pkg)
    src_doi = src.load().reprocrowd.identifiers.get("doi") or (
        src.load().reprocrowd.identifier.value if src.load().reprocrowd.identifier and src.load().reprocrowd.identifier.scheme == "doi" else None
    )
    r_plan = client.put(f"/v1/packages/{pkg}/extraction-archive", params={"include_plan": True})
    assert r_plan.status_code == 200
    zip_plan = src.path(r_plan.json()["path"])

    dst_dir = tmp_path / "dst-overwrite"
    dst_dir.mkdir()
    dst = Registry().create(dst_dir, Identifier(scheme="doi", value=src_doi or "10.1234/ex"), track="recreation", pid="dst-overwrite")
    assert client.post("/v1/packages/dst-overwrite/extraction:import", json={"zip_path": str(zip_plan)}).status_code == 200
    assert dst.path("analysis_plan.json").is_file()

    r_no_plan = client.put(f"/v1/packages/{pkg}/extraction-archive", params={"include_plan": False})
    assert r_no_plan.status_code == 200
    zip_no_plan = src.path(r_no_plan.json()["path"])
    assert client.post("/v1/packages/dst-overwrite/extraction:import", json={"zip_path": str(zip_no_plan), "overwrite": True}).status_code == 200
    assert not dst.path("analysis_plan.json").exists()
    assert dst.load().get("analysis-plan") is None


def test_inspect_rejects_contradictory_meta_and_oversized_zip(client, pkg, tmp_path):
    from test_zenodo import ready

    ready(client, pkg)
    src = Registry().get(pkg)
    r = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r.status_code == 200
    good_zip = src.path(r.json()["path"])

    # Rewrite ZIP with contradictory plan_step_count in extraction-package.json.
    bad_zip = tmp_path / "bad-meta.zip"
    with zipfile.ZipFile(good_zip) as zin:
        members = {n: zin.read(n) for n in zin.namelist()}
    meta = json.loads(members["extraction-package.json"])
    meta["pdf_status"] = "pdf_unavailable" if meta["pdf_status"] == "no_licensed_pdf" else "no_licensed_pdf"
    members["extraction-package.json"] = json.dumps(meta).encode()
    manifest = json.loads(members["datapackage.json"])
    import hashlib
    for res in manifest["resources"]:
        if res["path"] == "extraction-package.json":
            res["bytes"] = len(members["extraction-package.json"])
            res["hash"] = "sha256:" + hashlib.sha256(members["extraction-package.json"]).hexdigest()
    members["datapackage.json"] = json.dumps(manifest).encode()
    lics = json.loads(members["licenses.json"])
    with zipfile.ZipFile(bad_zip, "w", zipfile.ZIP_DEFLATED) as zout:
        for n, data in members.items():
            zout.writestr(n, data)
    with pytest.raises(Exception) as exc:
        extraction_archive.inspect(bad_zip)
    assert getattr(exc.value, "code", None) == "extraction_archive_invalid"

    # Oversized compressed archive rejected before inventory hashing.
    bomb_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", zipfile.ZIP_DEFLATED) as zout:
        zout.writestr("big.bin", b"\x00" * (extraction_archive.MAX_ZIP_UNCOMPRESSED + 1024))
    with pytest.raises(Exception) as exc2:
        extraction_archive.inspect(bomb_zip)
    assert getattr(exc2.value, "code", None) == "extraction_archive_invalid"


def test_ref_errors_fallback_when_local_extraction_shares_name(client, tmp_path):
    from datetime import datetime, timezone

    from reprocrowd.curation import Context
    from reprocrowd.schemas.document import Document, DocumentSource, Paragraph, Section, Sentence
    from reprocrowd.schemas.manifest import OtherMeta

    pkg_dir = tmp_path / "same-name"
    pkg_dir.mkdir()
    p = Registry().create(pkg_dir, Identifier(scheme="doi", value="10.1234/same"), track="recreation", pid="same-name")
    ts = datetime(2026, 6, 1, tzinfo=timezone.utc)
    doc = Document(
        source=DocumentSource(method="parse", format="md", fulltexts=[]),
        sections=[Section(id="sec1", title="Intro", level=1, paragraphs=[Paragraph(id="sec1.p1", sentences=[Sentence(id="sec1.p1.s1", text="Hi.")])])],
    )
    up = PaperEvidence(
        access="closed",
        pdf_status="no_licensed_pdf",
        passages=[PaperPassage(extraction="ex-local", id="sec9.p1.s1", kind="sentence", sha256="a" * 64, targets=["T001"])],
    )
    with p.edit() as m:
        p.write_json(m, "ex-local", "extractions/ex-local.json", doc, schema="document",
                     meta={"kind": "extraction", "added_at": ts, "method": "parse", "fulltexts": []})
        p.write_json(m, "upstream-paper", "evidence/upstream-paper.json", up, schema="paper-evidence",
                     meta=OtherMeta(kind="export", added_at=ts))
    assert Context(p).ref_errors([Ref(extraction="ex-local", id="sec9.p1.s1")]) == []
    assert Context(p).ref_errors([Ref(extraction="ex-local", id="sec9.p9.s9")]) != []


def test_extraction_zenodo_preview_deposit_and_cli(client, pkg, tmp_path, monkeypatch):
    import respx
    import httpx
    from typer.testing import CliRunner

    from reprocrowd import cli
    from test_zenodo import ME, mock_openalex, mock_zenodo, ready

    ready(client, pkg)
    assert client.put(f"/v1/packages/{pkg}/extraction-archive").status_code == 200

    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r"https://api\.openalex\.org/works/doi:.*").mock(
            return_value=httpx.Response(200, json={"id": "https://openalex.org/W1", "title": "Target Study", "publication_year": 2026})
        )
        assert client.post(f"/v1/packages/{pkg}/metadata", json={}).status_code == 201
        assert client.put(f"/v1/packages/{pkg}/paper-sharing", json={"results_permission": True, "mismatch_confirmed": True, "version": "accepted manuscript"}).status_code == 200
        pv = client.post(f"/v1/packages/{pkg}/extraction-deposits:preview", json={"creators": ME, "note": "targets only"})
        assert pv.status_code == 200, pv.text
        md = pv.json()["metadata"]
        assert md["upload_type"] == "dataset"
        assert md["related_identifiers"][0]["relation"] == "isSupplementTo"

        router.post("http://sandbox.zenodo.test/api/deposit/depositions").mock(
            return_value=httpx.Response(201, json={"id": 42, "links": {"bucket": "http://sandbox.zenodo.test/api/files/b", "html": "http://sandbox.zenodo.test/uploads/42"}, "metadata": {"prereserve_doi": {"doi": "10.5072/zenodo.42"}}})
        )
        upload = router.put(url__startswith="http://sandbox.zenodo.test/api/files/b/").mock(return_value=httpx.Response(201, json={}))
        dep = client.post(f"/v1/packages/{pkg}/extraction-deposits", json={"creators": ME, "zenodo_token": "t", "sandbox": True, "note": "draft"})
        assert dep.status_code == 201, dep.text
        assert dep.json()["status"] == "draft"
        assert upload.called

    # CLI inspect handles missing file cleanly (exit 1, no traceback).
    runner = CliRunner()
    res = runner.invoke(cli.app, ["extraction", "inspect", str(tmp_path / "missing.zip")])
    assert res.exit_code == 1
    assert "error extraction_archive_invalid" in res.output or "error extraction_archive_invalid" in res.stderr

    # Library import_extraction enforces allowed_roots.
    from reprocrowd.config import settings
    from reprocrowd.errors import ApiError
    from reprocrowd.library import Workspace

    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"not a zip")
    monkeypatch.setattr(settings(), "allowed_roots", [Registry().get(pkg).root])
    ws = Workspace()
    with pytest.raises(ApiError) as exc:
        ws.package(pkg).import_extraction(outside)
    assert exc.value.code == "path_not_allowed"

    # Export route keeps pure_ai provenance.
    from reprocrowd.api.app import KEEPS_PURE_AI
    assert ("PUT", "/extraction-archive") in KEEPS_PURE_AI
    assert ("POST", "/extraction-deposits:preview") in KEEPS_PURE_AI
    assert ("POST", "/extraction-deposits") in KEEPS_PURE_AI
