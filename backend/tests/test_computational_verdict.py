"""Computational results, attribution, coverage, tables and pilot checks."""
import io
import json
import re
import zipfile

import pytest
from pydantic import ValidationError

from reprocrowd import original_code, pilot_copy
from reprocrowd.compare import compare_target
from reprocrowd.extractor import compatible
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import ExtractionMapping, TableCellsSelector
from test_api import problem
from test_original_code_e2e import claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401

# A regression table: the estimate comes from the script's CSV, the sample size N is printed in the paper but never written.
PAPER = [["", "M1"], ["b", "0.53"], ["N", "120"]]
CSV = "term,M1\nb,0.53\n"
N_ROW = {"row": 1, "col": 0, "reason": "the script never writes the sample size"}


def layout(**kw):
    return {"omit_header": True, "omit_row_labels": True, "cells": [[{"row": "b", "col": "M1"}], [None]]} | kw


def table_target(**kw):
    return target(type="table", expected=PAPER) | kw


# ---------- cells the code doesn't produce ----------


@pytest.mark.parametrize(("cells", "excluded", "problem"), [
    ([[{"row": "b", "col": "M1"}], [{"row": "b", "col": "M1"}]], [N_ROW], "mapped to a source cell"),  # a present cell can't be hidden
    ([[{"row": "b", "col": "M1"}], [None]], [N_ROW | {"row": 2}], "outside the cells grid"),
    ([[{"row": "b", "col": "M1"}], [None]], [N_ROW, N_ROW], "listed twice"),
    ([[{"row": "b", "col": "M1"}], [None]], [N_ROW | {"reason": " "}], "reason"),
])
def test_only_a_null_slot_can_be_left_out(cells, excluded, problem):
    with pytest.raises(ValidationError, match=problem):
        TableCellsSelector.model_validate(layout(cells=cells, not_produced=excluded))


def test_a_left_out_cell_must_be_printed_and_is_part_of_the_confirmation():
    m = ExtractionMapping.model_validate(mapping(kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW])))
    t = Target.model_validate({"id": "T001", **table_target()})
    assert compatible(t, m)
    blank = t.model_copy(update={"expected": [["", "M1"], ["b", "0.53"], ["N", ""]]})
    assert not compatible(blank, m)  # leaving out a cell the paper doesn't print says nothing
    plain = m.model_copy(update={"selector": layout()})
    assert original_code.mapping_fingerprint(plain) != original_code.mapping_fingerprint(m)


def test_left_out_cells_are_not_counted_but_disclosed():
    t = Target.model_validate({"id": "T001", **table_target()})
    out = OutputResult(id="T001", table=[[0.53], [None]])
    strict = CompareSettings(rounding="reported", rounding_match=False, partial_units=0)
    row = compare_target(t, out, strict, table_layout=TableCellsSelector.model_validate(layout()))
    assert (row.status, row.matched, row.total) == ("deviation", 1, 2)  # the absent N is missing
    row = compare_target(t, out, strict, table_layout=TableCellsSelector.model_validate(layout(not_produced=[N_ROW])))
    assert (row.status, row.matched, row.total, row.not_produced) == ("match", 1, 1, 1)
    assert row.cells[2][1].status == "not_produced" and row.cells[2][1].reason == N_ROW["reason"]
    assert row.reproduced_text == "1/1 numeric cells match; 1 of 2 cells not produced by the code"


def test_a_table_verifies_without_the_cells_the_code_doesnt_produce(confined, pkg_a, tmp_path):
    m = mapping(kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW]), confirmed_by="LW")
    without = mapping("T002", kind="table_cells", artifact_relpath="t.csv", selector=layout(), confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=CSV)}, entrypoints=[py()], mappings=[m, without],
                       targets=[table_target(), table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "verified" and "1 of 2 cells not produced by the code" in claim(v)["reason"]
    assert (claim(v, "T002")["status"], claim(v, "T002")["blocker_code"]) == ("unverifiable_blocked", "incomplete_table_extraction")
    r = report(confined, url)
    assert r["table_cells"] == {"tables": 2, "matched": 2, "total": 3, "not_produced": 1}
    cmp = json.loads(pkg_a.path("comparison.json").read_text())
    assert cmp["table_cells"] == r["table_cells"] and set(cmp["summary"]) <= {"match", "deviation"}  # per-target counts stay apart
    html = pkg_a.path("report.html").read_text()
    assert "2 of 3 numeric cells match across 2 tables; 1 cell not produced by the code" in html


def test_a_tables_observed_cell_shows_the_verdicts_strict_tally(confined, pkg_a, tmp_path):
    # 0.534 prints as 0.53 at the paper's precision (the verdict), but not at 3 decimals (the report's exploratory setting)
    m = mapping(kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW]), confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv="term,M1\nb,0.534\n")}, entrypoints=[py()], mappings=[m],
                       targets=[table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert claim(verdict_of(confined, url))["status"] == "verified_within_rounding"
    report(confined, url, rounding=3, partial_units=5)
    html = pkg_a.path("report.html").read_text()
    row = html[html.index('<tr id="target-T001">'):]
    row = row[:row.index("</tr>")]
    assert "1/1 numeric cells match; 1 of 2 cells not produced by the code" in row and "0/1" not in row
    results = html[html.index('<section id="targets">'):html.index('<section id="code"')]  # strict throughout: count and cell by cell
    assert "Table cells: 1 of 1 numeric cells match" in results and 'class="st-partial"' not in results
    assert "0/1 numeric cells match" in html  # the exploratory comparison keeps its own tally, in its own section


def test_a_table_whose_numbers_are_all_left_out_compares_nothing(confined, pkg_a, tmp_path):
    # only the row label "b" is mapped; both numbers (and the label N) are marked as not produced, so no number is compared
    labels_only = layout(omit_row_labels=False, row_labels=False, cells=[[{"row": 1, "col": "term"}, None], [None, None]],
                         not_produced=[N_ROW | {"row": 0, "col": 1}, N_ROW | {"col": 0}, N_ROW | {"col": 1}])
    t = Target.model_validate({"id": "T001", **table_target()})
    row = compare_target(t, OutputResult(id="T001", table=[["b", None], [None, None]]), CompareSettings(rounding="reported", rounding_match=False, partial_units=0),
                         table_layout=TableCellsSelector.model_validate(labels_only))
    # the label N is left out too, but only the two numbers count, as only numbers count towards the total
    assert (row.status, row.matched, row.total, row.not_produced) == ("missing", 0, 0, 2)
    assert row.reproduced_text == "0/0 numeric cells match; 2 of 2 cells not produced by the code"
    m = mapping(kind="table_cells", artifact_relpath="t.csv", selector=labels_only, confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=CSV)}, entrypoints=[py()], mappings=[m], targets=[table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    c = claim(v)
    assert (c["status"], c["blocker_code"]) == ("unverifiable_blocked", "missing") and "none was compared" in c["reason"], c
    assert "2 of 2 cells not produced by the code" in c["reason"], c["reason"]
    assert v["package_status"] != "reproduced_original"
    assert report(confined, url)["table_cells"] == {"tables": 1, "matched": 0, "total": 0, "not_produced": 2}


# ---------- tables missing from the output ----------

PARTIAL = [["", "M1", "M2"], ["b", "0.10", "0.20"], ["c", "0.30", "0.40"]]


def compare_tables(results, layouts=None):
    from reprocrowd.compare import compare
    targets = [Target.model_validate({"id": "T001", **table_target()}), Target.model_validate({"id": "T002", **table_target(expected=PARTIAL)})]
    return compare(targets, {"results": results}, CompareSettings(rounding="reported", rounding_match=False, partial_units=0), table_layouts=layouts)


@pytest.mark.parametrize("second", [None, {"id": "T002"}, {"id": "T002", "table": []}])
def test_a_table_left_out_of_the_output_counts_its_cells_as_missing(second):
    first = {"id": "T001", "table": [["", "M1"], ["b", 0.53], ["N", 120]]}
    cmp = compare_tables([first] + ([second] if second else []))
    assert cmp.table_cells.model_dump() == {"tables": 2, "matched": 2, "total": 6, "not_produced": 0}  # never 2 of 2
    row = cmp.rows[1]
    assert (row.matched, row.total, row.not_produced) == (0, 4, None)
    if second is None or "table" not in second:  # left out: missing, with what it leaves uncompared; an empty table deviates
        assert (row.status, row.reproduced_text, row.cells) == ("missing", "Not in the output: 0/4 numeric cells match", None)
    else:
        assert (row.status, row.reproduced_text) == (
            "deviation", "0/4 numeric cells match; 4 text cells are missing (first at row 1, column 2)")
    assert cmp.summary == {"match": 1, row.status: 1}  # per-target counts unchanged


def test_tables_all_missing_count_every_cell():
    cmp = compare_tables([])
    assert cmp.table_cells.model_dump() == {"tables": 2, "matched": 0, "total": 6, "not_produced": 0}
    assert cmp.summary == {"missing": 2}


def test_a_missing_table_keeps_cells_the_code_doesnt_produce_apart():
    layouts = {"T001": TableCellsSelector.model_validate(layout(not_produced=[N_ROW]))}
    cmp = compare_tables([], layouts)
    row = cmp.rows[0]
    assert (row.status, row.matched, row.total, row.not_produced) == ("missing", 0, 1, 1)
    assert row.reproduced_text == "Not in the output: 0/1 numeric cells match; 1 of 2 cells not produced by the code"
    assert cmp.table_cells.model_dump() == {"tables": 2, "matched": 0, "total": 5, "not_produced": 1}
    blank = compare_one(Target.model_validate({"id": "T001", **table_target(expected=[["", ""]])}), None)
    assert (blank.total, blank.reproduced_text) == (None, "No reported cells to compare")  # nothing printed, nothing to count


def test_a_missing_table_counts_a_parenthesized_number():
    t = Target.model_validate({"id": "T001", **table_target(expected=[["", "M1"], ["b", "0.53"], ["", "(0.07)"], ["Model", "(1)"]])})
    row = compare_one(t, None)
    assert (row.status, row.matched, row.total) == ("missing", 0, 2)  # the standard error counts, the label "(1)" doesn't
    present = compare_one(t, OutputResult(id="T001", table=[["", "M1"], ["b", 0.53], ["", "(0.068)"], ["Model", "(1)"]]))
    assert (present.matched, present.total) == (2, 2)  # the same denominator as when the table is there


def compare_one(t, out):
    return compare_target(t, out, CompareSettings())


def test_a_failed_table_extraction_counts_in_the_report(confined, pkg_a, tmp_path):
    ok = mapping(kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW]), confirmed_by="LW")
    gone = mapping("T002", kind="table_cells", artifact_relpath="gone.csv", selector=layout(not_produced=[N_ROW]), confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=CSV)}, entrypoints=[py()], mappings=[ok, gone],
                       targets=[table_target(), table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    c = claim(verdict_of(confined, url), "T002")
    assert c["status"] == "unverifiable_blocked" and "not produced" not in c["reason"], c  # the verdict's reason stays as it was
    r = report(confined, url)
    assert r["table_cells"] == {"tables": 2, "matched": 1, "total": 2, "not_produced": 2}  # not 1 of 1
    html = pkg_a.path("report.html").read_text()
    assert "1 of 2 numeric cells match across 2 tables; 2 cells not produced by the code" in html
    exploratory = html[html.index('<section id="exploratory"'):]
    assert "Not in the output: 0/1 numeric cells match; 1 of 2 cells not produced by the code" in exploratory


# ---------- console predicates ----------


def test_a_console_operand_that_cant_decide_a_predicate_stays_unverifiable(confined, pkg_a, tmp_path):
    # 0.050 stands for 0.0495 to 0.0505: "> 0.05" is undecided, whatever the decimals of the paper
    selector = {"conditions": [{"left": {"console": {"pattern": r"^p = ([0-9.]+)$"}}, "op": ">", "right": "0.05"}],
                "when_true": "not significant", "when_false": "significant"}
    m = mapping(kind="categorical_predicate", artifact_relpath="stdout.log", selector=selector, confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "print('p = 0.050')\n"}, entrypoints=[py()], mappings=[m],
                       targets=[target("not significant", type="categorical")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    c = claim(verdict_of(confined, url))
    assert (c["status"], c["blocker_code"]) == ("unverifiable_blocked", "insufficient_precision")
    assert c["judged_by"] is None


NOT_COMPUTED = {"code": "not_computed_by_code", "detail": "the scripts never compute it", "target_ids": ["T004"]}


def mixed_package(confined, pkg_a, tmp_path, blocked=("T004",)):
    code = writes(res__csv="n,m\n42,7\n", t__csv=CSV)
    cells = [mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm"),
             mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "m"}, author="llm"),
             mapping("T003", artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
             mapping("T005", kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW]), author="llm")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=cells,
                       targets=[target("42"), target("8"), target("42"), target("0.08"), table_target()], suggested_blockers=[NOT_COMPUTED | {"target_ids": list(blocked)}])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    return url


def test_the_verdict_counts_what_a_model_did_and_says_so(confined, pkg_a, tmp_path):
    url = mixed_package(confined, pkg_a, tmp_path)
    p = verdict_of(confined, url)
    assert (p["package_status"], p["judged_by"]) == ("partial_reproduction", "Judged by AI")
    assert p["counts"] == {"verified": 3, "verified_within_rounding": 0, "different_specification": 0, "unverifiable_blocked": 1, "failed_verification": 1}
    got = {c["target_id"]: (c["status"], c["judged_by"]) for c in p["claims"]}
    assert got == {"T001": ("verified", "Judged by AI"), "T002": ("failed_verification", "Judged by AI"), "T003": ("verified", "Judged by a person"),
                   "T004": ("unverifiable_blocked", "Judged by AI"), "T005": ("verified", "Judged by AI")}
    assert claim(p, "T004")["reason"] == "not_computed_by_code: the scripts never compute it" and claim(p, "T004")["blocker_code"] == "not_computed_by_code"
    assert [b["code"] for b in p["ai_blockers"]] == ["not_computed_by_code"]


def test_a_report_on_a_persons_work_names_the_reviewer(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], targets=[target("42")],
                       suggested_blockers=[NOT_COMPUTED | {"target_ids": ["T001"]}])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["judged_by"] == "Judged by a person"
    html = pkg_a.path("report.html").read_text()
    assert "This verdict concerns computational reproducibility" in html and "Machine-generated" not in html
    summary = html[html.index('<section id="summary">'):]
    assert "Judged by a person" in summary.split("</section>", 1)[0]
    assert html.count("Judged by a person") == 1 and "Overall review" not in html
    assert summary.index('<span class="tag st-reproduced_original">') < summary.index("This verdict concerns computational reproducibility")
    assert "Of 1 selected result reported in the paper, 1 reproduced" in html and "person-confirmed" not in html  # nothing to set apart
    # a suggestion for a mapped target never counts: the report names it as awaiting review
    assert "<dt>Blockers</dt><dd>1 more suggested and awaiting review, not counted in this verdict" in html


def test_nobody_stands_behind_a_claim_that_stops_before_its_mapping_is_confirmed(confined, pkg_a, tmp_path):
    # a model's mapping, a person's mapping, and a suggestion for a mapped target, which never counts
    cells = [mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm"),
             mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "m"})]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n,m\n42,7\n")}, entrypoints=[py()], mappings=cells,
                       targets=[target("42"), target("7")], suggested_blockers=[NOT_COMPUTED | {"target_ids": ["T001"]}])
    p = verdict_of(confined, url)  # not run yet
    assert [(c["blocker_code"], c["judged_by"]) for c in p["claims"]] == [("not_run", None), ("not_run", None)]
    assert p["judged_by"] is None
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    p = verdict_of(confined, url)
    assert [c["judged_by"] for c in p["claims"]] == ["Judged by AI", "Judged by a person"]
    assert p["judged_by"] == "Judged by AI" and not p["ai_blockers"]


def test_a_failed_extraction_counts_nothing_of_the_models_work(confined, pkg_a, tmp_path):
    cells = [mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "absent"}, author="llm"),
             mapping("T002", kind="table_cells", artifact_relpath="gone.csv", selector=layout(not_produced=[N_ROW]), author="llm")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()], mappings=cells,
                       targets=[target("42"), table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    p = verdict_of(confined, url)
    assert all(c["status"] == "unverifiable_blocked" and c["judged_by"] is None for c in p["claims"]), p["claims"]
    assert p["judged_by"] is None


def test_a_failed_entrypoint_counts_nothing_of_the_models_work(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "raise SystemExit(3)\n"}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")], targets=[target("42")])
    run_job(confined, pkg_a, url, runs=2)
    p = verdict_of(confined, url)
    assert (claim(p)["status"], claim(p)["judged_by"]) == ("unverifiable_blocked", None), claim(p)
    assert p["judged_by"] is None


def test_a_blocker_the_backend_found_is_nobodys_confirmation():
    from reprocrowd import verdict
    from reprocrowd.schemas.jobs import EntrypointRunRecord
    from reprocrowd.schemas.original_code import OriginalCodeSpec
    from test_original_code_stage1 import spec

    # the run itself blocked the entrypoint with a code a person could also declare: no person declared it
    blocked = EntrypointRunRecord(id="E01", path="a.R", staged_path="a.R", runner="r_script", status="blocked", blocker_code="missing_input")
    declared = OriginalCodeSpec.model_validate(spec(mappings=[mapping(author="llm")], blockers=[{"code": "missing_input", "detail": "d", "target_ids": ["T001"]}]))
    t = Target.model_validate({"id": "T001", **target()})
    for s, records, who in ((OriginalCodeSpec.model_validate(spec(mappings=[mapping(author="llm")])), {"E01": blocked}, None),
                            (declared, {"E01": blocked.model_copy(update={"status": "succeeded", "blocker_code": None})}, "Judged by a person")):
        c = verdict._Context(None, None, s, None, object(), None, records, {}, {}, {}, [], set(), set(), {}, {},
                             ai_translations=set(), ai_changes=set())
        v, d, counted = verdict._claim(c, t, None)
        assert (v.blocker_code, d.tier, v.judged_by, counted) == ("missing_input", 2, who, None)


def test_a_suggested_blocker_cannot_hide_a_mapped_claim_that_fails(confined, pkg_a, tmp_path):
    url = mixed_package(confined, pkg_a, tmp_path, blocked=("T002", "T004"))
    p = verdict_of(confined, url)
    assert (claim(p, "T002")["status"], claim(p, "T002")["judged_by"]) == ("failed_verification", "Judged by AI")
    assert claim(p, "T004")["blocker_code"] == "not_computed_by_code"


def test_archive_and_badge_share_one_verdict(confined, pkg_a, tmp_path):
    url = mixed_package(confined, pkg_a, tmp_path)
    result = report(confined, url)
    assert result["judged_by"] == "Judged by AI"
    assert result["package_status"] == "partial_reproduction" and result["reproduced"] == "3/4"
    from test_activity import listed
    assert listed(confined, pkg_a.id)["verdict_headline"] == result["headline"]
    archived = confined.put(url + "/archive")
    assert archived.status_code == 201, archived.text
    data = pkg_a.path(archived.json()["path"]).read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert not any("provisional" in name for name in z.namelist())
        assert json.loads(z.read("verdict.json")) == pkg_a.read_json("verdict.json")
        for html in (z.read("report.html").decode(), pkg_a.path("report.html").read_text()):
            assert html.count("Judged by AI") == 1 and "Judged by a person" not in html
            assert "3 of 4 checked results reproduced" in html
            results = html.split('id="targets"', 1)[1].split("</section>", 1)[0]
            assert "Judged by" not in results and "✓ reproduced" in results and "did not reproduce" in results
            assert "1 not checked" in html and "1 did not reproduce" in html
            assert "provisional.json" not in html
    summary, _ = pilot_copy._from_zip(data)
    assert summary["verdict"]["package_status"] == "partial_reproduction"
    assert "Judged by AI" in pilot_copy.summary_line(summary)


def test_one_review_endorses_the_package_without_confirming_its_claims(confined, pkg_a, tmp_path):
    url = mixed_package(confined, pkg_a, tmp_path)
    report(confined, url)
    before = verdict_of(confined, url)
    mappings = pkg_a.path("original_code.json").read_bytes()
    body = {"expected": before, "reviewed_by": "Example reviewer"}
    for bad in ({"reviewed_by": "   "}, {"expected": before | {"package_status": "reproduced_original"}}):
        assert confined.put(url + "/verdict/review", json=body | bad).status_code in (409, 422)
        assert not pkg_a.path("attestations.json").exists()
    reviewed = confined.put(url + "/verdict/review", json=body)
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["reviewed_by"] == "Example reviewer"
    result = verdict_of(confined, url)
    assert result["judged_by"] == "Judged by a person"
    assert result["package_status"] == "partial_reproduction"
    assert result["basis"]["attempt_job_id"] == before["basis"]["attempt_job_id"]
    assert result["claims"] == before["claims"] and result["counts"] == before["counts"]
    assert pkg_a.path("original_code.json").read_bytes() == mappings
    problem(confined.put(url + "/verdict/review", json=body), 409, "review_stale")
    problem(confined.put(url + "/archive"), 409, "report_stale")
    assert report(confined, url)["judged_by"] == "Judged by a person"
    html = pkg_a.path("report.html").read_text()
    assert "Example reviewer" in html and html.count("Judged by a person") == 1 and "Judged by AI" not in html
    archived = confined.put(url + "/archive")
    assert archived.status_code == 201, archived.text
    data = pkg_a.path(archived.json()["path"]).read_bytes()
    summary, _ = pilot_copy._from_zip(data)
    assert summary["verdict"]["judged_by"] == "Judged by a person"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        current = json.loads(z.read("verdict.json"))
        assert "attestations.json" in z.namelist()
        with pytest.raises(pilot_copy.Refused):
            pilot_copy._verdict(current)  # label alone cannot override the evidence
        for bad in ({"reviewed_by": "x" * 201}, {"reviewed_at": "not a time"}, {"reviewed_at": "2026-02-30T12:00:00Z"}, {"extra": True}):
            with pytest.raises(pilot_copy.Refused):
                pilot_copy._verdict(current, review=reviewed.json() | bad)
        changed = current | {"basis": current["basis"] | {"attempt_job_id": "different"}}
        with pytest.raises(pilot_copy.Refused):
            pilot_copy._verdict(changed, review=reviewed.json())
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert verdict_of(confined, url)["judged_by"] == "Judged by AI"
    problem(confined.put(url + "/verdict/review", json=body), 409, "review_stale")


def test_library_endorsement_does_not_follow_a_changed_blocker(confined, pkg_a, tmp_path):
    from reprocrowd import Workspace

    url = mixed_package(confined, pkg_a, tmp_path)
    handle = Workspace().package(pkg_a.id)
    snapshot = handle.verdict()
    handle.endorse_verdict(snapshot, reviewed_by="Example reviewer")
    assert handle.verdict().judged_by == "Judged by a person"
    spec = confined.get(url + "/original-code").json()
    spec["suggested_blockers"] = []
    assert confined.put(url + "/original-code", json=spec).is_success
    assert handle.verdict().judged_by == "Judged by AI"


def test_a_verdict_that_isnt_the_reports_is_stale_wherever_the_report_is_used(confined, pkg_a, tmp_path):
    from reprocrowd import database, report as report_mod
    from reprocrowd.errors import ApiError

    url = mixed_package(confined, pkg_a, tmp_path)
    with pkg_a.edit() as m:
        m.reprocrowd.identifiers["doi"] = "10.1234/synthetic"  # submissions need one
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    uses = {"render": report_mod.render_html, "refresh": report_mod.refresh_html, "archive": report_mod.require_archive_matches,
            "submission": lambda p: database.Prepared(p, local_only=True)}
    for name, use in uses.items():
        if name != "refresh":  # it rewrites report.html, which would make the ZIP out of date
            use(pkg_a)
    saved = pkg_a.path("verdict.json").read_text()
    prov = json.loads(saved)
    for changed in ({"judged_by": "Judged by a person"}, {"claims": [c | {"judged_by": "Judged by a person"} for c in prov["claims"]]}):
        pkg_a.path("verdict.json").write_text(json.dumps(prov | changed))
        for name, use in uses.items():
            with pytest.raises(ApiError) as e:
                use(pkg_a)
            assert (e.value.status, e.value.code) == (409, "report_stale"), (name, e.value.message)
        problem(confined.get(url + "/archive"), 409, "report_stale")
        problem(confined.get(url + "/archive/status"), 409, "report_stale")
    pkg_a.path("verdict.json").unlink()
    for name, use in uses.items():
        with pytest.raises(ApiError) as e:
            use(pkg_a)
        assert (e.value.status, e.value.code) == (409, "report_stale"), (name, e.value.message)
    pkg_a.path("verdict.json").write_text(saved)
    for name, use in uses.items():
        if name != "refresh":
            use(pkg_a)


def test_the_pilot_action_accepts_a_model_mapped_figure_awaiting_attestation(confined, pkg_a, tmp_path):
    from test_original_code_e2e import PNG, attest
    from reprocrowd import pilots

    doi = "10.1234/synthetic"
    with pkg_a.edit() as m:
        m.reprocrowd.identifiers["doi"] = doi
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": f"from pathlib import Path\nPath('fig.png').write_bytes({PNG})\n" + writes(res__csv="n\n42\n")},
                       entrypoints=[py()], targets=[target(None, type="figure"), target("42")],
                       mappings=[mapping(artifact_relpath="fig.png", kind="figure_file", selector={}, author="llm"),
                                 mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    for attested in (False, True):
        if attested:
            assert attest(confined, url, note="same curves").status_code == 200
            # A later figure decision must not change the summary of the already prepared ZIP.
            prepared, _ = pilot_copy._from_zip(next(f.path for f in plan.files if f.name.endswith(".zip")).read_bytes())
            assert prepared["verdict"] == pilots._summary(plan)["verdict"] == summary["verdict"]
            assert prepared["verdict"]["judged_by"] == "Judged by a person"
        else:
            body = {"expected": verdict_of(confined, url), "reviewed_by": "Example reviewer"}
            assert confined.put(url + "/verdict/review", json=body).status_code == 200
        p = verdict_of(confined, url)
        want = ("verified", "Judged by a person") if attested else ("unverifiable_blocked", None)
        assert (claim(p)["status"], claim(p)["judged_by"]) == want, claim(p)
        report(confined, url)
        html = pkg_a.path("report.html").read_text()
        assert ("attested by LW" in html and "same curves" in html) == attested
        assert set(re.findall(r'href="#([^"]+)"', html)) <= set(re.findall(r'id="([^"]+)"', html))  # every link inside the report lands
        archived = confined.put(url + "/archive")
        assert archived.status_code in (200, 201), archived.text
        data = pkg_a.path(archived.json()["path"]).read_bytes()
        summary, _ = pilot_copy._from_zip(data)
        if not attested:
            folder = tmp_path / "prepared"
            folder.mkdir()
            with pkg_a.locked():
                plan = pilots._plan(pkg_a, None, None, "", True, (doi, {"title": "Synthetic"}))
                pilots._build_files(plan, folder)
    assert summary["verdict"]["judged_by"] == "Judged by AI"
    # The second archive has a figure decision but no overall endorsement.
    for replacement in (None, b'{"schema_version":"1.1","figures":[]}'):
        changed = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(changed, "w") as dst:
            for name in src.namelist():
                if name != "attestations.json":
                    dst.writestr(name, src.read(name))
                elif replacement:
                    dst.writestr(name, replacement)
        with pytest.raises(pilot_copy.Refused, match="attestations.json"):
            pilot_copy._from_zip(changed.getvalue())


def test_interpretation_reads_the_same_verdict(confined, pkg_a, tmp_path):
    # The assessment sees the same attribution as the report.
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")], targets=[target("42")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["judged_by"] == "Judged by AI"
    prompt = confined.post(url + "/interpretation:preview", json={}).json()["prompt"]
    assert "Computational verdict status" in prompt and "Judged by AI" in prompt
    r = confined.put(url + "/interpretation", json={})
    assert r.status_code == 201, r.text
    it = r.json()["interpretation"]
    assert it["claim_assessments"][0]["deterministic_statuses"] == {"T001": "verified (comparison: match)"}
    assert "verdict.json" in it["provenance"]["sources_consulted"]
    assert confined.get(url + "/interpretation").json()["stale"] is False
