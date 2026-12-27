"""Deterministic scoring of standalone paper extraction against external synthetic references."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from reprocrowd import cli, extraction_eval, extraction_stage, package_provenance
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
from reprocrowd.extraction_stage import ExtractionCall, PaperExtraction
from reprocrowd.library import Workspace
from reprocrowd.main_claims import ClaimEstimate, ClaimPassage, MainClaim, MainClaims
from reprocrowd.package import Registry
from reprocrowd.same_results import LinkedGroup, LinkedNumber, SameResults
from reprocrowd.schemas.curation import Ref, Target, TargetBundle
from reprocrowd.schemas.document import Document, DocumentSource, Paragraph, Section, Sentence, Table
from reprocrowd.schemas.extraction_eval import (
    ExtractionReference,
    ReferenceBundle,
    ReferenceClaim,
    ReferenceSameResultGroup,
    ReferenceTarget,
)
from test_automation import client, new_package  # noqa: F401


def _synthetic_doc() -> Document:
    return Document(
        title="Synthetic Study",
        source=DocumentSource(method="parse", format="jats", fulltexts=["ft-1"]),
        sections=[
            Section(
                id="sec1",
                title="Results",
                level=1,
                paragraphs=[
                    Paragraph(
                        id="sec1.p1",
                        sentences=[
                            Sentence(id="sec1.p1.s1", text="Mean difference was 5.20 ms."),
                            Sentence(id="sec1.p1.s2", text="The p-value was .05."),
                            Sentence(id="sec1.p1.s3", text="Extra sentence not in reference."),
                        ],
                    )
                ],
            )
        ],
        tables=[
            Table(
                id="tab1",
                label="Table 1",
                section="sec1",
                caption=[Sentence(id="tab1.s1", text="Summary statistics.")],
                rows=[["Metric", "Value"], ["Mean", "5.20"]],
            )
        ],
    )


def _extraction() -> PaperExtraction:
    t1 = Target(
        id="T001", type="number", description="Mean diff", expected=5.2, printed="5.20", decimals=2, unit="ms",
        refs=[Ref(extraction="ex1", id="sec1.p1.s1")], bundle="B001", role="point",
    )
    t2 = Target(
        id="T002", type="number", description="p value", expected=0.05, printed=".05", decimals=2,
        refs=[Ref(extraction="ex1", id="sec1.p1.s2")], bundle="B001", role="p_value",
    )
    t3 = Target(
        id="T003", type="table", description="Table 1", expected=[["Metric", "Value"], ["Mean", "5.20"]],
        refs=[Ref(extraction="ex1", id="tab1")],
    )
    t4 = Target(
        id="T004", type="number", description="False positive", expected=99.0, printed="99.0", decimals=1,
        refs=[Ref(extraction="ex1", id="sec1.p1.s3")],
    )
    bundle = TargetBundle(id="B001", description="Main finding", refs=[Ref(extraction="ex1", id="sec1.p1.s1")])
    sr_group = LinkedGroup(
        members=[
            LinkedNumber(key="T001", target="T001", printed="5.20", description="Mean diff", place="sec1"),
            LinkedNumber(key="T003[1,1]", target="T003", row=1, col=1, printed="5.20", description="Table 1", place="tab1"),
        ],
        by_person=False,
        agreement="same",
    )
    ambig_group = LinkedGroup(
        members=[
            LinkedNumber(key="T001", target="T001", printed="5.20", description="Mean diff", place="sec1"),
            LinkedNumber(key="T002", target="T002", printed=".05", description="p value", place="sec1"),
        ],
        by_person=False,
        agreement="conflict",
    )
    claim = MainClaim(
        id="C1",
        quotes=[ClaimPassage(extraction="ex1", id="sec1.p1.s1", text="Mean difference was 5.20 ms.", place="sec1")],
        direct=[ClaimEstimate(key="T001", target="T001", printed="5.20", description="Mean diff", place="sec1")],
        context=[],
        not_extracted=[],
        by_person=False,
        corrected=False,
    )
    return PaperExtraction(
        sha256="sha256:" + "a" * 64,
        texts=[],
        targets=[t1, t2, t3, t4],
        bundles=[bundle],
        origins=[],
        calls=[ExtractionCall(run="run1", call="c1", recipe="targets/windy-russet-thicket", model="m1",
                              shown={"passages": ["sec1.p1.s1", "sec1.p1.s2", "tab1"], "characters": 50})],
        same_results=SameResults(linked=[sr_group, ambig_group], unsure=[], separated=[], search=None, stale=False, changed_targets=[], numbers=4),
        main_claims=MainClaims(claims=[claim], removed=[], search=None, stale=False, changed_targets=[]),
    )


def test_evaluate_matches_by_place_and_value_ignoring_ids():
    doc = _synthetic_doc()
    ext = _extraction()
    ref = ExtractionReference(
        paper_id="syn-1",
        targets=[
            ReferenceTarget(id="REF-99", type="number", expected="5.2", unit="ms", refs=["sec1.p1.s1"], bundle="RB1", role="point"),
            ReferenceTarget(id="REF-88", type="number", expected="0.05", refs=["sec1.p1.s2"], bundle="RB1", role="p_value"),
            ReferenceTarget(id="REF-77", type="table", expected=[["Metric", "Value"], ["Mean", "5.20"]], table_label="Table 1"),
            ReferenceTarget(id="REF-66", type="number", expected="12.3", refs=["sec1.p1.s9"]),  # missed target & passage
        ],
        bundles=[ReferenceBundle(id="RB1", members=["REF-99", "REF-88"])],
        same_results=[
            ReferenceSameResultGroup(members=["REF-99", "REF-77"], ambiguous=False),
            ReferenceSameResultGroup(members=["REF-99", "REF-88"], ambiguous=True),
        ],
        main_claims=[ReferenceClaim(sentences=["sec1.p1.s1"], direct_targets=["REF-99"])],
    )
    ev = extraction_eval.evaluate(ext, ref, document=doc)
    assert ev.reference_paper_id == "syn-1"
    assert ev.targets.overall.matched == 3
    assert ev.targets.overall.predicted == 4
    assert ev.targets.overall.reference == 4
    assert ev.targets.overall.precision == pytest.approx(0.75)
    assert ev.targets.overall.recall == pytest.approx(0.75)
    assert ev.targets.text.matched == 2
    assert ev.targets.text.predicted == 3
    assert ev.targets.text.reference == 3
    assert ev.targets.table.matched == 1
    assert ev.targets.table.precision == pytest.approx(1.0)
    assert ev.targets.table.recall == pytest.approx(1.0)
    assert ev.targets.exact_value_rate == pytest.approx(1.0)
    assert ev.targets.unit_match_rate == pytest.approx(1.0)
    assert ev.targets.type_match_rate == pytest.approx(1.0)
    assert ev.passages.reference_passages == 4
    assert ev.passages.recalled_passages == 3
    assert ev.passages.recall == pytest.approx(0.75)
    assert ev.passages.text_excluded_fraction is not None and 0.0 < ev.passages.text_excluded_fraction < 1.0
    assert ev.bundles.pairwise.matched == 1 and ev.bundles.pairwise.precision == pytest.approx(1.0)
    assert ev.bundles.role_accuracy == pytest.approx(1.0)
    assert ev.same_results.ambiguous_pairs_excluded == 1
    assert ev.same_results.pairwise.matched == 1 and ev.same_results.pairwise.precision == pytest.approx(1.0)
    assert ev.main_claims.sentences.matched == 1 and ev.main_claims.sentences.f1 == pytest.approx(1.0)
    assert ev.main_claims.direct_estimates.matched == 1 and ev.main_claims.direct_estimates.f1 == pytest.approx(1.0)


def test_evaluate_package_api_library_cli_and_provenance(client, tmp_path, monkeypatch):  # noqa: F811
    url = new_package(client, tmp_path, name="evalpkg", track=None, data=False)
    pkg = Registry().get(url.rsplit("/", 1)[1])
    assert client.post(url + "/extraction", json={}).status_code == 200
    snap = client.post(url + "/extraction/snapshots").json()
    live = client.get(url + "/extraction").json()
    assert live["targets"]
    first = live["targets"][0]
    ref = ExtractionReference(
        paper_id="fixture",
        targets=[
            ReferenceTarget(
                id="R1",
                type=first["type"],
                expected=first.get("printed") if first["type"] == "number" else first.get("expected"),
                unit=first.get("unit"),
                refs=[r["id"] for r in first["refs"]],
            )
        ],
    )
    ref_file = tmp_path / "ref.json"
    ref_file.write_text(ref.model_dump_json(indent=2), encoding="utf-8")

    # Seed a call duration/token record so cost aggregation is exercised.
    call_dir = next(pkg.root.glob("llm-calls/*"))
    call_meta = json.loads((call_dir / "call.json").read_text(encoding="utf-8"))
    call_meta["duration_ms"] = 1250
    (call_dir / "call.json").write_text(json.dumps(call_meta), encoding="utf-8")

    prov_before = package_provenance.get(pkg).mode
    r_live = client.post(url + "/extraction:evaluate", json={"reference_path": str(ref_file)})
    assert r_live.status_code == 200, r_live.text
    ev_live = r_live.json()
    assert ev_live["snapshot_number"] is None
    assert ev_live["targets"]["overall"]["matched"] == 1
    assert ev_live["cost"]["calls"] >= 1
    assert ev_live["cost"]["duration_s"] >= 1.25
    assert package_provenance.get(pkg).mode == prov_before

    r_snap = client.post(url + "/extraction:evaluate", json={"reference_path": str(ref_file), "snapshot": snap["number"]})
    assert r_snap.status_code == 200, r_snap.text
    assert r_snap.json()["snapshot_number"] == snap["number"]
    assert r_snap.json()["extraction_sha256"] == snap["sha256"]

    # Library
    handle = Workspace(settings()).package(pkg.id)
    assert handle.evaluate_extraction(ref_file, snapshot=snap["number"]).targets.overall.matched == 1

    # CLI
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: client.post(f"/v1{path}", json=body).json())
    res = CliRunner().invoke(cli.app, ["extraction", "evaluate", pkg.id, "--reference", str(ref_file), "--snapshot", str(snap["number"])])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["targets"]["overall"]["matched"] == 1


def test_evaluate_rejects_symlink_outside_allowed_roots_and_invalid_json(client, tmp_path, monkeypatch):  # noqa: F811
    url = new_package(client, tmp_path, name="safe", track=None, data=False)
    real = tmp_path / "real-ref.json"
    real.write_text('{"schema_version": "1.0", "targets": []}', encoding="utf-8")
    link = tmp_path / "link-ref.json"
    os.symlink(real, link)
    r = client.post(url + "/extraction:evaluate", json={"reference_path": str(link)})
    assert r.status_code == 422 and r.json()["code"] == "reference_invalid"

    bad = tmp_path / "bad-ref.json"
    bad.write_text("{not json", encoding="utf-8")
    r_bad = client.post(url + "/extraction:evaluate", json={"reference_path": str(bad)})
    assert r_bad.status_code == 422 and r_bad.json()["code"] == "reference_invalid"

    monkeypatch.setattr(settings(), "allowed_roots", [tmp_path / "allowed"])
    r_out = client.post(url + "/extraction:evaluate", json={"reference_path": str(real)})
    assert r_out.status_code == 403 and r_out.json()["code"] == "path_not_allowed"
