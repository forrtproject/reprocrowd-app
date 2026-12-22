"""One Computational table can use multiple fresh files from one script."""
import hashlib
import json

import pytest
from pydantic import ValidationError

from reprocrowd import extractor, original_code, original_code_run
from reprocrowd.schemas.original_code import ExtractionMapping
from test_automation import client  # noqa: F401
from test_computational_revisions import automate
from test_original_code_e2e import claim, verdict_of
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401

CODE = """from pathlib import Path
Path('out').mkdir()
Path('out/means.csv').write_text('task,value\\nreading,6.2\\n')
Path('out/errors.csv').write_text('task,value\\nreading,0.3\\n')
"""
GRID = [["Mean", "SE", "Mean (SE)"], ["6.2", "0.3", "6.2 (0.3)"]]


def table_map(prefix=""):
    mean = {"row": "reading", "col": "value"}
    se = dict(mean, artifact_relpath=prefix + "errors.csv")
    return mapping(kind="table_cells", artifact_relpath=prefix + "means.csv",
                   selector={"omit_header": True, "cells": [[mean, se, {"parts": [mean, se]}]]})


@pytest.mark.parametrize("tamper", ["file", "record"])
def test_two_fresh_tables_are_resolved_reextracted_and_verified(client, pkg_a, tmp_path, monkeypatch, tamper):
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": CODE}, mappings=[], targets=[target(GRID, type="table")])
    state = automate(client, url, monkeypatch, f"""
assert 'another file' in prompt
if not s['mappings']:
    m = json.loads({json.dumps(table_map())!r})
    m["selector"]["cells"][0][1]["col"] = "missing"
    s["mappings"] = [m]
else:
    m = s['mappings'][0]
    assert "Mapping round" in prompt and m["artifact_relpath"] == "out/means.csv"
    assert m["selector"]["cells"][0][1]["artifact_relpath"] == "out/errors.csv"
    m["selector"]["cells"][0][1]["col"] = "value"
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    first, last = [j for j in client.get(url + "/jobs").json() if j["type"] == "run"]
    assert last["request"]["reextracted_from"] == first["id"]
    paths = pkg_a.read_json(first["result"]["attempt_file"])["resolved_paths"]
    assert [r["to"] for r in paths] == ["out/means.csv", "out/errors.csv"]
    m = original_code.get_spec(pkg_a).mappings[0]
    assert m.selector == table_map("out/")["selector"]
    v = verdict_of(client, url)
    assert claim(v)["status"] == "verified" and v["claim_determinism_status"] == "identical"
    html = pkg_a.path("report.html").read_text()
    assert "out/means.csv" in html and "out/errors.csv" in html
    job = pkg_a.path(last["result"]["attempt_file"]).parent
    attempt = json.loads((job / "attempt.json").read_bytes())
    for repeat in attempt["runs"]:
        [record] = repeat["extractions"]
        assert record["operand_artifacts"] == {"out/errors.csv": repeat["entrypoints"][0]["artifacts"]["out/errors.csv"]}
        assert record["table"] == [[6.2, 0.3, "6.2, 0.3"]]
    if tamper == "file":
        (job / "artifacts/run1/E01/out/errors.csv").write_text("task,value\nreading,0.8\n")
    else:
        # A consistent edit to every copy of a repeat cannot hide the second file.
        del attempt["runs"][0]["extractions"][0]["operand_artifacts"]
        record = job / "extraction_run1.json"
        record.write_text(json.dumps(json.loads(record.read_bytes()) | {"entries": attempt["runs"][0]["extractions"]}))
        (job / "attempt.json").write_text(json.dumps(attempt))
        assert "every table" in verdict_of(client, url)["reason"]
    assert verdict_of(client, url)["package_status"] == "stale_or_invalid"


def test_second_file_must_exist_in_both_repeats_to_correct_its_path(client, pkg_a, tmp_path, monkeypatch):
    collect = original_code_run._collect

    def omit_second(workspace, baseline, staged_hashes, folder, *args):
        if folder.parent.name == "run2":
            (workspace / "out/errors.csv").unlink()
        return collect(workspace, baseline, staged_hashes, folder, *args)

    monkeypatch.setattr(original_code_run, "_collect", omit_second)
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": CODE}, mappings=[table_map()], targets=[target(GRID, type="table")])
    state = automate(client, url, monkeypatch, 'assert "artifact_missing" in prompt')
    assert state["status"] == "completed" and state["outcome"]["matched"] == 0, state
    m = original_code.get_spec(pkg_a).mappings[0]
    assert m.artifact_relpath == "out/means.csv" and m.selector == table_map()["selector"]
    assert claim(verdict_of(client, url))["blocker_code"] == "artifact_missing"


def test_a_copied_second_file_cannot_verify_a_table(client, pkg_a, tmp_path):
    code = CODE.split("Path('out/errors.csv')")[0] + "Path('out/errors.csv').write_bytes(Path('input.csv').read_bytes())\n"
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code, "input.csv": "task,value\nreading,0.3\n"},
                       mappings=[table_map("out/")], targets=[target(GRID, type="table")])
    assert run_job(client, pkg_a, url, runs=2, allow_unconfined=True)["status"] == "succeeded"
    assert claim(verdict_of(client, url))["blocker_code"] == "copied_from_workspace"


def test_table_file_addresses_are_bounded_by_the_step_and_identify_distinct_cells(tmp_path):
    data = b"task,value\nreading,6.2\n"
    for name in ("means.csv", "errors.csv"):
        (tmp_path / name).write_bytes(data)
    m = table_map()
    assert extractor.extract(m, tmp_path, artifact_hashes={}).error_code == "artifact_missing"
    assert extractor.extract(m, tmp_path, artifact_hashes={"errors.csv": "0" * 64}).error_code == "artifact_hash_mismatch"
    assert extractor.extract(m, tmp_path, artifact_hashes={"errors.csv": hashlib.sha256(data).hexdigest()}).ok
    m["selector"]["cells"][0][2]["parts"][1] = {"row": 1, "col": 1, "artifact_relpath": "means.csv"}
    assert extractor.extract(m, tmp_path).error_code == "invalid_selector"
    m["selector"]["cells"][0][1]["artifact_relpath"] = "../E02/errors.csv"
    with pytest.raises(ValidationError):
        ExtractionMapping.model_validate(m)


def test_html_and_console_sources_in_cells_and_parts_survive_both_repeats(client, pkg_a, tmp_path, monkeypatch):
    # The same coordinates belong to two different HTML tables. A third result is printed as text.
    report = ("<table><tr><th>task</th><th>value</th></tr><tr><td>reading</td><td>6.2</td></tr></table>\n"
              "<table><tr><th>task</th><th>value</th></tr><tr><td>reading</td><td>0.3</td></tr></table>\n"
              "<pre>\nSE = 8.8\nReading test\nSE = 0.3\n</pre>\n")
    code = CODE + f"Path('out/result.html').write_text({report!r})\nprint('Mean = 6.2')\n"
    mean = {"row": "reading", "col": "value", "artifact_relpath": "result.html", "table_index": 0}
    se = dict(mean, table_index=1)
    logged = {"console": {"artifact_relpath": "result.html", "pattern": "^SE = (.+)$",
                          "after": {"pattern": "^Reading test$"}, "within_lines": 1}}
    printed = {"console": {"pattern": "^Mean = (.+)$"}}
    cells = [[printed, logged, {"parts": [mean, se]}, {"parts": [printed, logged]}, {"parts": [mean, logged]}]]
    m = mapping(kind="table_cells", artifact_relpath="stdout.log", selector={"cells": cells, "omit_header": True})
    grid = [GRID[0] + ["Printed", "Mixed"], GRID[1] + ["6.2 (0.3)", "6.2 (0.3)"]]
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code}, mappings=[], targets=[target(grid, type="table")])
    state = automate(client, url, monkeypatch, f"""
assert 'Prefer "kind": "html_table"' in prompt and 'table_index' in prompt
assert '6.2 (0.3)' not in prompt
if "Mapping round" in prompt:
    s['mappings'] = [json.loads({json.dumps(m)!r})]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    runs = [j for j in client.get(url + "/jobs").json() if j["type"] == "run"]
    assert len(runs) == 2 and runs[-1]["request"]["reextracted_from"] == runs[0]["id"]
    saved = original_code.get_spec(pkg_a).mappings[0]
    assert saved.selector["cells"][0][1]["console"]["artifact_relpath"] == "out/result.html"
    assert saved.selector["cells"][0][2]["parts"][0]["artifact_relpath"] == "out/result.html"
    for repeat in pkg_a.read_json(runs[-1]["result"]["attempt_file"])["runs"]:
        [record] = repeat["extractions"]
        assert record["table"] == [[6.2, 0.3, "6.2, 0.3", "6.2, 0.3", "6.2, 0.3"]]
        assert record["operand_artifacts"] == {"out/result.html": repeat["entrypoints"][0]["artifacts"]["out/result.html"]}
    assert claim(verdict_of(client, url))["status"] == "verified"


def test_html_only_decodes_entities_after_regex_capture(tmp_path):
    for name in ("output.HTM", "output.html", "output.log"):
        (tmp_path / name).write_text("p &amp; q = &lt;0.0001\n")
        selector = {"pattern": "^p &amp; q = (.+)$"}
        scalar = extractor.extract(mapping(artifact_relpath=name, kind="log_regex", selector=selector), tmp_path)
        cell = {"console": dict(selector, artifact_relpath=name)}
        table = extractor.extract(mapping(artifact_relpath=name, kind="table_cells", selector={"cells": [[cell]]}), tmp_path)
        expected = "&lt;0.0001" if name.endswith(".log") else "<0.0001"
        assert scalar.ok and scalar.raw_token == scalar.value == expected
        assert table.ok and table.table == [[expected]]


def test_repeated_bad_addresses_have_one_actionable_warning(client, pkg_a, tmp_path, monkeypatch):
    bad = {"console": {"pattern": "no anchors (.+)"}}
    m = mapping(kind="table_cells", artifact_relpath="stdout.log", selector={"cells": [[bad] * 24] * 8})
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": CODE}, mappings=[], targets=[target(GRID, type="table")])
    state = automate(client, url, monkeypatch, f"""
if "Mapping round" not in prompt:
    s['mappings'] = [json.loads({json.dumps(m)!r})]
else:
    assert 'Invalid table source' in prompt and 'validation errors' not in prompt
    s['mappings'] = [json.loads({json.dumps(table_map())!r})]
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    [warning] = [w for w in state["warnings"] if "Invalid table source" in w]
    assert len(warning) < 400 and "row and col" in warning and "parts" in warning
    assert warning.count("must be anchored") == 1 and "validation errors" not in warning and "no anchors" not in warning


@pytest.mark.parametrize(("reported", "unit"), [("16.731", "proportion"), ("0.16731", "%")])
def test_ambiguous_percentage_prompts_for_a_unit_without_reported_values(client, pkg_a, tmp_path, monkeypatch, reported, unit):
    code = "open('result.csv', 'w').write('rate\\n0.16731\\n')"
    m = mapping(artifact_relpath="result.csv", selector={"row": 1, "col": "rate"})
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code}, mappings=[m], targets=[target(reported, unit="%")])
    state = automate(client, url, monkeypatch, f"""
assert "Mapping round" in prompt and "ambiguous percentage scale" in prompt and {reported!r} not in prompt
s["mappings"][0]["unit"] = {unit!r}
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    first, last = [j for j in client.get(url + "/jobs").json() if j["type"] == "run"]
    assert last["request"]["reextracted_from"] == first["id"]
    assert original_code.get_spec(pkg_a).mappings[0].unit == unit


def test_redundant_subheader_notes_do_not_discard_numeric_mappings(client, pkg_a, tmp_path, monkeypatch):
    grid = [["", "Reading", "Reading"], ["Task", "Mean", "SE"], ["First", "6.2", "0.3"]]
    mean = {"row": "reading", "col": "value"}
    cells = [[None, None], [mean, None]]
    notes = [{"row": 0, "col": 0, "reason": "Second header"},
             {"row": 1, "col": 1, "reason": "Two possible standard errors"}]
    m = mapping(kind="table_cells", artifact_relpath="out/means.csv",
                selector={"omit_header": True, "omit_row_labels": True, "cells": cells, "not_checked": notes})
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": CODE}, mappings=[], targets=[target(grid, type="table")])
    state = automate(client, url, monkeypatch, f"s['mappings'] = [json.loads({json.dumps(m)!r})]")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 1, state
    assert original_code.get_spec(pkg_a).mappings[0].selector["not_checked"] == [notes[1]]


def test_mixed_formats_keep_table_bounds_and_require_distinct_sources(tmp_path):
    (tmp_path / "report.html").write_text("<table><tr><th>m</th></tr><tr><td>3.1</td></tr></table>")
    (tmp_path / "errors.tsv").write_text("group\tSE\nfirst\t0.2\n")
    html = {"row": 1, "col": "m"}
    error = {"row": "first", "col": "SE", "artifact_relpath": "errors.tsv"}

    def combined(a, b):
        return mapping(kind="table_cells", artifact_relpath="report.html", selector={"cells": [[{"parts": [a, b]}]]})

    assert extractor.extract(combined(html, error), tmp_path).table == [["3.1, 0.2"]]
    assert extractor.extract(combined(html, dict(html, table_index=0)), tmp_path).error_code == "invalid_selector"
    assert not extractor.extract(combined(dict(html, table_index=1), error), tmp_path).ok
    log = {"console": {"pattern": "^Mean = (.+)$"}}
    with pytest.raises(ValidationError, match="different source"):
        ExtractionMapping.model_validate(combined(log, {"console": dict(log["console"], artifact_relpath="stdout.log")}))
    for invalid in [dict(html, table_index=-1), {"console": {"pattern": "^(.+)$", "artifact_relpath": "../bad.log"}}]:
        with pytest.raises(ValidationError):
            ExtractionMapping.model_validate(combined(invalid, error))


REPORT = """<table><tr><th>task</th><th>estimate</th><th>p</th></tr>
<tr><td>reading</td><td>-1.9</td><td>0.81</td></tr></table>
<table><thead><tr><th>task</th><th>estimate</th><th>p</th></tr></thead>
<tbody><tr><td>reading</td><td>0.30</td><td>&lt;0.05</td></tr></tbody></table>"""


def test_predicate_reads_a_rendered_table_and_respects_printed_bounds_and_precision(tmp_path):
    path = tmp_path / "report.html"
    path.write_text(REPORT)
    estimate = {"row": "reading", "col": "estimate", "table_index": 1}
    p = dict(estimate, col="p")
    conditions = [{"left": estimate, "op": ">", "right": "0"}, {"left": p, "op": "<", "right": "0.05"}]
    m = mapping(kind="categorical_predicate", artifact_relpath=path.name,
                selector={"when_true": "positive and significant", "when_false": "other", "conditions": conditions})
    result = extractor.extract(ExtractionMapping.model_validate(m), tmp_path)
    assert result.value == "positive and significant"
    assert result.operand_values[1] == ("<0.05 (report.html, table_index=1)", "0.05")
    path.write_text(REPORT.replace("&lt;0.05", "0.050"))
    result = extractor.extract(m, tmp_path)
    assert result.error_code == "insufficient_precision" and "condition 2" in result.error_detail
    p["table_index"] = 2
    result = extractor.extract(m, tmp_path)
    assert result.error_code == "missing_match" and "table_index 2" in result.error_detail
    p["table_index"] = -1
    with pytest.raises(ValidationError, match="table_index"):
        ExtractionMapping.model_validate(m)


def test_delimited_predicate_stays_exact_and_html_terms_keep_their_own_precision(tmp_path):
    (tmp_path / "values.tsv").write_text("task\tvalue\nreading\t0.050\n")
    (tmp_path / "report.html").write_text(REPORT)
    bare = {"row": "reading", "col": "value"}
    condition = {"left": bare, "op": "=", "right": "0.05"}
    m = mapping(kind="categorical_predicate", artifact_relpath="values.tsv",
                selector={"format": "tsv", "outcomes": [{"label": "equal", "conditions": [condition]}]})
    result = extractor.extract(m, tmp_path)
    assert result.value == "equal" and result.operand_values == [("0.050", "0.05")]
    html = {"row": "reading", "col": "estimate", "artifact_relpath": "report.html", "table_index": 1}
    condition["right"] = {"terms": [{"cell": html}, {"cell": bare, "weight": "-5"}]}
    assert extractor.extract(m, tmp_path).error_code == "insufficient_precision"
    del html["table_index"]  # default first HTML table
    condition["op"] = ">"
    m["selector"]["outcomes"][0]["label"] = "greater"
    result = extractor.extract(m, tmp_path)
    assert result.value == "greater" and set(result.operand_artifacts) == {"report.html"}
    m["selector"].update(header=False, row_labels=False)
    assert extractor.extract(m, tmp_path).error_code == "missing_match"
    bare.update(row=1, col=1)
    html.update(row=1, col=1)
    assert extractor.extract(m, tmp_path).value == "greater"
    html.update(table_index=1, col="p")
    derived = mapping(kind="derived_value", artifact_relpath="values.tsv", selector={"terms": [{"cell": html}]})
    assert extractor.extract(derived, tmp_path).error_code == "invalid_predicate_operand"
    html["reversed_contrast"] = {"code_label": "B-A", "paper_wording": "A-B", "statistic": "estimate"}
    with pytest.raises(ValidationError, match="reversed_contrast"):
        ExtractionMapping.model_validate(derived)


def test_derived_value_resolves_and_checks_a_second_table(client, pkg_a, tmp_path, monkeypatch):
    code = CODE + f"Path('out/result.html').write_text({REPORT!r})\n"
    cell = {"row": "reading", "col": "value"}
    html = dict(cell, col="estimate", artifact_relpath="result.html", table_index=1)
    m = mapping(kind="derived_value", artifact_relpath="means.csv", selector={"terms": [{"cell": cell}, {"cell": html}]})
    low = mapping("T002", kind="derived_value", artifact_relpath="means.csv", selector={"aggregate": "min", "operands": [cell, html]})
    condition = {"left": cell, "op": ">", "right": {"terms": [{"cell": html, "weight": "2"}]}}
    count = mapping("T003", kind="derived_value", artifact_relpath="means.csv", selector={"aggregate": "count", "conditions": [condition]})
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code}, mappings=[], targets=[target("6.5"), target("0.30"), target("1")])
    state = automate(client, url, monkeypatch, f"""
assert 'table_index' in prompt.split('An OPERAND is')[1]
assert '"aggregate": "min"' in prompt and '"aggregate": "count"' in prompt
s['mappings'] = json.loads({json.dumps([m, low, count])!r})
""")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    saved, minimum, counted = original_code.get_spec(pkg_a).mappings
    assert saved.selector["terms"][1]["cell"]["artifact_relpath"] == "out/result.html"
    assert minimum.selector["operands"][1]["artifact_relpath"] == "out/result.html"
    assert counted.selector["conditions"][0]["right"]["terms"][0]["cell"]["artifact_relpath"] == "out/result.html"
    run = [j for j in client.get(url + "/jobs").json() if j["type"] == "run"][-1]
    job = pkg_a.path(run["result"]["attempt_file"]).parent
    for repeat in json.loads((job / "attempt.json").read_bytes())["runs"]:
        for record in repeat["extractions"]:
            assert record["operand_artifacts"] == {"out/result.html": repeat["entrypoints"][0]["artifacts"]["out/result.html"]}
        assert [x.get("interval") for x in repeat["extractions"]] == [["6.445", "6.555"], ["0.295", "0.305"], None]
    verdict = verdict_of(client, url)
    for tid, status in {"T001": "verified_within_rounding", "T002": "verified", "T003": "verified"}.items():
        verified = claim(verdict, tid)
        assert verified["status"] == status, (tid, verified)
        assert "out/means.csv" in verified["derivation"] and "out/result.html" in verified["derivation"]
    (job / "artifacts/run1/E01/out/result.html").write_text(REPORT.replace("0.30", "0.33"))
    assert verdict_of(client, url)["package_status"] == "stale_or_invalid"
