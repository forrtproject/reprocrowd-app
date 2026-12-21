"""Track A from the run to the verdict, the report, the archive and its publication. Synthetic author code only."""
import hashlib
import io
import json
import re
import zipfile

import httpx
import pytest
import respx

from reprocrowd import evidence, original_code_run, sandbox, verdict
from reprocrowd.config import settings
from reprocrowd.package import Registry, sha256_file
from test_api import mock_openalex, problem
from test_original_code_run import approve, configure, read, run_job
from test_original_code_stage1 import add_inputs, entry, mapping, pkg_a, propose, spec, target  # noqa: F401
from test_pilots import FORK, REPO, TOKEN, gh  # noqa: F401
from test_zenodo import ME, mock_zenodo, uploaded_zip


@pytest.fixture
def confined(client, monkeypatch):
    """Runs without a sandbox, recorded as confined: what depends on confinement is tested here, confinement in test_sandbox."""
    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    real = original_code_run._isolation
    monkeypatch.setattr(original_code_run, "_isolation", lambda meta, clean: real(meta, clean).model_copy(update={"confined": True}))
    return client


def writes(**files):
    return "from pathlib import Path\n" + "".join(f"Path({n.replace('__', '.')!r}).write_text({t!r})\n" for n, t in files.items())


def py(path="a.py", **kw):
    return entry(path=path, runner="python_script") | kw


def cell(tid="T001", file="res.csv", **kw):
    return mapping(tid, artifact_relpath=file, selector={"row": 1, "col": "n"}, **kw)


def grid(tid="T001", file="table.csv", **kw):
    return mapping(tid, artifact_relpath=file, kind="csv_table", selector={"header": False}, **kw)


def verdict_of(client, url):
    r = client.get(url + "/verdict")
    assert r.status_code == 200, r.text
    v = r.json()
    assert sum(v["counts"].values()) == v["total_targets"] == len(v["claims"])
    return v


def claim(v, tid="T001"):
    return next(c for c in v["claims"] if c["target_id"] == tid)


def one(client, pkg, tmp_path, value, expected, *, m=None, runs=2, **options):
    url, names = configure(client, pkg, tmp_path, {"a.py": writes(res__csv=f"n\n{value}\n")}, targets=[target(expected, **options)], mappings=[m or cell()])
    assert run_job(client, pkg, url, runs=runs)["status"] == "succeeded"
    return url


def report(client, url, **body):
    r = client.put(url + "/report", json=body)
    assert r.status_code in (200, 201), r.text
    return r.json()


# ---------- statuses ----------


def test_reproduced_original_report_and_archive(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    v = verdict_of(confined, url)
    assert (v["package_status"], v["confined"], v["claim_determinism_status"]) == ("reproduced_original", True, "identical")
    c = claim(v)
    assert (c["status"], c["match_basis"], c["provenance"], c["entrypoint"], c["artifact_relpath"]) == ("verified", "exact", "unmodified_author_code", "E01", "res.csv")
    job = confined.get(url + "/jobs").json()[-1]
    assert c["artifact_sha256"] == "sha256:" + sha256_file(pkg_a.path(f"jobs/{job['id']}/artifacts/run2/E01/res.csv"))
    r = report(confined, url)
    assert (r["package_status"], r["claim_counts"]["verified"], r["reproduced"], r["verdict"]) == ("reproduced_original", 1, "1/1", "verdict.json")
    stored = read(pkg_a, "verdict.json")
    assert stored["counts"] == v["counts"] and stored["basis"]["attempt_job_id"] == job["id"]
    ev = read(pkg_a, "evidence/execution.json")
    assert ev["verdict_summary"]["package_status"] == "reproduced_original" and ev["entrypoints"][0]["status"] == "succeeded"
    assert ev["targets"] == [{"target": "T001", "refs": [], "step": "E01", "step_evidence": "extracted", "level": "process", "artifact_relpath": "res.csv",
                              "artifact_sha256": c["artifact_sha256"], "copied_from_workspace": False, "provenance": "unmodified_author_code"}]
    assert confined.get(url + "/evidence").json()["verdict_summary"]["counts"] == v["counts"]
    html = pkg_a.path("report.html").read_text()
    for text in ("Computational reproducibility</h2>", "Computational — earned", "Reproduced (unmodified author code)", "Exploratory comparison", "text ignoring case and extra whitespace", "Entrypoints", "unmodified author code", "Environment"):
        assert text in html
    assert "analysis_plan.json is missing" not in html and "Analysis plan" not in html and str(tmp_path) not in html
    first = confined.put(url + "/archive")
    assert first.status_code == 201, first.text
    names = set(zipfile.ZipFile(pkg_a.path(first.json()["path"])).namelist())
    assert {"verdict.json", "comparison.json", "report.html", "original_code.json", "evidence/execution.json"} <= names
    assert not {n for n in names if n.startswith("jobs/") or n in ("repairs.json", "evidence/run.log")}


def test_evidence_hashes_once_per_request(confined, pkg_a, tmp_path, monkeypatch):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "data.csv": "n\n21\n"},
                       targets=[target(42)] * 3, mappings=[cell(f"T00{i}") for i in (1, 2, 3)])
    job = run_job(confined, pkg_a, url)
    hashed = []
    digest = evidence.digest

    def track(pkg, rel):
        hashed.append(rel)
        return digest(pkg, rel)

    monkeypatch.setattr(evidence, "digest", track)
    data = "inputs/proj/data.csv"
    assert verdict_of(confined, url)["counts"]["verified"] == 3
    assert hashed.count(data) == 1
    assert hashed.count(f"jobs/{job['id']}/artifacts/run1/E01/res.csv") == 1
    pkg_a.path(data).write_text("n\n22\n")
    ev = confined.get(url + "/evidence").json()
    assert ev["stale"] == [data] and ev["launch_basis"][data] == ev["stale_hashes"][data]
    assert hashed.count(data) == 2


def test_report_dependency_order(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "b.py": "", "c.py": "", "d.py": ""},
                       entrypoints=[py(depends_on=["E02"]), py("b.py", id="E02", depends_on=["E03"]), py("c.py", id="E03"),
                                    py("d.py", id="E04", produces_targets=["T001"])])
    run_job(confined, pkg_a, url)
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert 'data-from="s:E01" data-to="t:T001"' in html  # extraction mapping overrides E04’s declaration
    assert html.index("steps 1") < html.index("steps 2") < html.index("steps 3")
    assert html.index('data-node="s:E03"') < html.index('data-node="s:E02"') < html.index('data-node="s:E01"')


def test_report_names_disabled_dependency(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "", "b.py": ""},
                       entrypoints=[py(depends_on=["E02"]), py("b.py", id="E02", enabled=False)])
    run_job(confined, pkg_a, url)
    assert report(confined, url)["package_status"] == "blocked"
    assert "Needs E02 (disabled)" in pkg_a.path("report.html").read_text()


def test_reproduced_original_in_a_real_sandbox(client, pkg_a, tmp_path):
    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    v = verdict_of(client, one(client, pkg_a, tmp_path, 1.234, "1.23"))
    assert (v["package_status"], v["confined"], claim(v)["match_basis"]) == ("reproduced_original", True, "rounded"), v


def test_number_claims(confined, pkg_a, tmp_path):
    v = verdict_of(confined, one(confined, pkg_a, tmp_path, 1.5, "1.23"))
    assert (claim(v)["status"], v["package_status"]) == ("failed_verification", "failed_reproduction")
    assert claim(v)["reason"] == "Did not reproduce in this environment." and claim(v)["deviation"] > 20 and claim(v)["observed_raw"] == "1.5"


def test_report_settings_never_reach_the_verdict(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.4, "1.23")
    for settings_ in ({"rounding": 0}, {"threshold": 50}):
        r = report(confined, url, **settings_)
        assert r["matched"] + r["within"] == 1  # the exploratory comparison is lenient
        assert r["package_status"] == "failed_reproduction" and r["claim_counts"]["failed_verification"] == 1
        assert claim(read(pkg_a, "verdict.json"))["status"] == "failed_verification"


def test_unconfined_single_and_unstable_runs_are_inconclusive(client, pkg_a, tmp_path, monkeypatch):
    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    url = one(client, pkg_a, tmp_path, 1.23, "1.23")
    v = verdict_of(client, url)
    assert (v["package_status"], v["reason"], v["confined"], claim(v)["status"]) == (
        "inconclusive",
        "Unconfined execution: results are shown, but reproduction cannot be certified without an OS sandbox.",
        False,
        "verified",
    )
    html = report(client, url) and pkg_a.path("report.html").read_text()
    assert "outside a sandbox" in html


def test_different_repeats_are_inconclusive(confined, pkg_a, tmp_path):
    code = "from pathlib import Path\nfrom random import random\nPath('res.csv').write_text(f'n\\n{0.1 + random() / 1e6}\\n')\n"
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[target("0.10")], mappings=[cell()])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (v["package_status"], v["claim_determinism_status"], claim(v)["status"]) == ("inconclusive", "different", "verified_within_rounding")


def test_percentages(confined, pkg_a, tmp_path):
    code = writes(res__csv="n\n0.063\n", far__csv="n\n0.0006\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[target("6.3", unit="%"), target("6.3", unit="%"), target("6.32", unit="%")],
                       mappings=[cell(), cell("T002", unit="proportion"), cell("T003", "far.csv", unit="proportion")])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["blocker_code"]) == ("unverifiable_blocked", "unparsable")
    assert (claim(v, "T002")["status"], claim(v, "T002")["match_basis"]) == ("verified", "exact")
    assert claim(v, "T003")["status"] == "failed_verification" and claim(v, "T003")["deviation"] > 99
    assert v["package_status"] == "failed_reproduction"


def test_tables_and_text(confined, pkg_a, tmp_path):
    rows = [["", "M"], ["a", "1.2"], ["b", "3.4"]]
    t = target(rows, type="table")
    code = writes(ok__csv=",M\na,1.2\nb,3.4\n", hole__csv=",M\na,1.2\nb,\n", bad__csv=",M\na,1.2\nb,9\n", text__csv="n\nHigher\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[t, t, t, target("higher", type="categorical")],
                       mappings=[grid(file="ok.csv"), grid("T002", "hole.csv"), grid("T003", "bad.csv"), cell("T004", "text.csv")])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [(c["status"], c.get("blocker_code"), c.get("match_basis")) for c in v["claims"]] == [
        ("verified", None, "exact"), ("unverifiable_blocked", "incomplete_table_extraction", None), ("failed_verification", None, None),
        ("verified", None, "categorical_exact")]
    assert v["package_status"] == "failed_reproduction"


def test_wide_table_maps_to_stacked_estimates_and_standard_errors(confined, pkg_a, tmp_path):
    t = target([["", "(1)"], ["Treatment", "1.20***"], ["", "(0.10)"], ["N", "30"]], type="table")
    empty = target([["", "Model 1"], ["Treatment", ""], ["", ""], ["N", ""]], type="table")
    numeric_header = target([["", "(0.10)"], *t["expected"][1:]], type="table")
    integer_header = target([["", "(30)"], *t["expected"][1:]], type="table")
    selector = {"omit_header": True, "omit_row_labels": True, "model_header_columns": [1], "cells": [
        [{"row": "treatment", "col": "estimate"}],
        [{"row": "treatment", "col": "se", "parenthesized": True}],
        [{"row": "treatment", "col": "n"}],
    ]}
    code = writes(res__csv="term,estimate,se,n\ntreatment,1.2,0.101,30\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[t, t, t, empty, numeric_header, integer_header], mappings=[
        mapping(artifact_relpath="res.csv", kind="table_cells", selector=selector, confirmed_by="LW"),
        mapping("T002", artifact_relpath="res.csv", kind="table_cells", selector=selector | {"cells": selector["cells"][:-1] + [[None]]},
                confirmed_by="LW"),
        mapping("T003", artifact_relpath="res.csv", kind="table_cells",
                selector=selector | {"cells": selector["cells"][:-1] + [[{"row": "treatment", "col": "se"}]]}, confirmed_by="LW"),
        mapping("T004", artifact_relpath="res.csv", kind="table_cells", selector=selector, confirmed_by="LW"),
        mapping("T005", artifact_relpath="res.csv", kind="table_cells", selector=selector, confirmed_by="LW"),
        mapping("T006", artifact_relpath="res.csv", kind="table_cells", selector=selector | {"model_header_columns": []}, confirmed_by="LW"),
    ])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [(c["status"], c["blocker_code"]) for c in v["claims"]] == [
        ("verified_within_rounding", None), ("unverifiable_blocked", "incomplete_table_extraction"),
        ("failed_verification", None), ("unverifiable_blocked", "invalid_extracted_value"),
        ("unverifiable_blocked", "incomplete_table_extraction"),
        ("unverifiable_blocked", "incomplete_table_extraction"),
    ]
    comparison = confined.get(url + "/comparison").json()
    assert comparison["rows"][0]["matched"] == comparison["rows"][0]["total"] == 3
    assert comparison["rows"][0]["cells"][2][1]["expected"] == "(0.10)"


def test_reviewed_predicates_distinguish_contradictions_from_unusable_evidence(confined, pkg_a, tmp_path):
    t = target("human rated significantly higher", type="categorical")
    selector = {"conditions": [
        {"left": {"row": "human-model", "col": "estimate"}, "op": ">", "right": "0"},
        {"left": {"row": "human-model", "col": "p"}, "op": "<", "right": "0.05"},
    ], "when_true": t["expected"], "when_false": "direction or significance criterion not met"}
    code = writes(res__csv="contrast,estimate,p\nhuman-model,.2,.049\n", boundary__csv="contrast,estimate,p\nhuman-model,.2,.05\n",
                  missing__csv="contrast,estimate,p\nhuman-model,-.2,<.05\n",
                  duplicate__csv="contrast,estimate,p\nhuman-model,.2,.049\nhuman-model,.1,.03\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[t] * 5, mappings=[
        mapping(f"T{i:03}", artifact_relpath=file, kind="categorical_predicate", selector=selector,
                confirmed_by="LW" if i < 5 else None)
        for i, file in enumerate(("res.csv", "boundary.csv", "missing.csv", "duplicate.csv", "res.csv"), 1)
    ])
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert [(c["status"], c["blocker_code"]) for c in v["claims"]] == [
        ("verified", None), ("failed_verification", None), ("unverifiable_blocked", "invalid_predicate_operand"),
        ("unverifiable_blocked", "ambiguous_match"), ("unverifiable_blocked", "unconfirmed_mapping"),
    ]
    assert claim(v)["match_basis"] == "categorical_predicate"
    report(confined, url)
    html = pkg_a.path("report.html").read_text()  # the label the predicate gave, in place of the paper's
    assert "direction or significance criterion not met" in html and "categorical predicate" not in html

    s = confined.get(url + "/original-code").json()
    s["mappings"][0]["selector"]["conditions"][1]["right"] = "0.01"
    updated = confined.put(url + "/original-code", json=s)
    assert updated.status_code == 200 and updated.json()["mappings"][0]["confirmed_by"] is None
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


def test_predicate_repeatability_checks_operands_even_when_labels_agree(confined, pkg_a, tmp_path):
    code = """from pathlib import Path
p = '.04999999999999999999' if 'reprocrowd-run1-' in str(Path.cwd()) else '.049'
Path('res.tsv').write_text(f'contrast\tp\\nhuman-model\t{p}\\n')
"""
    m = mapping(artifact_relpath="res.tsv", kind="categorical_predicate", confirmed_by="LW", selector={
        "format": "tsv", "conditions": [{"left": {"row": "human-model", "col": "p"}, "op": "<", "right": ".05"}],
        "when_true": "significant", "when_false": "not significant",
    })
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[target("significant", type="categorical")], mappings=[m])
    job = run_job(confined, pkg_a, url, runs=2)
    det = job["result"]["claim_determinism"]
    assert det["status"] == "different" and [x["detail"] for x in det["differences"]] == ["Extracted operand_values changed."]
    assert verdict_of(confined, url)["package_status"] == "inconclusive"


def test_a_bound_in_the_output_verifies_nothing(confined, pkg_a, tmp_path):
    v = verdict_of(confined, one(confined, pkg_a, tmp_path, "<.05", ".05"))
    assert (claim(v)["status"], claim(v)["blocker_code"]) in {("unverifiable_blocked", "bound_in_output"), ("unverifiable_blocked", "invalid_extracted_value")}


# ---------- mappings ----------


def test_copied_files_verify_nothing(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "import shutil\nshutil.copy('shipped.csv', 'res.csv')\n", "shipped.csv": "n\n42\n"},
                       targets=[target(42)], mappings=[cell(author="llm")])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["blocker_code"], claim(v)["copied_from_workspace"]) == ("unverifiable_blocked", "copied_from_workspace", True)
    assert v["package_status"] == "inconclusive"
    p = confined.get(url + "/verdict/provisional").json()  # the model's mapping can't count: the run didn't compute the file
    assert (claim(p)["blocker_code"], claim(p)["confirmation"], p["machine_confirmed"], p["machine_mappings"]) == ("copied_from_workspace", None, 0, [])


def test_copied_files_cannot_be_certified_by_editing_copy_flags(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "import shutil\nshutil.copy('shipped.csv', 'res.csv')\n", "shipped.csv": "n\n42\n"})
    job = run_job(confined, pkg_a, url, runs=2)
    base = f"jobs/{job['id']}"
    edit_json(pkg_a, base + ".json", _set(["result", "entrypoints", 0, "copied_from_workspace"], []))
    edit_json(pkg_a, base + "/extraction.json", _set(["entries", 0, "copied_from_workspace"], False))
    for i in (1, 2):
        edit_json(pkg_a, base + f"/extraction_run{i}.json", _set(["entries", 0, "copied_from_workspace"], False))
        edit_json(pkg_a, base + "/attempt.json", _set(["runs", i - 1, "entrypoints", 0, "copied_from_workspace"], []))
        edit_json(pkg_a, base + "/attempt.json", _set(["runs", i - 1, "extractions", 0, "copied_from_workspace"], False))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


def test_quarantined_bytes_are_not_staged(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "shipped.csv": "n\n42\n"},
                       quarantine_preexisting=["inputs/proj/shipped.csv"])
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"


@pytest.mark.parametrize("flags", [{"author": "llm"}, {"outputs_seen": True}])
def test_unconfirmed_mappings(confined, pkg_a, tmp_path, flags):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23", m=cell(**flags))
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["blocker_code"], v["package_status"]) == ("unverifiable_blocked", "unconfirmed_mapping", "inconclusive")
    s = confined.get(url + "/original-code").json()
    s["mappings"][0]["confirmed_by"] = "LW"
    assert confined.put(url + "/original-code", json=s).status_code == 200
    v = verdict_of(confined, url)  # the mapping is part of what the run was launched from
    assert v["package_status"] == "stale_or_invalid" and "original_code.json" in v["reason"] and claim(v)["blocker_code"] == "stale_or_invalid"
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (claim(v)["status"], v["package_status"]) == ("verified", "reproduced_original")


def test_different_specifications_show_their_deviation(confined, pkg_a, tmp_path):
    code = writes(res__csv="n\n1.5\n", two__csv="n\n2.0\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, targets=[target("1.23"), target("2.0")], mappings=[
        cell(specification_status="different", specification_note="other exclusions"), cell("T002", "two.csv", uses_shipped_intermediate=True)])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [c["status"] for c in v["claims"]] == ["different_specification"] * 2 and v["package_status"] == "inconclusive"
    assert claim(v)["deviation"] == pytest.approx(21.95, abs=0.01) and "other exclusions" in claim(v)["reason"]


def test_partial_with_a_blocked_entrypoint(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "b.py": "raise SystemExit(3)\n"},
                       entrypoints=[py(), py("b.py", id="E02", required=False, produces_targets=["T003"])],
                       targets=[target(42), target(42), target(42)], mappings=[cell(), cell("T002", entrypoint="E02")])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [c["status"] for c in v["claims"]] == ["verified", "unverifiable_blocked", "unverifiable_blocked"]
    assert v["package_status"] == "partial_reproduction"
    assert claim(v, "T002")["blocker_code"] == claim(v, "T003")["blocker_code"] == "entrypoint_failed"
    b, = v["blockers"]
    assert (b["origin"], b["entrypoint"], b["target_ids"]) == ("backend", "E02", ["T002", "T003"])


def test_a_run_that_computes_nothing_is_blocked_with_a_report(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "raise SystemExit(3)\n"}, mappings=[cell()])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "failed"
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["blocker_code"]) == ("blocked", "entrypoint_failed")
    assert report(confined, url)["comparison"] is None and confined.put(url + "/archive").status_code == 201
    assert not pkg_a.path("outputs/results.json").exists() and not pkg_a.path("comparison.json").exists()


def test_a_blocked_run_replaces_an_earlier_comparison(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report(confined, url)
    s = confined.get(url + "/original-code").json()
    s["blockers"] = [{"code": "private_data", "detail": "not shared", "target_ids": ["T001"]}]
    s["mappings"] = []
    s["entrypoints"][0]["produces_targets"] = ["T001"]
    assert confined.put(url + "/original-code", json=s).status_code == 200
    problem(confined.put(url + "/archive"), 409, "report_stale")
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["blocker_code"]) == ("blocked", "private_data")
    assert report(confined, url)["comparison"] is None
    assert not pkg_a.path("comparison.json").exists() and pkg_a.load().get("comparison") is None
    assert confined.put(url + "/archive").status_code == 201


def test_results_are_needed_unless_blocked(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "x = 1\n"}, mappings=[cell()])
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["blocker_code"]) == ("inconclusive", "not_run")
    problem(confined.put(url + "/report", json={}), 409, "results_missing")
    run_job(confined, pkg_a, url, runs=2)  # runs, but writes nothing
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["blocker_code"]) == ("inconclusive", "artifact_missing")
    # a finished attempt gets its local report, which says what is missing and invents no comparison
    r = report(confined, url)
    assert (r["package_status"], r["comparison"]) == ("inconclusive", None) and not pkg_a.path("comparison.json").exists()
    assert "The run did not produce res.csv, the file the mapping reads (from E01)." in pkg_a.path("report.html").read_text()
    assert read(pkg_a, "verdict.json")["basis"].get("results_sha256") is None
    problem(confined.put(url + "/archive"), 409, "results_missing")  # nothing to share
    jid = latest(confined, url)
    job = read(pkg_a, f"jobs/{jid}.json")
    pkg_a.path(f"jobs/{jid}.json").write_text(json.dumps(job | {"status": "cancelled"}))  # a cancelled run gets no report
    problem(confined.put(url + "/report", json={}), 409, "results_missing")
    assert pkg_a.path("evidence/execution.json").exists() and confined.get(url + "/evidence").json()["stale"] == []


def test_a_blocked_report_leaves_out_results_no_run_computed(confined, pkg_a, tmp_path):
    from reprocrowd.schemas.manifest import OtherMeta
    from reprocrowd.schemas.common import now

    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "x = 1\n"}, entrypoints=[], mappings=[])
    with pkg_a.edit() as m:  # left over, from no run: e.g. an earlier configuration
        pkg_a.write_json(m, "results", "outputs/results.json", {"results": [{"id": "T001", "value": 42}]}, schema=None, meta=OtherMeta(kind="output", added_at=now()))
    pkg_a.path("comparison.json").write_text("{}")
    v = verdict_of(confined, url)
    assert v["package_status"] == "blocked" and v["basis"]["attempt_job_id"] is None
    assert report(confined, url)["comparison"] is None
    assert not pkg_a.path("outputs/results.json").exists() and not pkg_a.path("comparison.json").exists()
    assert all(r.path != "outputs/results.json" for r in pkg_a.load().resources)
    assert confined.put(url + "/archive").status_code == 201


def test_all_failed_entrypoints_block_unmapped_targets(confined, pkg_a, tmp_path):
    """When every enabled script fails or blocks, unmapped targets are still blocked without listing produces_targets."""
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "raise RuntimeError('boom')\n"}, mappings=[])
    assert run_job(confined, pkg_a, url, runs=1)["status"] == "failed"
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["status"], claim(v)["blocker_code"]) == ("blocked", "unverifiable_blocked", "entrypoint_failed")
    assert report(confined, url)["comparison"] is None
    assert confined.put(url + "/archive").status_code == 201


# ---------- repairs ----------


def patched(confined, pkg, tmp_path, category, text, **kw):
    script = "open('/old/data.csv').read()\n" + writes(res__csv="n\n42\n")
    url, names = configure(confined, pkg, tmp_path, {"a.py": script, "data.csv": "x\n"}, targets=[target(42)], mappings=[cell()])
    approve(confined, url, propose((confined, url + "/repairs", names, pkg), "a.py", (1, text), category=category, **kw))
    run_job(confined, pkg, url, runs=2)
    return url, verdict_of(confined, url)


def test_path_patch_gives_compat(confined, pkg_a, tmp_path):
    quoted = "open('/old/data.csv').read()"
    url, v = patched(confined, pkg_a, tmp_path, "path_portability", "open('data.csv').read()", resource="data.csv", rationale=f"was {quoted}")
    assert (v["package_status"], claim(v)["provenance"], v["provenance_counts"]) == ("reproduced_with_technical_adaptations", "technical_adaptation", {"technical_adaptation": 1})
    report(confined, url)
    assert "path portability" in pkg_a.path("report.html").read_text() and confined.put(url + "/archive").status_code == 201
    z = zipfile.ZipFile(pkg_a.path(pkg_a.load().reprocrowd.archive.path))
    assert "REPRODUCTION-NOTES.txt" in z.namelist() and "repairs.json" not in z.namelist()
    texts = {n: z.read(n).decode() for n in z.namelist() if not n.startswith(("inputs/", "outputs/"))}
    assert "[code omitted]" in texts["REPRODUCTION-NOTES.txt"] and [n for n, t in texts.items() if quoted in t or "/old/data.csv" in t] == []


def test_semantic_patch_is_verified_as_a_documented_fix(confined, pkg_a, tmp_path):
    url, v = patched(confined, pkg_a, tmp_path, "bugfix", "pass")
    assert (v["package_status"], claim(v)["status"], claim(v)["provenance"]) == ("reproduced_with_approved_changes", "verified", "approved_change")
    r = report(confined, url)
    assert r["package_status"] == "reproduced_with_approved_changes"
    html = pkg_a.path("report.html").read_text()
    assert "Reproduced (with approved changes that may affect results)" in html and "correction" not in html.lower()
    assert confined.put(url + "/archive").status_code == 201


def test_semantic_patch_with_a_wrong_number_fails(confined, pkg_a, tmp_path):
    script = "x = 1\n" + writes(res__csv="n\n43\n")
    url, names = configure(confined, pkg_a, tmp_path, {"a.py": script}, targets=[target(42)], mappings=[cell()])
    approve(confined, url, propose((confined, url + "/repairs", names, pkg_a), "a.py", (1, "x = 2"), category="bugfix"))
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["status"], claim(v)["provenance"]) == ("failed_reproduction", "failed_verification", "approved_change")


def test_other_specification_rules_hold_for_patched_code(confined, pkg_a, tmp_path):
    script = "x = 1\n" + writes(res__csv="n\n42\n", two__csv="n\n42\n")
    url, names = configure(confined, pkg_a, tmp_path, {"a.py": script}, targets=[target(42), target(42)], mappings=[
        cell(uses_shipped_intermediate=True), cell("T002", "two.csv", specification_status="different", specification_note="other sample")])
    approve(confined, url, propose((confined, url + "/repairs", names, pkg_a), "a.py", (1, "x = 2"), category="bugfix"))
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [c["status"] for c in v["claims"]] == ["different_specification"] * 2 and v["package_status"] == "inconclusive"


@pytest.mark.parametrize("category", ["estimator_change", "data_filter_change"])
def test_estimator_and_data_filter_patches_stay_different_specification(confined, pkg_a, tmp_path, category):
    _, v = patched(confined, pkg_a, tmp_path, category, "pass")
    assert (v["package_status"], claim(v)["status"], claim(v)["provenance"]) == ("inconclusive", "different_specification", "approved_change")


# ---------- figures ----------


def _png():
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return repr(buf.getvalue())


PNG = _png()


def figure_package(client, pkg, tmp_path, data=PNG):
    url, _ = configure(client, pkg, tmp_path, {"a.py": f"from pathlib import Path\nPath('fig.png').write_bytes({data})\n"},
                       targets=[target(None, type="figure")], mappings=[mapping(artifact_relpath="fig.png", kind="figure_file", selector={})])
    assert run_job(client, pkg, url, runs=2)["status"] == "succeeded"
    return url


def seen(client, url, target="T001"):
    """What the desktop sends: the run it shows, and the digests of the two images it fetched (the original: None without a crop)."""
    def digest(r):
        return "sha256:" + hashlib.sha256(r.content).hexdigest() if r.status_code == 200 else None
    v = client.get(url + "/verdict").json()
    return {"expected_attempt_job_id": (v.get("basis") or {}).get("attempt_job_id") or "none",
            "expected_reproduced_figure_sha256": digest(client.get(url + f"/files/outputs/figures/{target}.png")) or "sha256:" + "0" * 64,
            "expected_original_figure_sha256": digest(client.get(url + f"/figures/{target}"))}


def attest(client, url, verdict_="match", **kw):
    return client.put(url + "/figures/T001/attestation", json={"verdict": verdict_, "attested_by": "LW"} | seen(client, url) | kw)


def put_original(pkg, data=b"original"):
    from reprocrowd.figures import _store

    p = pkg.path("targets/figures/T001.png")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    _store(pkg, "T001", "targets/figures/T001.png", "crop", 1)


def test_figure_attestation_lifecycle(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    v = verdict_of(confined, url)
    assert (claim(v)["blocker_code"], v["figures_pending_visual"], v["package_status"]) == ("figure_pending_visual", 1, "inconclusive")
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201
    assert confined.get(url + "/figures/attestations").json() == {"schema_version": "1.0", "figures": []}

    snapshot = evidence.snapshot(pkg_a)
    r = attest(confined, url, note="same curves")
    assert r.status_code == 200, r.text
    assert evidence.snapshot(pkg_a) == snapshot and "attestations.json" not in snapshot
    ev = confined.get(url + "/evidence").json()
    assert ev["stale"] == [] and ev["added_since_run"] == [] and ev.get("verdict_summary") is None
    problem(confined.put(url + "/archive"), 409, "report_stale")
    assert report(confined, url)["package_status"] == "reproduced_original"
    assert (claim(read(pkg_a, "verdict.json"))["match_basis"], read(pkg_a, "verdict.json")["figures_pending_visual"]) == ("figure_attested", 0)
    assert confined.put(url + "/archive").status_code in (200, 201)
    html = pkg_a.path("report.html").read_text()
    assert "attested by LW" in html and "same curves" in html

    put_original(pkg_a)  # another original than the one compared (none)
    assert claim(verdict_of(confined, url))["blocker_code"] == "figure_pending_visual"
    problem(confined.put(url + "/archive"), 409, "report_stale")
    assert attest(confined, url, "mismatch").status_code == 200
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["reason"], v["package_status"]) == ("failed_verification", "Did not reproduce in this environment.", "failed_reproduction")
    assert attest(confined, url).status_code == 200 and verdict_of(confined, url)["package_status"] == "reproduced_original"
    assert len(confined.get(url + "/figures/attestations").json()["figures"]) == 1

    run_job(confined, pkg_a, url, runs=2)  # the same figure from another run was not compared
    assert claim(verdict_of(confined, url))["blocker_code"] == "figure_pending_visual"


def test_attestation_refuses_damaged_run(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    base = "jobs/" + latest(confined, url)
    attempt = read(pkg_a, base + "/attempt.json")
    attempt["runs"][-1]["entrypoints"][0]["status"] = "failed"
    for rel, replacement in [
        (base + "/attempt.json", json.dumps(attempt).encode()),
        (base + "/artifacts/run2/E01/fig.png", b"changed"),
        (base + "/attempt.json", b"{}"),
        (base + "/extraction.json", b'{"entries": [null]}'),
        (base + ".json", b"{"),
        ("outputs/results.json", b"[]"),
        ("outputs/results.json", pkg_a.path("outputs/results.json").read_bytes() + b" "),
    ]:
        path = pkg_a.path(rel)
        saved = path.read_bytes()
        path.write_bytes(replacement)
        problem(attest(confined, url), 409, "figure_not_reproduced")
        assert not pkg_a.path("attestations.json").exists()
        path.write_bytes(saved)
    edit_json(pkg_a, base + "/extraction.json", _set(["entries", 0, "artifact_sha256"], "sha256:" + "0" * 64))
    problem(attest(confined, url), 409, "figure_not_reproduced")


def test_a_changed_figure_is_no_longer_attested(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    assert attest(confined, url).status_code == 200 and claim(verdict_of(confined, url))["status"] == "verified"
    pkg_a.path("outputs/figures/T001.png").write_bytes(b"swapped")
    for _ in range(2):  # as an integrity error, and after the change was registered
        v = verdict_of(confined, url)
        assert claim(v)["status"] == "unverifiable_blocked" and v["package_status"] == "stale_or_invalid"
        problem(attest(confined, url), 409, "figure_not_reproduced")
        assert confined.post(url + ":sync").status_code == 200


def test_attestations_are_refused(confined, client, pkg, pkg_a, tmp_path):
    problem(client.get(f"/v1/packages/{pkg}/figures/attestations"), 409, "track_mismatch")
    problem(client.get(f"/v1/packages/{pkg}/verdict"), 409, "track_mismatch")
    problem(attest(client, f"/v1/packages/{pkg}"), 409, "track_mismatch")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")},
                       targets=[target(None, type="figure"), target(42)], mappings=[cell("T002")])
    problem(attest(confined, url), 409, "figure_not_reproduced")
    problem(confined.put(url + "/figures/T002/attestation", json={"verdict": "match", "attested_by": "LW"} | seen(confined, url)), 422, "not_a_figure_target")
    problem(confined.put(url + "/figures/T009/attestation", json={"verdict": "match", "attested_by": "LW"} | seen(confined, url)), 404, "not_found")
    problem(attest(confined, url, attested_by=" "), 422, "schema_invalid")
    problem(attest(confined, url, "perfect"), 422, "request_invalid")


def test_an_attestation_names_what_was_seen(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    put_original(pkg_a)
    bad = "sha256:" + "0" * 64
    problem(attest(confined, url, expected_reproduced_figure_sha256=bad), 409, "attestation_stale")
    problem(attest(confined, url, expected_original_figure_sha256=bad), 409, "attestation_stale")
    problem(attest(confined, url, expected_original_figure_sha256=None), 409, "attestation_stale")  # reviewed against the paper, but a crop came since
    digests = {"expected_reproduced_figure_sha256": evidence.digest(pkg_a, "outputs/figures/T001.png"),
               "expected_original_figure_sha256": evidence.digest(pkg_a, "targets/figures/T001.png")}
    assert digests == {k: v for k, v in seen(confined, url).items() if k in digests}
    assert attest(confined, url, **digests).status_code == 200


def test_a_review_must_say_what_it_saw(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    body = {"verdict": "match", "attested_by": "LW"} | seen(confined, url)
    assert body["expected_original_figure_sha256"] is None  # no crop: compared with the paper
    for field in ("expected_attempt_job_id", "expected_reproduced_figure_sha256", "expected_original_figure_sha256"):
        # an unspecified original is not the same as having compared with the paper
        problem(confined.put(url + "/figures/T001/attestation", json={k: v for k, v in body.items() if k != field}), 422, "request_invalid")
    problem(attest(confined, url, expected_original_figure_sha256=evidence.digest(pkg_a, "outputs/figures/T001.png")), 409, "attestation_stale")
    assert not pkg_a.path("attestations.json").exists()
    r = confined.put(url + "/figures/T001/attestation", json=body)  # the paper-side review
    assert r.status_code == 200 and r.json()["original_figure_sha256"] is None
    assert claim(verdict_of(confined, url))["match_basis"] == "figure_attested"


def test_a_pending_review_does_not_carry_over_to_a_newer_run(confined, pkg_a, tmp_path):
    url = figure_package(confined, pkg_a, tmp_path)
    put_original(pkg_a)
    pending = seen(confined, url)
    run_job(confined, pkg_a, url, runs=2)  # the same figure, byte for byte, from a run nobody reviewed
    now = seen(confined, url)
    assert now["expected_attempt_job_id"] != pending["expected_attempt_job_id"]
    assert {k: v for k, v in now.items() if k != "expected_attempt_job_id"} == {k: v for k, v in pending.items() if k != "expected_attempt_job_id"}
    assert problem(attest(confined, url, **pending), 409, "attestation_stale")["field"] == "run"
    assert not pkg_a.path("attestations.json").exists() and claim(verdict_of(confined, url))["blocker_code"] == "figure_pending_visual"
    put_original(pkg_a, b"another crop")  # and a review of an image that has since been replaced
    problem(attest(confined, url, **now), 409, "attestation_stale")
    r = attest(confined, url)
    assert r.status_code == 200 and r.json()["attempt_job_id"] == now["expected_attempt_job_id"]


# ---------- tampering ----------


def edit_json(pkg, rel, change):
    data = read(pkg, rel)
    change(data)
    pkg.path(rel).write_text(json.dumps(data))


def latest(client, url):
    return client.get(url + "/jobs").json()[-1]["id"]


def _set(path, value):
    def change(data):
        for k in path[:-1]:
            data = data[k]
        data[path[-1]] = value
    return change


def test_missing_and_edited_files(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.5, "1.23")
    jid = latest(confined, url)
    for rel in (f"jobs/{jid}/attempt.json", f"jobs/{jid}/artifacts/run2/E01/res.csv"):
        data = pkg_a.path(rel).read_bytes()
        pkg_a.path(rel).unlink()
        assert verdict_of(confined, url)["package_status"] == "stale_or_invalid", rel
        pkg_a.path(rel).write_bytes(b"{" if rel.endswith("json") else b"n\n1.23\n")
        assert verdict_of(confined, url)["package_status"] == "stale_or_invalid", rel
        pkg_a.path(rel).write_bytes(data)
    assert verdict_of(confined, url)["package_status"] == "failed_reproduction"
    edit_json(pkg_a, "outputs/results.json", _set(["results", 0, "value"], 1.23))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"
    assert confined.post(url + ":sync").status_code == 200  # valid again, but not what the run wrote
    v = verdict_of(confined, url)
    assert v["package_status"] == "stale_or_invalid" and "outputs/results.json" in v["reason"]


def test_input_change_after_the_run(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report(confined, url)
    add_inputs(confined, pkg_a, tmp_path, {"more.csv": "1"}, name="extra")
    v = verdict_of(confined, url)
    assert v["package_status"] == "stale_or_invalid" and "inputs/extra/more.csv" in v["reason"]
    problem(confined.put(url + "/archive"), 409, "report_stale")
    assert report(confined, url)["package_status"] == "stale_or_invalid"  # reportable, and disclosed
    assert confined.put(url + "/archive").status_code == 201


def test_a_damaged_generated_file_doesn_t_invalidate_the_run(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report(confined, url)
    edit_json(pkg_a, "verdict.json", _set(["package_status"], "blocked"))
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    problem(confined.put(url + "/archive"), 409, "report_stale")
    pkg_a.path("verdict.json").write_text("{")
    problem(confined.put(url + "/archive"), 409, "report_stale")
    assert report(confined, url)["package_status"] == "reproduced_original" and confined.put(url + "/archive").status_code == 201


def test_the_archive_refuses_any_drift(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report(confined, url)
    run_job(confined, pkg_a, url, runs=2)  # a newer, identical run
    problem(confined.put(url + "/archive"), 409, "report_stale")
    report(confined, url)
    pkg_a.path("evidence/execution.json").unlink()
    problem(confined.put(url + "/archive"), 409, "report_stale")
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201


# ---------- blocked packages ----------


def blocked_package(client, pkg, tree=None, tmp_path=None, **options):
    """A control without author code (as Kiss & Linnell)."""
    url = f"/v1/packages/{pkg.id}"
    if tree:
        add_inputs(client, pkg, tmp_path, tree)
    assert client.post(url + "/targets", json=target(42)).status_code == 201
    assert client.put(url + "/original-code", json=spec(entrypoints=[], **options)).status_code == 201
    return url


@pytest.mark.parametrize("tree,blockers,code", [
    (None, [], "no_author_code"), ({"d.csv": "x\n1\n"}, [], "no_author_code"), ({"a.sas": "run;\n", "d.csv": "x\n"}, [], "no_enabled_entrypoint"),
    (None, [{"code": "no_author_code", "detail": "Not shared by the authors."}], "no_author_code"), ({"a.py": "x\n"}, [], "no_enabled_entrypoint"),
])
def test_blocked_package_without_code(client, pkg_a, tmp_path, tree, blockers, code):
    url = blocked_package(client, pkg_a, tree, tmp_path, blockers=blockers)
    v = verdict_of(client, url)
    assert (v["package_status"], claim(v)["blocker_code"], v.get("confined")) == ("blocked", code, None)
    r = client.put(url + "/report", json={})
    assert r.status_code == 201, r.text
    assert (r.json()["package_status"], r.json()["comparison"], r.json()["summary"], r.json()["verdict"]) == ("blocked", None, {}, "verdict.json")
    html = pkg_a.path("report.html").read_text()
    assert "T001" in html and "Track B" in html and code in html
    archive = client.put(url + "/archive")
    assert archive.status_code == 201, archive.text
    names = set(zipfile.ZipFile(pkg_a.path(archive.json()["path"])).namelist())
    assert {"verdict.json", "report.html", "evidence/execution.json"} <= names and not names & {"outputs/results.json", "comparison.json"}
    assert not pkg_a.path("outputs/results.json").exists()
    assert client.get(url + "/validation").json()["valid"]
    # what the report rests on is still checked
    add_inputs(client, pkg_a, tmp_path, {"late.R": "x <- 1\n"}, name="late")
    problem(client.put(url + "/archive"), 409, "report_stale")


def test_unconfigured_package_with_code_is_not_blocked(client, pkg_a, tmp_path):
    url = f"/v1/packages/{pkg_a.id}"
    add_inputs(client, pkg_a, tmp_path, {"a.R": "x <- 1\n"})
    client.post(url + "/targets", json=target(42))
    problem(client.put(url + "/report", json={}), 409, "script_missing")
    client.post(url + "/targets:freeze")
    v = verdict_of(client, url)
    assert (v["package_status"], claim(v)["blocker_code"]) == ("inconclusive", "not_configured")


def test_an_invalid_package_is_not_blocked(client, pkg_a, tmp_path):
    url = blocked_package(client, pkg_a, {"d.csv": "x\n1\n"}, tmp_path)
    pkg_a.path("inputs/proj/d.csv").write_text("changed")
    assert verdict_of(client, url)["package_status"] == "stale_or_invalid"
    pkg_a.path("inputs/proj/d.csv").write_bytes(b"x\n1\n")
    assert verdict_of(client, url)["package_status"] == "blocked"
    pkg_a.path("datapackage.json").write_text("{}")
    assert verdict.evaluate(pkg_a).package_status == "stale_or_invalid"


# ---------- publication ----------


DOI = "10.1371/journal.pbio.1002106"


@pytest.fixture
def published(confined, tmp_path):
    def make(redistribution="unknown", licence=None, value=1.23, expected="1.23", author="human"):
        pkg = Registry().create(tmp_path / "pub", None, track="original_code")
        with pkg.edit() as m:
            m.reprocrowd.identifiers = {"doi": DOI}
        url, _ = configure(confined, pkg, tmp_path, {"a.py": writes(res__csv=f"n\n{value}\n")}, targets=[target(expected)], mappings=[cell(author=author)],
                           source_bundle={"license_info": {"redistribution_allowed": redistribution, "declared_license": licence}})
        run_job(confined, pkg, url, runs=2)
        report(confined, url)
        assert confined.put(url + "/archive").status_code == 201
        return pkg, url
    return make


@pytest.mark.parametrize("redistribution", ["no", "restricted"])
@respx.mock
def test_restricted_inputs_go_nowhere(confined, published, redistribution):
    mock_openalex()
    pkg, url = published(redistribution, "CC-BY-NC-ND-4.0")
    files = {f["path"]: f for f in read(pkg, "licenses.json")["files"]}
    assert (files["inputs/proj/a.py"]["license"], files["inputs/proj/a.py"]["source_license"]) == (None, "CC-BY-NC-ND-4.0")
    assert {p: files[p]["license"] for p in ("verdict.json", "original_code.json", "report.html")} == {
        "verdict.json": "CC-BY-4.0", "original_code.json": "CC0-1.0", "report.html": "CC-BY-4.0"}
    problem(confined.post(url + "/submissions", json={}), 409, "redistribution_restricted")
    problem(confined.post(url + "/deposits:preview", json={"exclude": []}), 409, "redistribution_restricted")
    problem(confined.post(url + "/deposits", json={"exclude": [], "creators": ME, "zenodo_token": "t"}), 409, "redistribution_restricted")
    problem(confined.post(url + "/pilots:preview", json={"exclude": []}), 409, "redistribution_restricted")
    z = mock_zenodo()
    pv = confined.post(url + "/deposits:preview", json={}).json()
    assert pv["exclude"] == ["inputs"] and pv["contents"]["default_exclude"] == ["inputs"]
    md = pv["metadata"]["description"]
    assert "reproduced_original" in md and "authors' own code" in md and "master script" not in md and "Exploratory comparison" in md
    assert confined.post(url + "/pilots:preview", json={}).json()["exclude"] == ["inputs"]
    r = confined.post(url + "/deposits", json={"creators": ME, "zenodo_token": "t"})
    assert r.status_code == 201, r.text
    names = set(uploaded_zip(z["upload"]).namelist())
    assert not any(n.startswith("inputs/") for n in names) and "verdict.json" in names


@respx.mock
def test_unrestricted_inputs_as_before(confined, published):
    mock_openalex()
    pkg, url = published("yes", "MIT")
    assert confined.post(url + "/deposits:preview", json={}).json()["exclude"] == []
    upload = respx.post("http://db.test/api/uploads").mock(return_value=httpx.Response(201, json={
        "id": "u", "finish_url": "http://db.test/s", "status_url": "http://db.test/api/uploads/u", "expires": "2026-11-01T00:00:00Z"}))
    assert confined.post(url + "/submissions", json={}).status_code == 201 and upload.called


def test_blocked_package_is_not_published(client, tmp_path):
    pkg = Registry().create(tmp_path / "kiss", None, track="original_code")
    with pkg.edit() as m:
        m.reprocrowd.identifiers = {"doi": DOI}
    url = blocked_package(client, pkg)
    report(client, url)
    assert client.put(url + "/archive").status_code == 201
    for path in ("/submissions", "/deposits:preview", "/pilots:preview"):
        problem(client.post(url + path, json={}), 409, "run_not_succeeded")


def test_pilot_is_submitted_and_copied(gh, confined, published):  # noqa: F811
    _, url = published(value=1.5)
    pv = confined.post(url + "/pilots:preview", json={})
    assert pv.status_code == 200, pv.text
    assert "failed_reproduction" in pv.json()["summary"] and "verdict.json" in {a["name"] for a in pv.json()["assets"]}
    rec = confined.post(url + "/pilots", json={"github_token": TOKEN}).json()
    assert rec["status"] == "submitted", rec
    pilot = json.loads(gh.blob(FORK, rec["tag"], "pilot.json"))
    assert pilot["track"] == "original_code" and pilot["verdict"]["package_status"] == "failed_reproduction" and "authors' own code" in pilot["statement"]
    assert "is copied" in gh.run_action()[0]
    notes = gh.releases[REPO][0]["body"]
    assert "verdict **did not reproduce** (`failed_reproduction`)" in notes and "Exploratory comparison" in notes and "0 of 1 match" in notes
    assert "running the authors' own code" in notes and "recreating the analysis" not in notes
    assert "failed_reproduction" in gh.issues[0]["body"] and "Track: original_code" in gh.issues[0]["body"]
    from reprocrowd import pilots
    assert "failed_reproduction" in pilots.find(DOI)[0]["latest_summary"]


def test_a_machine_confirmed_run_is_submitted_labelled_as_such(gh, confined, published):  # noqa: F811
    pkg, url = published(author="llm")
    pv = confined.post(url + "/pilots:preview", json={}).json()
    assert "verdict **inconclusive** (`inconclusive`)" in pv["summary"] and "provisional.json" in {a["name"] for a in pv["assets"]}
    assert "**Preliminary, machine-confirmed — not reviewed by a person:** **reproduced with the authors' unmodified code** (`reproduced_original`)" in pv["summary"]
    rec = confined.post(url + "/pilots", json={"github_token": TOKEN}).json()
    pilot = json.loads(gh.blob(FORK, rec["tag"], "pilot.json"))
    assert (pilot["verdict"]["package_status"], pilot["provisional"]["package_status"], pilot["provisional"]["machine_confirmed"]) == (
        "inconclusive", "reproduced_original", 1) and "not reviewed by a person" in pilot["provisional"]["statement"]
    assert "is copied" in gh.run_action()[0]
    notes = gh.releases[REPO][0]["body"]
    assert "verdict **inconclusive**" in notes and "machine-confirmed — not reviewed by a person:** **reproduced with the authors' unmodified code** (`reproduced_original`)" in notes
    labels = lambda: {lb["name"] for lb in gh.issues[0]["labels"]}  # noqa: E731
    assert "machine-confirmed" in labels() and "Preliminary, machine-confirmed" in gh.issues[0]["body"]
    # a person confirms the mapping: blockers and confirmations aside, original_code.json changed, so run again
    shas = confined.get(url + "/original-code/mappings").json()
    r = confined.put(url + "/original-code/mappings/T001", json={"expected_spec_sha256": shas["spec_sha256"],
                                                                "expected_target_set_sha256": shas["target_set_sha256"], "mapping": {"reviewer": "LW"}})
    assert r.status_code == 200, r.text
    run_job(confined, pkg, url, runs=2)
    assert report(confined, url)["package_status"] == "reproduced_original" and confined.put(url + "/archive").status_code == 200
    rec = confined.post(url + "/pilots", json={"github_token": TOKEN}).json()
    pilot = json.loads(gh.blob(FORK, rec["tag"], "pilot.json"))
    assert "provisional" not in pilot and "Run **v2** is copied" in gh.run_action()[0]
    assert "machine-confirmed" not in labels() and "Preliminary" not in gh.releases[REPO][-1]["body"]


def test_pilot_of_a_run_without_results(gh, confined, tmp_path):  # noqa: F811
    """One entrypoint ran, but every target is blocked: a verdict, and no comparison."""
    pkg = Registry().create(tmp_path / "part", None, track="original_code")
    with pkg.edit() as m:
        m.reprocrowd.identifiers = {"doi": DOI}
    url, _ = configure(confined, pkg, tmp_path, {"a.py": "x = 1\n"}, targets=[target(42)], mappings=[], blockers=[{"code": "private_data", "detail": "not shared"}])
    assert run_job(confined, pkg, url, runs=2)["status"] == "succeeded"
    assert report(confined, url)["package_status"] == "blocked" and confined.put(url + "/archive").status_code == 201
    rec = confined.post(url + "/pilots", json={"github_token": TOKEN}).json()
    assert "is copied" in gh.run_action()[0]
    notes = gh.releases[REPO][0]["body"]
    assert "verdict **blocked**" in notes and "none, there are no results" in notes and "match" not in notes.split("Exploratory comparison")[1].split("|")[0]
    assert "comparison.json" not in {a["name"] for a in rec["assets"]}
    assert confined.post(url + "/deposits:preview", json={}).status_code == 200


def pilot_zip(track="original_code", v=None, comparison=True, extra=None):
    statuses = ("verified", "verified_within_rounding", "different_specification", "unverifiable_blocked", "failed_verification")
    v = {"policy": "reprocrowd-verdict/2", "track": "original_code", "package_status": "reproduced_original", "total_targets": 1, "confined": True,
         "claim_determinism_status": "identical", "counts": {s: int(s == "verified") for s in statuses},
         "basis": {"run": "j1"}, "claims": [{"status": "verified", "provenance": "unmodified_author_code"}]} | (v or {})
    v["claims"] = [c if "target_id" in c else {"target_id": f"T{i + 1:03}", **c} for i, c in enumerate(v["claims"])]  # unless a test sets it
    members = {"datapackage.json": {"reprocrowd": {"track": track}}, "original_code.json": {}, **(extra or {})}
    if comparison:
        members["comparison.json"] = {"policy": "reprocrowd-compare/4", "settings": {"threshold": 5, "rounding": "reported"}, "summary": {"match": 1}, "rows": [{"type": "number"}]}
    if v.get("policy"):
        members["verdict.json"] = v
    kinds = {"datapackage.json": "manifest", "original_code.json": "curation", "comparison.json": "report", "verdict.json": "report", "provisional.json": "report",
             "other_track.json": "report", "licenses.json": "export"}
    files = [{"path": p, "kind": kinds[p], "rights": "ours", "license": "CC-BY-4.0" if kinds[p] == "report" else "CC0-1.0"} for p in [*members, "licenses.json"]]
    members["licenses.json"] = {"policy": "reprocrowd-licensing/1", "files": files}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, json.dumps(data))
    return buf.getvalue()


def _relicensed(zipped: bytes, path: str, **entry) -> bytes:
    """The ZIP with one licenses.json entry changed, everything else as it was."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zipped)) as src, zipfile.ZipFile(buf, "w") as z:
        for name in src.namelist():
            data = json.loads(src.read(name))
            if name == "licenses.json":
                data["files"] = [f | entry if f["path"] == path else f for f in data["files"]]
            z.writestr(name, json.dumps(data))
    return buf.getvalue()


@pytest.mark.parametrize("track", ["original_code", "recreation"])
def test_the_action_pins_the_kind_of_the_other_tracks_badges(track):
    """other_track.json (the paper's other track as this report shows it) is the app's report in both tracks: optional, CC-BY-4.0."""
    from reprocrowd.pilot_copy import Refused, _from_zip
    v = None if track == "original_code" else {"policy": None}  # a recreation ZIP carries no verdict
    other = {"other_track.json": {"package": "p2", "folder": "recreation", "badges": []}}
    with_badges, without = pilot_zip(track, v=v, extra=other), pilot_zip(track, v=v)
    assert _from_zip(with_badges)[0] == _from_zip(without)[0]  # optional, and it changes nothing the Action reads
    for relabel in ({"kind": "export", "license": "CC0-1.0"}, {"kind": "input", "rights": "third-party", "license": None}):
        with pytest.raises(Refused, match="other_track.json"):
            _from_zip(_relicensed(with_badges, "other_track.json", **relabel))


def test_the_action_checks_the_preliminary_verdict_against_the_official_one():
    from reprocrowd.pilot_copy import Refused, _from_zip, summary_line
    statuses = ("verified", "verified_within_rounding", "different_specification", "unverifiable_blocked", "failed_verification")
    official = {"package_status": "inconclusive", "reason": "No target could be verified.", "counts": {s: int(s == "unverifiable_blocked") for s in statuses},
                "basis": {"run": "j1"},
                "claims": [{"target_id": "T001", "status": "unverifiable_blocked", "blocker_code": "unconfirmed_mapping", "provenance": "unmodified_author_code"}]}
    prov = {"policy": "reprocrowd-provisional/2", "track": "original_code", "package_status": "reproduced_original", "official_status": "inconclusive",
            "basis": {"run": "j1"}, "total_targets": 1, "counts": {s: int(s == "verified") for s in statuses}, "machine_confirmed": 1, "person_confirmed": 0,
            "claims": [{"target_id": "T001", "status": "verified", "provenance": "unmodified_author_code", "confirmation": "machine"}]}
    s, _ = _from_zip(pilot_zip(v=official, extra={"provisional.json": prov}))
    assert s["provisional"]["package_status"] == "reproduced_original" and "not reviewed by a person" in summary_line(s)
    # all confirmed by a person: nothing preliminary to say
    missing = official | {"claims": [official["claims"][0] | {"blocker_code": "missing"}]}  # a person's mapping found no value
    person = prov | {"package_status": "inconclusive", "machine_confirmed": 0, "person_confirmed": 1, "counts": official["counts"],
                     "claims": [missing["claims"][0] | {"confirmation": "person"}]}
    assert "provisional" not in _from_zip(pilot_zip(v=missing, extra={"provisional.json": person}))[0]
    with pytest.raises(Refused, match="claim `T001` of the archived `provisional.json` differs"):  # a mapping no person confirmed is never a person's
        _from_zip(pilot_zip(v=official, extra={"provisional.json": person | {"claims": [official["claims"][0] | {"confirmation": "person"}]}}))
    for bad in ({"policy": "reprocrowd-provisional/9"}, {"official_status": "blocked"}, {"basis": {"run": "j2"}}, {"machine_confirmed": 0},
                {"person_confirmed": 1}, {"package_status": "partial_reproduction"}, {"counts": official["counts"]},
                {"claims": [prov["claims"][0] | {"target_id": "T002"}]}, {"claims": [prov["claims"][0] | {"confirmation": "model"}]},
                {"claims": [prov["claims"][0] | {"provenance": "approved_change"}]}):  # a fact of the run, not the model's to decide
        with pytest.raises(Refused, match="provisional"):
            _from_zip(pilot_zip(v=official, extra={"provisional.json": prov | bad}))
    # an unmapped target that a suggested blocker covers: blocked by it, labelled machine; the suggestion must be a code
    unmapped = official | {"claims": [official["claims"][0] | {"blocker_code": "no_mapping", "suggested_blocker": "private_data"}]}
    suggested = prov | {"package_status": "blocked", "counts": official["counts"], "claims": [
        {"target_id": "T001", "status": "unverifiable_blocked", "blocker_code": "private_data", "provenance": "unmodified_author_code", "confirmation": "machine"}]}
    assert _from_zip(pilot_zip(v=unmapped, extra={"provisional.json": suggested}))[0]["provisional"]["package_status"] == "blocked"
    for code in (["private_data"], {"code": "private_data"}, ""):
        odd = unmapped | {"claims": [unmapped["claims"][0] | {"suggested_blocker": code}]}
        with pytest.raises(Refused, match="claim `T001` of the archived `provisional.json` differs"):
            _from_zip(pilot_zip(v=odd, extra={"provisional.json": suggested}))


STATUSES = ("verified", "verified_within_rounding", "different_specification", "unverifiable_blocked", "failed_verification")


def verdict_pair(official, preliminary, status, preliminary_status, reason=""):
    """A ZIP with this verdict.json and provisional.json, their counts and totals following from their claims (T001, T002, …)."""
    def numbered(claims):
        return [{"target_id": f"T{i + 1:03}", "provenance": "unmodified_author_code"} | c for i, c in enumerate(claims)]
    official, preliminary = numbered(official), numbered(preliminary)
    def counts(claims):
        return {s: sum(c["status"] == s for c in claims) for s in STATUSES}
    v = {"package_status": status, "reason": reason, "total_targets": len(official), "counts": counts(official), "claims": official}
    p = {"policy": "reprocrowd-provisional/2", "track": "original_code", "package_status": preliminary_status, "official_status": status,
         "basis": {"run": "j1"}, "total_targets": len(preliminary), "counts": counts(preliminary), "claims": preliminary,
         "machine_confirmed": sum(c.get("confirmation") == "machine" for c in preliminary),
         "person_confirmed": sum(c.get("confirmation") == "person" for c in preliminary)}
    return pilot_zip(v=v, extra={"provisional.json": p})


def test_the_preliminary_status_keeps_what_the_official_one_says_about_the_package():
    """Both verdicts are computed on the same package and run: a fact about them that kept the official verdict from a positive
    status (a problem with the package, an incomplete run) holds for the preliminary one too. Only the claims differ."""
    from reprocrowd.pilot_copy import NO_TARGET_VERIFIED, Refused, _from_zip
    ok, person = {"status": "verified", "match_basis": "exact"}, {"status": "verified", "match_basis": "exact", "confirmation": "person"}
    unconfirmed = {"status": "unverifiable_blocked", "blocker_code": "unconfirmed_mapping"}
    machine_ok = ok | {"confirmation": "machine"}
    machine_failed = {"status": "failed_verification", "confirmation": "machine"}
    stale = {"status": "unverifiable_blocked", "blocker_code": "stale_or_invalid"}
    declared = {"status": "unverifiable_blocked", "blocker_code": "private_data"}
    incomplete = "Required entrypoint a did not run in run 2."
    accepted = [  # (official claims, preliminary claims, official status, preliminary status, official reason)
        ([ok, unconfirmed], [person, machine_ok], "partial_reproduction", "reproduced_original", ""),
        ([ok, unconfirmed], [person, machine_failed], "partial_reproduction", "failed_reproduction", ""),
        ([unconfirmed], [machine_ok], "inconclusive", "reproduced_original", NO_TARGET_VERIFIED),
        ([unconfirmed, unconfirmed], [machine_ok, unconfirmed], "inconclusive", "partial_reproduction", NO_TARGET_VERIFIED),
        ([ok, unconfirmed], [person, machine_ok], "inconclusive", "inconclusive", incomplete),  # the run is incomplete: still
        ([unconfirmed], [machine_ok], "inconclusive", "inconclusive", incomplete),
        ([unconfirmed], [machine_failed], "inconclusive", "failed_reproduction", incomplete),  # a failed claim comes first
    ]
    for official, preliminary, status, preliminary_status, reason in accepted:
        assert _from_zip(verdict_pair(official, preliminary, status, preliminary_status, reason))[0]["provisional"]["package_status"] == preliminary_status
    refused = [
        # a required entrypoint failed: the official claims would be partial, so the package is inconclusive for a fact
        # verdict.json doesn't record as a claim, and the preliminary verdict can't step past it
        ([ok, unconfirmed], [person, machine_ok], "inconclusive", "reproduced_original", incomplete),
        ([ok, unconfirmed], [person, machine_ok], "inconclusive", "partial_reproduction", incomplete),
        ([unconfirmed], [machine_ok], "inconclusive", "reproduced_original", incomplete),  # no claim verified officially, either
        ([ok, unconfirmed], [person, unconfirmed], "inconclusive", "partial_reproduction", incomplete),  # the same claims, another status
        ([ok, unconfirmed], [person, machine_ok], "partial_reproduction", "inconclusive", ""),  # nothing else stops it
        ([ok, unconfirmed], [person, machine_ok], "partial_reproduction", "partial_reproduction", ""),  # every claim verified
        ([unconfirmed], [machine_ok], "stale_or_invalid", "reproduced_original", ""),  # stale stays stale ...
        ([stale], [stale], "stale_or_invalid", "inconclusive", ""),
        ([stale], [stale], "inconclusive", "inconclusive", ""),  # ... and only a stale package stops a claim at tier 1
        ([declared], [declared], "blocked", "inconclusive", ""),
        ([declared, {"status": "different_specification"}], [declared, {"status": "different_specification"}], "blocked", "blocked", ""),
        ([], [], "blocked", "blocked", ""),
        ([unconfirmed], [unconfirmed], "blocked", "blocked", ""),  # a stop at tier 3 isn't a blocker
        ([unconfirmed], [{"status": "unverifiable_blocked", "blocker_code": "missing", "confirmation": "machine"}], "inconclusive", "blocked", NO_TARGET_VERIFIED),
        # unverified_extraction is also a tier-2 code, but a claim the model's mapping decided is past tier 2: never blocked
        ([unconfirmed], [{"status": "unverifiable_blocked", "blocker_code": "unverified_extraction", "confirmation": "machine"}], "inconclusive", "blocked", NO_TARGET_VERIFIED),
        ([unconfirmed], [{"status": "unverifiable_blocked", "blocker_code": "unverified_extraction", "confirmation": "machine"}], "inconclusive", "blocked", incomplete),
        # the same claims but for a null field the official one leaves out: the same claims, so the same status
        ([declared], [declared | {"suggested_blocker": None}], "inconclusive", "blocked", NO_TARGET_VERIFIED),
    ]
    for official, preliminary, status, preliminary_status, reason in refused:
        with pytest.raises(Refused):
            _from_zip(verdict_pair(official, preliminary, status, preliminary_status, reason))
            pytest.fail(f"{status} -> {preliminary_status}: {preliminary}")


def test_a_machine_label_needs_a_claim_the_models_mapping_decided():
    from reprocrowd.pilot_copy import NO_TARGET_VERIFIED, Refused, _from_zip
    unconfirmed = {"status": "unverifiable_blocked", "blocker_code": "unconfirmed_mapping"}
    def pair(claim, official=unconfirmed):
        return verdict_pair([official], [claim], "inconclusive", "reproduced_original" if claim["status"] == "verified" else "inconclusive", NO_TARGET_VERIFIED)
    # counted, the mapping found no value to compare: it decided the claim, which keeps its label
    assert _from_zip(pair({"status": "unverifiable_blocked", "blocker_code": "missing", "confirmation": "machine"}))[0]["provisional"]["machine_confirmed"] == 1
    figure = unconfirmed | {"type": "figure"}
    for claim, official in (
        ({**unconfirmed, "confirmation": "machine"}, unconfirmed),  # still awaiting a person's confirmation
        ({"type": "figure", "status": "unverifiable_blocked", "blocker_code": "figure_pending_visual", "confirmation": "machine"}, figure),  # awaiting attestation
        ({"status": "unverifiable_blocked", "blocker_code": "no_mapping", "confirmation": "machine"}, unconfirmed),  # stopped before the mapping
        ({"status": "verified", "blocker_code": "missing", "match_basis": "exact", "confirmation": "machine"}, unconfirmed)):  # a code on a decided claim
        with pytest.raises(Refused, match="claim `T001` of the archived `provisional.json` differs"):
            _from_zip(pair(claim, official))
    # an unchanged claim stopped before any mapping is nobody's: not a person's either
    no_mapping = {"status": "unverifiable_blocked", "blocker_code": "no_mapping"}
    machine_ok = {"status": "verified", "match_basis": "exact", "confirmation": "machine"}
    for label in ("person", None):
        pair2 = verdict_pair([unconfirmed, no_mapping], [machine_ok, no_mapping | {"confirmation": label}], "inconclusive", "partial_reproduction", NO_TARGET_VERIFIED)
        if label is None:
            assert _from_zip(pair2)[0]["provisional"]["machine_confirmed"] == 1
        else:
            with pytest.raises(Refused, match="claim `T002` of the archived `provisional.json` differs"):
                _from_zip(pair2)
    # awaiting attestation, unlabelled, is accepted (no one stands behind it)
    unlabelled = {"type": "figure", "status": "unverifiable_blocked", "blocker_code": "figure_pending_visual"}
    assert "provisional" not in _from_zip(pair(unlabelled, figure))[0]


def test_the_actions_package_rules_are_the_apps():
    """pilot_copy._implied mirrors verdict.decide_package for a package that ran completely, and knows its reason when no target verified."""
    import itertools
    from typing import get_args

    from reprocrowd import pilot_copy, verdict
    from reprocrowd.schemas.original_code import BlockerCode
    provenances = ("unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change", "reconstructed")
    for n in (1, 2):
        for claims in itertools.product(itertools.product(STATUSES, provenances), repeat=n):
            for confined, determinism in itertools.product((True, False), ("identical", "different")):
                good = [p for s, p in claims if s in ("verified", "verified_within_rounding")]
                status, _ = verdict.decide_package(verdict.PackageFacts(
                    total=n, verified=sum(s == "verified" for s, _ in claims), rounded=sum(s == "verified_within_rounding" for s, _ in claims),
                    different=sum(s == "different_specification" for s, _ in claims), unverifiable=sum(s == "unverifiable_blocked" for s, _ in claims),
                    failed=sum(s == "failed_verification" for s, _ in claims), confined=confined, determinism=determinism,
                    compat="technical_adaptation" in good, other_provenance=any(p == "reconstructed" for p in good),
                    translated=any(p in ("translated", "translated_with_approved_change") for p in good),
                    changed=any(p in ("approved_change", "translated_with_approved_change") for p in good)))
                v = {"claims": [{"status": s, "provenance": p} for s, p in claims], "counts": {s: sum(c == s for c, _ in claims) for s in STATUSES}}
                assert pilot_copy._implied(v, {"confined": confined, "claim_determinism_status": determinism}) == status, (claims, confined, determinism)
    assert verdict.decide_package(verdict.PackageFacts(total=1, unverifiable=1)) == ("inconclusive", pilot_copy.NO_TARGET_VERIFIED)
    assert set(pilot_copy.BLOCKERS) == {*get_args(BlockerCode), "no_enabled_entrypoint"}


def test_the_action_reads_track_and_verdict_from_the_zip():
    from reprocrowd.pilot_copy import ORIGINAL_CODE_DISCLAIMER, Refused, _from_zip, _release_body, disclaimer, summary_line
    s, code = _from_zip(pilot_zip())
    assert s["track"] == "original_code" and s["verdict"]["package_status"] == "reproduced_original" and code == "none in this package"
    assert "1 verified" in summary_line(s) and "1 of 1 match" in summary_line(s)
    pilot = {"reproduction_id": "repro-0123456789", "run_key": "k", "tag": "t", "paper": {"doi": "10.1234/x"}}
    body = _release_body(pilot, s | {"version": 1}, code, "alice", 1, [])
    assert ORIGINAL_CODE_DISCLAIMER in body and "machine-run" not in body and "reproduced_original" in body
    # Track B, and packages without a track: nothing of this, even with a file called verdict.json
    for track in ("recreation", None):
        s, _ = _from_zip(pilot_zip(track))
        assert set(s) == {"match", "within", "numeric", "threshold", "rounding", "policy", "track", "code_origin"}
        assert (s["track"], s["code_origin"]) == (track, "not_recorded")
        assert disclaimer(track, "not_recorded") in _release_body(pilot, s | {"version": 1}, code, "alice", 1, [])
    assert disclaimer("recreation") != disclaimer(None) and "AI coding agent" not in disclaimer(None)
    for provenance, status in (("approved_change", "reproduced_with_approved_changes"), ("translated", "reproduced_with_translation"),
                               ("translated_with_approved_change", "reproduced_with_translation_and_approved_changes"),
                               ("technical_adaptation", "reproduced_with_technical_adaptations"), ("unmodified_author_code", "reproduced_original")):
        s, _ = _from_zip(pilot_zip(v={"package_status": status, "claims": [{"status": "verified", "provenance": provenance}]}))
        assert s["verdict"]["package_status"] == status and f"(`{status}`)" in summary_line(s) and "correction" not in summary_line(s)
    # a translation on one claim and an approved change on another: both facts
    mixed = {"package_status": "reproduced_with_translation_and_approved_changes", "total_targets": 2,
             "counts": {"verified": 2, "verified_within_rounding": 0, "different_specification": 0, "unverifiable_blocked": 0, "failed_verification": 0},
             "claims": [{"status": "verified", "provenance": "translated"}, {"status": "verified", "provenance": "approved_change"}]}
    s, _ = _from_zip(pilot_zip(v=mixed))
    assert "approved translation and approved changes that may affect results" in summary_line(s)
    for status in ("reproduced_with_translation", "reproduced_with_approved_changes"):  # either alone hides the other fact
        with pytest.raises(Refused):
            _from_zip(pilot_zip(v=mixed | {"package_status": status}))
    # a ZIP of an earlier app version, whose status didn't tell a translation from a change: regenerate
    with pytest.raises(Refused, match="regenerate the report"):
        _from_zip(pilot_zip(v={"policy": "reprocrowd-verdict/1", "package_status": "reproduced_with_code_corrections",
                               "claims": [{"status": "verified", "provenance": "translated"}]}))
    with pytest.raises(Refused, match="regenerate the report"):  # a provisional.json of the earlier policy next to a current verdict
        _from_zip(pilot_zip(v=mixed, extra={"provisional.json": {"policy": "reprocrowd-provisional/1"}}))
    for policy in ([], {}, 1):  # an unhashable or odd policy is refused, never a crash of the Action
        with pytest.raises(Refused):
            _from_zip(pilot_zip(v=mixed | {"policy": policy}))
    # runs copied under that policy keep their notes; the table of runs says their status doesn't tell the two apart
    old = {"verdict": {"policy": "reprocrowd-verdict/1", "package_status": "reproduced_with_code_corrections", "total": 1,
                       "counts": {"verified": 1, "verified_within_rounding": 0, "different_specification": 0, "unverifiable_blocked": 0, "failed_verification": 0}}}
    assert "doesn't tell them apart" in summary_line(old) and "(`reproduced_with_code_corrections`)" in summary_line(old)
    claims = {"verified": 0, "verified_within_rounding": 0, "different_specification": 0, "unverifiable_blocked": 1, "failed_verification": 0}
    blocked = {"package_status": "blocked", "counts": claims, "claims": [{"status": "unverifiable_blocked", "blocker_code": "private_data"}], "confined": None,
               "claim_determinism_status": None}
    s, _ = _from_zip(pilot_zip(v=blocked, comparison=False))
    assert s["verdict"]["package_status"] == "blocked" and "no results" in summary_line(s)
    for bad in ({"v": {"policy": None}}, {"comparison": False}, {"track": "recreation", "comparison": False}, {"v": {"confined": False}}, {"v": {"claim_determinism_status": None}},
                {"v": {"total_targets": 2}}, {"v": {"counts": {"verified": 1}}}, {"v": {"package_status": "certified"}}, {"v": {"package_status": "blocked"}},
                {"v": {"claims": [{"status": "verified", "provenance": "approved_change"}]}}, {"v": {"claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_translation"}}, {"v": {"package_status": "reproduced_with_translation", "confined": False, "claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_translation", "claim_determinism_status": "different", "claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_approved_changes", "claims": [{"status": "verified", "provenance": "reconstructed"}]}},
                {"v": {"package_status": "reproduced_with_translation", "claims": [{"status": "verified", "provenance": ["translated"]}]}},
                {"v": {"package_status": "reproduced_with_technical_adaptations", "claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_technical_adaptations", "claims": [{"status": "verified", "provenance": "approved_change"}]}},
                {"v": {"package_status": "reproduced_with_translation", "claims": [{"status": "verified", "provenance": "translated_with_approved_change"}]}},
                {"v": {"package_status": "reproduced_with_approved_changes", "claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_approved_changes", "claims": [{"status": "verified", "provenance": "code_correction"}]}},  # a run record's old name, never a claim's
                {"v": {"package_status": "reproduced_with_code_corrections", "claims": [{"status": "verified", "provenance": "translated"}]}},
                {"v": {"package_status": "reproduced_with_approved_changes", "claims": [{"status": "verified", "provenance": "technical_adaptation"}]}}, {"v": {"claims": [{"status": "verified", "provenance": "technical_adaptation"}]}},
                {"v": {"package_status": "failed_reproduction"}}, {"v": {"claims": []}}, {"v": {"policy": "reprocrowd-verdict/9"}}, {"v": blocked | {"package_status": "inconclusive"}, "comparison": False},
                {"v": {"total_targets": True}}, {"v": {"basis": ["j1"]}}, {"v": {"basis": None}},  # loose types
                {"v": {"claims": [{"target_id": "", "status": "verified", "provenance": "unmodified_author_code"}]}},
                {"v": {"claims": [{"target_id": ["T001"], "status": "verified", "provenance": "unmodified_author_code"}]}},
                {"v": {"total_targets": 2, "counts": {s: 2 * (s == "verified") for s in claims}, "claims": [{"target_id": "T001", "status": "verified", "provenance": "unmodified_author_code"}] * 2}}):
        with pytest.raises(Refused):
            _from_zip(pilot_zip(**bad))


# ---------- rc ----------


def test_cli(confined, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from reprocrowd import cli

    def route(method, url, **kw):
        assert url.startswith(cli._state["url"])
        return confined.request(method, url, json=kw.get("json"), params=kw.get("params"), headers=kw.get("headers"))
    monkeypatch.setattr(cli.httpx, "request", route)
    runner = CliRunner()

    def rc(*args, code=0):
        r = runner.invoke(cli.app, [str(a) for a in args])
        assert r.exit_code == code, r.output
        return json.loads(r.stdout) if code == 0 and r.stdout.startswith(("{", "[")) else r.output

    assert rc("package", "create", tmp_path / "plain")["track"] == "recreation"
    pid = rc("package", "create", tmp_path / "study", "--track", "original_code")
    assert pid["track"] == "original_code"
    rc("package", "create", tmp_path / "x", "--track", "other", code=2)
    pkg = Registry().get(pid["id"])
    url = f"/v1/packages/{pkg.id}"
    add_inputs(confined, pkg, tmp_path, {"a.py": "input('Enter')\n" + writes(res__csv="n\n42\n") + f"Path('fig.png').write_bytes({PNG})\n"})
    for t in (target(42), target(None, type="figure")):
        assert confined.post(url + "/targets", json=t).status_code == 201
    assert rc("original-code", "discover", pkg.id)["executable_entrypoints"][0]["path"].endswith("a.py")
    f = tmp_path / "oc.json"
    f.write_text(json.dumps(spec(entrypoints=[py()], mappings=[cell(), mapping("T002", artifact_relpath="fig.png", kind="figure_file", selector={})])))
    assert rc("original-code", "set", pkg.id, f) == rc("original-code", "get", pkg.id)

    f.write_text(json.dumps({"target_file": "inputs/proj/a.py", "category": "non_interactive", "rationale": "no terminal",
                             "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["input('Enter')"], "replacement_lines": []}]}))
    p = rc("repairs", "propose", pkg.id, f)
    assert p["output_changing"] is False and p["status"] == "approved" and rc("repairs", "list", pkg.id)["patches"][0]["id"] == p["id"]
    rc("repairs", "approve", pkg.id, p["id"], "--by", "LW", code=2)  # fingerprints required

    job = rc("run", pkg.id, "--runs", "2", "--allow-unconfined", "--detach")
    assert job["request"]["allow_unconfined"] is True
    from test_jobs import wait
    assert wait(confined, pkg.id, job["id"], timeout=55)["status"] == "succeeded"
    text = rc("verdict", pkg.id)
    assert text.startswith("partial_reproduction:") and "figure_pending_visual" in text
    run_id = text.splitlines()[1].removeprefix("run ")
    assert run_id == rc("verdict", pkg.id, "--json")["basis"]["attempt_job_id"]
    reproduced = evidence.digest(pkg, "outputs/figures/T002.png")
    attest_args = ("figures", "attest", pkg.id, "T002", "--verdict", "match", "--by", "LW", "--run", run_id, "--reproduced-sha256", reproduced)
    usage = re.sub(r"\x1b\[[0-9;]*m|[│╭╮╰╯─\s]", "", rc(*attest_args, code=2))  # rich colours and wraps it in a terminal
    assert "--original-sha256" in usage and "--paper" in usage  # neither the crop nor --paper
    rc(*attest_args, "--original-sha256", reproduced, "--paper", code=2)  # both is as ambiguous as neither
    assert "attestation_stale" in rc(*attest_args, "--original-sha256", reproduced, code=1)
    assert "attestation_stale" in rc(*attest_args[:-4], "--run", "other", "--reproduced-sha256", reproduced, "--paper", code=1)
    assert rc(*attest_args, "--paper")["attested_by"] == "LW"
    assert len(rc("figures", "attestations", pkg.id)["figures"]) == 1
    v = rc("verdict", pkg.id, "--json")
    assert (v["package_status"], v["provenance_counts"]) == ("reproduced_with_technical_adaptations", {"technical_adaptation": 2})
    assert rc("report", pkg.id)["package_status"] == "reproduced_with_technical_adaptations"
    assert rc("archive", pkg.id)["files"] > 1
    assert "error 404 not_found" in rc("figures", pkg.id, "T009", code=1)  # still gets the original of a target
    assert rc("repairs", "reject", pkg.id, p["id"])["status"] == "rejected"
    assert rc("verdict", pkg.id, "--json")["package_status"] == "stale_or_invalid"


def test_both_repeats_must_support_the_verdict(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    jid = latest(confined, url)
    report(confined, url)
    for rel in ("artifacts/run1/E01/res.csv", "extraction_run1.json", "extraction_run2.json"):
        path = pkg_a.path(f"jobs/{jid}/{rel}")
        original = path.read_bytes()
        path.write_bytes(b"{}")
        assert verdict_of(confined, url)["package_status"] == "stale_or_invalid", rel
        assert confined.get(url + "/evidence").json().get("verdict_summary") is None
        problem(confined.put(url + "/archive"), 409, "report_stale")
        path.write_bytes(original)
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    edit_json(pkg_a, f"jobs/{jid}/attempt.json", _set(["runs", 0, "extractions", 0, "value"], 99))
    edit_json(pkg_a, f"jobs/{jid}/extraction_run1.json", _set(["entries", 0, "value"], 99))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


def test_incomplete_extraction_records_fail_closed(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 42, "42")
    base = f"jobs/{latest(confined, url)}"
    for i in (1, 2):
        edit_json(pkg_a, base + "/attempt.json", lambda d: d["runs"][i - 1]["extractions"][0].pop("raw_token"))
        edit_json(pkg_a, base + f"/extraction_run{i}.json", lambda d: d["entries"][0].pop("raw_token"))
    edit_json(pkg_a, base + "/extraction.json", lambda d: d["entries"][0].pop("raw_token"))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


def test_one_run_cannot_claim_repeatability(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23", runs=1)
    jid = latest(confined, url)
    edit_json(pkg_a, f"jobs/{jid}.json", _set(["result", "claim_determinism"], {"status": "identical", "runs": 2, "summary": "identical"}))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


def test_failed_required_script_cannot_certify_the_package(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "b.py": "raise SystemExit(3)"},
                       entrypoints=[py(), py("b.py", id="E02")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "failed"
    v = verdict_of(confined, url)
    assert claim(v)["status"] == "verified" and v["package_status"] == "inconclusive"
    assert "E02" in v["reason"]


def test_copy_in_first_repeat_is_not_independent(confined, pkg_a, tmp_path):
    # Different file bytes but identical selected cell. Only the first run copied a supplied output.
    code = "from pathlib import Path\np = Path('shipped.csv')\nPath('res.csv').write_bytes(p.read_bytes() + (b'' if 'run1-' in str(p.resolve()) else b'\\n'))\n"
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code, "shipped.csv": "n\n42\n"})
    job = run_job(confined, pkg_a, url, runs=2)
    runs = read(pkg_a, job["result"]["attempt_file"])["runs"]
    assert [r["extractions"][0]["copied_from_workspace"] for r in runs] == [True, False]
    assert verdict_of(confined, url)["package_status"] == "inconclusive"


def test_review_one_mapping_against_both_snapshots(client, pkg_a, tmp_path):
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": ""}, targets=[target(42), target(43)], mappings=[cell("T002")])
    path = url + "/original-code/mappings/T001"

    def request(mapping):
        return {"expected_spec_sha256": "sha256:" + sha256_file(pkg_a.path("original_code.json")),
                "expected_target_set_sha256": read(pkg_a, "results_schema.json")["target_set_sha256"], "mapping": mapping}

    data = request(cell(outputs_seen=True, confirmed_by="Reviewer"))
    old = read(pkg_a, "original_code.json")["mappings"][0]
    problem(client.put(path, json=data | {"expected_target_set_sha256": "sha256:" + "0" * 64}), 409, "mapping_stale")
    problem(client.put(path, json=request(cell("T002"))), 422, "invalid_reference")
    saved = client.put(path, json=data)
    assert saved.status_code == 200 and saved.json()["mappings"][1]["confirmed_at"]
    problem(client.put(path, json=data | {"mapping": None}), 409, "mapping_stale")
    edited = client.put(path, json=request(saved.json()["mappings"][1] | {"artifact_relpath": "other.csv"}))
    assert edited.status_code == 200 and not edited.json()["mappings"][1].get("confirmed_by")
    reviewed = client.put(path, json=request({"reviewer": "Second reviewer"})).json()["mappings"][1]
    assert reviewed["confirmed_by"] == "Second reviewer" and reviewed["artifact_relpath"] == "other.csv"
    assert client.put(path, json=request(None)).status_code == 200
    assert read(pkg_a, "original_code.json")["mappings"] == [old]


def test_exact_tokens_survive_lookup_and_comparison(confined, pkg_a, tmp_path):
    # A double would turn the first into a rounding tie and the second into equality.
    csv = "id,n\n1,1.23500000000000000001\n2,01\n"
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv=csv, res__json='{"p":0.0499999999999999999}')},
                       targets=[target("1.23"), target("<.05"), target("01", type="categorical"), target("1", type="categorical")],
                       mappings=[cell(), mapping("T002", artifact_relpath="res.json", kind="json_pointer", selector={"pointer": "/p"}),
                                 *(mapping(t, artifact_relpath="res.csv", selector={"row": 2, "col": "n"}) for t in ("T003", "T004"))])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [x["status"] for x in v["claims"]] == ["failed_verification", "verified", "verified", "failed_verification"]
    assert claim(v, "T002")["bound_satisfied"]
    assert report(confined, url)["package_status"] == "failed_reproduction"


def test_archived_evidence_must_match_actual_run(confined, pkg_a, tmp_path):
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    report(confined, url)
    edit_json(pkg_a, "evidence/execution.json", _set(["targets", 0, "artifact_sha256"], "sha256:" + "0" * 64))
    with pkg_a.edit() as manifest:
        pkg_a.refresh(manifest, "execution-evidence")
    problem(confined.put(url + "/archive"), 409, "report_stale")


def test_incompatible_mapping_must_be_replaced_before_confirmation(client, pkg_a, tmp_path):
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": ""}, mappings=[grid(confirmed_by="Previous reviewer")])
    path = url + "/original-code/mappings"
    review = client.get(path).json()
    assert review["targets"] == [{"id": "T001", "type": "number", "description": "mean RT", "incompatible": True}]
    snapshot = {"expected_spec_sha256": review["spec_sha256"], "expected_target_set_sha256": review["target_set_sha256"]}
    for bad in ({"reviewer": "New reviewer"}, grid(), mapping(kind="figure_file", selector={})):
        problem(client.put(path + "/T001", json=snapshot | {"mapping": bad}), 422, "invalid_reference")
    assert client.get(path).json() == review
    assert client.put(path + "/T001", json=snapshot | {"mapping": cell()}).status_code == 200
    assert not client.get(path).json()["targets"][0]["incompatible"]


def test_mapping_review_distinguishes_html_cells_from_tables(confined, pkg_a, tmp_path):
    table = target([["", "M"], ["a", "42"]], type="table")
    axis = {"row_label": "a", "column_header": "M"}
    selectors = [{}, axis, {"row": 1}, {}, axis, {"row": "a"}, {"col": "M"}]
    html = "<table><tr><th></th><th>M</th></tr><tr><td>a</td><td>42</td></tr></table>"
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__html=html)}, targets=[target(42)] * 3 + [table] * 4,
                       mappings=[mapping(f"T{i:03}", artifact_relpath="res.html", kind="html_table", selector={"table_index": 0, **s})
                                 for i, s in enumerate(selectors, 1)])
    review = confined.get(url + "/original-code/mappings").json()
    assert [t["incompatible"] for t in review["targets"]] == [True, False, True, False, True, False, False]
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert [c["target_id"] for c in v["claims"] if c["status"] == "verified"] == ["T002", "T004", "T006", "T007"]


def test_refreeze_does_not_strand_mapping_edits(confined, pkg_a, tmp_path, monkeypatch):
    from reprocrowd.curation import Curation

    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "off.py": "raise SystemExit(1)"},
                       entrypoints=[py(produces_targets=["T001", "T002", "T003"]), py("off.py", id="E02", enabled=False, required=True)],
                       targets=[target(42)] * 3, mappings=[cell(t, confirmed_by="Reviewer") for t in ("T001", "T002", "T003")],
                       blockers=[{"code": "private_data", "detail": "Deleted only", "target_ids": ["T002"]},
                                 {"code": "missing_input", "detail": "Both", "target_ids": ["T002", "T003"]}])
    path = url + "/original-code/mappings"
    previous = read(pkg_a, "original_code.json")
    assert confined.delete(url + "/targets/T002").status_code == 204
    # Manual targets are deleted, so simulate the disabled state of an extracted target.
    effective = Curation.effective

    def disable_last(self, include_disabled=False):
        rows = effective(self, include_disabled)
        return [(t, o | {"disabled": t.id == "T003"}) for t, o in rows if include_disabled or t.id != "T003"]

    monkeypatch.setattr(Curation, "effective", disable_last)
    assert confined.post(url + "/targets:freeze").json()["disabled_targets"] == ["T003"]
    frozen_spec = read(pkg_a, "original_code.json")
    assert [m["target_id"] for m in frozen_spec["mappings"]] == ["T001", "T003"]
    assert not any(m.get("confirmed_by") for m in frozen_spec["mappings"])

    def review_first():
        review = confined.get(path).json()
        return confined.put(path + "/T001", json={"mapping": {"reviewer": "Reviewer"},
                            "expected_spec_sha256": review["spec_sha256"], "expected_target_set_sha256": review["target_set_sha256"]})

    response = review_first()
    assert response.status_code == 200, response.text
    assert response.json()["mappings"][0]["confirmed_by"] == "Reviewer"
    assert response.json()["entrypoints"][0]["produces_targets"] == ["T001", "T003"]
    assert [b["target_ids"] for b in response.json()["blockers"]] == [["T003"]]
    # Older packages may still contain deleted references even after a freeze.
    pkg_a.path("original_code.json").write_text(json.dumps(previous))
    assert review_first().status_code == 200
    job = run_job(confined, pkg_a, url, runs=2)
    assert [x["target_id"] for x in read(pkg_a, job["result"]["extraction_file"])["entries"]] == ["T001"]
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    monkeypatch.setattr(Curation, "effective", effective)
    confined.post(url + "/targets:freeze")
    restored = confined.get(path).json()["spec"]["mappings"][1]
    assert restored["target_id"] == "T003" and not restored.get("confirmed_by")
