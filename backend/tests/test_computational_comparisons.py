"""Computational claims with labels, coordinated estimates and repeat plots."""
import io
import json

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject

from reprocrowd import original_code, original_code_run
from reprocrowd.table_layout import blinded_grid
from test_original_code_e2e import claim, confined, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_track_a_assist import assist, ok  # noqa: F401


def test_null_subheaders_are_labels_only_when_no_result_is_printed(confined, pkg_a, tmp_path):
    grid = [["Task", "Scores", ""], ["", "Mean", "SE"], ["Reading", "5.2", "0.3"]]
    mean, se = ({"row": 1, "col": name} for name in ("mean", "se"))
    blank, other = ({"row": 1, "col": name} for name in ("blank", "other"))
    slots = [[[None, None], [mean, se]], [[blank, None], [mean, se]],
             [[other, None], [mean, se]], [[None, None], [mean, None]]]
    mappings = [mapping(f"T{i:03}", artifact_relpath="res.csv", kind="table_cells",
                        selector={"omit_header": True, "omit_row_labels": True, "cells": cells})
                for i, cells in enumerate(slots, 1)]
    code = writes(res__csv="mean,se,blank,other\n5.2,0.3,,Median\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=mappings,
                       targets=[target(grid, type="table", description=f"Task {i}") for i in range(len(slots))])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    report(confined, url)
    rows = pkg_a.read_json("comparison.json")["rows"]
    assert [(r["matched"], r["total"]) for r in rows] == [(2, 2), (2, 2), (2, 2), (1, 2)]
    assert [r["cells"][1][1]["status"] for r in rows] == ["match", "missing", "deviation", "match"]
    assert rows[-1]["cells"][2][2]["status"] == "missing"
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "verified"
    assert claim(v, "T003")["status"] == "verified" and "label differs" in claim(v, "T003")["reason"]
    for tid in ("T002", "T004"):
        assert claim(v, tid)["blocker_code"] == "incomplete_table_extraction"


def test_design_levels_and_wave_subheader_share_the_blinded_layout(confined, pkg_a, tmp_path):
    rows = [["Repeated items", "Mean"], ["", "Wave 1"], ["2", "6.2"], ["4", "5.1"]]
    ambiguous = [["Rate", "Mean"], *rows[1:]]
    assert blinded_grid(rows)[1:] == [[None, "Wave 1"], ["2", "#"], ["4", "#"]]
    assert blinded_grid(ambiguous)[2][0].startswith("#")
    selector = {"omit_header": True, "omit_row_labels": True, "cells": [[None], [{"row": 1, "col": "m"}], [{"row": 2, "col": "m"}]]}
    mappings = [mapping(tid, artifact_relpath="res.csv", kind="table_cells", selector=selector) for tid in ("T001", "T002")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="m\n6.2\n5.1\n")}, mappings=mappings,
                       targets=[target(grid, type="table") for grid in (rows, ambiguous)])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    report(confined, url)
    first, second = pkg_a.read_json("comparison.json")["rows"]
    assert (first["status"], first["matched"], first["total"]) == ("match", 2, 2)
    assert (second["status"], second["matched"], second["total"]) == ("deviation", 2, 4)
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "verified"
    assert claim(v, "T002")["blocker_code"] == "incomplete_table_extraction"


def test_axis_punctuation_is_immaterial_but_a_text_finding_can_fail(confined, pkg_a, tmp_path):
    grid = [["Phase", "Cue", "Mean", "Finding"], ["Learning", "Blue-card choice", "5.2", "significant"]]
    outputs = ["BLUE–CARD-CHOICE,5.2,significant", "Other,5.2,significant", "Blue-card choice,5.2,not significant"]
    code = writes(**{f"s{i}__csv": f"Phase,Cue,Mean,Finding\nLearning,{line}\n" for i, line in enumerate(outputs)})
    mappings = [mapping(f"T{i+1:03}", artifact_relpath=f"s{i}.csv", kind="csv_table", selector={}) for i in range(len(outputs))]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=mappings,
                       targets=[target(grid, type="table", description=f"Reading {i}") for i in range(len(outputs))])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    assert report(confined, url)["reproduced"] == "2/3"
    first, second, third = pkg_a.read_json("comparison.json")["rows"]
    assert first["cells"][1][1]["status"] == "match" and not first.get("note")
    assert second["status"] == "match" and "label differs" in second["note"]
    assert third["status"] == "deviation" and third["cells"][1][3]["status"] == "deviation"
    v = verdict_of(confined, url)
    assert claim(v, "T002")["status"] == "verified" and "label differs" in claim(v, "T002")["reason"]
    assert claim(v, "T003")["status"] == "failed_verification"


def citations(client, pkg, tmp_path, paragraphs):
    url = f"/v1/packages/{pkg.id}"
    paper = tmp_path / "synthetic.jats.xml"
    paper.write_text("<article><body><sec><title>Results</title>" + "".join(f"<p>{p}</p>" for p in paragraphs)
                     + "</sec></body></article>")
    ft = client.post(url + "/fulltexts", json={"path": str(paper)})
    ex = client.post(url + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text

    def cited(value, *refs):
        return target(value, description="Reading contrast", unreferenced=False,
                      refs=[{"extraction": ex.json()["name"], "id": f"sec1.p{n}.s1"} for n in refs])
    return cited


def test_coordinated_cues_and_already_absolute_output(confined, pkg_a, tmp_path, assist):
    cited = citations(confined, pkg_a, tmp_path, [
        "The samples differ by 2.4 and 3.1 percentage points, respectively.",
        "The samples differ by 2.4 Journal of Reading (2020), volume 2, 10.1234/abc-1 | 17",
        "Reading in Schools and 3.1 percentage points, respectively (both p &lt; .05).",
        "Scores were higher for readers, who differ by 2.4 and 3.1 points.",
        "The samples differ by 2.4 and 3.1 points, with the first sample lower.",
        "The samples differ by 2.4 and the average was 3.1.",
        "The samples differ by 2.4 points.",
        "The reading average was 3.1.",
    ])
    targets = [cited("3.1", 1), cited("3.1", 2, 3), cited("3.1", 4), cited("3.1", 5), cited("3.1", 6),
               cited("3.1", 7, 8), target("3.1")]
    code = writes(res__csv="estimate,abs_estimate\n-3.1,3.1\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=targets, mappings=[])
    proposals = [mapping(f"T{i:03}", artifact_relpath="res.csv", selector={"row": 1, "col": "abs_estimate" if i == 7 else "estimate"},
                         undirected_difference=True) for i in range(1, len(targets) + 1)]
    edited = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps(proposals)) + ")\n"
              "Path('original_code.json').write_text(json.dumps(s))")
    rejected = ok(assist(edited))["rejected"]
    assert len(rejected) == 4 and all(tid in warning for tid, warning in zip(("T003", "T004", "T005", "T006"), rejected))
    assert [bool(m.direction) for m in original_code.get_spec(pkg_a).mappings] == [True, True, False, False, False, False, False]
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert [claim(v, tid)["status"] for tid in ("T001", "T002", "T007")] == ["verified"] * 3


def test_difference_split_across_pages(confined, pkg_a, tmp_path, assist):
    footer = "Journal of Sample Studies (JSS), 2026, vol 2, 10.1234/example-42 | 4"
    first = "The response probabilities differ by 11.5"
    second = "and 11.6 percentage points, respectively (both p &lt; 0.001)."
    continuation = f"Who Responds? {second}"
    cited = citations(confined, pkg_a, tmp_path, [
        f"{first} {footer}", continuation,
        first, continuation,
        f"The response probabilities were higher by 11.5 {footer}", continuation,
        f"{first} {footer}", second,
    ])
    targets = [cited("11.6", *refs) | {"unit": "percentage points"} for refs in [(2,), (1, 2), (4,), (6,), (8,)]]
    code = writes(res__csv="estimate\n-0.116\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=targets, mappings=[])
    proposals = [mapping(f"T{i:03}", artifact_relpath="res.csv", selector={"row": 1, "col": "estimate"},
                         unit="proportion", undirected_difference=True) for i in range(1, len(targets) + 1)]
    edited = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps(proposals)) + ")\n"
              "Path('original_code.json').write_text(json.dumps(s))")
    rejected = ok(assist(edited))["rejected"]
    stored = original_code.get_spec(pkg_a).mappings
    assert [m.undirected_difference.paper_wording if m.undirected_difference else None for m in stored] == [
        "differ by", "differ by", None, None, None]
    assert len(rejected) == 3 and all(tid in warning for tid, warning in zip(("T003", "T004", "T005"), rejected))
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    v = verdict_of(confined, url)
    for tid in ("T001", "T002"):
        assert claim(v, tid)["status"] == "verified" and claim(v, tid)["observed_raw"] == "-0.116"
    for tid in ("T003", "T005"):
        assert claim(v, tid)["blocker_code"] == "contrast_direction_unclear"
    assert claim(v, "T004")["status"] == "failed_verification"


def test_only_unsigned_sign_mismatch_with_nondirectional_evidence_needs_review(confined, pkg_a, tmp_path):
    cited = citations(confined, pkg_a, tmp_path, [
        "The reading contrast was 3.1 points.",
        "The first group scored 3.1 points higher.",
        "The reading contrast was +3.1 points.",
        "The reading contrast was -3.1 points.",
    ])
    targets = [cited("3.1", 1), cited("3.1", 2), cited("+3.1", 1), cited("-3.1", 1), target("3.1"),
               cited("3.1", 1), cited("3.1", 3), cited("3.1", 4)]
    code = writes(res__csv="estimate\n-3.1\n-3.1\n-3.1\n3.1\n-3.1\n-3.3\n-3.1\n-3.1\n")
    mappings = [mapping(f"T{i:03}", artifact_relpath="res.csv", selector={"row": i, "col": "estimate"})
                for i in range(1, len(targets) + 1)]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=targets, mappings=mappings)
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    report(confined, url)
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "unverifiable_blocked" and claim(v)["blocker_code"] == "contrast_direction_unclear"
    assert claim(v)["observed_raw"] == "-3.1"
    assert "Same size, opposite sign." in pkg_a.path("report.html").read_text()
    assert v["counts"]["failed_verification"] == len(targets) - 1


def plot(timestamp, line=80, caption="20010101000000"):
    writer = PdfWriter()
    page = writer.add_blank_page(width=120, height=120)
    content = DecodedStreamObject()
    content.set_data(f"0 0 m 100 {line} l S\n% /CreationDate (D:{caption})\n".encode())
    page.replace_contents(content)
    writer.add_metadata({"/CreationDate": f"D:{timestamp}", "/ModDate": f"D:{timestamp}Z", "/Title": "Reading"})
    data = io.BytesIO()
    writer.write(data)
    return data.getvalue()


@pytest.mark.parametrize("change", [{}, {"line": 90}, {"caption": "20010101000001"}])
def test_repeat_ignores_only_pdf_info_dates(confined, pkg_a, tmp_path, monkeypatch, change):
    one, two = plot("20200615090000"), plot("20200615090004", **change)
    collect = original_code_run._collect

    def write_plot(workspace, baseline, staged_hashes, folder, *args):
        (workspace / "plot.pdf").write_bytes(one if folder.parent.name == "run1" else two)
        return collect(workspace, baseline, staged_hashes, folder, *args)

    monkeypatch.setattr(original_code_run, "_collect", write_plot)
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "pass\n"}, targets=[target(None, type="figure")],
                       mappings=[mapping(artifact_relpath="plot.pdf", kind="figure_file", selector={})])
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded"
    result = job["result"]["claim_determinism"]
    expected = "different" if change else "identical"
    assert result["status"] == verdict_of(confined, url)["claim_determinism_status"] == expected
    records = pkg_a.read_json(job["result"]["attempt_file"])["runs"]
    first, second = [r["extractions"][0]["figure_sha256"] for r in records]
    assert first != second and pkg_a.path("outputs/figures/T001.pdf").read_bytes() == two
    if change:
        assert result["differences"][0]["kind"] == "file_changed"
    else:
        assert "PDF creation or modification dates" in result["summary"]
        assert original_code.claim_determinism([r["extractions"] for r in records], 2).status == "different"
        # A timestamp-only edit after the run is still tampering with the recorded evidence.
        pkg_a.path("outputs/figures/T001.pdf").write_bytes(one)
        assert claim(verdict_of(confined, url))["blocker_code"] == "stale_or_invalid"
