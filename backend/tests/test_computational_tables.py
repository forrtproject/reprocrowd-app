"""Computational mappings use the paper's layout and wording, never its results."""
import json
import re
from decimal import Decimal

import pytest
from pydantic import ValidationError

from reprocrowd import blinding, extractor, original_code, original_code_agent, original_code_run
from reprocrowd.compare import compare_target, comparison_number
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import ExtractionMapping, TableCellsSelector
from reprocrowd.table_layout import blinded_grid, combined_tokens
from test_original_code_e2e import claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_track_a_assist import assist, ok  # noqa: F401

SCORE = {"row": "reading", "col": "mean"}
WORDS = {"paper_wording": "differ by"}
DIFFERENCE = "Reading scores differ by several points between groups"


def test_printed_grid_and_rejections_are_blind(confined, assist, pkg_a, tmp_path):
    header = [["", "Model 1", "", "N = 78656"], ["Measure", "Mean", "SE", "F (p)"],
              ["Treatment (n=23451)", "−121.4907***", "(+32.654)", "9.218 (p < .000573)"]]
    sections = [["Measure", "Group 2"], ["Reading", ""], ["First visit", "-8.753e-03"],
                ["Writing", ""], ["Last visit", "≤ 12.6543†"]]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "pass\n"}, entrypoints=[py()], mappings=[],
                       targets=[target(header, type="table"), target(sections, type="table", description="Change at the final visit 12.6543"),
                                target(None, type="figure"), target("63.9832")])
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False)
    assert "3 rows × 4 columns" in prompt and "5 rows × 2 columns" in prompt
    assert "Signs, precision, significance marks and comparison operators are withheld." in prompt
    assert '[null, "Model 1", null, "N #"]' in prompt
    assert '["Measure", "Mean", "SE", "F (p)"]' in prompt
    assert '["Treatment (n#)", "#", "(#)", "# (p #)"]' in prompt
    assert '["Reading", null]' in prompt and '["Writing", null]' in prompt and '"Group 2"' in prompt
    assert '"kind": "figure_file"' in prompt and "plots/means.png" in prompt
    assert "not_checked" in prompt and "wording alone, never from numbers" in prompt
    assert "Change at the final visit [withheld]" in prompt
    wrong = {"omit_header": True, "omit_row_labels": True, "cells": [[SCORE, None], [None, None]]}
    proposals = [mapping(kind="table_cells", selector=wrong), mapping("T003", kind="table_cells", selector=wrong), mapping("T004")]
    draft = confined.get(url + "/original-code").json()
    refused = confined.put(url + "/original-code", json=draft | {"mappings": proposals})
    assert refused.status_code == 422 and "Expected 2 rows" in refused.text and "figure_file" in refused.text
    edited = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps(proposals)) + ")\n"
              "Path('original_code.json').write_text(json.dumps(s))")
    rejected = ok(assist(edited))["rejected"]
    assert len(rejected) == 2 and "Expected 2 rows × 3 columns" in rejected[0] and "grid has 2 rows × 2 columns" in rejected[0]
    assert "figure target cannot use table_cells" in rejected[1] and "figure_file" in rejected[1]
    assert [m.target_id for m in original_code.get_spec(pkg_a).mappings] == ["T004"]
    retry = original_code_agent.agent_prompt(pkg_a, allow_install=False, feedback=original_code_agent.RunFeedback(rejected=rejected))
    assert "grid has 2 rows × 2 columns" in retry
    for secret in ("78656", "23451", "121.49", "32.654", "9.218", ".000573", "8.753", "12.6543", "63.9832", "−#", "***", "p < #", "≤ #"):
        assert secret not in prompt and secret not in retry


def test_grouping_and_exponents_do_not_reveal_precision_or_permit_skipping_a_number():
    cells = ["−21\u2009412.68***", "2.44 × 10⁻⁷", "3,105.012", "+.000002", "9.56e-125", "≥.015†"]
    assert blinded_grid([cells]) == [[f"# [column {i}]" for i in range(1, len(cells) + 1)]]
    assert not any(combined_tokens(value) for value in cells)


@pytest.mark.parametrize("token", ["2.44 × 10⁻⁷", "2.44 × 10^{-7}", "2.44 x 10^−7", "2.44e-7", "0.000000244"])
def test_scientific_notation_withholds_the_whole_number_and_only_that_number(token):
    rows = [["Condition", "Mean"], ["Level 10", token]]
    t = Target.model_validate(target(rows, type="table") | {"id": "T001"})
    values = blinding.withheld_values([t], mapping=True)
    assert [v.value for v in values] == [Decimal("2.44e-7")]
    assert blinded_grid(rows)[1] == ["Level 10", "#"]
    text = f"Estimate = {token}, also 2.44 × 10⁻⁷ or 2.44e-7. Study 7, n = 10, mean = 2.44."
    assert blinding.mapping_text(text, blinding.Redactor(values)) == (
        "Estimate = [withheld], also [withheld] or [withheld]. Study 7, n = 10, mean = 2.44.")


def test_compact_intervals_are_masked_in_both_grid_and_description():
    rows = [["Condition", "Estimate"], ["Cue left", "−0.5291 [−0.6826,0.3310]"]]
    t = Target.model_validate(target(rows, type="table") | {"id": "T001"})
    values = blinding.withheld_values([t], mapping=True)
    assert [v.value for v in values] == [Decimal("0.5291"), Decimal("0.6826"), Decimal("0.3310")]
    assert blinded_grid(rows)[1] == ["Cue left", "# [#,#]"]
    assert blinding.mapping_text(rows[1][1], blinding.Redactor(values)) == "[withheld] [[withheld],[withheld]]"


def test_mapping_prompt_keeps_design_levels_and_one_target_per_line(confined, pkg_a, tmp_path):
    waves = [["", "Method X T1", "Method X T2"], ["Label", "Outcome 1", "Outcome 2"],
             ["T1-A", "3561", "89.145"], ["T2-A", "211.7", "3631"], ["T1-B", "≤.0075", "4618"], ["T2-B", "195.9", "8.714"]]
    levels = [["Angle", "Mean", "SE"], ["45", "7781", "3.45"], ["90", "7654", "4.67"], ["135", "6581", "2.89"]]
    design = "Figure 1, Table 2, Study 2, Experiment 2, Model 2, Wave 2, Time 2, T1 in 2018 at 45, 90 and 135 degrees"
    configure(confined, pkg_a, tmp_path, {"a.py": "pass"}, mappings=[],
              targets=[target(1, description="Table 1, mean = 1"), target(2, description=design),
                       target(waves, type="table", description="Method by wave"),
                       target(levels, type="table", description="Results by angle"),
                       target("yes", type="categorical", options=["yes", "no"]), target(None, type="figure")])
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False, instructions="Experiment 2, use 2 cores")
    assert "Experiment 2, use 2 cores" in prompt
    section = prompt.split("## Targets")[1].split("## Current")[0]
    assert re.findall(r"^- (T\d+) ", section, re.M) == [f"T{i:03}" for i in range(1, 7)]
    assert "Table 1, mean = [withheld]" in section and design in section
    assert "Method by wave\n  Printed layout" in section and "Results by angle\n  Printed layout" in section
    assert '[null, "Method X T1", "Method X T2"]' in section
    assert '["Label", "Outcome 1", "Outcome 2"]' in section
    for table, first in [(waves, 2), (levels, 1)]:
        for label, *values in table[first:]:
            assert f'["{label}", "#", "#"]' in section
            for value in values:
                assert value.lstrip("≤") not in section


def test_mapping_prompt_keeps_nested_labels_and_unfamiliar_design_levels(confined, pkg_a, tmp_path):
    cues = [["Phase", "Cue", "Response", ""], ["", "", "Left", "Right"],
            ["Learning", "Cue left", "7841", "7512"], ["", "Cue right", "8143", "8254"],
            ["Test", "Cue left", "8453", "8719"], ["", "Cue right", "8791", "8951"]]
    items = [["Repeated items", "Mean", "SD"], ["3", "8512", "6123"], ["5", "8634", "6981"],
             ["7", "9123", "5723"], ["10", "9613", "5881"], ["20", "9852", "6987"]]
    configure(confined, pkg_a, tmp_path, {"a.py": "pass"}, mappings=[],
              targets=[target(rows, type="table") for rows in (cues, items)])
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False)
    section = prompt.split("## Targets")[1].split("## Current")[0]
    assert '[null, null, "Left", "Right"]' in section
    labels = re.sub(r" \[row \d+\]", "", section)  # two continuation rows have identical labels
    for row in cues[2:] + items[1:]:
        assert json.dumps([*(s or None for s in row[:-2]), "#", "#"]) in labels
        assert all(value not in section for value in row[-2:])


@pytest.mark.parametrize("heading", ["Age group", "Dose", "Trial", "Block", "Repeated items"])
def test_identifiable_integer_design_levels_stay_visible(heading):
    rows = [[heading, "N"], ["18", "23"], ["25", "36"]]
    assert blinded_grid(rows) == [rows[0], ["18", "#"], ["25", "#"]]
    assert blinded_grid([[heading, "%"], ["18", "67"], ["−25", "33"]])[1:] == [["18", "#"], ["#", "#"]]


@pytest.mark.parametrize("heading", ["Age", "Mean age", "Rate", "Group (rate)", "Unfamiliar outcome", ""])
def test_unclear_integer_column_is_hidden_and_rows_remain_distinct(heading):
    rows = [[heading, "N"], ["18", "23"], ["25", "36"]]
    assert blinded_grid(rows)[1:] == [["# [row 2]", "#"], ["# [row 3]", "#"]]
    t = Target.model_validate(target(rows, type="table") | {"id": "T001"})
    assert {v.value for v in blinding.withheld_values([t], mapping=True)} == {18, 23, 25, 36}


def test_a_stacked_heading_must_unambiguously_name_a_level():
    rows = [["Group", "Sample"], ["Rate", "N"], ["18", "23"], ["25", "36"]]
    assert blinded_grid(rows)[2:] == [["# [row 3]", "#"], ["# [row 4]", "#"]]


@pytest.mark.parametrize("heading", ["n", "N", "Count", "M", "Mean", "SD", "SE", "%", "Estimate", "Sample size", "Score"])
def test_first_measurement_is_not_an_integer_level(heading):
    assert blinded_grid([[heading, "Group"], ["12", "A"]])[1][0] == "#"


def test_results_in_labels_stay_hidden_and_masked_axes_are_distinct(confined, pkg_a, tmp_path):
    rows = [["Condition", "Test (n = 3681)", "Test (n = 5792)", "95% CI"],
            ["Group 1 (n=4732)", "9952", "8642", "8031"], ["Group 1 (n=7582)", "4112", "6179", "2018"],
            ["Group 2, 15.65%", "8442", "2961", "3871"], ["Group 9952", "7223", "3487", "2495"]]
    configure(confined, pkg_a, tmp_path, {"a.py": "pass"}, mappings=[],
              targets=[target(rows, type="table", description="Trial in 2018, n = 2018")])
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False)
    section = prompt.split("## Targets")[1].split("## Current")[0]
    assert "Trial in 2018, n = [withheld]" in section
    assert '"Test (n #) [column 2]", "Test (n #) [column 3]", "95% CI"' in section
    assert '"Group 1 (n#) [row 2]"' in section and '"Group 1 (n#) [row 3]"' in section
    assert '"Group 2, #%"' in section and '"Group #"' in section
    assert all(value not in section for value in ("3681", "5792", "4732", "7582", "15.65"))
    # 2018 occurs as both an observation and a calendar year. Only the latter should remain.
    result_text = section.replace("Trial in 2018", "")
    assert all(value not in result_text for row in rows[1:] for value in row[1:])


def test_side_by_side_measurements_have_no_label_column():
    rows = [["Method X T1", "Method X T2"], ["5542", "6431"], ["9748", "8712"]]
    assert blinded_grid(rows) == [rows[0], ["# [row 2]", "#"], ["# [row 3]", "#"]]
    assert blinded_grid([["Age", "38", "40"], ["BMI", "23.5", "21.5"]])[0] == ["Age", "# [column 2]", "# [column 3]"]
    assert blinded_grid([["Variable", "Time", "Score"], ["Reading", "512", "53"]])[1] == ["Reading", "#", "#"]
    assert blinded_grid([["Estimate", "Condition"], ["123", "Treatment"]])[1][0] == "#"
    assert blinded_grid([["Variable", "Angle", "Mean"], ["A", "135", "9876"]])[1] == ["A", "135", "#"]
    assert blinded_grid([["", "45", "90", "135"], ["Score", "743", "894", "951"]]) == [
        [None, "45", "90", "135"], ["Score", "#", "#", "#"]]


def test_dynamic_type_mismatch_only_reports_structure():
    t = Target.model_validate(target([["9.0123", "7"]], type="table") | {"id": "T001"})
    m = ExtractionMapping.model_validate(mapping(kind="rds_path", selector={"path": []}))
    scalar = extractor.ExtractionOutcome(True, value=387.123)
    assert original_code_run._extraction_problem(t, scalar, m) == "Expected a table with 1 row × 2 columns. rds_path extracted a scalar."
    t = Target.model_validate(target("9.0123") | {"id": "T001"})
    table = extractor.ExtractionOutcome(True, table=[["7.082"], ["4.563"]])
    assert original_code_run._extraction_problem(t, table, m) == "Expected a number target. rds_path extracted a table with 2 rows × 1 column."


def test_combined_cell_and_undirected_wording(confined, pkg_a, tmp_path):
    grid = [["Measure", "Mean", "F (p)"], ["Reading", "15.8", "4.21 (.03)"]]
    why = "The script writes F but omits the p-value."
    selector = {"omit_header": True, "omit_row_labels": True, "cells": [[SCORE, None]],
                "not_checked": [{"row": 0, "col": 1, "reason": why}]}
    mappings = [mapping(kind="table_cells", artifact_relpath="res.csv", selector=selector, author="llm"),
                mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "difference"},
                        undirected_difference=WORDS, author="llm")]
    code = writes(res__csv="term,mean,F,difference\nreading,15.8,4.21,-3.2\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=mappings,
                       targets=[target(grid, type="table", description="Reading by group"), target("3.2", description=DIFFERENCE)])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    verdict = verdict_of(confined, url)
    assert verdict["package_status"] == "reproduced_original"
    assert claim(verdict)["status"] == "verified" and "1 combined cell not checked" in claim(verdict)["reason"]
    difference = claim(verdict, "T002")
    assert difference["status"] == "verified" and difference["observed_raw"] == "-3.2"
    assert "Compared magnitudes" in difference["reason"]
    report(confined, url)
    row, number = pkg_a.read_json("comparison.json")["rows"]
    assert (row["matched"], row["total"], row["not_produced"]) == (1, 1, 0)
    assert row["cells"][1][2]["status"] == "not_checked" and row["cells"][1][2]["reason"] == why
    assert number["status"] == "match" and number["relative_error"] == 0
    assert number["reproduced_text"] == "-3.2  (-3.2)"
    assert pkg_a.read_json("outputs/results.json")["results"][1]["value"] == -3.2
    html = pkg_a.path("report.html").read_text()
    assert why in html and "1 combined cell not checked" in html and "not produced by the code" not in html
    assert "1 combined cell not checked" in html.split("Table cells not compared")[1].split("</ul>")[0]
    assert "Compared magnitudes" in html and "-3.2" in html


def test_not_checked_requires_a_numeric_null_slot_and_a_reason():
    skipped = {"row": 0, "col": 1, "reason": "Two sources."}
    raw = {"cells": [[SCORE, None]], "not_checked": [skipped]}
    for bad in [{"not_produced": [skipped]}, {"not_checked": [skipped | {"reason": ""}]}, {"cells": [[SCORE, SCORE]]}]:
        with pytest.raises(ValidationError):
            TableCellsSelector.model_validate(raw | bad)
    m = ExtractionMapping.model_validate(mapping(kind="table_cells", selector=raw))
    t = Target.model_validate(target([["Reading", ""]], type="table") | {"id": "T001"})
    assert not extractor.compatible(t, m)
    t = t.model_copy(update={"expected": [["Reading", "0.124 (p = 0.225)"]]})
    assert extractor.compatible(t, m)
    row = compare_target(t, OutputResult(id=t.id, table=[["Reading", None]]), CompareSettings(), table_layout=TableCellsSelector.model_validate(raw))
    assert row.status == "missing"  # matching labels cannot carry a table


def test_agent_requests_magnitude_from_the_cited_clause_or_description(confined, assist, pkg_a, tmp_path):
    p = f"/v1/packages/{pkg_a.id}"
    paper = tmp_path / "synthetic.jats.xml"
    paper.write_text("""<article><body><sec><title>Results</title>
        <p>These estimates correspond to a difference of 4.9 percentage points between the two contrasts.</p>
        <p>The two samples differ by 11.5 percentage points, whereas group B is 8.7 points higher than A.</p>
        <p>Group A was lower, corresponding to a difference of 6.8 percentage points.</p>
        </sec></body></article>""")
    ft = confined.post(p + "/fulltexts", json={"path": str(paper)})
    ex = confined.post(p + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text

    def cited(n, value, description):
        return target(value, description=description, unreferenced=False, refs=[{"extraction": ex.json()["name"], "id": f"sec1.p{n}.s1"}])

    probability = "Difference in response probability between the two samples for group A (text)"
    contrast = "Difference between the two sample-specific contrasts (omitted vs selected sample)"
    targets = [cited(1, "4.9", "Contrast estimate (text)"), cited(2, "11.5", contrast),
               cited(2, "8.7", probability), cited(3, "6.8", DIFFERENCE),
               target("5.3", description=probability), target("7.2", description=contrast)]
    code = writes(res__csv="estimate\n-4.9\n-11.5\n-8.7\n-6.8\n-5.3\n-7.2\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=[], targets=targets)
    mappings = [mapping(f"T{i:03}", artifact_relpath="res.csv", selector={"row": i, "col": "estimate"},
                        undirected_difference=True) for i in range(1, 7)]
    edited = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps(mappings)) + ")\n"
              "Path('original_code.json').write_text(json.dumps(s))")
    rejected = ok(assist(edited))["rejected"]
    stored = original_code.get_spec(pkg_a).mappings
    assert len(stored) == 6 and len(rejected) == 2, rejected
    assert [m.undirected_difference.paper_wording.casefold() if m.undirected_difference else None for m in stored] == [
        "difference of", "differ by", None, None, "difference in", "difference between"]
    assert all("mapping kept" in r and "undirected_difference" in r for r in rejected)
    assert rejected[0].replace("T003", "T004") == rejected[1]
    # A later round that leaves the request out of an unchanged mapping keeps it. A changed mapping needs a new request.
    again = ("s = json.loads(Path('original_code.json').read_text())\n"
             "for m in s['mappings']: m.pop('undirected_difference', None)\n"
             "s['mappings'][1]['selector']['row'] = 5\nPath('original_code.json').write_text(json.dumps(s))")
    ok(assist(again))
    later = original_code.get_spec(pkg_a).mappings
    assert later[0] == stored[0]
    assert later[1].undirected_difference is None and later[1].selector["row"] == 5
    withdrawn = ("s = json.loads(Path('original_code.json').read_text())\n"
                 "s['mappings'][0]['undirected_difference'] = False\nPath('original_code.json').write_text(json.dumps(s))")
    ok(assist(withdrawn))
    assert original_code.get_spec(pkg_a).mappings[0].undirected_difference is None
    ok(assist(edited))
    assert original_code.get_spec(pkg_a).mappings == stored
    preview = original_code_agent.agent_prompt(pkg_a, allow_install=False, feedback=original_code_agent.RunFeedback(rejected=rejected))
    assert '"undirected_difference": true' in preview
    assert not any(t["expected"] in preview for t in targets)
    assert "points higher" not in preview and "Group A was lower" not in preview
    assert not any(t["incompatible"] for t in confined.get(url + "/original-code/mappings").json()["targets"])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    assert report(confined, url)["reproduced"] == "4/6"
    rows = pkg_a.read_json("comparison.json")["rows"]
    assert [row["status"] for row in rows] == ["match", "match", "deviation", "deviation", "match", "match"]
    assert all("Only the sign differs" in row["note"] for row in rows[2:4])
    assert claim(verdict_of(confined, url))["status"] == "verified"


def test_magnitude_requires_a_signed_estimate_and_the_actual_undirected_phrase():
    t = Target.model_validate(target("3.2", description=DIFFERENCE) | {"id": "T001"})
    raw = mapping(selector={"row": 1, "col": "estimate"}, undirected_difference=WORDS)
    m = ExtractionMapping.model_validate(raw)
    assert extractor.compatible(t, m)
    plain = ExtractionMapping.model_validate(mapping(selector=m.selector))
    assert original_code.mapping_fingerprint(plain) != original_code.mapping_fingerprint(m)
    for description in ("Difference of the means", "A minus B", "B is higher", "Overall decrease"):
        assert not extractor.compatible(t.model_copy(update={"description": description}), m)
    for word in ("higher", "lower", "A minus B", "A − B", "decrease", "increase", "positive", "p-value", "F statistic", "95% CI", "standard error"):
        assert not extractor.compatible(t.model_copy(update={"description": f"{DIFFERENCE}, {word}"}), m)
    for phrase in ("change from baseline", "from start to end", "baseline to follow-up", "T1 to T2", "changes over time"):
        assert not extractor.compatible(t.model_copy(update={"description": f"{DIFFERENCE}, {phrase}"}), m)
    for role in ("interval_upper", "interval_lower", "statistic", "se", "p_value", "df"):
        assert not extractor.compatible(t.model_copy(update={"role": role}), m)
    for col in ("p", "F", "t", "z", "SE", "lower", "upper", "ci_low", "odds ratio"):
        assert not extractor.compatible(t, m.model_copy(update={"selector": {"row": 1, "col": col}}))
    assert not extractor.compatible(t.model_copy(update={"comparator": "<"}), m)
    assert not extractor.compatible(t, m.model_copy(update={"kind": "rds_path", "selector": {"path": [{"key": "upper"}]}}))
    with pytest.raises(ValidationError):
        ExtractionMapping.model_validate(raw | {"reversed_contrast": {"code_label": "B − A", "paper_wording": "A − B", "statistic": "estimate"}})
    for value, expected in [("-3.2", "match"), ("3.2", "match"), ("-4.9", "deviation")]:
        out = OutputResult(id=t.id, value=value)
        assert compare_target(t, out, CompareSettings(), direction=m.direction).status == expected
        assert out.value == value


def test_magnitude_transforms_output_uncertainty_as_a_pair():
    t = Target.model_validate(target("3.2", description=DIFFERENCE) | {"id": "T001"})
    direction = ExtractionMapping.model_validate(mapping(undirected_difference=WORDS)).direction
    raw = OutputResult(id=t.id, value="-3.2", interval=("-3.25", "-3.15"))
    assert comparison_number(t, raw, direction).interval == ("3.15", "3.25")
    assert raw.interval == ("-3.25", "-3.15")
    row = compare_target(t, raw, CompareSettings(), direction=direction)
    assert row.status == "match" and row.reproduced_text == "-3.2  (-3.2); known to lie in [-3.25, -3.15]"
    zero = OutputResult(id=t.id, value="0", interval=("-0.3", "0.1"))
    assert comparison_number(t, zero, direction).interval == ("0", "0.3")


def test_missing_table_keeps_combined_cell_reasons_separate(confined, pkg_a, tmp_path):
    reasons = ["F and p are separate", "Mean and SE are separate"]
    grid = [["Measure", "Score", "F (p)", "Mean (SE)"], ["Reading", "15.8", "4.21 (.03)", "12.5 (0.25)"]]
    selector = {"omit_header": True, "omit_row_labels": True, "cells": [[SCORE, None, None]],
                "not_checked": [{"row": 0, "col": i, "reason": r} for i, r in enumerate(reasons, 1)]}
    m = mapping(kind="table_cells", artifact_relpath="gone.csv", selector=selector)
    ok = mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "score"})
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="score\n2\n")}, entrypoints=[py()], mappings=[m, ok],
                       targets=[target(grid, type="table", description="Reading by group"), target("2")])
    run_job(confined, pkg_a, url, runs=2)
    report(confined, url)
    row = pkg_a.read_json("comparison.json")["rows"][0]
    assert (row["status"], row["total"], row["not_produced"]) == ("missing", 1, 0)
    assert "2 combined cells not checked" in row["reproduced_text"]
    assert [c["reason"] for c in row["cells"][1] if c["status"] == "not_checked"] == reasons
    html = pkg_a.path("report.html").read_text()
    assert "; ".join(reasons) in html and "2 combined cells not checked" in html


def test_combined_estimate_and_label_mismatch_reach_the_report(confined, pkg_a, tmp_path):
    rows = [["Task", "Effect [CI]"], ["Reading", ".53 [.33, .68]"]]
    code = writes(scores__csv='Task,Effect [CI]\nReading,"0.5291 [0.3310, 0.6826]"\n')
    mappings = [mapping(f"T{i:03}", artifact_relpath="scores.csv", kind="csv_table", selector={}) for i in (1, 2)]
    targets = [target(rows, type="table", description="Reading task"),
               target([rows[0], ["Writing", rows[1][1]]], type="table", description="Writing task")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=mappings, targets=targets)
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    assert report(confined, url)["reproduced"] == "2/2"
    first, second = pkg_a.read_json("comparison.json")["rows"]
    assert first["status"] == "match" and len(first["cells"][1][1]["parts"]) == 3
    assert second["reproduced_text"] == "1/1 numeric cells match; 1 text cell differs (row 2, column 1)"
    html = pkg_a.path("report.html").read_text()
    assert html.split('id="targets"')[1].split("</section>")[0].count("1 text cell differs (row 2, column 1)") == 1
    v = verdict_of(confined, url)
    assert claim(v)["match_basis"] == "rounded" and "1 text cell differs" in claim(v, "T002")["reason"]


def test_combined_parts_must_address_distinct_cells_even_when_selectors_differ():
    with pytest.raises(ValidationError, match="different source cell"):
        TableCellsSelector(cells=[[{"parts": [SCORE, SCORE]}]])
    data = b"task,mean,se\nreading,10,10\n"
    mixed = TableCellsSelector(cells=[[{"parts": [SCORE, {"row": 1, "col": 1}]}]])
    with pytest.raises(ValueError, match="different source cell"):
        extractor._compound_table(data, mixed)
    distinct = TableCellsSelector(cells=[[{"parts": [SCORE, {"row": 1, "col": 2}]}]])
    assert extractor._compound_table(data, distinct) == {"table": [["10, 10"]]}


def test_ordered_source_parts_and_ambiguous_df_are_handled_without_guessing(confined, assist, pkg_a, tmp_path):
    rows = [["Task", "Mean (SE)", "Effect [CI]", "df pair", "df"], ["Reading", "572 (22)", ".53 [.33, .68]", "2, 18", "18"]]
    code = writes(scores__csv="Task,mean,SE,estimate,low,high,DFn,DFd\nreading,571.92,(22.1),0.5291,0.3310,0.6826,2,18\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=[],
                       targets=[target(rows, type="table", description="Reading task")])

    def parts(*columns):
        return {"parts": [{"row": "reading", "col": col} for col in columns]}

    why = "The paper's df column could be DFn or DFd."
    cells = [parts("mean", "SE"), parts("estimate", "low"), parts("DFn", "DFd"), None]
    selector = {"omit_header": True, "omit_row_labels": True, "cells": [cells],
                "not_checked": [{"row": 0, "col": 3, "reason": why}]}

    def propose():
        proposal = mapping(kind="table_cells", artifact_relpath="scores.csv", selector=selector)
        edited = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps([proposal])) + ")\n"
                  "Path('original_code.json').write_text(json.dumps(s))")
        return ok(assist(edited))["rejected"]

    rejected = propose()
    assert len(rejected) == 1 and "row 2, column 3 needs 3 parts, received 2" in rejected[0]
    prompt = original_code_agent.agent_prompt(pkg_a, allow_install=False, feedback=original_code_agent.RunFeedback(rejected=rejected))
    assert '"parts": [' in prompt and "DFn or DFd" in prompt and "do not guess" in prompt
    assert '"# (#)", "# [#, #]", "#, #", "#"' in prompt
    assert all(value not in prompt.split("## Targets")[1].split("## Current")[0] for value in ("572", ".53", ".33", ".68"))
    assert all(value not in rejected[0] for value in ("572", ".53", ".33", ".68"))
    assert not original_code.get_spec(pkg_a).mappings
    cells[1] = parts("estimate", "low", "high")
    assert not propose()
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["reproduced"] == "1/1"
    result, = pkg_a.read_json("outputs/results.json")["results"]
    assert result["table"] == [["571.92, 22.1", "0.5291, 0.3310, 0.6826", "2, 18", None]]
    row, = pkg_a.read_json("comparison.json")["rows"]
    assert (row["status"], row["matched"], row["total"], row["not_produced"]) == ("match", 3, 3, 0)
    assert [len(c["parts"]) for c in row["cells"][1][1:4]] == [2, 3, 2]
    assert row["cells"][1][-1]["status"] == "not_checked" and row["cells"][1][-1]["reason"] == why
    c = claim(verdict_of(confined, url))
    assert c["match_basis"] == "rounded" and "1 cell not checked" in c["reason"]
    html = pkg_a.path("report.html").read_text()
    assert "DFn or DFd" in html and "1 combined cell not checked" not in html
    assert "1 cell not checked" in html.split("Table cells not compared")[1].split("</ul>")[0]
