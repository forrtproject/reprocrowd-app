"""Computational mappings use the paper's layout and wording, never its results."""
import json

import pytest
from pydantic import ValidationError

from reprocrowd import extractor, original_code, original_code_agent, original_code_run
from reprocrowd.compare import compare_target, comparison_number
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import ExtractionMapping, TableCellsSelector
from reprocrowd.table_layout import blinded_grid, compound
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
    assert blinded_grid([cells]) == [["#"] * len(cells)]
    assert not any(compound(value) for value in cells)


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
    why = "The script writes F and p in separate columns."
    selector = {"omit_header": True, "omit_row_labels": True, "cells": [[SCORE, None]],
                "not_checked": [{"row": 0, "col": 1, "reason": why}]}
    mappings = [mapping(kind="table_cells", artifact_relpath="res.csv", selector=selector, author="llm"),
                mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "difference"},
                        undirected_difference=WORDS, author="llm")]
    code = writes(res__csv="term,mean,F,p,difference\nreading,15.8,4.21,.03,-3.2\n")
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
    assert number["status"] == "match" and number["deviation"] == 0
    assert pkg_a.read_json("outputs/results.json")["results"][1]["value"] == -3.2
    html = pkg_a.path("report.html").read_text()
    assert why in html and "1 combined cell not checked" in html and "not produced by the code" not in html
    assert "Compared magnitudes" in html and "-3.2" in html


def test_not_checked_requires_a_combined_null_slot_and_a_reason():
    skipped = {"row": 0, "col": 1, "reason": "Two sources."}
    raw = {"cells": [[SCORE, None]], "not_checked": [skipped]}
    for bad in [{"not_produced": [skipped]}, {"not_checked": [skipped | {"reason": ""}]}, {"cells": [[SCORE, SCORE]]}]:
        with pytest.raises(ValidationError):
            TableCellsSelector.model_validate(raw | bad)
    m = ExtractionMapping.model_validate(mapping(kind="table_cells", selector=raw))
    t = Target.model_validate(target([["Reading", "0.124"]], type="table") | {"id": "T001"})
    assert not extractor.compatible(t, m)
    t = t.model_copy(update={"expected": [["Reading", "0.124 (p = 0.225)"]]})
    assert extractor.compatible(t, m)
    row = compare_target(t, OutputResult(id=t.id, table=[["Reading", None]]), CompareSettings(), table_layout=TableCellsSelector.model_validate(raw))
    assert row.status == "missing"  # matching labels cannot carry a table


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
    zero = OutputResult(id=t.id, value="0", interval=("-0.3", "0.1"))
    assert comparison_number(t, zero, direction).interval == ("0", "0.3")
