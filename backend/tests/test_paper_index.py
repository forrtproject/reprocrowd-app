"""Tests for per-paper publication index and paper-level RO-Crate Collection export."""
from __future__ import annotations

import json
import os
import zipfile
from datetime import datetime, timezone

import httpx
import pytest
import respx
from pydantic import ValidationError
from typer.testing import CliRunner

from reprocrowd import cli, paper_index, ro_crate
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
from reprocrowd.library import Workspace
from reprocrowd.package import Registry
from reprocrowd.schemas.common import Identifier
from reprocrowd.schemas.paper_index import IndexedPackage, PaperIndex, PaperIndexSummary


def _make_extraction_and_repro_zips(client, pkg: str, tmp_path):
    from test_zenodo import ready

    ready(client, pkg)
    src = Registry().get(pkg)
    src_doi = src.load().reprocrowd.identifiers.get("doi") or (
        src.load().reprocrowd.identifier.value if src.load().reprocrowd.identifier and src.load().reprocrowd.identifier.scheme == "doi" else None
    )
    r_ext = client.put(f"/v1/packages/{pkg}/extraction-archive")
    assert r_ext.status_code == 200, r_ext.text
    ext_zip = src.path(r_ext.json()["path"])

    r_arch = client.put(f"/v1/packages/{pkg}/archive")
    assert r_arch.status_code == 200, r_arch.text
    repro_zip = src.path(r_arch.json()["path"])
    return src_doi, ext_zip, repro_zip


def test_build_from_zips_local_and_zenodo_with_lineage_and_ro_crate(client, pkg, tmp_path):
    src_doi, ext_zip, repro_zip = _make_extraction_and_repro_zips(client, pkg, tmp_path)
    assert src_doi is not None

    with respx.mock(assert_all_called=False) as router:
        router.get("http://sandbox.zenodo.test/api/records").mock(
            return_value=httpx.Response(
                200,
                json={
                    "hits": {
                        "hits": [
                            {
                                "id": 1001,
                                "doi": "10.5072/zenodo.1001",
                                "links": {"self_html": "https://sandbox.zenodo.org/records/1001"},
                                "metadata": {
                                    "title": "Extraction for Target Paper",
                                    "upload_type": "dataset",
                                    "keywords": ["ReproCrowd", "reproduction extraction", "targets"],
                                    "creators": [{"name": "Team A"}],
                                    "publication_date": "2026-06-01",
                                    "related_identifiers": [
                                        {"identifier": src_doi, "relation": "isSupplementTo", "scheme": "doi"}
                                    ],
                                },
                            },
                            {
                                "id": 1002,
                                "doi": "10.5072/zenodo.1002",
                                "links": {"self_html": "https://sandbox.zenodo.org/records/1002"},
                                "metadata": {
                                    "title": "Computational reproduction of Target Paper",
                                    "upload_type": "publication",
                                    "keywords": ["ReproCrowd", "computational reproducibility"],
                                    "creators": [{"name": "Team B"}],
                                    "publication_date": "2026-06-05",
                                    "related_identifiers": [
                                        {"identifier": src_doi, "relation": "reviews", "scheme": "doi"},
                                        {"identifier": "10.5072/zenodo.1001", "relation": "isDerivedFrom", "scheme": "doi"},
                                    ],
                                },
                            },
                        ]
                    }
                },
            )
        )

        # Combine ZIPs, local registry, and mocked Zenodo records.
        idx = paper_index.build(
            src_doi,
            zip_paths=[ext_zip, repro_zip],
            include_local=True,
            include_zenodo=True,
            sandbox=True,
        )
        assert idx.paper.doi == src_doi
        assert set(idx.summary.by_kind.keys()) == {"extraction", "original_code", "recreation", "descriptive"}
        # Both the extraction ZIP and reproduction ZIP stay distinct (no collision on paper DOI).
        assert idx.summary.by_kind["extraction"] == 2  # extraction ZIP + Zenodo extraction record
        assert idx.summary.by_kind["recreation"] == 1  # reproduction ZIP (merged with local package by archive_sha256)
        assert idx.summary.by_kind["original_code"] == 1  # Zenodo "computational reproducibility" record
        assert any(e.relation == "isDerivedFrom" and e.target_identifier == "10.5072/zenodo.1001" for e in idx.lineage)

        # Paper-level RO-Crate Collection export.
        crate = paper_index.to_ro_crate(idx)
        assert crate["@context"] == ro_crate.CONTEXT
        assert ro_crate.validate(crate, []) == []
        by_id = {n["@id"]: n for n in crate["@graph"]}
        assert by_id["./"]["@type"] == ["Dataset", "Collection"]
        assert by_id["./"]["about"] == {"@id": f"https://doi.org/{src_doi}"}
        assert by_id[f"https://doi.org/{src_doi}"]["@type"] == "ScholarlyArticle"
        assert by_id["https://doi.org/10.5072/zenodo.1002"]["isBasedOn"] == {"@id": "https://doi.org/10.5072/zenodo.1001"}

        # HTTP endpoint (JSON and RO-Crate with application/ld+json).
        r_json = client.get("/v1/papers/index", params={"doi": src_doi, "include_local": True, "include_zenodo": True, "sandbox": True})
        assert r_json.status_code == 200, r_json.text
        parsed = PaperIndex.model_validate(r_json.json())
        assert parsed.summary.total_packages >= 3

        r_rc = client.get(
            "/v1/papers/index",
            params={"doi": src_doi, "include_local": True, "include_zenodo": True, "sandbox": True, "format": "ro-crate"},
        )
        assert r_rc.status_code == 200, r_rc.text
        assert "application/ld+json" in r_rc.headers["content-type"]
        assert r_rc.json()["@graph"][1]["@type"] == ["Dataset", "Collection"]


def test_ro_crate_property_ids_stay_distinct_across_packages():
    from reprocrowd.schemas.exports import Paper

    packages = [
        IndexedPackage(id="p1", package_kind="extraction", source="zenodo", doi="10.5072/zenodo.1001", verdict_status="reproduced",
                       archive_sha256="sha256:" + "a" * 64),
        IndexedPackage(id="p2", package_kind="recreation", source="zenodo", doi="10.5072/zenodo.1002", verdict_status="not_reproduced"),
    ]
    idx = PaperIndex(
        paper=Paper(doi="10.1234/target", title="Target"),
        generated_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        packages=packages,
        summary=PaperIndexSummary(total_packages=2, by_kind={"extraction": 1, "original_code": 0, "recreation": 1, "descriptive": 0},
                                  unique_target_sets=0),
    )
    crate = ro_crate.for_paper_index(idx)
    assert ro_crate.validate(crate, []) == []
    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert len(by_id) == len(crate["@graph"])  # no duplicate @id

    def props(eid: str) -> dict[str, tuple[str, str]]:
        refs = by_id[eid]["additionalProperty"]
        return {by_id[r["@id"]]["name"]: (r["@id"], by_id[r["@id"]]["value"]) for r in refs}

    first, second = props("https://doi.org/10.5072/zenodo.1001"), props("https://doi.org/10.5072/zenodo.1002")
    assert set(first) == set(second) == {"reprocrowd:package_kind", "reprocrowd:source", "reprocrowd:verdict_status"}
    for name in first:
        assert first[name][0] != second[name][0]
    assert first["reprocrowd:package_kind"][1] == "extraction" and second["reprocrowd:package_kind"][1] == "recreation"
    assert first["reprocrowd:verdict_status"][1] == "reproduced" and second["reprocrowd:verdict_status"][1] == "not_reproduced"
    assert by_id["https://doi.org/10.5072/zenodo.1001"]["sha256"] == "a" * 64
    assert not any(n["@id"].startswith("#root-") for n in crate["@graph"])


def test_deduplicates_by_doi_and_archive_sha256(client, pkg, tmp_path):
    src_doi, ext_zip, _ = _make_extraction_and_repro_zips(client, pkg, tmp_path)
    idx = paper_index.build(src_doi, zip_paths=[ext_zip, ext_zip])
    assert idx.summary.total_packages == 1
    assert idx.summary.by_kind == {"extraction": 1, "original_code": 0, "recreation": 0, "descriptive": 0}


def test_schema_validators_and_security_guards(client, pkg, tmp_path, monkeypatch):
    # Malformed DOI raises ValidationError (not ApiError).
    with pytest.raises(ValidationError):
        IndexedPackage(id="p1", package_kind="extraction", source="zenodo", doi="not-a-doi")

    # Incomplete by_kind rejected.
    with pytest.raises(ValidationError):
        PaperIndexSummary(total_packages=0, by_kind={"extraction": 0}, unique_target_sets=0)

    # CLI offline --zip rejects symlink cleanly.
    runner = CliRunner()
    real = tmp_path / "real.zip"
    with zipfile.ZipFile(real, "w") as z:
        z.writestr("a.txt", "hello")
    if os.name != "nt":
        link = tmp_path / "link.zip"
        link.symlink_to(real)
        res = runner.invoke(cli.app, ["paper", "index", "--zip", str(link), "--no-local"])
        assert res.exit_code == 1
        assert "extraction_archive_invalid" in res.output or "extraction_archive_invalid" in res.stderr

    # Oversized compressed archive rejected before full inventory scan.
    from reprocrowd import extraction_archive

    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.bin", b"\x00" * (extraction_archive.MAX_ZIP_UNCOMPRESSED + 1024))
    with pytest.raises(ApiError) as exc:
        paper_index.from_zips([bomb])
    assert exc.value.code == "extraction_archive_invalid"

    # Library paper_index enforces allowed_roots on zip_paths.
    monkeypatch.setattr(settings(), "allowed_roots", [Registry().get(pkg).root])
    with pytest.raises(ApiError) as exc2:
        Workspace().paper_index(zip_paths=[real])
    assert exc2.value.code == "path_not_allowed"
