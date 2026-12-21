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


def _track_b_with_report(client, pkg, threshold: float = 5):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    r = client.put(p + "/report", json={"threshold": threshold})
    assert r.status_code in (200, 201), r.text
    return root, p


def test_opt_in_default_and_preconditions(client, pkg):
    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"

    # Before PUT /report, interpretation preview & run require a report first.
    problem(client.get(p + "/interpretation"), 404, "not_found")
    problem(client.post(p + "/interpretation:preview", json={}), 409, "report_missing")
    problem(client.put(p + "/interpretation", json={}), 409, "report_missing")

    # Default PUT /report stays strictly deterministic and opt-out of interpretation.
    r = client.put(p + "/report", json={})
    assert r.status_code == 201, r.text
    assert r.json()["interpretation"] is None and r.json()["interpretation_stale"] is False
    assert not (root / "interpretation.json").exists()
    html = (root / "report.html").read_text()
    assert "id=\"interpretive-assessment\"" not in html

    # Preview returns the grounded prompt without running an LLM or creating files.
    pv = client.post(p + "/interpretation:preview", json={"instructions": "Focus on T001."})
    assert pv.status_code == 200, pv.text
    data = pv.json()
    assert "[ex-paper-tei:sec3.p1.s1]" in data["prompt"]
    assert "**T001**" in data["prompt"]
    assert "Focus on T001." in data["prompt"]
    assert not (root / "interpretation.json").exists()


def test_track_b_interpretation_lifecycle_isolation_and_archive(client, pkg, tmp_path, monkeypatch):
    _add_fake_profiles(monkeypatch)
    root, p = _track_b_with_report(client, pkg, threshold=5)

    cmp_sha_before = _sha(root / "comparison.json")
    ev_sha_before = _sha(root / "evidence" / "execution.json")

    # Opt-in interpretive pass (first creation -> 201)
    r = client.put(p + "/interpretation", json={"instructions": "Check units."})
    assert r.status_code == 201 and r.headers["location"] == f"{p}/interpretation", r.text
    view = r.json()
    assert view["stale"] is False and view["stale_reason"] is None
    it = view["interpretation"]
    assert it["policy"] == it["basis"]["policy"] == "reprocrowd-interpretation/2"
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
    rep = client.put(p + "/report", json={"threshold": 5})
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
    rep2 = client.put(p + "/report", json={"threshold": 10})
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

    pv = confined.post(url + "/interpretation:preview", json={})
    assert pv.status_code == 200, pv.text
    assert "Track A verdict status:" in pv.json()["prompt"]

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

    br = confined.put(bp + "/interpretation", json={})
    assert br.status_code == 201, br.text
    bit = br.json()["interpretation"]
    assert bit["overall_assessment"] == "unassessable_blocked"
    assert bit["basis"]["comparison_content_sha256"] is None
    assert bit["basis"]["verdict_content_sha256"] is not None
    assert bit["claim_assessments"][0]["deterministic_statuses"] == {"T001": "unverifiable_blocked"}
    assert "Interpretive assessment</h2>" in (blocked_dir / "report.html").read_text()
    assert confined.get(bp + "/validation").json()["valid"] is True


def test_interpretation_cli_commands(client, pkg, monkeypatch):
    _track_b_with_report(client, pkg)

    def through_test_api(method, url, **kwargs):
        return client.request(method, url, json=kwargs.get("json"), params=kwargs.get("params"), headers=kwargs.get("headers"))

    monkeypatch.setattr(cli.httpx, "request", through_test_api)
    runner = CliRunner()

    pv = runner.invoke(cli.app, ["interpret", "preview", pkg])
    assert pv.exit_code == 0, pv.output
    assert "prompt" in json.loads(pv.stdout)

    run_res = runner.invoke(cli.app, ["interpret", "run", pkg])
    assert run_res.exit_code == 0, run_res.output
    assert json.loads(run_res.stdout)["stale"] is False

    show_human = runner.invoke(cli.app, ["interpret", "show", pkg])
    assert show_human.exit_code == 0, show_human.output
    assert "conclusions_supported_with_caveats" in show_human.stdout
    assert "False-assurance caveats:" in show_human.stdout

    show_json = runner.invoke(cli.app, ["interpret", "show", pkg, "--json"])
    assert show_json.exit_code == 0, show_json.output
    assert json.loads(show_json.stdout)["interpretation"]["policy"] == "reprocrowd-interpretation/2"

    prompt_res = runner.invoke(cli.app, ["interpret", "prompt", pkg])
    assert prompt_res.exit_code == 0, prompt_res.output
    saved = client.get(f"/v1/packages/{pkg}/interpretation/prompt").json()
    on_disk = (Path(client.get(f"/v1/packages/{pkg}").json()["path"]) / saved["path"]).read_text(encoding="utf-8")
    assert prompt_res.stdout.strip() == on_disk.strip()  # the prompt saved with the assessment's call, not a fresh preview

    rm_res = runner.invoke(cli.app, ["interpret", "rm", pkg])
    assert rm_res.exit_code == 0, rm_res.output
    assert runner.invoke(cli.app, ["interpret", "show", pkg]).exit_code == 1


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
    (root / "analysis.py").write_text("# Note: using ML rather than REML for AIC comparison\n" + modified)
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={"threshold": 5}).status_code == 201

    pv = client.post(p + "/interpretation:preview", json={}).json()["prompt"]
    assert "ML used instead of REML" in pv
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


def test_interpretation_placement_and_title_fallback(client, pkg, confined, pkg_a, tmp_path, monkeypatch):
    """The interpretive assessment follows the headline of both Track B and Track A reports, separate from the deterministic results, and the report title falls back cleanly."""
    from types import SimpleNamespace
    from reprocrowd.report import _report_title

    _add_fake_profiles(monkeypatch)

    # Title fallback order: manifest.title -> openalex -> extraction doc.title -> DOI -> non-generic name -> (untitled)
    def mk(title=None, name="package", doi=None):
        return SimpleNamespace(title=title, name=name, reprocrowd=SimpleNamespace(identifiers={"doi": doi} if doi else {}))

    assert _report_title(mk(title="Explicit Title"), {"title": "OA"}, {"ex": SimpleNamespace(title="Doc")}) == "Explicit Title"
    assert _report_title(mk(), {"title": "OpenAlex Title"}, {"ex": SimpleNamespace(title="Doc")}) == "OpenAlex Title"
    assert _report_title(mk(), {}, {"ex": SimpleNamespace(title="Extraction Title")}) == "Extraction Title"
    assert _report_title(mk(doi="10.1234/example"), {}, {}) == "DOI 10.1234/example"
    assert _report_title(mk(name="schenk-pkg"), {}, {}) == "schenk-pkg"
    assert _report_title(mk(name="package"), {}, {}) == "(untitled)"

    # Track B: the interpretive assessment follows the headline and comes ahead of the full results; so does its contents entry.
    root, p = _track_b_with_report(client, pkg, threshold=5)
    deterministic_b = (root / "report.html").read_text(encoding="utf-8")
    assert client.put(p + "/interpretation", json={}).status_code == 201
    html_b = (root / "report.html").read_text(encoding="utf-8")
    assert (html_b.index("</header>") < html_b.index('<section id="summary">') < html_b.index('id="interpretive-assessment"')
            < html_b.index('<section id="recreation">') < html_b.index('<section id="results">') < html_b.index('<section id="method"'))
    assert html_b.index('href="#summary"') < html_b.index('href="#interpretive-assessment"') < html_b.index('href="#recreation"') < html_b.index('href="#results"')

    def body(html: str, first: str) -> str:  # the deterministic sections, without the assessment, numbers, generation time and blank lines
        import re
        html = re.sub(r"<!--rc:interpretation[^>]*-->.*?<!--/rc:interpretation-->", "", html, flags=re.S)
        html = re.sub(r'<span class="num">\d+</span>|Generated [^<]*', "", html[html.index(first):html.index('<section id="provenance"')])
        return re.sub(r"\n\s*\n", "\n", html)  # blank lines are not content

    assert body(html_b, '<section id="summary">') == body(deterministic_b, '<section id="summary">')
    assert '<a href="#summary">Summary</a>' in html_b and '<a href="#recreation">Recreation</a>' in html_b

    # Track A: the interpretive assessment follows the verdict and comes ahead of the results and the code.
    from test_original_code_e2e import configure, run_job, target
    from test_original_code_stage1 import mapping

    url, _ = configure(
        confined,
        pkg_a,
        tmp_path,
        {"a.py": "from pathlib import Path\nPath('res.csv').write_text('n\\n1.23\\n')\n"},
        targets=[target("1.23")],
        mappings=[mapping("T001", artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
    )
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert confined.put(url + "/report", json={}).status_code == 201
    kept = [f for f in ("verdict.json", "provisional.json", "comparison.json", "evidence/execution.json") if pkg_a.path(f).is_file()]
    hashes = {f: _sha(pkg_a.path(f)) for f in kept}
    assert confined.put(url + "/interpretation", json={}).status_code == 201
    assert "verdict.json" in kept and {f: _sha(pkg_a.path(f)) for f in kept} == hashes
    html_a = pkg_a.path("report.html").read_text(encoding="utf-8")
    assert (
        html_a.index("</header>")
        < html_a.index('<section id="summary">')
        < html_a.index('id="interpretive-assessment"')
        < html_a.index('<section id="computational">')
        < html_a.index('<section id="targets">')
        < html_a.index('<section id="code"')
    )
    assert html_a.index('href="#summary"') < html_a.index('href="#interpretive-assessment"') < html_a.index('href="#computational"') < html_a.index('href="#targets"')
    assert '<a href="#summary">Summary</a>' in html_a and '<a href="#computational">Computational reproducibility</a>' in html_a
    assert f'href="llm-calls/{json.loads(pkg_a.path("interpretation.json").read_text())["provenance"]["llm_call_id"]}/prompt.txt"' in html_a


def test_evidence_change_makes_it_stale_and_served_report_drops_it(client, pkg, monkeypatch):
    """The basis covers the evidence the model was sent: a script edit that changes nothing else still makes the assessment stale."""
    root, p = _track_b_with_report(client, pkg)
    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.get(p + "/interpretation").json()["stale"] is False  # writing interpretation.json doesn't change its own basis
    assert "Opt-in · LLM-assisted" in client.get(p + "/report").text
    (root / "analysis.py").write_text((root / "analysis.py").read_text() + "\n# a comment the model would now see\n")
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
    assert "paraphrased" in (root / "report.html").read_text()


def test_unreadable_interpretation_is_reported_and_removable(client, pkg):
    root, p = _track_b_with_report(client, pkg)
    assert client.put(p + "/interpretation", json={}).status_code == 201
    (root / "interpretation.json").write_text("{")
    problem(client.get(p + "/interpretation"), 409, "interpretation_invalid")
    assert "Opt-in · LLM-assisted" not in client.get(p + "/report").text
    assert client.delete(p + "/interpretation").status_code == 204
    problem(client.get(p + "/interpretation"), 404, "not_found")


def test_prompt_budgets_hold_at_the_edges():
    from reprocrowd.grounding import truncate_head_tail

    for budget in (0, 10, 50, 120, 1_000):
        for n in (0, 49, 51, 1_000, 100_000):
            out = truncate_head_tail("x" * n, budget)
            assert len(out) <= max(budget, 0) or n <= budget, (budget, n, len(out))
    assert truncate_head_tail("a" * 600 + "b" * 600, 300).startswith("a") and truncate_head_tail("a" * 600 + "b" * 600, 300).endswith("b")


def test_publication_paths_refuse_an_assessment_that_is_not_current(client, pkg, monkeypatch):
    """Removal takes the archive that holds the assessment with it; a stale one blocks the download; the files route serves the
    guarded report; a change the context can't see (an input's bytes) still hides it through the deterministic report."""
    from test_api import FIXTURES

    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    r = client.post(p + "/inputs", json={"path": str(FIXTURES / "data.csv")})
    assert r.status_code == 201, r.text
    data = root / r.json()[0]["path"]
    (root / "analysis.py").write_text(SCRIPT)
    assert wait(client, pkg, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(p + "/report", json={}).status_code == 201
    assert client.put(p + "/interpretation", json={}).status_code == 201
    assert client.put(p + "/archive").status_code == 201 and client.get(p + "/archive").status_code == 200

    data.write_text(data.read_text() + "\n")  # same path and listing, other bytes: the report is out of date
    got = client.get(p + "/interpretation").json()
    assert got["stale"] is True and "deterministic report is out of date" in got["stale_reason"]
    for html in (client.get(p + "/report").text, client.get(p + "/files/report.html").text):
        assert "Opt-in · LLM-assisted" not in html
    problem(client.get(p + "/archive"), 409, "report_stale")

    assert client.delete(p + "/interpretation").status_code == 204
    problem(client.get(p + "/archive"), 409, "report_stale")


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


def test_cited_line_ranges_are_checked_line_by_line():
    from reprocrowd.interpretation import _evidence_errors
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    parts = {"run_log": "L1: a\nL3: c", "script": "\n".join(f"L{i}: x" for i in range(1, 400))}
    gap = _evidence_errors("e", [EvidenceExcerpt(source="run_log", locator="run.log:L1-L3", quote="a")], parts, set())
    assert gap and "L2" in gap[0]
    long = _evidence_errors("e", [EvidenceExcerpt(source="script", locator="analysis.py:L1-L399", quote="x")], parts, set())
    assert long and "more than 200" in long[0]
    huge = _evidence_errors("e", [EvidenceExcerpt(source="script", locator="L1-L999999999999999999999", quote="x")], parts, set())
    assert huge and "more than 200" in huge[0]  # counted, not expanded
    assert not _evidence_errors("e", [EvidenceExcerpt(source="script", locator="analysis.py:L5-L9", quote="x")], parts, set())


def test_shortened_quotes_preserve_order_and_do_not_reuse_text():
    from reprocrowd.grounding import is_verbatim

    text = "Treatment group outperformed control group"
    assert not is_verbatim("Control group … outperformed … treatment group", text)
    assert not is_verbatim("Treatment group … treatment group", text)
    assert not is_verbatim("Treatment group … group outperformed", text)
    assert is_verbatim("Treatment   GROUP ... control group", text)
    assert is_verbatim("Treatment group … treatment group", text + " and another treatment group")
    assert is_verbatim("pre-test … “follow-up”", 'Pre–test and "follow-up"')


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


def test_evidence_quote_cannot_bridge_a_context_cut_or_separate_blocks(client, pkg, monkeypatch):
    from reprocrowd import interpretation, report
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    root, _ = _track_b_with_report(client, pkg)
    package = Package(pkg, root)
    cmp, _ = report.recorded(package)
    monkeypatch.setattr(interpretation, "_CONTEXT_BUDGET", 40_000)
    monkeypatch.setattr(report, "_report_title", lambda *args: "a" * 80_000 + "\nSurviving suffix")
    text, _, parts = interpretation.build_context(package, cmp, None)
    assert "characters of context omitted" in text and "Surviving suffix" in text
    left = parts["evidence"].splitlines()[0][-10:]
    assert left == "a" * 10
    items = [EvidenceExcerpt(source="evidence", locator="metadata", quote=left + sep + "Surviving suffix")
             for sep in (" ", " … ")]
    assert [e.verbatim for e in interpretation._cite(package, items, parts)] == [False, True]
    # The metadata and execution evidence share a source but have other sections between them.
    track = next(line for line in parts["evidence"].splitlines() if line.startswith("- Track:"))
    items = [EvidenceExcerpt(source="evidence", locator="run", quote=track + sep + "- Run: {")
             for sep in (" ", " … ")]
    assert [e.verbatim for e in interpretation._cite(package, items, parts)] == [False, True]


def test_locator_filter_preserves_adjacent_lines_and_separates_skipped_ones():
    from reprocrowd.grounding import is_verbatim
    from reprocrowd.interpretation import _cited_entry
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    item = EvidenceExcerpt(source="script", locator="L1-L2", quote="first line L2: second line")
    assert is_verbatim(item.quote, _cited_entry(item, "L1: first line\nL2: second line"))
    assert not is_verbatim(item.quote, _cited_entry(item, "L1: first line\n[…]\nL2: second line"))


def test_citation_preserves_gap_before_surviving_target_header(client, pkg, monkeypatch):
    from reprocrowd import interpretation, report
    from reprocrowd.package import Package
    from reprocrowd.schemas.interpretation import EvidenceExcerpt

    root, _ = _track_b_with_report(client, pkg)
    package = Package(pkg, root)
    cmp, _ = report.recorded(package)
    # Track A verdict fields between these comparison fields are not part of the cited source.
    first, second = "- **T001** first result", "- **T002** second result"
    rows = first + " | verdict_reason='other evidence'\n" + second
    fields = [("T001", "target", 0, len(first)), ("T001", "verdict", len(first) + 3, rows.index("\n")),
              ("T002", "target", rows.index("\n") + 1, len(rows))]
    monkeypatch.setattr(interpretation, "_format_target_rows", lambda *args: (rows, fields))
    _, _, parts = interpretation.build_context(package, cmp, None)
    items = [EvidenceExcerpt(source="comparison", locator="T001, T002", quote="first result" + sep + second)
             for sep in (" ", " … ")]
    assert [e.verbatim for e in interpretation._cite(package, items, parts)] == [False, True]


def test_report_links_the_prompt_saved_with_its_own_assessment(client, pkg, monkeypatch):
    """"View prompt used" opens the prompt of the assessment's own call (custom instructions included), never another or a fresh preview;
    a missing or edited prompt shows as unavailable; the shareable ZIP holds neither the prompt nor the assessment; deterministic files stay."""
    root, p = _track_b_with_report(client, pkg, threshold=5)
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
    assert client.put(p + "/report", json={"threshold": 5}).status_code == 200  # records the comparison again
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


def test_comparison_digest_leaves_out_the_file_version():
    """Assessments saved before comparison.json had a schema_version recorded a digest without it; they stay current."""
    from reprocrowd.curation import canonical_sha256
    from reprocrowd.interpretation import _comparison_digest
    from reprocrowd.schemas.comparison import Comparison, CompareSettings

    old = {"settings": CompareSettings().model_dump(mode="json"), "summary": {"match": 1}, "rows": [], "output_errors": [], "output_warnings": []}
    cmp = Comparison.model_validate(old)
    assert cmp.schema_version == "1.0"
    before_the_field = {k: v for k, v in cmp.model_dump(mode="json").items() if k not in ("basis", "schema_version")}  # what was hashed then
    assert _comparison_digest(cmp) == canonical_sha256(before_the_field)
