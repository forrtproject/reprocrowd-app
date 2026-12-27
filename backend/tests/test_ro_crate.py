"""Tests for companion RO-Crate 1.1 metadata generation and offline validation."""
from __future__ import annotations

import json
import re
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


def _code_resource(path: str, *, kind: str, ts=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)) -> Resource:
    meta = (
        {"kind": "input", "added_at": ts, "role": "code", "origin": LocalOrigin(path=path.rsplit("/", 1)[-1])}
        if kind == "input"
        else {"kind": "script", "added_at": ts, "template": "r", "generated_hash": "sha256:" + "f" * 64}
    )
    return Resource(name=re.sub(r"[^a-z0-9]+", "-", path.casefold()), path=path, type="file", format=path.rsplit(".", 1)[-1],
                    mediatype="text/plain", bytes=10, hash="sha256:" + "f" * 64, reprocrowd=meta)


def test_track_a_author_script_in_inputs_is_the_instrument():
    from reprocrowd.schemas.jobs import EntrypointRunRecord

    base = _sample_manifest()
    manifest = base.model_copy(update={
        "resources": [*base.resources, *(_code_resource(f"inputs/{n}.R", kind="input") for n in ("analysis", "helper", "blocked", "skipped"))],
        "reprocrowd": base.reprocrowd.model_copy(update={"track": "original_code"}),
    })
    execution = ExecutionEvidence(
        track="original_code",
        run={"exit_code": 0, "created_at": "2026-06-01T12:00:00+00:00"},
        entrypoints=[
            EntrypointRunRecord(id="e1", path="inputs/analysis.R", staged_path="analysis.R", runner="Rscript", status="succeeded"),
            EntrypointRunRecord(id="e2", path="inputs/blocked.R", staged_path="blocked.R", runner="Rscript", status="blocked"),
            EntrypointRunRecord(id="e3", path="inputs/skipped.R", staged_path="skipped.R", runner="Rscript", status="skipped"),
        ],
    )
    crate = ro_crate.build_for_archive(manifest, licenses=_sample_licenses(base), paper=_sample_paper(), execution=execution)
    members = ["datapackage.json", *(r.path for r in manifest.resources)]
    assert ro_crate.validate(crate, members) == []
    by_id = {n["@id"]: n for n in crate["@graph"]}
    action = by_id["#execution-run"]
    assert action["instrument"] == {"@id": "inputs/analysis.R"}
    assert by_id["inputs/analysis.R"]["@type"] == ["File", "SoftwareSourceCode"]
    assert {"@id": "inputs/analysis.R"} not in action["object"]
    assert {"@id": "inputs/scores.csv"} in action["object"]
    # an input that was not launched stays an input
    # so do entrypoints that were blocked or skipped and never ran
    for path in ("inputs/helper.R", "inputs/blocked.R", "inputs/skipped.R"):
        assert {"@id": path} in action["object"]
        assert by_id[path]["@type"] == "File"


def test_track_b_instruments_are_code_files_and_fall_back_to_reprocrowd():
    base = _sample_manifest()
    manifest = base.model_copy(update={"resources": [
        *base.resources, _code_resource("analysis.R", kind="script"), _code_resource("install.R", kind="script"),
        _code_resource("Snakefile", kind="script"),
    ]})
    execution = ExecutionEvidence(track="recreation", run={"exit_code": 0})
    crate = ro_crate.build_for_archive(manifest, licenses=_sample_licenses(base), paper=_sample_paper(), execution=execution)
    assert ro_crate.validate(crate, ["datapackage.json", *(r.path for r in manifest.resources)]) == []
    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert by_id["#execution-run"]["instrument"] == [{"@id": "Snakefile"}, {"@id": "analysis.R"}]
    assert by_id["install.R"]["@type"] == "File"
    assert by_id["analysis.R"]["@type"] == ["File", "SoftwareSourceCode"]

    # A copy without the executed code names ReproCrowd as the instrument.
    crate = ro_crate.build_for_archive(base, licenses=_sample_licenses(base), paper=_sample_paper(), execution=execution)
    assert {n["@id"]: n for n in crate["@graph"]}["#execution-run"]["instrument"] == {"@id": "#reprocrowd"}


def test_file_ids_are_percent_encoded():
    base = _sample_manifest(with_input=False)
    spaced = _code_resource("inputs/my data.R", kind="input")
    manifest = base.model_copy(update={"resources": [*base.resources, spaced]})
    crate = ro_crate.build_for_archive(manifest, licenses=_sample_licenses(base), paper=_sample_paper())
    members = ["datapackage.json", *(r.path for r in manifest.resources)]
    assert ro_crate.validate(crate, members) == []
    by_id = {n["@id"]: n for n in crate["@graph"]}
    assert by_id["inputs/my%20data.R"]["name"] == "inputs/my data.R"
    assert {"@id": "inputs/my%20data.R"} in by_id["./"]["hasPart"]


def _valid_crate() -> tuple[dict, list[str]]:
    manifest = _sample_manifest()
    crate = ro_crate.build_for_archive(manifest, licenses=_sample_licenses(manifest), paper=_sample_paper(),
                                       execution=ExecutionEvidence(track="recreation", run={"exit_code": 0}),
                                       edit_provenance=_sample_provenance())
    members = ["datapackage.json", *(r.path for r in manifest.resources)]
    assert ro_crate.validate(crate, members) == []
    return crate, members


def test_validate_rejects_unflattened_non_software_instrument_and_missing_profile():
    crate, members = _valid_crate()
    by_id = {n["@id"]: n for n in crate["@graph"]}
    by_id["./"]["additionalProperty"] = [{"@type": "PropertyValue", "name": "reprocrowd:provenance_mode", "value": "pure_ai"}]
    assert any("nested object in ./.additionalProperty" in p for p in ro_crate.validate(crate, members))

    crate, members = _valid_crate()
    by_id = {n["@id"]: n for n in crate["@graph"]}
    by_id["#execution-run"]["instrument"] = {"@id": "results_schema.json"}
    assert any("#execution-run.instrument results_schema.json is not software" in p for p in ro_crate.validate(crate, members))

    crate, members = _valid_crate()
    crate["@graph"] = [n for n in crate["@graph"] if n["@id"] != ro_crate.PROCESS_RUN_PROFILE]
    assert any("has no contextual entity" in p for p in ro_crate.validate(crate, members))


# What build_for_archive wrote for an extraction archive before Process Run Crate 0.5 (bare context, nested property values,
# license strings, prefixed digests, integer sizes); validate() must keep accepting it so those ZIPs stay importable.
_LEGACY_EXTRACTION_CRATE = {
    "@context": "https://w3id.org/ro/crate/1.1/context",
    "@graph": [
        {"@id": "ro-crate-metadata.json", "@type": "CreativeWork", "conformsTo": {"@id": "https://w3id.org/ro/crate/1.1"},
         "about": {"@id": "./"}},
        {
            "@id": "./",
            "@type": "Dataset",
            "name": "ReproCrowd extraction package: example-pkg",
            "conformsTo": {"@id": "https://w3id.org/ro/crate/1.1"},
            "hasPart": [{"@id": "datapackage.json"}, {"@id": "licenses.json"}, {"@id": "results_schema.json"}],
            "about": {"@id": "https://doi.org/10.1234/example.2026"},
            "sdPublisher": {"@id": "#reprocrowd"},
            "license": "https://spdx.org/licenses/CC0-1.0",
            "additionalProperty": [{"@type": "PropertyValue", "name": "reprocrowd:provenance_mode", "value": "pure_ai"}],
        },
        {"@id": "#reprocrowd", "@type": "SoftwareApplication", "name": "ReproCrowd", "version": "0.2.0"},
        {"@id": "datapackage.json", "@type": "File", "encodingFormat": "application/json",
         "license": "https://spdx.org/licenses/CC0-1.0"},
        {"@id": "https://doi.org/10.1234/example.2026", "@type": "ScholarlyArticle", "identifier": "https://doi.org/10.1234/example.2026"},
        {"@id": "licenses.json", "@type": "File", "encodingFormat": "application/json", "contentSize": 200,
         "sha256": "sha256:" + "d" * 64, "license": "https://spdx.org/licenses/CC0-1.0"},
        {"@id": "results_schema.json", "@type": "File", "encodingFormat": "application/json", "contentSize": 120,
         "sha256": "sha256:" + "a" * 64, "license": "https://spdx.org/licenses/CC0-1.0"},
    ],
}


def test_validate_accepts_legacy_extraction_crate():
    members = ["datapackage.json", "licenses.json", "results_schema.json", "ro-crate-metadata.json"]
    assert ro_crate.validate(_LEGACY_EXTRACTION_CRATE, members) == []


def test_start_time_comes_from_collected_evidence(client, pkg):
    from test_zenodo import ready

    from reprocrowd import evidence
    from reprocrowd.package import Registry

    ready(client, pkg)
    p = Registry().get(pkg)
    ev = evidence.collect(p)
    assert "started_at" not in ev.run and ev.run["created_at"]
    manifest = p.load()
    licenses = LicenseMap(policy="reprocrowd-licensing/1", rules={}, paper_license=None, files=[])
    crate = ro_crate.build_for_archive(manifest, licenses=licenses, paper=_sample_paper(), execution=ev)
    action = {n["@id"]: n for n in crate["@graph"]}["#execution-run"]
    assert action["startTime"] == datetime.fromisoformat(ev.run["created_at"]).isoformat(timespec="seconds")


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
        by_id = {n["@id"]: n for n in crate["@graph"]}
        action = by_id["#execution-run"]
        assert action["startTime"]
        # The recreation's executed code is its workflow file (the fixture's Snakefile runs the analysis inline).
        assert action["instrument"] == {"@id": "Snakefile"}
        assert by_id["Snakefile"]["@type"] == ["File", "SoftwareSourceCode"]
        assert by_id["./"]["mentions"] == [{"@id": "#execution-run"}, {"@id": "#comparison"}]
        assert {"@id": "comparison.json"} in by_id["#comparison"]["result"]
        lic_files = {f["path"]: f for f in json.loads(z.read("licenses.json"))["files"]}
        assert lic_files["ro-crate-metadata.json"]["license"] == "CC0-1.0"
        assert lic_files["ro-crate-metadata.json"]["rights"] == "ours"
