"""Track A: table cells the authors' code doesn't produce, cell counts, an undecidable console predicate, and the preliminary,
machine-confirmed verdict kept apart from the official one."""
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
    strict = CompareSettings(rounding="reported", threshold=0)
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
    report(confined, url, rounding=3, threshold=5)
    html = pkg_a.path("report.html").read_text()
    row = html[html.index('<tr id="target-T001">'):]
    row = row[:row.index("</tr>")]
    assert "1/1 numeric cells match; 1 of 2 cells not produced by the code" in row and "0/1" not in row
    results = html[html.index('<section id="targets">'):html.index('<section id="code"')]  # strict throughout: count and cell by cell
    assert "Table cells: 1 of 1 numeric cells match" in results and 'class="st-within"' not in results
    assert "0/1 numeric cells match" in html  # the exploratory comparison keeps its own tally, in its own section


def test_a_table_whose_numbers_are_all_left_out_compares_nothing(confined, pkg_a, tmp_path):
    # only the row label "b" is mapped; both numbers (and the label N) are marked as not produced, so no number is compared
    labels_only = layout(omit_row_labels=False, row_labels=False, cells=[[{"row": 1, "col": "term"}, None], [None, None]],
                         not_produced=[N_ROW | {"row": 0, "col": 1}, N_ROW | {"col": 0}, N_ROW | {"col": 1}])
    t = Target.model_validate({"id": "T001", **table_target()})
    row = compare_target(t, OutputResult(id="T001", table=[["b", None], [None, None]]), CompareSettings(rounding="reported", threshold=0),
                         table_layout=TableCellsSelector.model_validate(labels_only))
    # the label N is left out too, but only the two numbers count, as only numbers count towards the total
    assert (row.status, row.matched, row.total, row.not_produced) == ("missing", 0, 0, 2)
    assert row.reproduced_text == "0/0 numeric cells match; 2 of 2 cells not produced by the code"
    m = mapping(kind="table_cells", artifact_relpath="t.csv", selector=labels_only, confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=CSV)}, entrypoints=[py()], mappings=[m], targets=[table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    for v in (verdict_of(confined, url), confined.get(url + "/verdict/provisional").json()):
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
    return compare(targets, {"results": results}, CompareSettings(rounding="reported", threshold=0), table_layouts=layouts)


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
        assert (row.status, row.reproduced_text) == ("deviation", "0/4 numeric cells match")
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
    p = confined.get(url + "/verdict/provisional").json()  # a person's mapping: the preliminary layer changes nothing
    # the extraction failed before the mapping's confirmation could decide anything: nobody stands behind the claim
    assert (claim(p)["status"], claim(p)["confirmation"], p["person_confirmed"]) == ("unverifiable_blocked", None, 0)


# ---------- the preliminary, machine-confirmed verdict ----------

NOT_COMPUTED = {"code": "not_computed_by_code", "detail": "the scripts never compute it", "target_ids": ["T004"]}


def provisional_package(confined, pkg_a, tmp_path, blocked=("T004",)):
    code = writes(res__csv="n,m\n42,7\n", t__csv=CSV)
    cells = [mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm"),
             mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "m"}, author="llm"),
             mapping("T003", artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
             mapping("T005", kind="table_cells", artifact_relpath="t.csv", selector=layout(not_produced=[N_ROW]), author="llm")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=cells,
                       targets=[target("42"), target("8"), target("42"), target("0.08"), table_target()], suggested_blockers=[NOT_COMPUTED | {"target_ids": list(blocked)}])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    return url


def test_the_preliminary_layer_counts_what_a_model_did_and_says_so(confined, pkg_a, tmp_path):
    url = provisional_package(confined, pkg_a, tmp_path)
    v = verdict_of(confined, url)
    assert v["package_status"] == "partial_reproduction", (v["reason"], [(c["target_id"], c["reason"]) for c in v["claims"]])  # only T003, a person's mapping, is checked officially
    assert [claim(v, t)["blocker_code"] for t in ("T001", "T002", "T004", "T005")] == ["unconfirmed_mapping", "unconfirmed_mapping", "no_mapping", "unconfirmed_mapping"]
    p = confined.get(url + "/verdict/provisional").json()
    assert (p["policy"], p["official_status"], p["package_status"]) == ("reprocrowd-provisional/2", "partial_reproduction", "failed_reproduction")
    assert p["counts"] == {"verified": 3, "verified_within_rounding": 0, "different_specification": 0, "unverifiable_blocked": 1, "failed_verification": 1}
    got = {c["target_id"]: (c["status"], c["confirmation"]) for c in p["claims"]}
    assert got == {"T001": ("verified", "machine"), "T002": ("failed_verification", "machine"), "T003": ("verified", "person"),
                   "T004": ("unverifiable_blocked", "machine"), "T005": ("verified", "machine")}
    assert claim(p, "T004")["reason"] == "not_computed_by_code: the scripts never compute it" and claim(p, "T004")["blocker_code"] == "not_computed_by_code"
    assert (p["machine_confirmed"], p["person_confirmed"], p["machine_mappings"], p["machine_exclusions"]) == (4, 1, ["T001", "T002", "T005"], ["T005"])
    assert [b["code"] for b in p["machine_blockers"]] == ["not_computed_by_code"]
    assert p["basis"] | {"created_at": None} == v["basis"] | {"created_at": None}


def test_a_report_on_a_persons_work_leads_with_the_certified_verdict(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], targets=[target("42")],
                       suggested_blockers=[NOT_COMPUTED | {"target_ids": ["T001"]}])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["machine_confirmed"] == 0
    html = pkg_a.path("report.html").read_text()
    assert "This verdict concerns computational reproducibility" in html and "Machine-generated" not in html
    summary = html[html.index('<section id="summary">'):]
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
    p = confined.get(url + "/verdict/provisional").json()  # not run yet
    assert [(c["blocker_code"], c["confirmation"]) for c in p["claims"]] == [("not_run", None), ("not_run", None)]
    assert (p["machine_confirmed"], p["person_confirmed"], p["machine_mappings"], p["machine_exclusions"], p["machine_blockers"]) == (0, 0, [], [], [])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    p = confined.get(url + "/verdict/provisional").json()
    assert [c["confirmation"] for c in p["claims"]] == ["machine", "person"]
    assert (p["machine_confirmed"], p["person_confirmed"], p["machine_mappings"], p["machine_blockers"]) == (1, 1, ["T001"], [])


def test_a_failed_extraction_counts_nothing_of_the_models_work(confined, pkg_a, tmp_path):
    cells = [mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "absent"}, author="llm"),
             mapping("T002", kind="table_cells", artifact_relpath="gone.csv", selector=layout(not_produced=[N_ROW]), author="llm")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()], mappings=cells,
                       targets=[target("42"), table_target()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    p = confined.get(url + "/verdict/provisional").json()
    assert all(c["status"] == "unverifiable_blocked" and c["confirmation"] is None for c in p["claims"]), p["claims"]
    assert (p["machine_confirmed"], p["machine_mappings"], p["machine_exclusions"]) == (0, [], [])


def test_a_failed_entrypoint_counts_nothing_of_the_models_work(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "raise SystemExit(3)\n"}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")], targets=[target("42")])
    run_job(confined, pkg_a, url, runs=2)
    p = confined.get(url + "/verdict/provisional").json()
    assert (claim(p)["status"], claim(p)["confirmation"]) == ("unverifiable_blocked", None), claim(p)
    assert (p["machine_confirmed"], p["person_confirmed"], p["machine_mappings"]) == (0, 0, [])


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
                            (declared, {"E01": blocked.model_copy(update={"status": "succeeded", "blocker_code": None})}, "person")):
        c = verdict._Context(None, s, None, object(), None, records, {}, {}, {}, [], set(), set(), {}, machine=True)
        v, d, (confirmation, counted) = verdict._claim(c, t, None)
        assert (v.blocker_code, d.tier, confirmation, counted) == ("missing_input", 2, who, None)


def test_a_suggested_blocker_cannot_hide_a_mapped_claim_that_fails(confined, pkg_a, tmp_path):
    url = provisional_package(confined, pkg_a, tmp_path, blocked=("T002", "T004"))
    p = confined.get(url + "/verdict/provisional").json()
    assert (claim(p, "T002")["status"], claim(p, "T002")["confirmation"]) == ("failed_verification", "machine")
    assert claim(p, "T004")["blocker_code"] == "not_computed_by_code"


def test_the_preliminary_layer_is_archived_and_labelled(confined, pkg_a, tmp_path):
    url = provisional_package(confined, pkg_a, tmp_path)
    official = verdict_of(confined, url)
    r = report(confined, url)
    assert (r["package_status"], r["provisional_status"], r["machine_confirmed"]) == ("partial_reproduction", "failed_reproduction", 4)
    saved = json.loads(pkg_a.path("verdict.json").read_text())
    def statuses(v):
        return v["package_status"], v["counts"], [(c["target_id"], c["status"], c.get("blocker_code"), c["reason"]) for c in v["claims"]]
    assert statuses(saved) == statuses(official)
    assert "confirmation" not in json.dumps(saved) and json.loads(pkg_a.path("provisional.json").read_text())["package_status"] == "failed_reproduction"
    html = pkg_a.path("report.html").read_text()
    # a machine-generated report: the machine verdict leads, with one caveat that names the certified verdict; only the
    # exception (the person-confirmed claim) is marked
    for text in ("Machine-generated reproduction report · not reviewed by a person", "Machine-generated, not reviewed by a person:</b>",
                 "4 of 5 results rest on an AI model's work (finding the result in the code's output; judging why a result can't be checked); "
                 "the 1 result a person confirmed is marked", "the certified verdict is <b>partially reproduced</b>", "person-confirmed</span>",
                 "Not computed by the authors&#39; code", "the scripts never compute it", "(suggested by the AI model, not reviewed)"):
        assert text in html, text
    # the summary leads with the machine-generated badge, then names the certified verdict once; the verdict's section is headed by its badge
    summary = html[html.index('<section id="summary">'):html.index('<section id="computational">')]
    assert summary.index('aria-label="Computational — not earned"') < summary.index("the certified verdict is <b>partially reproduced</b>")
    computational = html[html.index('<section id="computational">'):html.index('<section id="targets">')]
    assert computational.index('aria-label="Computational — not earned"') < computational.index('<div class="headline">')
    assert html.count('<p class="machine-caveat">') == 1 and "Machine-generated: see the caveat in the" in html  # once, where it leads
    assert "not reviewed by a person:</b> computational reproducibility. In the computational verdict" in summary  # nothing else ran
    assert 'marked in the <a href="#targets">results</a>' in summary
    assert "<dt>Blockers</dt><dd>1 suggested by the AI model, not reviewed · <a href=\"#not-checked\">which results</a>" in html
    for text in ("machine-confirmed</span>", "Preliminary", "not counted in this verdict"):  # the counted suggestion is a blocker here
        assert text not in html, text
    svg = html[html.index('<section id="provenance"'):]
    assert "T002: " in svg and "✗ did not reproduce" in svg  # the diagram shows the verdict the report leads with
    after = verdict_of(confined, url)  # writing the report and provisional.json changes no verdict, nor its basis
    for v in (after, official):
        v["basis"].pop("created_at")
    assert after == official
    archived = confined.put(url + "/archive")
    assert archived.status_code == 201, archived.text
    zipped = pkg_a.path(archived.json()["path"]).read_bytes()
    z = zipfile.ZipFile(io.BytesIO(zipped))
    assert {"verdict.json", "provisional.json", "schemas/provisional.schema.json"} <= set(z.namelist()), z.namelist()
    assert json.loads(z.read("provisional.json")) == json.loads(pkg_a.path("provisional.json").read_text())
    licences = {f["path"]: f["license"] for f in json.loads(z.read("licenses.json"))["files"]}
    assert licences["provisional.json"] == "CC-BY-4.0"
    shared = z.read("report.html").decode()
    for text in ("Machine-generated, not reviewed by a person:", "provisional.json", "partially reproduced"):
        assert text in shared, text
    # the pilots repository's Action checks it against verdict.json and labels the run
    summary, _ = pilot_copy._from_zip(zipped)
    assert summary["verdict"]["package_status"] == "partial_reproduction"
    assert summary["provisional"] == {"policy": "reprocrowd-provisional/2", "package_status": "failed_reproduction", "total": 5,
                                      "counts": {"verified": 3, "verified_within_rounding": 0, "different_specification": 0,
                                                 "unverifiable_blocked": 1, "failed_verification": 1},
                                      "machine_confirmed": 4, "person_confirmed": 1}
    line = pilot_copy.summary_line(summary)
    assert "verdict **partially reproduced** (`partial_reproduction`)" in line and "Preliminary, machine-confirmed — not reviewed by a person:** **did not reproduce** (`failed_reproduction`)" in line
    assert "4 of 5 rest on a model's unconfirmed" in line
    one = summary | {"provisional": summary["provisional"] | {"machine_confirmed": 1}}
    assert "1 of 5 rests on a model's unconfirmed" in pilot_copy.summary_line(one)
    # a malformed provisional.json or verdict.json is refused by its own name, not as a missing comparison
    for name in ("provisional.json", "verdict.json"):
        broken = io.BytesIO()
        with zipfile.ZipFile(broken, "w") as out:
            for info in z.infolist():
                out.writestr(info.filename, b"{not json" if info.filename == name else z.read(info))
        with pytest.raises(pilot_copy.Refused, match=f"`{name}` in the ZIP isn't readable JSON"):
            pilot_copy._from_zip(broken.getvalue())
    # a provisional.json that isn't the report's is out of date: the ZIP can't be made from it
    prov = json.loads(pkg_a.path("provisional.json").read_text())
    pkg_a.path("provisional.json").write_text(json.dumps(prov | {"machine_confirmed": 3}))
    problem(confined.put(url + "/archive"), 409, "report_stale")


def test_a_provisional_json_that_isnt_the_reports_is_stale_wherever_the_report_is_used(confined, pkg_a, tmp_path):
    from reprocrowd import database, report as report_mod
    from reprocrowd.errors import ApiError

    url = provisional_package(confined, pkg_a, tmp_path)
    with pkg_a.edit() as m:
        m.reprocrowd.identifiers["doi"] = "10.1234/provisional"  # submissions need one
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    uses = {"render": report_mod.render_html, "refresh": report_mod.refresh_html, "archive": report_mod.require_archive_matches,
            "submission": lambda p: database.Prepared(p, local_only=True)}
    for name, use in uses.items():
        if name != "refresh":  # it rewrites report.html, which would make the ZIP out of date
            use(pkg_a)
    saved = pkg_a.path("provisional.json").read_text()
    prov = json.loads(saved)
    # the same basis, so verdict.json and the run still look current: only the recorded preliminary verdict is wrong
    for changed in ({"machine_confirmed": 3}, {"claims": [c | {"confirmation": "person"} for c in prov["claims"]]}):
        pkg_a.path("provisional.json").write_text(json.dumps(prov | changed))
        for name, use in uses.items():
            with pytest.raises(ApiError) as e:
                use(pkg_a)
            assert (e.value.status, e.value.code) == (409, "report_stale"), (name, e.value.message)
        problem(confined.get(url + "/archive"), 409, "report_stale")
        problem(confined.get(url + "/archive/status"), 409, "report_stale")
    pkg_a.path("provisional.json").unlink()  # the report recorded one: losing it would hide the preliminary result
    for name, use in uses.items():
        with pytest.raises(ApiError) as e:
            use(pkg_a)
        assert (e.value.status, e.value.code) == (409, "report_stale"), (name, e.value.message)
    pkg_a.path("provisional.json").write_text(saved)
    for name, use in uses.items():
        if name != "refresh":
            use(pkg_a)


def _with_provisional(zipped: bytes, change) -> bytes:
    """The ZIP with its provisional.json changed by ``change`` (which edits the parsed file in place)."""
    z, out = zipfile.ZipFile(io.BytesIO(zipped)), io.BytesIO()
    prov = json.loads(z.read("provisional.json"))
    change(prov)
    with zipfile.ZipFile(out, "w") as w:
        for info in z.infolist():
            w.writestr(info.filename, json.dumps(prov).encode() if info.filename == "provisional.json" else z.read(info))
    return out.getvalue()


def _claim_of(prov, tid):
    return next(c for c in prov["claims"] if c["target_id"] == tid)


def _forge(tid, *, status=None, counts=None, machine=0, person=0, **fields):
    """Change one claim and keep the counts and confirmations consistent, so only the tie to verdict.json can refuse it."""
    def change(prov):
        c = _claim_of(prov, tid)
        if status:
            prov["counts"][c["status"]] -= 1
            prov["counts"][status] += 1
            c["status"] = status
        c.update(fields)
        prov["machine_confirmed"] += machine
        prov["person_confirmed"] += person
    return change


def test_the_pilot_action_ties_each_preliminary_claim_to_the_official_one(confined, pkg_a, tmp_path):
    url = provisional_package(confined, pkg_a, tmp_path)
    report(confined, url)
    archived = confined.put(url + "/archive")
    assert archived.status_code == 201, archived.text
    zipped = pkg_a.path(archived.json()["path"]).read_bytes()
    assert pilot_copy._from_zip(zipped)[0]["provisional"]["machine_confirmed"] == 4
    # T001, T002, T005: a model's mapping; T003: a person's; T004: unmapped, a suggested blocker counted as accepted. Each
    # forgery keeps the counts, the status and the confirmed totals consistent, so only the official claim can refute it.
    forgeries = {
        "a person's claim changed": _forge("T003", status="failed_verification", reason="Did not reproduce in this environment."),
        "a blocker turned into a match": _forge("T004", status="verified", blocker_code=None, reason="Equal to the printed value.", match_basis="exact"),
        "a fact of the run changed": _forge("T001", observed_raw="41"),
        "an official claim labelled machine": _forge("T003", confirmation="machine", machine=1, person=-1),
        "a machine label dropped": _forge("T001", confirmation=None, machine=-1),
    }
    for name, change in forgeries.items():
        with pytest.raises(pilot_copy.Refused, match=r"claim `T00\d` of the archived `provisional.json` differs from the official one"):
            pilot_copy._from_zip(_with_provisional(zipped, change))
            pytest.fail(name)


def test_the_pilot_action_accepts_a_model_mapped_figure_awaiting_attestation(confined, pkg_a, tmp_path):
    from test_original_code_e2e import PNG, attest

    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": f"from pathlib import Path\nPath('fig.png').write_bytes({PNG})\n" + writes(res__csv="n\n42\n")},
                       entrypoints=[py()], targets=[target(None, type="figure"), target("42")],
                       mappings=[mapping(artifact_relpath="fig.png", kind="figure_file", selector={}, author="llm"),
                                 mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    for attested in (False, True):
        if attested:
            assert attest(confined, url, note="same curves").status_code == 200
        official, p = verdict_of(confined, url), confined.get(url + "/verdict/provisional").json()
        assert claim(official)["blocker_code"] == "unconfirmed_mapping"
        # awaiting a person's attestation, the figure isn't the model's to decide: not labelled, though it differs officially
        want = ("verified", "machine") if attested else ("unverifiable_blocked", None)
        assert (claim(p)["status"], claim(p)["confirmation"]) == want, claim(p)
        report(confined, url)
        html = pkg_a.path("report.html").read_text()
        # the attestation counts only preliminarily, but the report says who made it and why
        assert ("attested by LW" in html and "same curves" in html) == attested
        assert set(re.findall(r'href="#([^"]+)"', html)) <= set(re.findall(r'id="([^"]+)"', html))  # every link inside the report lands
        archived = confined.put(url + "/archive")
        assert archived.status_code in (200, 201), archived.text
        summary, _ = pilot_copy._from_zip(pkg_a.path(archived.json()["path"]).read_bytes())
        assert summary["provisional"]["machine_confirmed"] == (2 if attested else 1)


def test_the_pilot_actions_declarable_codes_are_the_apps():
    from reprocrowd import verdict

    assert set(pilot_copy.DECLARABLE) == verdict.DECLARABLE


def test_an_interpretation_reads_the_machine_verdict_the_report_leads_with(confined, pkg_a, tmp_path):
    # a model's mapping no person confirmed: the report leads with the machine verdict, so the assessment reads that one
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}, author="llm")], targets=[target("42")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["machine_confirmed"] == 1
    prompt = confined.post(url + "/interpretation:preview", json={}).json()["prompt"]
    assert "Track A verdict status (machine-generated, the verdict the report leads with): `reproduced_original`" in prompt
    assert "Certified verdict (counts only what a person reviewed): `inconclusive`" in prompt and "rests_on=machine" in prompt
    r = confined.put(url + "/interpretation", json={})
    assert r.status_code == 201, r.text
    it = r.json()["interpretation"]
    assert it["claim_assessments"][0]["deterministic_statuses"] == {"T001": "verified (comparison: match)"}  # not the certified "unverifiable_blocked"
    assert "provisional.json" in it["provenance"]["sources_consulted"]
    assert confined.get(url + "/interpretation").json()["stale"] is False
