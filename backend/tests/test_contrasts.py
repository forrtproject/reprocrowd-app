"""Direction comes from labels in the mapping. Raw extraction evidence always stays in code order."""
import json

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from reprocrowd import original_code
from reprocrowd.compare import compare_target
from reprocrowd.extractor import compatible
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import ExtractionMapping, OriginalCodeSpec
from test_original_code_e2e import claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_track_a_assist import assist, ok  # noqa: F401

REVERSE = {"code_label": "B − A", "paper_wording": "A compared with B", "statistic": "estimate"}
NOTE = "The code prints this contrast the other way round (B − A)."


def scalar(i, col, statistic=None):
    reversal = {"reversed_contrast": REVERSE | {"statistic": statistic}} if statistic else {}
    return mapping(f"T{i:03}", artifact_relpath="res.csv", selector={"row": 1, "col": col}, author="llm", **reversal)


@pytest.mark.parametrize("declared", [False, True])
def test_opposite_directions_require_a_declaration(confined, pkg_a, tmp_path, declared):
    code = writes(res__csv="estimate,lower,upper,t,z,F,p,SE\n-0.459,-0.673,-0.245,-2.61,-2.54,6.81,0.01,0.18\n")
    # Separate paper endpoints are scalar targets. Select the code's upper endpoint for the paper's lower one and vice versa.
    cols = ["estimate", "upper", "lower", "t", "z", "F", "p", "SE"]
    stats = ["estimate", "lower", "upper", "t", "z", None, None, None]
    mappings = [scalar(i, col, stat if declared else None) for i, (col, stat) in enumerate(zip(cols, stats), 1)]
    values = ["0.459", "0.25", "0.67", "2.61", "2.54", "6.81", "0.01", "0.18"]
    targets = [target(v, description=f"A compared with B, {stat or col}") for v, col, stat in zip(values, cols, stats)]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=mappings, targets=targets)
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert v["package_status"] == ("reproduced_original" if declared else "failed_reproduction")
    assert v["judged_by"] == "Judged by AI"
    assert claim(v)["observed_raw"] == "-0.459"
    expected_note = NOTE if declared else "Only the sign differs. Check the contrast direction."
    assert expected_note in claim(v)["reason"]
    assert all(c["status"] == "verified" and NOTE not in c["reason"] for c in v["claims"][5:])
    assert report(confined, url)["reproduced"] == ("8/8" if declared else "3/8")
    rows = pkg_a.read_json("comparison.json")["rows"]
    assert expected_note in rows[0]["note"]
    assert rows[0]["status"] == ("match" if declared else "deviation")
    results = pkg_a.path("report.html").read_text().split('id="targets"')[1].split("</section>")[0]
    assert expected_note in results
    assert str(pkg_a.read_json("outputs/results.json")["results"][0]["value"]) == "-0.459"
    if declared:
        assert "Equal to the printed value." in claim(v)["reason"]
        assert "Equal to the printed value." not in results  # raw code column keeps the opposite sign
        assert "2.00%" not in results and "0.45%" not in results
        assert rows[0]["relative_error"] == 0
        assert [c["status"] for c in v["claims"][:3]] == ["verified", "verified_within_rounding", "verified_within_rounding"]
        assert confined.put(url + "/archive").status_code == 201


def test_reversed_derived_value_and_table(confined, pkg_a, tmp_path):
    code = writes(res__csv="b,a,d,t,p\n1.000,1.459,-0.459,-2.54,0.01\n")

    def at(col):
        return {"row": 1, "col": col}

    derived = mapping(artifact_relpath="res.csv", kind="derived_value", reversed_contrast=REVERSE,
                      selector={"terms": [{"cell": at("b")}, {"weight": "-1", "cell": at("a")}]})
    row = [at("d") | {"reversed_contrast": REVERSE}, at("t") | {"reversed_contrast": REVERSE | {"statistic": "t"}},
           at("p"), at("d")]
    table = mapping("T002", artifact_relpath="res.csv", kind="table_cells", selector={"cells": [row]})
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=[derived, table],
                       targets=[target("0.46"), target([["0.459", "2.54", "0.01", "0.459"]], type="table")])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "verified_within_rounding" and NOTE in claim(v)["reason"]
    assert claim(v, "T002")["status"] == "failed_verification" and "Only the sign differs" in claim(v, "T002")["reason"]
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert NOTE in html and f"not produced by the code: {NOTE}" not in html
    assert "not produced by the code: Only the sign" not in html
    derived, table = pkg_a.read_json("comparison.json")["rows"]
    assert "[0.458, 0.46]" in derived["reproduced_text"]
    assert [c["status"] for c in table["cells"][0]] == ["match", "match", "match", "deviation"]
    assert NOTE in table["cells"][0][0]["reason"] and "Only the sign differs" in table["cells"][0][3]["reason"]


def test_only_signed_statistics_can_be_reversed_and_the_reason_is_bound_to_review():
    plain = ExtractionMapping.model_validate(scalar(1, "d"))
    signed = ExtractionMapping.model_validate(scalar(1, "d", "estimate"))
    assert original_code.mapping_fingerprint(plain) != original_code.mapping_fingerprint(signed)
    for invalid in [{"code_label": "  "}, {"paper_wording": ""}, *({"statistic": s} for s in ["F", "p", "SE"])]:
        with pytest.raises(ValidationError):
            ExtractionMapping.model_validate(scalar(1, "d") | {"reversed_contrast": REVERSE | invalid})

    for role in ("p_value", "se", "F", "F statistic", "p-value", "standard error", "Std. Error"):
        assert not compatible(Target.model_construct(type="number", role=role), signed)
        assert not compatible(Target.model_construct(type="number", role=None, description=role), signed)
        assert not compatible(Target.model_construct(type="number", role=None), ExtractionMapping.model_validate(scalar(1, role, "t")))


def test_assistant_admits_only_signed_reversals_without_seeing_reported_values(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="d,other\n-0.459,0.01\n")}, entrypoints=[py()],
                       mappings=[], targets=[target("0.459", description="A compared with B"), target("0.013257", description="p-value")])
    assist()
    prompt = confined.post(url + "/jobs:preview", json={"type": "original_code_assist", "profile": "test"}).json()["prompt"]
    assert "reversed_contrast" in prompt and "0.459" not in prompt and "0.013257" not in prompt
    mappings = [scalar(1, "d", "estimate"), scalar(2, "other", "estimate")]
    edit = ("s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = json.loads(" + repr(json.dumps(mappings)) + ")\n"
            "Path('original_code.json').write_text(json.dumps(s))")
    rejected, = ok(assist(edit))["rejected"]
    assert "mapping T002 dropped" in rejected and "0.013257" not in rejected
    spec = confined.get(url + "/original-code").json()
    kept, = spec["mappings"]
    assert kept["target_id"] == "T001" and kept["reversed_contrast"] == REVERSE
    assert confined.put(url + "/original-code", json=spec | {"mappings": mappings}).status_code == 422


def test_only_unsigned_statistic_labels_block_a_signed_mapping(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="d\n-0.459\n")}, mappings=[scalar(1, "d", "estimate")],
                       targets=[target("0.459", description="Treatment estimate; standard error reported separately.")])
    spec = confined.get(url + "/original-code").json()
    for kind, selector in [("json_pointer", {"pointer": "/test/p_value"}), ("rds_path", {"path": [{"key": "SE"}]}),
                           ("rds_path", {"steps": [{"key": "frame"}, {"row": "d", "col": "F"}]})]:
        bad = mapping(kind=kind, selector=selector, reversed_contrast=REVERSE)
        assert confined.put(url + "/original-code", json=spec | {"mappings": [bad]}).status_code == 422
    assert confined.get(url + "/original-code").json() == spec
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"


def test_declared_table_statistic_cannot_override_unsigned_labels():
    for source, paper in [("p", "Value"), ("Statistic", "F statistic"), ("SE", "Estimate"), ("column", "p-value")]:
        address = {"row": 1, "col": source, "reversed_contrast": REVERSE}
        m = ExtractionMapping.model_validate(mapping(kind="table_cells", selector={"cells": [[address]], "omit_header": True}))
        t = Target.model_validate(target([[paper], ["0.459"]], type="table") | {"id": "T001"})
        assert not compatible(t, m)
        assert original_code.declaration_errors(m, t)


def test_schema_checks_signed_mappings_and_each_table_address():
    defs = OriginalCodeSpec.model_json_schema()["$defs"]
    validator = Draft202012Validator({"$defs": defs, **defs["ExtractionMapping"]})
    signed = scalar(1, "d", "estimate")
    validator.validate(signed)
    for kind in ("categorical_predicate", "figure_file", "csv_table", "table_cells"):
        assert not validator.is_valid(signed | {"kind": kind})
    for statistic in ("estimate", "upper", "F", "p", "SE", None):
        rev = REVERSE | {"statistic": statistic}
        if statistic is None:
            del rev["statistic"]
        cell = {"row": 0, "col": 1, "reversed_contrast": rev}
        mapped = mapping(kind="table_cells", selector={"cells": [[cell]]})
        assert validator.is_valid(mapped) == (statistic in {"estimate", "upper"})
        if not validator.is_valid(mapped):
            with pytest.raises(ValidationError):
                ExtractionMapping.model_validate(mapped)


def test_sign_diagnostic_respects_precision_and_bounds():
    t = Target.model_validate(target("0.46") | {"id": "T001"})
    for actual, diagnostic in [("-0.459", True), ("-0.42", False), ("0.47", False), ("< -0.46", False)]:
        row = compare_target(t, OutputResult(id=t.id, value=actual), CompareSettings())
        assert row.status != "match"
        assert ("Only the sign differs" in (row.note or "")) == diagnostic
    bound = t.model_copy(update={"comparator": ">"})
    row = compare_target(bound, OutputResult(id=t.id, value="-0.46"), CompareSettings())
    assert row.status == "deviation" and "Only the sign differs" not in (row.note or "")
