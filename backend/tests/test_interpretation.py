"""Tests for the opt-in LLM-assisted interpretive reporting pass (Track B and Track A)."""
import hashlib
import json
import sys
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from reprocrowd import cli
from reprocrowd.config import LlmProfile, settings
from fake_snakemake import snakefile
from test_api import problem
from test_jobs import wait
from test_original_code_e2e import confined, one, pkg_a  # noqa: F401
from test_original_code_stage1 import target
from test_run import SCRIPT, package_with_targets

FAKE_LLM = str(Path(__file__).parent / "fake_llm.py")


def _add_fake_profiles(monkeypatch):
    for mode in ("badtarget", "badref", "badschema", "garbage", "fail", "structured"):
        prof = LlmProfile(
            argv=[sys.executable, FAKE_LLM, mode, "--model", "{model}", "--effort", "{effort}"],
            model=f"fake-{mode}",
            effort="low",
            timeout_s=30,
            output="claude-json" if mode == "structured" else "text",
            json_schema_argv=["--json-schema", "{schema}"] if mode == "structured" else [],
        )
        monkeypatch.setitem(settings().llm_profiles, f"interp-{mode}", prof)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _track_b_with_report(client, pkg, partial_units: int = 5):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    r = client.put(p + "/report", json={"partial_units": partial_units})
    assert r.status_code in (200, 201), r.text
    return root, p


def test_interpretation_audiences_share_evidence_and_save_preview(client, pkg, monkeypatch):
    """The CLI, HTTP routes and saved request agree. Only the audience brief varies."""
    from reprocrowd import interpretation

    root, p = _track_b_with_report(client, pkg)
    before = _sha(root / "comparison.json")

    def call(method, path, body=None, **kwargs):
        response = client.request(method, "/v1" + path, json=body)
        assert response.is_success, response.text
        return response.json()

    monkeypatch.setattr(cli, "call", call)
    runner = CliRunner()
    instructions = "Check Study 2 and $context."
    prompts = {}
    openings = {
        "readers": "Open with the substantive result",
        "authors": "give them a decision or ask the actual question",
        "reviewers": "Connect method to judgement",
    }
    for audience in openings:
        args = [pkg, "--audience", audience, "--instructions", instructions]
        preview = runner.invoke(cli.app, ["interpret", "preview", *args])
        assert preview.exit_code == 0, preview.exception
        text = prompts[audience] = json.loads(preview.output)["prompt"]
        assert f"## For {audience} " in text and text.count("## For ") == 1
        brief, shared = text.split("## Reason from the evidence", 1)
        assert [name for name, cue in openings.items() if cue in brief] == [audience]
        assert "Never fill in a missing comparator" in shared
        assert "Never infer non-reporting" in shared
        assert "A row count alone cannot establish the number of distinct participants" in shared
        assert "Leave claim_assessments and false_assurance_flags empty" in shared
        assert "Never ask people to inspect files" in shared
        assert ("Do not give the reviewer a checklist" in text) == (audience == "reviewers")
        assert text.count(instructions) == 1 and "$audience" not in text
        assert "cmp=match" in text and "cmp=missing" in text
        assert "For evidence.source choose only from comparison, evidence, paper, run_log, script." in text
        run = runner.invoke(cli.app, ["interpret", "run", *args])
        assert run.exit_code == 0, run.exception
        saved = client.get(p + "/interpretation/prompt").json()
        assert saved["prompt"] == text and saved["instructions"] == instructions
        assert json.loads(run.output)["interpretation"]["provenance"]["prompt_sha256"] == interpretation.prompt_digest(text)
        assert _sha(root / "comparison.json") == before

    assert len({s.split("## Reason from the evidence")[1] for s in prompts.values()}) == 1
    default = client.post(p + "/interpretation:preview", json={"instructions": instructions}).json()
    assert default["prompt"] == prompts["readers"]


def test_reviewers_get_recorded_checks_without_raw_rows(client, pkg, tmp_path):
    """The assessment can use a check logged during the run even though it sees only the input listing."""
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    data = tmp_path / "recall.csv"
    data.write_text("name,schedule,week\nprivate-name,spaced,10\nsecond-name,together,9\n")
    assert client.post(p + "/inputs", json={"path": str(data)}).is_success
    check = """import csv
with open("inputs/recall.csv") as f:
    rows = list(csv.DictReader(f))
for group in ("spaced", "together"):
    count = sum(row["schedule"] == group and bool(row["week"]) for row in rows)
    print(f"{group} scores available: {count}")
"""
    (root / "Snakefile").write_text(snakefile(check + SCRIPT))
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={}).status_code == 201
    text = client.post(p + "/interpretation:preview", json={"audience": "reviewers"}).json()["prompt"]
    assert "spaced scores available: 1" in text and "together scores available: 1" in text
    assert "private-name" not in text and "second-name" not in text


def test_interpretation_rejects_invalid_or_conflicting_audience(client, pkg):
    from reprocrowd import ApiError, Workspace

    root, p = _track_b_with_report(client, pkg)
    handle = Workspace(settings()).package(pkg)
    for body in ({"audience": "unknown"}, {"audience": "authors", "prompt": "Custom template"}):
        problem(client.post(p + "/interpretation:preview", json=body), 422, "request_invalid")
        problem(client.put(p + "/interpretation", json=body), 422, "request_invalid")
        with pytest.raises(ApiError) as exc:
            handle.interpret(**body)
        assert exc.value.code == "request_invalid"
    assert not (root / "interpretation.json").exists()
    result = handle.interpret(audience="reviewers")
    assert "## For reviewers " in (root / "llm-calls" / result.provenance.llm_call_id / "prompt.txt").read_text(encoding="utf-8")


def test_track_b_interpretation_lifecycle_isolation_and_archive(client, pkg, tmp_path, monkeypatch):
    _add_fake_profiles(monkeypatch)
    root, p = _track_b_with_report(client, pkg, partial_units=5)

    cmp_sha_before = _sha(root / "comparison.json")
    ev_sha_before = _sha(root / "evidence" / "execution.json")

    # Opt-in interpretive pass (first creation -> 201)
    r = client.put(p + "/interpretation", json={"instructions": "Check units."})
    assert r.status_code == 201 and r.headers["location"] == f"{p}/interpretation", r.text
    view = r.json()
    assert view["stale"] is False and view["stale_reason"] is None
    it = view["interpretation"]
    assert it["policy"] == it["basis"]["policy"] == "reprocrowd-interpretation/3"
    from reprocrowd import interpretation as assessment
    from reprocrowd.package import Package
    for legacy in ({}, {"policy": "reprocrowd-interpretation/1"}):
        raw = it.copy()
        raw.pop("policy")
        raw["basis"] = {k: v for k, v in it["basis"].items() if k != "policy"}
        raw.update(legacy)
        old = assessment.Interpretation.model_validate(raw)
        assert old.policy == old.basis.policy == "reprocrowd-interpretation/1"
        stale, reason = assessment.staleness(Package(pkg, root), old)
        assert stale and "policy changed" in reason
    for mismatch in ({"policy": old.policy}, {"basis": old.basis}):
        with pytest.raises(ValueError, match="policy must match basis.policy"):
            assessment.Interpretation.model_validate(it | mismatch)
    assert it["overall_assessment"] == "conclusions_supported_with_caveats"
    assert it["claim_assessments"][0]["deterministic_statuses"] == {"T001": "match"}
    assert it["false_assurance_flags"][0]["deterministic_statuses"] == {"T002": "match"}
    assert it["provenance"]["llm_call_id"].startswith("interpretation-")
    assert "comparison.json" in it["provenance"]["sources_consulted"]

    # Deterministic files must NEVER be altered by the interpretive pass.
    assert _sha(root / "comparison.json") == cmp_sha_before
    assert _sha(root / "evidence" / "execution.json") == ev_sha_before

    # Report HTML embeds the clearly labeled opt-in section and escapes HTML in LLM output.
    html = (root / "report.html").read_text()
    assert "<h2><span class=\"num\">2</span>Interpretive assessment</h2>" in html  # right after the headline, ahead of the full results
    assert '<a href="#recreation">Recreation</a>' in html
    assert "Opt-in · LLM-assisted" in html
    assert "interpretation.json" in html
    assert 'href="#target-T001"' in html
    assert "Matches that need caution" in html
    assert "Possible errors in the published paper" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    # line breaks in the LLM's text become paragraphs and lists
    assert '<p class="listhead">What needs a caveat</p>\n<ul><li>Percent versus proportion scaling.</li><li>A suspected typo in the paper.</li></ul>' in html

    # Structured output profile replaces cleanly (200).
    r2 = client.put(p + "/interpretation", json={"profile": "interp-structured"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["interpretation"]["provenance"]["profile"] == "interp-structured"
    assert r2.json()["interpretation"]["provenance"]["model_used"] == "fake-1-2026"
    assert "fake-1-2026 (requested fake-structured)" in (root / "report.html").read_text()
    v = r2.json()["interpretation"]["provenance"]["vetting"]
    assert (v["requested"], v["reported"], v["mismatch"], v["status"]) == ("fake-structured", "fake-1-2026", True, "unknown")
    assert ("no comparable benchmark available"
            in (root / "report.html").read_text())

    # Whole package validates (manifest, Frictionless, JSON Schema, Pydantic model).
    val = client.get(p + "/validation").json()
    assert val["valid"], val["errors"]

    # Regenerating report with the SAME settings keeps interpretation current.
    rep = client.put(p + "/report", json={"partial_units": 5})
    assert rep.status_code == 200, rep.text
    assert rep.json()["interpretation"] == "interpretation.json" and rep.json()["interpretation_stale"] is False
    assert "Opt-in · LLM-assisted" in (root / "report.html").read_text()

    # The working assessment can quote the paper. The shareable archive leaves it out.
    arc = client.put(p + "/archive")
    assert arc.status_code == 201, arc.text
    with zipfile.ZipFile(root / arc.json()["path"]) as z:
        assert "interpretation.json" not in z.namelist()
        assert b"LLM-assisted interpretive assessment" not in z.read("report.html")
    assert (root / "interpretation.json").is_file()
    from reprocrowd.pilot_copy import _from_zip

    summary, _ = _from_zip((root / arc.json()["path"]).read_bytes())
    assert "match" in summary  # not refused

    # Changing comparison settings makes interpretation stale: hidden from report.html and blocks archiving.
    rep2 = client.put(p + "/report", json={"partial_units": 3})
    assert rep2.status_code == 200, rep2.text
    assert rep2.json()["interpretation"] is None and rep2.json()["interpretation_stale"] is True
    got = client.get(p + "/interpretation").json()
    assert got["stale"] is True and "comparison" in (got["stale_reason"] or "")
    stale_html = (root / "report.html").read_text()
    assert "Interpretive assessment · out of date" in stale_html and "Opt-in · LLM-assisted" not in stale_html
    problem(client.put(p + "/archive"), 409, "report_stale")

    # Deleting interpretation opts back out, refreshes report.html cleanly, keeps comparison untouched, and unblocks archive.
    cmp_sha_after_rep2 = _sha(root / "comparison.json")
    assert client.delete(p + "/interpretation").status_code == 204
    assert not (root / "interpretation.json").exists()
    assert _sha(root / "comparison.json") == cmp_sha_after_rep2
    clean_html = (root / "report.html").read_text()
    assert "id=\"interpretive-assessment\"" not in clean_html
    problem(client.get(p + "/interpretation"), 404, "not_found")
    assert client.put(p + "/archive").status_code == 200


def test_interpretation_grounding_and_schema_validation(client, pkg, monkeypatch):
    _add_fake_profiles(monkeypatch)
    root, p = _track_b_with_report(client, pkg)

    # Hallucinated target_id is rejected at references stage.
    e = problem(client.put(p + "/interpretation", json={"profile": "interp-badtarget"}), 422, "llm_output_invalid")
    assert e["stage"] == "references" and any("T999" in msg for msg in e["errors"])
    assert not (root / "interpretation.json").exists()

    # Hallucinated paper_ref passage id is rejected at references stage.
    e = problem(client.put(p + "/interpretation", json={"profile": "interp-badref"}), 422, "llm_output_invalid")
    assert e["stage"] == "references" and any("sec99.p9.s9" in msg for msg in e["errors"])

    # Invalid JSON / schema / CLI failures map cleanly to standard LLM problem codes.
    assert problem(client.put(p + "/interpretation", json={"profile": "interp-garbage"}), 422, "llm_output_invalid")["stage"] == "json"
    assert problem(client.put(p + "/interpretation", json={"profile": "interp-badschema"}), 422, "llm_output_invalid")["stage"] == "schema"
    problem(client.put(p + "/interpretation", json={"profile": "interp-fail"}), 502, "llm_call_failed")
    assert not (root / "interpretation.json").exists()


def test_track_a_interpretation_verified_and_blocked(confined, pkg_a, tmp_path):
    # 1. Track A package with runnable author code and a verdict
    url = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    assert confined.put(url + "/report", json={}).status_code == 201

    verdict_sha = _sha(pkg_a.path("verdict.json"))
    cmp_sha = _sha(pkg_a.path("comparison.json"))

    for audience in ("readers", "authors", "reviewers"):
        pv = confined.post(url + "/interpretation:preview", json={"audience": audience})
        assert pv.status_code == 200, pv.text
        text = pv.json()["prompt"]
        assert f"## For {audience} " in text and "Computational verdict status:" in text
        assert "source=descriptive" not in text and "source=linked_check" not in text
        assert "A matching value or sign cannot establish which calculation produced it" in text
        assert "The match alone cannot show whether the code used" in text
        assert "Use this rating for a clean Computational match from unmodified author code with no conflicting evidence" in text
        assert "Leave out any account of who inspected the code" in text

    r = confined.put(url + "/interpretation", json={})
    assert r.status_code == 201, r.text
    it = r.json()["interpretation"]
    assert it["basis"]["track"] == "original_code"
    assert it["basis"]["verdict_content_sha256"] is not None
    assert it["claim_assessments"][0]["deterministic_statuses"] == {"T001": "verified (comparison: match)"}
    # Deterministic verdict.json and comparison.json remain byte-for-byte unchanged.
    assert _sha(pkg_a.path("verdict.json")) == verdict_sha
    assert _sha(pkg_a.path("comparison.json")) == cmp_sha
    # Live verdict evaluation ignores interpretation.json (it's in GENERATED).
    assert confined.get(url + "/verdict").status_code == 200
    assert confined.get(url + "/validation").json()["valid"] is True
    assert "Interpretive assessment</h2>" in pkg_a.path("report.html").read_text()
    # citations of the comparison and of the verdict are checked against their own fields
    from reprocrowd import interpretation as interp_mod, report as report_mod

    _, _, parts = interp_mod.build_context(pkg_a, *report_mod.recorded(pkg_a))
    assert "cmp=" in parts["comparison"] and "verdict=" not in parts["comparison"]
    assert "verdict=" in parts["verdict"] and "cmp=" not in parts["verdict"]

    # 2. Blocked Track A package (no author code, no comparison.json)
    blocked_dir = tmp_path / "track_a_blocked"
    blocked_id = confined.post("/v1/packages", json={"path": str(blocked_dir), "track": "original_code"}).json()["id"]
    bp = f"/v1/packages/{blocked_id}"
    assert confined.post(bp + "/targets", json=target("1.23")).status_code == 201
    assert confined.post(bp + "/targets:freeze").status_code == 200
    rep = confined.put(bp + "/report", json={})
    assert rep.status_code == 201 and rep.json()["package_status"] == "blocked" and rep.json()["comparison"] is None

    # No comparison ran, and neither an author-code specification nor a paper was supplied.
    preview = confined.post(bp + "/interpretation:preview", json={"audience": "reviewers"}).json()["prompt"]
    assert "For evidence.source choose only from evidence, verdict." in preview
    br = confined.put(bp + "/interpretation", json={})
    assert br.status_code == 201, br.text
    bit = br.json()["interpretation"]
    assert bit["overall_assessment"] == "unassessable_blocked"
    assert bit["basis"]["comparison_content_sha256"] is None
    assert bit["basis"]["verdict_content_sha256"] is not None
    assert bit["claim_assessments"][0]["deterministic_statuses"] == {"T001": "unverifiable_blocked"}
    assert "Interpretive assessment</h2>" in (blocked_dir / "report.html").read_text()
    assert confined.get(bp + "/validation").json()["valid"] is True


def test_mixed_local_quote_saved_as_two_verified_citations(confined, pkg_a, tmp_path, monkeypatch):
    """Replay a live response that quoted both the outcome and the compared values under verdict."""
    from test_descriptive import _custom_profile

    url = one(confined, pkg_a, tmp_path, -2, "-2")
    assert confined.put(url + "/report", json={}).status_code == 201
    verdict = "verdict=verified (exact) prov=unmodified_author_code"
    comparison = "cmp=match | expected='-2' | reproduced='-2 (-2)'"
    text = confined.post(url + "/interpretation:preview", json={}).json()["prompt"]
    assert f"\n    [source=verdict] {verdict}" in text and "\n    [source=comparison] cmp=match" in text
    _custom_profile(monkeypatch, "mixed", {
        "overall_assessment": "conclusions_supported", "executive_summary": "The code returned the reported difference.",
        "scope_and_limitations": [{"topic": "Calculation", "summary": "The calculation is unverified.", "impact": "undetermined",
                                   "evidence": [{"source": "verdict", "locator": "T001", "quote": f"{verdict} | {comparison}"}]}],
    })
    response = confined.put(url + "/interpretation", json={"profile": "mixed"})
    assert response.status_code == 201, response.text
    saved = json.loads(pkg_a.path("interpretation.json").read_bytes())
    assert saved["scope_and_limitations"][0]["evidence"] == [
        {"source": "verdict", "locator": "T001", "quote": verdict, "verbatim": True},
        {"source": "comparison", "locator": "T001", "quote": comparison, "verbatim": True},
    ]
    html = confined.get(url + "/report").text
    assert "Verdict · <code>T001</code>" in html and "Comparison · <code>T001</code>" in html
    assert "Quote unverified" not in html


def test_mixed_quote_requires_two_complete_source_specific_matches_for_one_target(tmp_path):
    from reprocrowd import interpretation
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    parts = {"verdict": "- **T001** [number] | verdict=verified\n- **T002** [number] | verdict=failed_verification",
             "comparison": "- **T001** [number] | cmp=match | expected='-2'\n- **T002** [number] | cmp=deviation"}

    def cite(quote, source="verdict", locator="T001"):
        item = EvidenceExcerpt(source=source, locator=locator, quote=quote)
        return interpretation._cite(Package("example", tmp_path), [item], parts)

    for quote in ("cmp=match … verdict=verified", "cmp=match\nverdict=verified"):
        result = cite(quote, source="comparison")
        assert [(e.source, e.verbatim) for e in result] == [("comparison", True), ("verdict", True)]
    for quote in ("verdict=verified | cmp=deviation", "verdict=verified | cmp=match | expected='-9'",
                  "verdict=verified | invented | cmp=match", "verdict=verified | cmp", "cmp=match",
                  "**T001** | cmp=match"):
        [unsplit] = cite(quote)
        assert not unsplit.verbatim and unsplit.quote == quote and unsplit.source == "verdict"
    assert not cite("verdict=verified | cmp=deviation", locator="T001, T002")[0].verbatim
    del parts["comparison"]
    assert not cite("verdict=verified | cmp=match")[0].verbatim


@pytest.mark.parametrize("source,short,actual,other", [
    ("verdict", "verdict=verified", "verdict=verified_within_rounding", "cmp=rounding_match"),
    ("verdict", "prov=translated", "prov=translated_with_approved_change", "cmp=match"),
    ("comparison", "reproduced='-2'", "reproduced='-2  (-2.4)'", "verdict=verified"),
    ("comparison", "reproduced='-2", "reproduced='-2  (-2.4)'", "verdict=verified"),
    ("comparison", "cmp=deviation … '-25.1", "cmp=deviation | reproduced='-25.1  (-25.14)'", "verdict=failed_verification"),
    ("comparison", "expected='<", "expected='< 5 %'", "verdict=verified"),
    ("comparison", "rep='49", "rep='49 (49.1)'", "verdict=verified"),
    ("comparison", "rel_error=3.25", "rel_error=3.25%", "verdict=failed_verification"),
    ("comparison", "units_off=1", "units_off=10", "verdict=failed_verification"),
    ("comparison", "rel_error=3", "rel_error=3.25%", "verdict=failed_verification"),
])
def test_incomplete_fields_never_verify_in_single_mixed_or_linked_quotes(tmp_path, source, short, actual, other):
    from reprocrowd import interpretation
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    second = "comparison" if source == "verdict" else "verdict"
    parts = {source: f"- **T001** {actual}", second: f"- **T001** {other}",
             "linked_check": f"[computational/T001] {actual} | {other}"}
    for cited, locator, quote in [(source, "T001", short), (source, "T001", f"{short} | {other}"),
                                  ("linked_check", "computational/T001", short)]:
        item = EvidenceExcerpt(source=cited, locator=locator, quote=quote)
        [stored] = interpretation._cite(Package("example", tmp_path), [item], parts)
        assert not stored.verbatim and stored.quote == quote


def test_computational_contrast_keeps_raw_output_separate_from_comparison(confined, pkg_a, tmp_path):
    from test_original_code_e2e import cell

    direction = {"code_label": "without cue minus with cue", "paper_wording": "with cue minus without cue", "statistic": "estimate"}
    url = one(confined, pkg_a, tmp_path, 50, "-50", m=cell(reversed_contrast=direction), description=direction["paper_wording"])
    assert confined.put(url + "/report", json={}).status_code == 201
    text = confined.post(url + "/interpretation:preview", json={"audience": "reviewers"}).json()["prompt"]
    assert "observed_raw='50'" in text and "cmp=match | expected='-50' | reproduced='-50" in text
    assert "The code prints this contrast the other way round" in text
    assert "Never present a converted value as raw output" in text
    assert "note in result_note or verdict_reason" in text


def test_table_notes_identify_the_cell_with_the_reversed_contrast(confined, pkg_a, tmp_path):
    from test_contrasts import REVERSE, NOTE
    from test_original_code_e2e import py, writes
    from test_original_code_run import configure, run_job
    from test_original_code_stage1 import mapping

    cells = [[{"row": 1, "col": "rt", "reversed_contrast": REVERSE}, {"row": 1, "col": "other"}]]
    table = mapping(artifact_relpath="res.csv", kind="table_cells", selector={"cells": cells})
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="rt,other\n49,17\n")},
                       entrypoints=[py()], mappings=[table], targets=[target([["-50", "18"]], type="table")])
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    assert confined.put(url + "/report", json={}).status_code == 201
    text = confined.post(url + "/interpretation:preview", json={}).json()["prompt"]
    reversed_cell, other = [line for line in text.splitlines() if line.startswith("    cell(")]
    assert "exp='-50' vs rep='49'" in reversed_cell and f"cell_note={NOTE!r}" in reversed_cell
    assert "rep='17'" in other and "cell_note=" not in other
    assert "rep shows the output before any sign reversal" in text


def test_track_a_privacy_excludes_repairs_source_and_sanitizes_paths(confined, pkg_a, tmp_path, monkeypatch):
    """repairs.json holds author source lines and must never enter the prompt; REPRODUCTION-NOTES.txt is included;
    local machine paths in LLM quotes are sanitized before storing interpretation.json."""
    from test_original_code_run import approve, configure, run_job
    from test_original_code_stage1 import mapping, propose

    secret_source = "SECRET_AUTHOR_SOURCE_LINE = 42"
    url, _ = configure(
        confined,
        pkg_a,
        tmp_path,
        {"a.py": f"{secret_source}\nfrom pathlib import Path\nPath('res.csv').write_text('n\\n1.23\\n')\n"
                 "Path('participants.csv').write_text('id,score\\nP0001,PARTICIPANT_ROW_7\\n')\nprint('ECHOED_AUTHOR_DATA')\n"},
        targets=[target("1.23")],
        mappings=[mapping("T001", artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
    )
    patch = confined.post(
        url + "/repairs",
        json={
            "target_file": "inputs/proj/a.py",
            "edits": [{"start_line": 1, "end_line": 1, "expected_lines": [secret_source], "replacement_lines": ["SECRET_AUTHOR_SOURCE_LINE = 43"]}],
            "category": "bugfix",
            "output_changing": True,
            "rationale": "Fix synthetic constant",
        },
    )
    approve(confined, url, patch)
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert confined.put(url + "/report", json={}).status_code == 201

    pv = confined.post(url + "/interpretation:preview", json={}).json()
    assert "REPRODUCTION-NOTES.txt" in pv["prompt"]
    assert "P01" in pv["prompt"]
    assert secret_source not in pv["prompt"]
    # only what the archive publishes: not the authors' other outputs, not their run log
    assert "PARTICIPANT_ROW_7" not in pv["prompt"] and "ECHOED_AUTHOR_DATA" not in pv["prompt"]

    # Custom fake LLM echoing pkg_a.root inside an evidence quote: must be sanitized out in stored JSON.
    payload = {
        "overall_assessment": "conclusions_supported_with_caveats",
        "executive_summary": "Approved bugfix reproduced the target.",
        "claim_assessments": [{
            "title": "Patched claim", "target_ids": ["T001"], "reproducibility": "reproduced_with_caveat",
            "category": "specification_or_implementation_difference", "impact": "qualifying", "affects_headline_conclusion": False,
            "explanation": "Depends on approved patch P01.", "paper_refs": [],
            "evidence": [{"source": "reproduction_notes", "locator": f"{pkg_a.root}/REPRODUCTION-NOTES.txt", "quote": f"Found in {pkg_a.root}/inputs/a.py"}],
        }],
        "false_assurance_flags": [], "paper_error_candidates": [], "scope_and_limitations": [],
    }
    script = f"import sys; sys.stdin.read(); print({json.dumps(payload)!r})"
    monkeypatch.setitem(settings().llm_profiles, "path-leak", LlmProfile(argv=[sys.executable, "-c", script, "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", timeout_s=30, output="text"))
    r = confined.put(url + "/interpretation", json={"profile": "path-leak"})
    assert r.status_code == 201, r.text
    ev_item = r.json()["interpretation"]["claim_assessments"][0]["evidence"][0]
    assert str(pkg_a.root) not in ev_item["quote"] and str(pkg_a.root) not in ev_item["locator"]
    assert "…" in ev_item["quote"]


def test_context_includes_table_cell_diffs_notes_and_rerun_staleness(client, pkg):
    """Non-matching table cells, target reproduction notes, script comments, and re-run staleness are handled cleanly."""
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    # Modify script so T001 deviates, table T003 has a cell deviation, and a reproduction note is emitted.
    modified = SCRIPT.replace("2.3149", "2.9999").replace("512.38", "599.9").replace(
        '{"id": "T001", "value": 2.9999, "step": "A01"}',
        '{"id": "T001", "value": 2.9999, "step": "A01", "note": "ML used instead of REML; differs from paper"}',
    )
    (root / "Snakefile").write_text(snakefile("# Note: using ML rather than REML for AIC comparison\n" + modified))
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={"partial_units": 5}).status_code == 201

    pv = client.post(p + "/interpretation:preview", json={}).json()["prompt"]
    assert "result_note='ML used instead of REML" in pv
    assert "using ML rather than REML for AIC comparison" in pv
    assert "cell('A', 'M'): exp='512.4' vs rep='599.9' [deviation" in pv

    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.get(p + "/interpretation").json()["stale"] is False

    # A new run makes both the report and the stored interpretation stale.
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    got = client.get(p + "/interpretation").json()
    assert got["stale"] is True and "different run" in (got["stale_reason"] or "")
    problem(client.put(p + "/interpretation", json={}), 409, "report_stale")
    # the stale prose is gone from the served report and, after the run, from the file too (same id, so the contents still link)
    served, on_disk = client.get(p + "/report").text, (root / "report.html").read_text()
    for html in (served, on_disk):
        assert "Opt-in · LLM-assisted" not in html and "Interpretive assessment · withdrawn" in html and 'id="interpretive-assessment"' in html
    # removal works although the deterministic report is out of date (it can't be re-rendered)
    problem(client.put(p + "/archive"), 409, "report_stale")
    assert client.delete(p + "/interpretation").status_code == 204
    assert "Opt-in · LLM-assisted" not in (root / "report.html").read_text()


def test_evidence_change_makes_it_stale_and_served_report_drops_it(client, pkg, monkeypatch):
    """The basis covers the evidence the model was sent: a script edit that changes nothing else still makes the assessment stale."""
    root, p = _track_b_with_report(client, pkg)
    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.get(p + "/interpretation").json()["stale"] is False  # writing interpretation.json doesn't change its own basis
    assert "Opt-in · LLM-assisted" in client.get(p + "/report").text
    (root / "Snakefile").write_text((root / "Snakefile").read_text() + "\n# a comment the model would now see\n")
    got = client.get(p + "/interpretation").json()
    assert got["stale"] is True and "evidence it was based on changed" in got["stale_reason"]
    served = client.get(p + "/report").text
    assert "Opt-in · LLM-assisted" not in served and "withdrawn" in served
    assert "Opt-in · LLM-assisted" in (root / "report.html").read_text()  # a GET doesn't write


def test_citations_are_checked_against_what_was_sent(client, pkg, monkeypatch):
    root, p = _track_b_with_report(client, pkg)

    def profile(name, evidence):
        out = {"overall_assessment": "conclusions_supported", "executive_summary": "Fine.", "false_assurance_flags": [], "paper_error_candidates": [],
               "scope_and_limitations": [], "claim_assessments": [{
                   "title": "t", "target_ids": ["T001"], "reproducibility": "reproduced_minor_difference", "category": "minor_rounding_or_precision", "impact": "negligible",
                   "affects_headline_conclusion": False, "explanation": "e", "paper_refs": [], "evidence": evidence}]}
        script = f"import sys; sys.stdin.read(); print({json.dumps(json.dumps(out))})"
        monkeypatch.setitem(settings().llm_profiles, name, LlmProfile(argv=[sys.executable, "-c", script, "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", timeout_s=30, output="text"))

    profile("ghost", [{"source": "run_log", "locator": "run.log:L99999 and T777", "quote": "x"}])
    e = problem(client.put(p + "/interpretation", json={"profile": "ghost"}), 422, "llm_output_invalid")
    assert any("T777" in m for m in e["errors"]) and any("L99999" in m for m in e["errors"]), e
    profile("wrong-source", [{"source": "run_log", "locator": "run.log:L99999", "quote": "x"}, {"source": "paper", "locator": "[ex-paper-tei:sec9.p9.s9]", "quote": "x"},
                             {"source": "verdict", "locator": "T001", "quote": "x"}])  # a recreation has no verdict
    e = problem(client.put(p + "/interpretation", json={"profile": "wrong-source"}), 422, "llm_output_invalid")
    assert any("L99999" in m for m in e["errors"]) and any("sec9.p9.s9" in m for m in e["errors"]) and any("'verdict' was sent" in m for m in e["errors"]), e
    profile("quotes", [{"source": "comparison", "locator": "T001", "quote": "**T001**"},
                       {"source": "comparison", "locator": "T001", "quote": "the effect was enormous and unprecedented"},
                       {"source": "comparison", "locator": "T001", "quote": "**T001** … zq"},  # an invented fragment counts
                       {"source": "paper", "locator": "T001", "quote": "**T001**"},  # verbatim elsewhere, not in the paper
                       {"source": "comparison", "locator": "T002", "quote": "**T001**"},  # in the source, but in another target's row
                       {"source": "paper", "locator": "ex-paper-tei:sec3.p1.s1", "quote": "[ex-paper-tei:sec3.p1.s1]"},
                       {"source": "paper", "locator": "ex-paper-tei:sec3.p1.s1", "quote": "[ex-paper-tei:sec3.p1.s2]"},  # another passage's
                       {"source": "comparison", "locator": "comparison.json", "quote": "**T001**"},  # no target named: no anchor
                       {"source": "comparison", "locator": "T001", "quote": "T001"}])  # too short to count
    ev = client.put(p + "/interpretation", json={"profile": "quotes"}).json()["interpretation"]["claim_assessments"][0]["evidence"]
    assert [x["verbatim"] for x in ev] == [True, False, False, False, False, True, False, False, False]
    # a paper_ref must be among the excerpts sent, not only in the package
    from reprocrowd import interpretation as interp_mod
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import InterpretationLlmOutput

    out = InterpretationLlmOutput.model_validate({"overall_assessment": "conclusions_supported", "executive_summary": "x", "scope_and_limitations": [
        {"topic": "t", "summary": "s", "impact": "negligible", "paper_refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]}]})
    errs = interp_mod._validate_references(Package(pkg, root), out, {"T001"}, sent_paper="")
    assert any("wasn't among the paper excerpts" in e for e in errs)
    assert "Quote unverified" in (root / "report.html").read_text()


@pytest.mark.parametrize("source", ["script", "run_log"])
def test_continuous_quote_can_omit_prompt_line_numbers_only_within_cited_lines(tmp_path, source):
    from reprocrowd import interpretation
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    parts = {source: "L8: first operation\nL9:     second operation\nL10: third operation\nL11: last operation"}

    def verified(locator, quote):
        item = EvidenceExcerpt(source=source, locator=locator, quote=quote)
        return interpretation._cite(Package("example", tmp_path), [item], parts)[0].verbatim

    assert verified("L8-L9", "first operation second operation")
    assert verified("L8-L9", "first operation L9: second operation")
    assert not verified("L8", "first operation second operation")
    assert not verified("L8-L10", "first operation third operation")
    assert not verified("L8, L10, L11", "first operation third operation")
    assert verified("L8, L10, L11", "first operation … third operation")


def test_publication_paths_refuse_an_assessment_that_is_not_current(client, pkg, monkeypatch):
    """Removal takes the archive that holds the assessment with it; a stale one blocks the download; the files route serves the
    guarded report; a change the context can't see (an input's bytes) still hides it through the deterministic report."""
    from test_api import FIXTURES

    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    r = client.post(p + "/inputs", json={"path": str(FIXTURES / "data.csv")})
    assert r.status_code == 201, r.text
    data = root / r.json()[0]["path"]
    (root / "Snakefile").write_text(snakefile(SCRIPT))
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={}).status_code == 201
    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.put(p + "/archive").status_code == 201 and client.get(p + "/archive").status_code == 200

    data.write_text(data.read_text() + "\n")  # same path and listing, other bytes: the report is out of date
    got = client.get(p + "/interpretation").json()
    assert got["stale"] is True and "deterministic report is out of date" in got["stale_reason"]
    for html in (client.get(p + "/report").text, client.get(p + "/files/report.html").text):
        assert "Opt-in · LLM-assisted" not in html
    problem(client.get(p + "/archive"), 409, "run_stale")  # an input the run read changed: only a new run helps

    assert client.delete(p + "/interpretation").status_code == 204
    problem(client.get(p + "/archive"), 409, "run_stale")
    data.write_text(data.read_text()[:-1])  # back to the bytes the run read: the removal took the archive's assessment with it
    problem(client.get(p + "/archive"), 409, "archive_stale")


def test_generation_is_committed_with_its_report_or_not_at_all(client, pkg, monkeypatch):
    from reprocrowd import interpretation, llm, report

    root, p = _track_b_with_report(client, pkg)
    assert client.put(p + "/interpretation", json={}).status_code == 201
    first = (root / "interpretation.json").read_bytes()
    # the report's file summary lists the assessment it shows, with its hash
    import hashlib as _h
    assert _h.sha256(first).hexdigest()[:12] in (root / "report.html").read_text()

    def fail(pkg, **kw):
        raise RuntimeError("rendering failed")

    monkeypatch.setattr(report, "render_html", fail)
    try:
        client.put(p + "/interpretation", json={})
    except RuntimeError:
        pass
    monkeypatch.undo()
    assert (root / "interpretation.json").read_bytes() == first  # the earlier assessment is back
    assert client.get(p + "/validation").json()["valid"]  # with the manifest's record of it
    assert report.shown_interpretation((root / "report.html").read_text()) == json.loads(first)["provenance"]["llm_call_id"]

    real, step = llm.run, []

    def removed_meanwhile(pkg_, *a, **kw):
        call = real(pkg_, *a, **kw)
        if not step:  # while this generation waits for the model: another one is saved, then removed
            step.append(1)
            assert client.put(p + "/interpretation", json={}).status_code == 200
            assert client.delete(p + "/interpretation").status_code == 204
        return call

    monkeypatch.setattr(interpretation.llm, "run", removed_meanwhile)
    problem(client.put(p + "/interpretation", json={}), 409, "interpretation_changed")  # also with no file before and after
    assert not (root / "interpretation.json").exists() and "Opt-in · LLM-assisted" not in (root / "report.html").read_text()
    monkeypatch.undo()

    # an archive made with assessment A isn't handed out once B replaced it, and a Zenodo draft of it isn't published
    from reprocrowd import zenodo
    from reprocrowd.package import Package
    from reprocrowd.schemas.common import now
    from reprocrowd.schemas.manifest import ZenodoDeposit

    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.put(p + "/archive").status_code == 201 and client.get(p + "/archive").status_code == 200
    pk = Package(pkg, root)
    with pk.edit() as m:
        m.reprocrowd.deposits.append(ZenodoDeposit(id="zen-1", server=zenodo.server(True)[0], sandbox=True, deposition_id=1, status="draft",
                                                   title="t", url="u", file="f.zip", sha256="s", archive_sha256="a", creators=[],
                                                   created_at=now(), interpretation_sha256=interpretation.digest(pk)))
    assert client.put(p + "/interpretation", json={}).status_code == 200
    problem(client.get(p + "/archive"), 409, "archive_stale")
    try:
        zenodo.publish_deposit(pk, "zen-1", None)
        raise AssertionError("published")
    except Exception as e:
        assert getattr(e, "code", None) == "archive_stale", e


def test_citations_use_only_sent_fields_and_cells_under_both_caps(client, pkg, monkeypatch):
    from reprocrowd import interpretation, report
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    root, _ = _track_b_with_report(client, pkg)
    package = Package(pkg, root)
    cmp, _ = report.recorded(package)
    before = _sha(root / "comparison.json")
    marker = "Unique unsent observation"

    def check(tid):
        for cap in ("_TARGETS_BUDGET", "_CONTEXT_BUDGET"):
            with monkeypatch.context() as patch:
                patch.setattr(interpretation, "_TARGETS_BUDGET", 200_000)
                patch.setattr(interpretation, cap, 60_000)
                text, _, parts = interpretation.build_context(package, cmp, None)
                assert f"- **{tid}**" in text and marker not in text
                assert marker not in parts["comparison"]
                evidence = [EvidenceExcerpt(source="comparison", locator=tid, quote=q)
                            for q in (marker, f"**{tid}**")]
                assert [e.verbatim for e in interpretation._cite(package, evidence, parts)] == [False, True]

    cmp.rows[0].note = "a" * 35_000 + marker + "a" * 35_000
    check("T001")
    cmp.rows[0].note = None
    table = cmp.rows[2]
    table.note = "a" * 35_000
    cell = table.cells[-1][-1]
    cell.status = "deviation"
    cell.reproduced = marker + "b" * 35_000
    check("T003")
    assert _sha(root / "comparison.json") == before


def test_report_links_the_prompt_saved_with_its_own_assessment(client, pkg, monkeypatch):
    """"View prompt used" opens the prompt of the assessment's own call (custom instructions included), never another or a fresh preview;
    a missing or edited prompt shows as unavailable; the shareable ZIP holds neither the prompt nor the assessment; deterministic files stay."""
    root, p = _track_b_with_report(client, pkg, partial_units=5)
    deterministic = ("comparison.json", "evidence/execution.json", "outputs/results.json", "targets.json", "results_schema.json", "analysis_plan.json")
    before = {f: _sha(root / f) for f in deterministic}

    def link(html: str) -> str | None:
        import re
        m = re.search(r'<a href="(llm-calls/[^"]+/prompt.txt)">View prompt used</a>', html)
        return m and m[1]

    first = client.put(p + "/interpretation", json={"instructions": "PRIVATE-MARKER-ONE: check units."}).json()["interpretation"]
    html = (root / "report.html").read_text(encoding="utf-8")
    assert link(html) == f"llm-calls/{first['provenance']['llm_call_id']}/prompt.txt"
    assert "Default prompt template, with custom instructions" in html
    assert "PRIVATE-MARKER-ONE" in (root / link(html)).read_text(encoding="utf-8")
    assert first["provenance"]["prompt_sha256"].startswith("sha256:")
    got = client.get(p + "/interpretation/prompt").json()
    assert got["call_id"] == first["provenance"]["llm_call_id"] and got["path"] == link(html)
    assert got["instructions"] == "PRIVATE-MARKER-ONE: check units." and "PRIVATE-MARKER-ONE" in got["prompt"] and got["template"] == "default"
    assert link(client.get(p + "/report").text) == link(html)

    # A later custom prompt and new instructions: the report links the new call's prompt, not the earlier one or today's preview.
    template = "Custom interpretive assessment prompt.\n$instructions\n$schema\n$context"
    second = client.put(p + "/interpretation", json={"prompt": template, "instructions": "PRIVATE-MARKER-TWO"}).json()["interpretation"]
    assert second["provenance"]["llm_call_id"] != first["provenance"]["llm_call_id"]
    html = (root / "report.html").read_text(encoding="utf-8")
    assert link(html) == f"llm-calls/{second['provenance']['llm_call_id']}/prompt.txt"
    assert "Custom prompt template, with custom instructions" in html
    got = client.get(p + "/interpretation/prompt").json()
    assert got["template"] == "custom" and got["prompt"].startswith("Custom interpretive assessment prompt.")
    assert "PRIVATE-MARKER-TWO" in got["prompt"] and "PRIVATE-MARKER-ONE" not in got["prompt"]
    assert "PRIVATE-MARKER-ONE" not in client.post(p + "/interpretation:preview", json={}).json()["prompt"]

    # The shareable ZIP holds no prompt, no call record, no assessment and no custom instructions.
    arc = client.put(p + "/archive")
    assert arc.status_code == 201, arc.text
    with zipfile.ZipFile(root / arc.json()["path"]) as z:
        names = z.namelist()
        assert not [n for n in names if n.startswith("llm-calls/") or n.endswith("prompt.txt") or n == "interpretation.json"]
        for n in names:
            data = z.read(n)
            assert b"PRIVATE-MARKER" not in data and b"View prompt used" not in data and b"Custom interpretive assessment prompt" not in data, n

    # An edited prompt never stands in for the one sent: the API refuses and the served report says it is unavailable.
    saved = root / link(html)
    saved.write_text(saved.read_text(encoding="utf-8") + "\nedited later", encoding="utf-8")
    problem(client.get(p + "/interpretation/prompt"), 409, "interpretation_prompt_unavailable")
    served = client.get(p + "/report").text
    assert link(served) is None and "Prompt used: not available." in served and "no longer matches this assessment" in served
    assert 'id="interpretive-assessment" class="ai"' in served  # the assessment itself stays

    # A missing prompt: the same, also once the report is rendered again.
    import shutil
    shutil.rmtree(saved.parent)
    problem(client.get(p + "/interpretation/prompt"), 409, "interpretation_prompt_unavailable")
    assert {f: _sha(root / f) for f in deterministic} == before  # two assessments, an archive and two prompt failures changed none of them
    assert client.put(p + "/report", json={"partial_units": 5}).status_code == 200  # records the comparison again
    before = {f: _sha(root / f) for f in deterministic}
    html = (root / "report.html").read_text(encoding="utf-8")
    assert link(html) is None and "is no longer in llm-calls/" in html

    # Regenerating saves a new prompt and links it again, also when it holds carriage returns (written without newline translation).
    third = client.put(p + "/interpretation", json={"instructions": "line one\r\nline two\rthree"}).json()["interpretation"]
    assert link((root / "report.html").read_text(encoding="utf-8")) == f"llm-calls/{third['provenance']['llm_call_id']}/prompt.txt"
    assert b"line one\r\nline two\rthree" in (root / f"llm-calls/{third['provenance']['llm_call_id']}/prompt.txt").read_bytes()
    assert client.get(p + "/interpretation/prompt").json()["instructions"] == "line one\r\nline two\rthree"
    fourth = client.put(p + "/interpretation", json={}).json()["interpretation"]
    assert link((root / "report.html").read_text(encoding="utf-8")) == f"llm-calls/{fourth['provenance']['llm_call_id']}/prompt.txt"
    assert "with custom instructions" not in (root / "report.html").read_text(encoding="utf-8")
    assert client.get(p + "/interpretation/prompt").json()["instructions"] == ""

    # Removed: no assessment, no prompt link; the deterministic files never changed.
    assert client.delete(p + "/interpretation").status_code == 204
    problem(client.get(p + "/interpretation/prompt"), 404, "not_found")
    assert "View prompt used" not in (root / "report.html").read_text(encoding="utf-8")
    assert {f: _sha(root / f) for f in deterministic} == before


def test_report_groups_local_targets_separately_from_linked_targets():
    from reprocrowd import report

    template = report.template_env().get_template("_report_interpretation.html.j2")
    macros = template.make_module({"interpretation": None, "interpretation_stale": None, "targets": {"T001", "T002", "T003"}})
    html = macros.targets_line({"target_ids": ["T001", "recreation/T001", "T002", "T003"]}, show_status=False)
    assert '<a href="#target-T001">T001–T003</a>, <code>recreation/T001</code>' in html
    assert "no longer" not in html


def test_comparison_digest_leaves_out_the_file_version():
    """Assessments saved before comparison.json had a schema_version recorded a digest without it; they stay current."""
    from reprocrowd.curation import canonical_sha256
    from reprocrowd import versions
    from reprocrowd.interpretation import _comparison_digest

    old = {"settings": {"rounding": "reported", "threshold": 5.0}, "summary": {"match": 1}, "rows": [], "output_errors": [], "output_warnings": []}
    cmp = versions.read("comparison", old)
    assert cmp.schema_version == "1.0"
    before_the_field = {k: v for k, v in cmp.model_dump(mode="json").items() if k not in ("basis", "schema_version")}  # what was hashed then
    assert _comparison_digest(cmp) == canonical_sha256(before_the_field)


def test_descriptive_only_interpretation_without_targets_or_report(client, tmp_path, monkeypatch):
    from test_descriptive import _add_fake_profiles as profiles, _create_track_a_fixture_pkg, _custom_profile, _spec_with_license

    profiles(monkeypatch)
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path)
    _spec_with_license(client, p)
    problem(client.post(p + "/interpretation:preview", json={}), 409, "report_missing")
    desc = client.put(p + "/descriptive", json={"profile": "desc-ok"})
    assert desc.status_code == 201, desc.text
    before = _sha(root / "descriptive.json")
    finding = desc.json()["descriptive"]["reported_analyses"][0]
    ev = {"source": "descriptive", "locator": finding["id"], "quote": finding["title"]}
    payload = {"overall_assessment": "methods_only", "executive_summary": "Only the methods were examined.",
               "scope_and_limitations": [{"topic": "Analysis", "impact": "undetermined", "summary": "Numerical result untested.",
                                          "evidence": [ev]}]}
    _custom_profile(monkeypatch, "methods", payload)
    for audience in ("readers", "authors", "reviewers"):
        request = {"audience": audience, "profile": "methods"}
        preview = client.post(p + "/interpretation:preview", json=request)
        assert preview.status_code == 200, preview.text
        text = preview.json()["prompt"]
        assert f"## For {audience} " in text and "For evidence.source choose only from descriptive, paper." in text
        assert "Preserve the paper's wording for associations" in text
        assert f'[{finding["id"]}] {finding["title"]}' in text
        assert "hospitalised ~ vaccinated + age_c + sex + ethnicity" not in text
        generated = client.put(p + "/interpretation", json=request)
        assert generated.is_success, generated.text
        saved = client.get(p + "/interpretation").json()
        assert not saved["stale"] and saved["interpretation"]["overall_assessment"] == "methods_only"
        assert saved["interpretation"]["scope_and_limitations"][0]["evidence"][0]["verbatim"]
        assert client.get(p + "/interpretation/prompt").json()["prompt"] == text
    assert _sha(root / "descriptive.json") == before
    assert not any((root / f).exists() for f in ("report.html", "comparison.json", "verdict.json", "results_schema.json"))
    _custom_profile(monkeypatch, "overclaim", payload | {"overall_assessment": "conclusions_supported"})
    problem(client.put(p + "/interpretation", json={"profile": "overclaim"}), 422, "llm_output_invalid")
    _custom_profile(monkeypatch, "no-finding", payload | {"scope_and_limitations": []})
    problem(client.put(p + "/interpretation", json={"profile": "no-finding"}), 422, "llm_output_invalid")
    note = payload["scope_and_limitations"][0]
    _custom_profile(monkeypatch, "unsupported", payload | {"scope_and_limitations": [note | {"impact": "negligible"}]})
    problem(client.put(p + "/interpretation", json={"profile": "unsupported"}), 422, "llm_output_invalid")
    ev["locator"] = "D999"
    _custom_profile(monkeypatch, "ghost", payload)
    problem(client.put(p + "/interpretation", json={"profile": "ghost"}), 422, "llm_output_invalid")
    assert client.delete(p + "/descriptive").status_code == 204
    assert client.get(p + "/interpretation").json()["stale"]
    assert client.delete(p + "/interpretation").status_code == 204


def test_verified_number_can_come_from_a_different_method(confined, pkg_a, tmp_path, monkeypatch):
    """Run an actual script. Its median equals the printed number, while the reported mean would be 4."""
    from test_descriptive import _add_jats, _custom_profile
    from test_original_code_e2e import cell
    from test_original_code_run import configure, run_job

    statement = "The mean response time was 2 seconds."
    ex = _add_jats(confined, f"/v1/packages/{pkg_a.id}", tmp_path / "time.jats.xml",
                   f"<sec><title>Results</title><p>{statement}</p></sec>")
    passage = {"extraction": ex, "id": "sec1.p1.s1"}
    result = {"type": "number", "description": "Mean response time in seconds", "expected": "2", "refs": [passage]}
    script = """from statistics import median
from pathlib import Path
value = median([1, 2, 9])
Path("res.csv").write_text(f"n\\n{value}\\n")
"""
    p, _ = configure(confined, pkg_a, tmp_path, {"a.py": script}, targets=[result], mappings=[cell()])
    assert run_job(confined, pkg_a, p, runs=2)["status"] == "succeeded"
    assert confined.put(p + "/report", json={}).status_code == 201
    citations = {"paper_evidence": [{"extraction": ex, "passage": passage["id"], "quote": statement}],
                 "code_evidence": [{"path": "inputs/proj/a.py", "line_start": 3, "line_end": 3, "quote": "median([1, 2, 9])"}]}
    difference = {"dimension": "test", "status": "differs", "paper_says": "Arithmetic mean", "code_does": "Median",
                  "note": "These are different summaries.", **citations}
    analysis = {"title": "Response time", "paper_description": statement, "found_in_code": True,
                "summary": "Different summaries of response time.", "dimensions": [difference], **citations}
    _custom_profile(monkeypatch, "different", {"reported_analyses": [analysis], "summary": analysis["summary"], "code_only": []})
    check = confined.put(p + "/descriptive", json={"profile": "different"})
    assert check.status_code == 201, check.text
    assert check.json()["descriptive"]["reported_analyses"][0]["status"] == "differs"
    for audience in ("readers", "authors", "reviewers"):
        prompt = confined.post(p + "/interpretation:preview", json={"audience": audience}).json()["prompt"]
        assert statement in prompt and "verdict=verified" in prompt
        assert "[D01] Response time | differs" in prompt and "Paper: Arithmetic mean | Code: Median" in prompt
        assert "Never ask people to inspect files" in prompt


def test_truncated_checks_keep_only_complete_citable_entries(tmp_path):
    from reprocrowd.interpretation import _evidence_errors
    from reprocrowd.interpretation_checks import _entries
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    rows = iter([("D01", "first\n[D99] embedded"), ("D02", "x" * 300), ("D03", "last")])
    text = _entries(Package("example", tmp_path), rows, 100)
    assert text.splitlines()[:2] == ["[D01] first [D99] embedded", "[D03] last"]
    assert "[truncated] 1 entries omitted" in text
    for locator in ("D99", "D02", "D01] first [D99"):
        e = EvidenceExcerpt(source="descriptive", locator=locator, quote="embedded")
        assert _evidence_errors("scope", [e], {"descriptive": text}, set())
