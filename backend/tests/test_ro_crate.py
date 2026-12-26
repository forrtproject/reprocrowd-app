"""Tests for companion RO-Crate 1.1 metadata generation and offline validation."""
from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone

from reprocrowd import ro_crate
from reprocrowd.schemas.common import Identifier
from reprocrowd.schemas.evidence import ExecutionEvidence
from reprocrowd.schemas.exports import ExcludedFile, ExcludedFiles, LicenseEntry, LicenseMap
from reprocrowd.schemas.manifest import LocalOrigin, Manifest, OtherMeta, PackageMeta, Resource
from reprocrowd.schemas.package_provenance import ExportedComponentProvenance, ExportedEditProvenance
from reprocrowd.schemas.paper import PaperEvidence


def _sample_manifest(*, doi: str | None = "10.1234/example.2026", with_input: bool = True) -> Manifest:
    ts = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    resources = [
        Resource(
            name="results-schema",
            path="results_schema.json",
            type="json",
            format="json",
            mediatype="application/json",
            bytes=120,
            hash="sha256:" + "a" * 64,
            reprocrowd=OtherMeta(kind="export", added_at=ts),
        ),
        Resource(
            name="outputs-results",
            path="outputs/results.json",
            type="json",
            format="json",
            mediatype="application/json",
            bytes=80,
            hash="sha256:" + "b" * 64,
            reprocrowd=OtherMeta(kind="output", added_at=ts),
        ),
        Resource(
            name="report",
            path="report.html",
            type="file",
            format="html",
            mediatype="text/html",
            bytes=500,
            hash="sha256:" + "c" * 64,
            reprocrowd=OtherMeta(kind="report", added_at=ts),
        ),
        Resource(
            name="licenses",
            path="licenses.json",
            type="json",
            format="json",
            mediatype="application/json",
            bytes=200,
            hash="sha256:" + "d" * 64,
            reprocrowd=OtherMeta(kind="export", added_at=ts),
        ),
    ]
    if with_input:
        resources.append(
            Resource(
                name="in-scores",
                path="inputs/scores.csv",
                type="file",
                format="csv",
                mediatype="text/csv",
                bytes=42,
                hash="sha256:" + "e" * 64,
                reprocrowd={
                    "kind": "input",
                    "added_at": ts,
                    "role": "data",
                    "origin": LocalOrigin(path="scores.csv"),
                },
            )
        )
    return Manifest(
        name="example-pkg",
        title="A Very Long Synthetic Paper Title About Reproducibility Across Multiple Scientific Disciplines",
        resources=resources,
        reprocrowd=PackageMeta(
            track="recreation",
            created_at=ts,
            identifier=Identifier(scheme="doi", value=doi) if doi else None,
            identifiers={"doi": doi} if doi else {},
        ),
    )


def _sample_licenses(manifest: Manifest) -> LicenseMap:
    files = [LicenseEntry(path="datapackage.json", kind="manifest", rights="ours", license="CC0-1.0")]
    for r in manifest.resources:
        if r.reprocrowd.kind == "input":
            files.append(LicenseEntry(path=r.path, kind="input", rights="third-party", license=None, source_license="CC-BY-4.0"))
        elif r.reprocrowd.kind in ("output", "report"):
            files.append(LicenseEntry(path=r.path, kind=r.reprocrowd.kind, rights="ours", license="CC-BY-4.0"))
        else:
            files.append(LicenseEntry(path=r.path, kind=r.reprocrowd.kind, rights="ours", license="CC0-1.0"))
    files.append(LicenseEntry(path="ro-crate-metadata.json", kind="export", rights="ours", license="CC0-1.0"))
    return LicenseMap(policy="reprocrowd-licensing/1", rules={"metadata": "CC0-1.0"}, paper_license=None, files=files)


def _sample_paper() -> PaperEvidence:
    return PaperEvidence(
        access="closed",
        pdf_status="no_licensed_pdf",
        passages=[],
    )


def _sample_provenance(mode: str = "pure_ai") -> ExportedEditProvenance:
    components = {
        name: ExportedComponentProvenance(component=name, status="pure_ai" if mode == "pure_ai" else "edited_ai")
        for name in ("inputs", "extraction", "code", "run", "report")
    }
    return ExportedEditProvenance(mode=mode, components=components)


def test_build_for_archive_reproduction_and_process_run():
    manifest = _sample_manifest()
    licenses = _sample_licenses(manifest)
    execution = ExecutionEvidence(
        track="recreation",
        run={"exit_code": 0, "started_at": "2026-06-01T12:00:00Z", "finished_at": "2026-06-01T12:01:00Z"},
    )
    crate = ro_crate.build_for_archive(
        manifest,
        licenses=licenses,
        paper=_sample_paper(),
        execution=execution,
        edit_provenance=_sample_provenance("pure_ai"),
        published_at=datetime(2026, 6, 1, 12, 5, tzinfo=timezone.utc),
    )

    members = ["datapackage.json", *(r.path for r in manifest.resources), "ro-crate-metadata.json"]
    assert ro_crate.validate(crate, members) == []
    assert crate["@context"] == [
        "https://w3id.org/ro/crate/1.1/context",
        {"sha256": "https://w3id.org/ro/terms/workflow-run#sha256"},
    ]

    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert by_id["ro-crate-metadata.json"]["@type"] == "CreativeWork"
    assert by_id["ro-crate-metadata.json"]["about"] == {"@id": "./"}

    root = by_id["./"]
    assert root["@type"] == "Dataset"
    assert root["about"] == {"@id": "https://doi.org/10.1234/example.2026"}
    assert root["mentions"] == [{"@id": "#execution-run"}, {"@id": "#comparison"}]
    assert root["conformsTo"] == {"@id": "https://w3id.org/ro/wfrun/process/0.5"}
    assert by_id["ro-crate-metadata.json"]["conformsTo"] == {"@id": "https://w3id.org/ro/crate/1.1"}
    assert by_id["https://w3id.org/ro/wfrun/process/0.5"] == {
        "@id": "https://w3id.org/ro/wfrun/process/0.5", "@type": "CreativeWork", "name": "Process Run Crate", "version": "0.5",
    }
    # flattened: property values and licenses are contextual entities
    assert root["additionalProperty"] == {"@id": "#root-prop-provenance-mode"}
    assert by_id["#root-prop-provenance-mode"] == {
        "@id": "#root-prop-provenance-mode", "@type": "PropertyValue", "name": "reprocrowd:provenance_mode", "value": "pure_ai",
    }
    assert root["license"] == {"@id": "https://spdx.org/licenses/CC-BY-4.0"}
    assert by_id["https://spdx.org/licenses/CC-BY-4.0"] == {
        "@id": "https://spdx.org/licenses/CC-BY-4.0", "@type": "CreativeWork", "name": "CC-BY-4.0",
        "url": "https://spdx.org/licenses/CC-BY-4.0",
    }
    assert by_id["#reprocrowd"]["url"] == "https://github.com/forrtproject/reprocrowd-app"

    scores = by_id["inputs/scores.csv"]
    assert scores["contentSize"] == "42"
    assert scores["sha256"] == "e" * 64
    assert scores["name"] == "inputs/scores.csv"

    # datapackage.json avoids a size/hash cycle
    assert "contentSize" not in by_id["datapackage.json"]
    assert "sha256" not in by_id["datapackage.json"]

    action = by_id["#execution-run"]
    assert action["@type"] == "CreateAction"
    assert action["actionStatus"] == "http://schema.org/CompletedActionStatus"
    assert action["startTime"] == "2026-06-01T12:00:00+00:00"
    assert action["endTime"] == "2026-06-01T12:01:00+00:00"
    assert action["instrument"] == {"@id": "#reprocrowd"}  # no executed code in this sample
    assert {"@id": "inputs/scores.csv"} in action["object"]
    assert {"@id": "results_schema.json"} in action["object"]
    assert action["result"] == [{"@id": "outputs/results.json"}]

    comparison = by_id["#comparison"]
    assert comparison["@type"] == "CreateAction"
    assert comparison["name"] == "ReproCrowd comparison and report"
    assert comparison["instrument"] == {"@id": "#reprocrowd"}
    assert comparison["object"] == [{"@id": "outputs/results.json"}]
    assert comparison["result"] == [{"@id": "report.html"}]
    assert comparison["endTime"] == "2026-06-01T12:05:00+00:00"


def test_build_for_archive_without_inputs_records_external_entities():
    manifest = _sample_manifest(with_input=False)
    licenses = _sample_licenses(manifest)
    excluded = ExcludedFiles(
        note="Omitted",
        files=[
            ExcludedFile(
                name="in-scores",
                path="inputs/scores.csv",
                kind="input",
                group="inputs",
                bytes=42,
                hash="sha256:" + "e" * 64,
                origin={"type": "local", "path": "/Users/secret/scores.csv"},
            )
        ],
    )
    execution = ExecutionEvidence(track="recreation", run={"exit_code": 0})
    crate = ro_crate.build_for_archive(
        manifest,
        licenses=licenses,
        paper=_sample_paper(),
        execution=execution,
        excluded=excluded,
    )

    members = ["datapackage.json", *(r.path for r in manifest.resources), "ro-crate-metadata.json"]
    assert ro_crate.validate(crate, members, excluded_paths=["inputs/scores.csv"]) == []
    by_id = {n["@id"]: n for n in crate["@graph"]}
    has_part = {ref["@id"] for ref in by_id["./"]["hasPart"]}
    assert "inputs/scores.csv" not in has_part
    assert "#excluded-1" not in has_part
    ext = by_id["#excluded-1"]
    assert ext["name"] == "inputs/scores.csv"
    assert ext["sha256"] == "e" * 64
    assert ext["contentSize"] == "42"
    assert "url" not in ext
    assert "/Users/secret" not in json.dumps(crate)
    assert {"@id": "#excluded-1"} in by_id["#execution-run"]["object"]


def test_validate_catches_invalid_crates():
    bad_empty = {"@context": "https://example.org/wrong", "@graph": []}
    probs = ro_crate.validate(bad_empty, ["datapackage.json"])
    assert any("@context" in p for p in probs)
    assert any("missing metadata descriptor" in p for p in probs)
    assert any("missing root Dataset" in p for p in probs)

    crate = {
        "@context": "https://w3id.org/ro/crate/1.1/context",
        "@graph": [
            {"@id": "ro-crate-metadata.json", "@type": "CreativeWork", "about": {"@id": "./"}},
            {
                "@id": "./",
                "@type": "Dataset",
                "hasPart": [{"@id": "datapackage.json"}, {"@id": "fulltext/paper.md"}, {"@id": "inputs/raw.csv"}],
                "mentions": {"@id": "#missing"},
            },
            {"@id": "datapackage.json", "@type": "File"},
            {"@id": "fulltext/paper.md", "@type": "File"},
            {"@id": "inputs/raw.csv", "@type": "File"},
        ],
    }
    probs = ro_crate.validate(crate, ["datapackage.json", "other.json"], excluded_paths=["inputs/raw.csv"])
    assert any("other.json" in p for p in probs)
    assert any("fulltext/paper.md" in p for p in probs)
    assert any("inputs/raw.csv" in p for p in probs)
    assert any("#missing" in p for p in probs)


def test_spdx_aliases_and_root_name_without_paper_title():
    from reprocrowd.schemas.paper import PublishedPdf

    long_title = "This Twelve Word Synthetic Paper Title Appears Verbatim Inside The Source Article Body"
    manifest = _sample_manifest(with_input=False).model_copy(update={"title": long_title})
    licenses = _sample_licenses(manifest)
    paper = PaperEvidence(
        access="open",
        pdf_status="annotated",
        pdf=PublishedPdf(
            path="paper/annotated.pdf",
            source_url="https://example.org/paper.pdf",
            source_license="cc-by",
            source_sha256="1" * 64,
            source_title=long_title,
            source_authors=["Ada Lovelace"],
        ),
        passages=[],
    )
    crate = ro_crate.build_for_archive(manifest, licenses=licenses, paper=paper)
    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert by_id["https://doi.org/10.1234/example.2026"]["name"] == long_title
    assert by_id["https://doi.org/10.1234/example.2026"]["license"] == {"@id": "https://spdx.org/licenses/CC-BY-4.0"}
    assert by_id["https://spdx.org/licenses/CC-BY-4.0"]["@type"] == "CreativeWork"
    assert "conformsTo" not in by_id["./"]  # no execution evidence: plain RO-Crate, not a Process Run Crate
    assert "https://w3id.org/ro/wfrun/process/0.5" not in by_id
    assert long_title not in by_id["./"]["name"]
    assert by_id["./"]["name"] == "ReproCrowd recreation archive: example-pkg"
    assert ro_crate._spdx_url("public-domain") == "https://spdx.org/licenses/PDM-1.0"
    assert ro_crate._spdx_url("cc0") == "https://spdx.org/licenses/CC0-1.0"


def test_archive_endpoint_emits_valid_ro_crate(client, pkg):
    from test_zenodo import ready

    ready(client, pkg)
    r = client.put(f"/v1/packages/{pkg}/archive")
    assert r.status_code == 200, r.text
    info = r.json()
    from reprocrowd.package import Registry

    zip_path = Registry().get(pkg).path(info["path"])
    with zipfile.ZipFile(zip_path) as z:
        assert "ro-crate-metadata.json" in z.namelist()
        crate = json.loads(z.read("ro-crate-metadata.json"))
        assert ro_crate.validate(crate, z.namelist()) == []
        lic_files = {f["path"]: f for f in json.loads(z.read("licenses.json"))["files"]}
        assert lic_files["ro-crate-metadata.json"]["license"] == "CC0-1.0"
        assert lic_files["ro-crate-metadata.json"]["rights"] == "ours"
