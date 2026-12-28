"""Tests for the opt-in Track A descriptive reproducibility check (descriptive.json)."""
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest
from markupsafe import escape
from pydantic import ValidationError
from typer.testing import CliRunner

from reprocrowd import cli, descriptive, report, zenodo
from reprocrowd.config import LlmProfile, settings
from reprocrowd.errors import ApiError
from reprocrowd.package import Package
from reprocrowd.schemas import schema_path
from reprocrowd.schemas.descriptive import Descriptive, DescriptiveCoverage
from test_api import problem
from test_jobs import wait
from test_original_code_e2e import confined, one, pkg_a  # noqa: F401
from test_run import package_with_targets

FAKE_LLM = str(Path(__file__).parent / "fake_llm.py")
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "descriptive"


@pytest.mark.parametrize("paper_complete", [True, False])
@pytest.mark.parametrize("omitted", [None, [], [{"path": "extra.R", "reason": "budget"}]])
def test_coverage_flag_agrees_in_exported_schema_and_python(paper_complete, omitted):
    from jsonschema import Draft202012Validator

    from reprocrowd.schemas import json_schema
    from reprocrowd.schemas.descriptive import DescriptiveCoverage

    defs = json_schema("descriptive")["$defs"]
    validator = Draft202012Validator({"$defs": defs, "$ref": "#/$defs/DescriptiveCoverage"})
    coverage = {"paper_complete": paper_complete, "complete": paper_complete and not omitted}
    if omitted is not None:
        coverage["omitted"] = omitted
    validator.validate(coverage)
    DescriptiveCoverage.model_validate(coverage)
    coverage["complete"] = not coverage["complete"]
    assert not validator.is_valid(coverage)
    with pytest.raises(ValidationError, match="complete must be"):
        DescriptiveCoverage.model_validate(coverage)


def _add_fake_profiles(monkeypatch):
    for mode in ("ok", "badschema", "badref", "badpath", "badline", "nonverbatim", "leakline", "crossfile", "structured"):
        prof = LlmProfile(
            argv=[sys.executable, FAKE_LLM, mode, "--model", "{model}", "--effort", "{effort}"],
            model=f"fake-{mode}",
            effort="low",
            timeout_s=30,
            output="claude-json" if mode == "structured" else "text",
            json_schema_argv=["--json-schema", "{schema}"] if mode == "structured" else [],
        )
        monkeypatch.setitem(settings().llm_profiles, f"desc-{mode}", prof)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _add_paper(client, p: str):
    ft = client.post(p + "/fulltexts", json={"path": str(FIXTURE_DIR / "paper.jats.xml")})
    assert ft.status_code == 201, ft.text
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text
    return ex.json()["name"]


def _or_target(extraction: str = "ex-paper-jats"):
    return {"type": "number", "description": "Adjusted OR", "expected": "0.42", "refs": [{"extraction": extraction, "id": "sec3.p1.s1"}]}


def _create_track_a_fixture_pkg(client, tmp_path: Path, name: str = "desc-pkg", *, add_script: bool = True, add_paper: bool = True):
    folder = tmp_path / name
    r = client.post("/v1/packages", json={"path": str(folder), "track": "original_code"})
    assert r.status_code == 201, r.text
    pkg_id = r.json()["id"]
    p = f"/v1/packages/{pkg_id}"
    if add_paper:
        _add_paper(client, p)
    if add_script:
        inp = client.post(p + "/inputs", json={"path": str(FIXTURE_DIR / "analysis.R"), "role": "code"})
        assert inp.status_code == 201, inp.text
    return pkg_id, folder, p


def _spec_with_license(client, p: str, redistribution_allowed: str = "yes", entrypoints: list[dict] | None = None):
    spec = {
        "source_bundle": {
            "license_info": {
                "declared_license": "MIT" if redistribution_allowed == "yes" else None,
                "redistribution_allowed": redistribution_allowed,
            }
        },
        "entrypoints": entrypoints or [],
        "mappings": [],
        "blockers": [],
    }
    r = client.put(p + "/original-code", json=spec)
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_track_b_refused_and_missing_inputs_refused(client, pkg, tmp_path):
    # Track B returns 409 track_mismatch on every descriptive endpoint.
    package_with_targets(client, pkg)
    pb = f"/v1/packages/{pkg}"
    problem(client.get(pb + "/descriptive"), 409, "track_mismatch")
    problem(client.post(pb + "/descriptive:preview", json={}), 409, "track_mismatch")
    problem(client.put(pb + "/descriptive", json={}), 409, "track_mismatch")
    problem(client.delete(pb + "/descriptive"), 409, "track_mismatch")

    # Track A without scripts -> 409 descriptive_inputs_missing
    _, _, p_no_code = _create_track_a_fixture_pkg(client, tmp_path, "no-code", add_script=False, add_paper=True)
    problem(client.post(p_no_code + "/descriptive:preview", json={}), 409, "descriptive_inputs_missing")
    problem(client.put(p_no_code + "/descriptive", json={}), 409, "descriptive_inputs_missing")

    # Track A without paper -> 409 descriptive_inputs_missing
    _, _, p_no_paper = _create_track_a_fixture_pkg(client, tmp_path, "no-paper", add_script=True, add_paper=False)
    problem(client.post(p_no_paper + "/descriptive:preview", json={}), 409, "descriptive_inputs_missing")
    problem(client.put(p_no_paper + "/descriptive", json={}), 409, "descriptive_inputs_missing")


def test_pre_report_never_run_track_a_and_later_report(client, tmp_path, monkeypatch):
    """PUT /descriptive works on a never-run Track A package without original_code.json or report.html,
    and a subsequent PUT /report automatically embeds it."""
    _add_fake_profiles(monkeypatch)
    pkg_id, root, p = _create_track_a_fixture_pkg(client, tmp_path, "never-run")

    # Absent before running
    problem(client.get(p + "/descriptive"), 404, "not_found")

    # Preview works with no report, no run, no original_code.json
    pv = client.post(p + "/descriptive:preview", json={"instructions": "Check covariates carefully."})
    assert pv.status_code == 200, pv.text
    prompt = pv.json()["prompt"]
    assert "### Script: inputs/analysis.R" in prompt
    assert "hospitalised ~ vaccinated + age_c + sex + ethnicity" in prompt
    assert "Check covariates carefully." in prompt
    assert "Inventory the paper before matching code" in prompt
    assert "An unstated detail alone never creates uncertainty" in prompt
    assert "interpretive assessment" not in prompt.lower()
    assert not (root / "descriptive.json").exists()

    # PUT /descriptive succeeds (201), in_report is False, quotes withheld (no original_code.json -> unknown licence)
    r = client.put(p + "/descriptive", json={"profile": "desc-ok"})
    assert r.status_code == 201 and r.headers["location"] == f"{p}/descriptive", r.text
    view = r.json()
    assert view["stale"] is False and view["stale_reason"] is None and view["in_report"] is False
    d = view["descriptive"]
    assert d["policy"] == d["basis"]["policy"] == "reprocrowd-descriptive/6"
    for legacy in ({}, {"policy": "reprocrowd-descriptive/1"}):
        raw = d.copy()
        raw.pop("policy")
        raw["basis"] = {k: v for k, v in d["basis"].items() if k != "policy"}
        raw.update(legacy)
        old = descriptive.Descriptive.model_validate(raw)
        assert old.policy == old.basis.policy == "reprocrowd-descriptive/1"
        stale, reason = descriptive.staleness(Package(pkg_id, root), old)
        assert stale and "policy changed" in reason
    for mismatch in ({"policy": old.policy}, {"basis": old.basis}):
        with pytest.raises(ValueError, match="policy must match basis.policy"):
            descriptive.Descriptive.model_validate(d | mismatch)
    assert d["taxonomy"] == "cummins-elson-devito-2026"
    assert d["basis"]["code_quotes"] == "withheld"
    assert d["coverage"]["complete"] is True
    assert d["counts"] == {"consistent": 0, "differs": 1, "not_found_in_code": 1, "unclear": 0}
    assert [a["id"] for a in d["reported_analyses"]] == ["D01", "D02"]
    assert d["reported_analyses"][0]["status"] == "differs"
    assert d["reported_analyses"][0]["differing_dimensions"] == ["variable", "inference"]
    from reprocrowd.schemas.descriptive import ReportedAnalysis
    from pydantic import ValidationError
    from reprocrowd.schemas.descriptive import DimensionCheck
    dim = next(v for v in d["reported_analyses"][0]["dimensions"] if v["status"] == "differs")
    for edits in ({"paper_evidence": []}, {"code_evidence": []}, {"status": "unclear", "paper_evidence": []}):
        with pytest.raises(ValidationError, match="must cite"):
            DimensionCheck.model_validate(dim | edits)
    for edits in ({"status": "consistent"}, {"differing_dimensions": []}):
        with pytest.raises(ValidationError, match="disagree"):
            ReportedAnalysis.model_validate(d["reported_analyses"][0] | edits)
    assert d["reported_analyses"][1]["status"] == "not_found_in_code"
    assert [c["id"] for c in d["code_only"]] == ["C01"]
    # Verbatim checked, quote withheld because licence is unknown
    c_ev = d["reported_analyses"][0]["code_evidence"][0]
    assert c_ev["verbatim"] is True and c_ev["quote"] is None and c_ev["sha256"].startswith("sha256:")

    # Saving original_code.json with a blocker (licence still unknown) does NOT make descriptive.json stale!
    assert client.post(p + "/targets", json=_or_target()).status_code == 201
    _spec_with_license(client, p, redistribution_allowed="unknown")
    r_spec = client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"redistribution_allowed": "unknown"}},
        "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}],
        "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Patient cohort cannot be shared", "target_ids": ["T001"]}],
    })
    assert r_spec.status_code in (200, 201), r_spec.text

    # Still current after saving original_code.json!
    g = client.get(p + "/descriptive")
    assert g.status_code == 200 and g.json()["stale"] is False and g.json()["in_report"] is False

    # Now create the blocked report: it picks up descriptive.json automatically!
    rep = client.put(p + "/report", json={})
    assert rep.status_code == 201, rep.text
    assert rep.json()["descriptive"] == "descriptive.json" and rep.json()["descriptive_stale"] is False
    g2 = client.get(p + "/descriptive").json()
    assert g2["stale"] is False and g2["in_report"] is True
    html = (root / "report.html").read_text()
    assert 'id="descriptive-reproducibility"' in html
    assert 'href="https://doi.org/10.31222/osf.io/5439n_v1">Cummins, Elson &amp; DeVito (2026)' in html
    assert 'href="https://github.com/JamieCummins/codebot">CodeBot' in html
    assert "Additional observations from the scripts" in html
    assert "do not affect the assessment of reported analyses" in html
    assert "dc-code_only" not in html
    assert "leaves a stated claim unresolved" in html
    assert "quote withheld (licence)" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    # Long multi-paragraph / bulleted summary (>500 chars) is preserved intact and rendered as list HTML.
    assert len(d["summary"]) > 500
    assert '<p class="listhead">Key findings</p>\n<ul><li>Region covariate is omitted from the model formula.</li>' in html
    assert client.get(p + "/validation").json()["valid"] is True


def test_quote_withholding_and_freetext_redaction_and_license_change(client, tmp_path, monkeypatch):
    """Quotes are stored only when redistribution_allowed == 'yes'; otherwise withheld and >=30-char script lines
    copied into prose are redacted. Changing licence between yes and non-yes invalidates descriptive.json."""
    _add_fake_profiles(monkeypatch)
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, "quote-policy")
    # Add target + blocked spec so we can render report.html and archive
    assert client.post(p + "/targets", json=_or_target()).status_code == 201
    client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"redistribution_allowed": "restricted"}},
        "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}],
        "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Private", "target_ids": ["T001"]}],
    })
    assert client.put(p + "/report", json={}).status_code == 201

    # Run with leakline mode while redistribution_allowed == "restricted": leaked >=30-char script line must be redacted!
    r = client.put(p + "/descriptive", json={"profile": "desc-leakline"})
    assert r.status_code == 201, r.text
    d = r.json()["descriptive"]
    assert d["basis"]["code_quotes"] == "withheld"
    assert "[code not shown]" in d["summary"]
    assert "[code not shown]" in d["reported_analyses"][0]["dimensions"][0]["code_does"]
    # Ensure the leaked script line is in neither descriptive.json nor report.html
    first_long = next(line.strip() for line in (FIXTURE_DIR / "analysis.R").read_text().splitlines() if len(" ".join(line.split())) >= 30)
    assert first_long not in (root / "descriptive.json").read_text()
    assert first_long not in (root / "report.html").read_text()
    # Every stored code quote is null
    assert all(ev["quote"] is None for a in d["reported_analyses"] for ev in a["code_evidence"])

    # Switch licence to "yes": existing withheld descriptive.json becomes stale -> regenerate includes quotes!
    client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"declared_license": "MIT", "redistribution_allowed": "yes"}},
        "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}],
        "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Private", "target_ids": ["T001"]}],
    })
    assert client.get(p + "/descriptive").json()["stale"] is True
    assert client.put(p + "/report", json={}).status_code == 200  # refreshes report for new original_code.json
    r2 = client.put(p + "/descriptive", json={"profile": "desc-ok"})
    assert r2.status_code == 200, r2.text
    d2 = r2.json()["descriptive"]
    assert d2["basis"]["code_quotes"] == "included"
    assert d2["reported_analyses"][0]["code_evidence"][0]["quote"] is not None
    assert "quote withheld (licence)" not in (root / "report.html").read_text()

    # Tighten licence back to "no": descriptive.json becomes stale, report strips it on serve, archive refuses!
    client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"redistribution_allowed": "no"}},
        "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}],
        "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Private", "target_ids": ["T001"]}],
    })
    assert client.put(p + "/report", json={}).status_code == 200
    assert client.get(p + "/descriptive").json()["stale"] is True
    assert "Descriptive reproducibility · out of date" in client.get(p + "/report").text
    problem(client.put(p + "/archive", json={}), 409, "report_stale")


def test_full_track_a_run_coexistence_with_interpretation_and_isolation(pkg_a, tmp_path, monkeypatch, confined):  # noqa: F811
    """Descriptive check coexists with interpretation.json, survives re-runs / report regeneration / entrypoint
    reordering, and never modifies comparison.json, verdict.json, or interpretation.json."""
    _add_fake_profiles(monkeypatch)
    p = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    root = pkg_a.root
    client = confined
    _add_paper(client, p)
    # Add a second script via API so we can test entrypoint reordering and used-toggle staleness
    extra = tmp_path / "helper.py"
    extra.write_text("# Helper script\nx = 1 + 1\n")
    inp_extra = client.post(p + "/inputs", json={"path": str(extra), "role": "code"})
    assert inp_extra.status_code == 201, inp_extra.text
    extra_name = inp_extra.json()[0]["name"]
    assert client.put(p + "/report", json={}).status_code == 201

    # Generate both interpretation and descriptive check
    assert client.put(p + "/interpretation", json={}).status_code == 201
    cmp_sha = _sha(root / "comparison.json")
    ver_sha = _sha(root / "verdict.json")
    int_sha = _sha(root / "interpretation.json")

    r_desc = client.put(p + "/descriptive", json={"profile": "desc-structured"})
    assert r_desc.status_code == 201 and r_desc.json()["in_report"] is True, r_desc.text
    assert r_desc.json()["descriptive"]["provenance"]["profile"] == "desc-structured"
    assert r_desc.json()["descriptive"]["provenance"]["model_used"] == "fake-1-2026"
    assert "fake-1-2026 (requested fake-structured)" in (root / "report.html").read_text()
    v = r_desc.json()["descriptive"]["provenance"]["vetting"]
    assert (v["requested"], v["reported"], v["mismatch"], v["status"]) == ("fake-structured", "fake-1-2026", True, "unknown")
    assert ("no comparable benchmark available"
            in (root / "report.html").read_text())

    # Deterministic files + interpretation.json are byte-identical!
    assert _sha(root / "comparison.json") == cmp_sha
    assert _sha(root / "verdict.json") == ver_sha
    assert _sha(root / "interpretation.json") == int_sha

    # An interpretation from before the methods check must not imply it covers both.
    html = (root / "report.html").read_text()
    assert report.shown_interpretation(html) is None
    assert client.get(p + "/interpretation").json()["stale"]
    assert report.shown_descriptive(html) is not None

    # Regenerating and deleting interpretation.json MUST preserve the descriptive section in report.html!
    for audience in ("readers", "reviewers", "authors"):
        prompt = client.post(p + "/interpretation:preview", json={"audience": audience}).json()["prompt"]
        assert f"## For {audience} " in prompt and "[D01]" in prompt and "verdict=unverifiable_blocked" in prompt
    assert client.put(p + "/interpretation", json={}).status_code == 200
    assert report.shown_interpretation((root / "report.html").read_text()) is not None
    assert not client.get(p + "/interpretation").json()["stale"]
    assert report.shown_descriptive((root / "report.html").read_text()) == r_desc.json()["descriptive"]["provenance"]["llm_call_id"]
    assert client.delete(p + "/interpretation").status_code == 204
    assert report.shown_interpretation((root / "report.html").read_text()) is None
    assert report.shown_descriptive((root / "report.html").read_text()) == r_desc.json()["descriptive"]["provenance"]["llm_call_id"]

    # Reordering entrypoints in original_code.json does NOT invalidate descriptive.json (order-independent code_sha256).
    spec = client.get(p + "/original-code").json()
    extra_rel = inp_extra.json()[0]["path"]
    spec["entrypoints"].append({"id": "E02", "path": extra_rel, "runner": "python_script"})
    assert client.put(p + "/original-code", json=spec).status_code == 200
    spec["entrypoints"] = list(reversed(spec["entrypoints"]))
    assert client.put(p + "/original-code", json=spec).status_code == 200
    assert client.get(p + "/descriptive").json()["stale"] is False

    # Re-running the Track A code and regenerating the report leaves descriptive.json CURRENT!
    assert wait(client, pkg_a.id, client.post(p + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.get(p + "/descriptive").json()["stale"] is False
    rep2 = client.put(p + "/report", json={})
    assert rep2.status_code == 200 and rep2.json()["descriptive"] == "descriptive.json" and rep2.json()["descriptive_stale"] is False
    assert client.get(p + "/descriptive").json()["in_report"] is True

    # The shareable archive keeps the current descriptive.json and its report section, labelled advisory, without the paper's
    # words: each paper citation keeps its passage, its quote is null; the working copies keep the quotes (CC-BY-4.0 in licenses.json).
    arc = client.put(p + "/archive", json={})
    assert arc.status_code == 201, arc.text
    working = json.loads((root / "descriptive.json").read_text())
    with zipfile.ZipFile(root / arc.json()["path"]) as z:
        shared = json.loads(z.read("descriptive.json"))
        html = z.read("report.html").decode()
        assert schema_path("descriptive") in z.namelist()
    quotes = lambda d: [q for a in d["reported_analyses"] for q in a["paper_evidence"] + [q for dc in a["dimensions"] for q in dc["paper_evidence"]]]  # noqa: E731
    assert quotes(working) and all(q["quote"] for q in quotes(working))
    assert [(q["extraction"], q["passage"]) for q in quotes(shared)] == [(q["extraction"], q["passage"]) for q in quotes(working)]
    assert all(q.get("quote") is None for q in quotes(shared))  # left out
    assert shared["counts"] == working["counts"] and shared["reported_analyses"][0]["code_evidence"] == working["reported_analyses"][0]["code_evidence"]
    assert 'id="descriptive-reproducibility"' in html and "quote left out of the shareable copy" in html
    assert not any(str(escape(q["quote"])) in html for q in quotes(working))
    # every passage link in the ZIP's report points at a passage that report lists
    assert set(re.findall(r'href="#(passage-[^"]+)"', html)) <= set(re.findall(r'id="(passage-[^"]+)"', html))
    # only the ZIP's copy may leave quotes out: the same file as the working copy is invalid
    (root / "descriptive.json").write_text(json.dumps(shared))
    with pytest.raises(ValueError, match="no quote"):
        descriptive.load(pkg_a)
    (root / "descriptive.json").write_text(json.dumps(working))
    working_lic = json.loads((root / "licenses.json").read_text())
    assert "opt-in assessments" in working_lic["rules"]["quotes"]
    desc_lic = next(f for f in working_lic["files"] if f["path"] == "descriptive.json")
    assert desc_lic["kind"] == "report" and desc_lic["rights"] == "ours" and desc_lic["license"] == "CC-BY-4.0"
    assert "authors' scripts" in desc_lic["note"]

    # Toggling an input script's `used` flag makes descriptive.json stale; restoring it makes it current again
    assert client.patch(f"{p}/inputs/{extra_name}", json={"used": False}).status_code == 200
    assert client.get(p + "/descriptive").json()["stale"] is True
    assert client.patch(f"{p}/inputs/{extra_name}", json={"used": True}).status_code == 200
    assert client.get(p + "/descriptive").json()["stale"] is False

    # Replacing descriptive.json after archiving makes GET /archive refuse archive_stale
    assert client.put(p + "/descriptive", json={"profile": "desc-ok"}).status_code == 200
    problem(client.get(p + "/archive"), 409, "archive_stale")

    # Deleting descriptive.json removes it, strips report.html, and leaves deterministic files untouched
    cmp_sha2, ver_sha2 = _sha(root / "comparison.json"), _sha(root / "verdict.json")
    assert client.delete(p + "/descriptive").status_code == 204
    assert not (root / "descriptive.json").exists()
    assert report.shown_descriptive((root / "report.html").read_text()) is None
    assert _sha(root / "comparison.json") == cmp_sha2
    assert _sha(root / "verdict.json") == ver_sha2
    problem(client.get(p + "/descriptive"), 404, "not_found")


def test_grounding_errors_crossfile_and_nonverbatim(client, tmp_path, monkeypatch):
    _add_fake_profiles(monkeypatch)
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, "grounding")
    # Add a second script for the crossfile test
    second = tmp_path / "other.R"
    second.write_text("# Totally different script\ny <- mean(c(1, 2, 3))\n")
    assert client.post(p + "/inputs", json={"path": str(second), "role": "code"}).status_code == 201

    err = problem(client.put(p + "/descriptive", json={"profile": "desc-badschema"}), 422, "llm_output_invalid")
    assert err["stage"] == "schema"
    assert not (root / "descriptive.json").exists()

    # Never move a citation across files, or treat a failed match as a missing analysis.
    for mode in ("badref", "badpath", "badline", "crossfile"):
        r = client.put(p + "/descriptive", json={"profile": f"desc-{mode}"})
        assert r.status_code in (200, 201), r.text
        d = r.json()["descriptive"]
        partial, missing = d["reported_analyses"]
        assert missing["title"] == "Unimplemented secondary check"
        assert partial["evidence_unverified"] and partial["status"] == "differs"
        assert partial["differing_dimensions"] == (["inference"] if mode == "crossfile" else ["variable", "inference"])
        assert not partial["paper_evidence" if mode == "badref" else "code_evidence"]
        assert d["coverage"]["dropped"] and not d["coverage"]["complete"]
        assert not d["data_corrections"]

    assert client.post(p + "/targets", json=_or_target()).status_code == 201
    client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"declared_license": "MIT", "redistribution_allowed": "yes"}},
        "entrypoints": [], "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Private", "target_ids": ["T001"]}],
    })
    assert client.put(p + "/report", json={}).status_code == 201
    r_nv = client.put(p + "/descriptive", json={"profile": "desc-nonverbatim"})
    assert r_nv.status_code == 200, r_nv.text
    d_nv = r_nv.json()["descriptive"]
    assert d_nv["coverage"]["dropped"] and len(d_nv["reported_analyses"]) == 2
    assert not d_nv["reported_analyses"][0]["paper_evidence"][0]["verbatim"]
    html = (root / "report.html").read_text()
    assert "Incomplete evidence" in html
    assert "completely_invented_code_call" not in html
    assert "Completely paraphrased" in html and "paraphrased</i>" in html
    assert "Analysis-level evidence unverified" in html


def test_staleness_damaged_file_revision_race_and_zenodo_gate(pkg_a, tmp_path, monkeypatch, confined):  # noqa: F811
    _add_fake_profiles(monkeypatch)
    p = one(confined, pkg_a, tmp_path, 1.23, "1.23")
    root = pkg_a.root
    client = confined
    _add_paper(client, p)
    assert client.put(p + "/report", json={}).status_code == 201
    assert client.put(p + "/descriptive", json={"profile": "desc-ok"}).status_code == 201

    # 1. Editing an author script makes descriptive.json stale; in_report becomes False; served report withdraws it; archive refuses.
    script_path = next((root / "inputs").rglob("*.py"))
    orig_bytes = script_path.read_bytes()
    script_path.write_text(script_path.read_text() + "\n# edited\n")
    g = client.get(p + "/descriptive").json()
    assert g["stale"] is True and g["in_report"] is False and "author scripts" in (g["stale_reason"] or "")
    assert "Descriptive reproducibility · withdrawn" in client.get(p + "/report").text
    assert "Descriptive reproducibility · withdrawn" in client.get(p + "/files/report.html").text
    problem(client.put(p + "/archive", json={}), 409, "run_stale")  # the edited script didn't run

    # Restore script -> current again
    script_path.write_bytes(orig_bytes)
    assert client.get(p + "/descriptive").json()["stale"] is False

    # 2. Damaged descriptive.json returns 409 descriptive_invalid, does NOT invalidate verdict.json, and can be deleted.
    (root / "descriptive.json").write_text("{corrupt")
    problem(client.get(p + "/descriptive"), 409, "descriptive_invalid")
    v = client.get(p + "/verdict")
    assert v.status_code == 200 and v.json()["package_status"] != "stale_or_invalid"
    assert client.delete(p + "/descriptive").status_code == 204

    # 3. Revision race: deletion during generation fails with 409 descriptive_changed and writes nothing.
    assert client.put(p + "/descriptive", json={"profile": "desc-ok"}).status_code == 201
    orig_run = descriptive.llm.run
    deleted = False

    def _race_run(*args, **kwargs):
        nonlocal deleted
        res = orig_run(*args, **kwargs)
        # Simulate another request removing descriptive.json while the model was running
        if not deleted:
            deleted = True
            descriptive.delete(pkg_a)
        return res

    monkeypatch.setattr(descriptive.llm, "run", _race_run)
    problem(client.put(p + "/descriptive", json={"profile": "desc-ok"}), 409, "descriptive_changed")
    assert not (root / "descriptive.json").exists()
    monkeypatch.setattr(descriptive.llm, "run", orig_run)

    # 4. Zenodo publish gate: changing/removing descriptive.json after draft creation invalidates the archive and refuses publish_deposit.
    pkg_obj = pkg_a
    with pkg_obj.edit() as m:
        m.reprocrowd.identifiers["doi"] = "10.1234/test-desc"
    assert client.put(p + "/descriptive", json={"profile": "desc-ok"}).status_code == 201
    assert client.put(p + "/archive", json={}).status_code in (200, 201)
    from reprocrowd.schemas.common import now
    from reprocrowd.schemas.manifest import ZenodoCreator, ZenodoDeposit

    dep = ZenodoDeposit(
        id="zen-12345678",
        server=zenodo.server(True)[0],
        sandbox=True,
        deposition_id=42,
        status="draft",
        title="Test",
        url="https://sandbox.zenodo.org/deposit/42",
        file="pkg.zip",
        sha256="a" * 64,
        archive_sha256=pkg_obj.load().reprocrowd.archive.sha256,
        creators=[ZenodoCreator(name="Doe, Jane")],
        created_at=now(),
    )
    with pkg_obj.edit() as m:
        m.reprocrowd.deposits.append(dep)
    assert client.delete(p + "/descriptive").status_code == 204
    with pytest.raises(ApiError) as exc:
        zenodo.publish_deposit(pkg_obj, dep.id, "fake-token")
    assert exc.value.code == "archive_stale"


def test_notebook_cell_mapping_budget_omission_and_plain_fulltext(client, tmp_path, monkeypatch):
    """Notebooks map L<n> to cell + cell-local line; oversized scripts are omitted with coverage.complete=False;
    plain fulltext markdown works when no structured extractions exist; non-executable languages (.sas) are inspected."""
    _add_fake_profiles(monkeypatch)
    folder = tmp_path / "nb-pkg"
    r = client.post("/v1/packages", json={"path": str(folder), "track": "original_code"})
    assert r.status_code == 201
    pkg_id = r.json()["id"]
    p = f"/v1/packages/{pkg_id}"

    # Plain markdown fulltext (no structured extractions)
    md = tmp_path / "paper.md"
    md.write_text("\nTitle\n\nWe fitted a logistic regression predicting hospitalisation from vaccination, age, and region at alpha = .05.\n")
    ft = client.post(p + "/fulltexts", json={"path": str(md)})
    assert ft.status_code == 201, ft.text

    # Notebook with markdown cell, 2 code cells, and fake base64 output (must NOT leak into prompt)
    nb_path = tmp_path / "analysis.ipynb"
    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"language": "python"}},
        "cells": [
            {"cell_type": "markdown", "source": ["# Markdown prose that must be ignored\n"]},
            {
                "cell_type": "code",
                "source": ["import statsmodels.api as sm\n", "model = sm.Logit(y, X).fit()\n"],
                "outputs": [{"output_type": "display_data", "data": {"image/png": "BASE64_OUTPUT_BLOB_SHOULD_NOT_APPEAR"}}],
            },
            {
                "cell_type": "code",
                "source": ["significant = model.pvalues < 0.01\n", "print(significant)\n"],
                "outputs": [],
            },
        ],
    }
    nb_path.write_text(json.dumps(nb))
    assert client.post(p + "/inputs", json={"path": str(nb_path), "role": "code"}).status_code == 201

    # Add a SAS script (unsupported runtime, but SHOULD be inspected by descriptive check!)
    sas_path = tmp_path / "extra.sas"
    sas_path.write_text("proc logistic data=cohort; model hospitalised = vaccinated age; run;\n")
    assert client.post(p + "/inputs", json={"path": str(sas_path), "role": "code"}).status_code == 201

    # Add an oversized R script (> 250,000 chars) -> omitted cleanly, setting coverage.complete = False
    huge_path = tmp_path / "huge.R"
    huge_path.write_text("# big generated script\n" + ("x <- 1234567890\n" * 15_000))
    assert client.post(p + "/inputs", json={"path": str(huge_path), "role": "code"}).status_code == 201

    # Add a CSV data file -> MUST NOT be sent
    csv_path = tmp_path / "secret_patients.csv"
    csv_path.write_text("patient_id,name\n1,Alice\n")
    assert client.post(p + "/inputs", json={"path": str(csv_path), "role": "data"}).status_code == 201

    pv = client.post(p + "/descriptive:preview", json={}).json()["prompt"]
    assert "### Script: inputs/analysis.ipynb" in pv
    assert "### Script: inputs/extra.sas" in pv
    assert "BASE64_OUTPUT_BLOB_SHOULD_NOT_APPEAR" not in pv
    assert "Markdown prose that must be ignored" not in pv
    assert "secret_patients.csv" not in pv
    assert "inputs/huge.R" in pv  # listed in coverage summary as omitted

    res = client.put(p + "/descriptive", json={"profile": "desc-ok"})
    assert res.status_code == 201, res.text
    d = res.json()["descriptive"]
    assert d["coverage"]["complete"] is False
    assert any(o["path"] == "inputs/huge.R" for o in d["coverage"]["omitted"])
    assert any(s["path"] == "inputs/extra.sas" and s["language"] == "sas" for s in d["coverage"]["scripts"])
    # Notebook citations mapped to 1-based notebook cell index (cell 1 is markdown, so code cells are 2 and 3) + line within cell.
    c1 = d["reported_analyses"][0]["code_evidence"][0]
    assert c1["path"] == "inputs/analysis.ipynb" and c1["cell"] == 2 and c1["line_start"] == 1
    c_only = d["code_only"][0]["code_evidence"][0]
    assert c_only["path"] == "inputs/analysis.ipynb" and c_only["cell"] == 3 and c_only["line_start"] == 2
    # Plain fulltext paper evidence has extraction=None, passage=None
    p_ev = d["reported_analyses"][0]["paper_evidence"][0]
    assert p_ev["extraction"] is None and p_ev["passage"] is None


def test_cli_descriptive_commands(client, tmp_path, monkeypatch):
    _add_fake_profiles(monkeypatch)
    pkg_id, _, _ = _create_track_a_fixture_pkg(client, tmp_path, "cli-desc")

    def fake_call(method, path, body=None, **_kw):
        r = client.request(method, "/v1" + path, json=body)
        assert r.status_code < 400, r.text
        return None if r.status_code == 204 else r.json()

    monkeypatch.setattr(cli, "call", fake_call)
    runner = CliRunner()

    r_prev = runner.invoke(cli.app, ["descriptive", "preview", pkg_id])
    assert r_prev.exit_code == 0 and "inputs/analysis.R" in r_prev.output

    r_run = runner.invoke(cli.app, ["descriptive", "run", pkg_id, "--profile", "desc-ok"])
    assert r_run.exit_code == 0 and "reprocrowd-descriptive/6" in r_run.output

    r_show = runner.invoke(cli.app, ["descriptive", "show", pkg_id])
    assert r_show.exit_code == 0 and "D01 (differs [variable, inference])" in r_show.output and "C01" in r_show.output
    assert "Additional observations from the scripts (1, excluded from reported analysis counts)" in r_show.output

    r_json = runner.invoke(cli.app, ["descriptive", "show", pkg_id, "--json"])
    assert r_json.exit_code == 0 and json.loads(r_json.output)["descriptive"]["policy"] == "reprocrowd-descriptive/6"

    r_rm = runner.invoke(cli.app, ["descriptive", "rm", pkg_id])
    assert r_rm.exit_code == 0


def _custom_profile(monkeypatch, name: str, payload: dict):
    # Monolithic DescriptiveLlmOutput fixtures exercise single-call grounding directly.
    monkeypatch.setattr(settings(), "descriptive_max_workers", 1)
    script = f"import sys; sys.stdin.read(); print({json.dumps(json.dumps(payload))})"
    monkeypatch.setitem(
        settings().llm_profiles,
        name,
        LlmProfile(argv=[sys.executable, "-c", script, "--model", "{model}", "--effort", "{effort}"], model=f"custom-{name}", effort="low", timeout_s=30, output="text"),
    )


def test_section_prioritization_under_paper_budget(client, tmp_path, monkeypatch):
    """Plural/compound Methods & Results headings get tier 0, Backmatter gets tier 3, and over-budget papers keep Methods/Results ahead of Intro/References."""
    for heading in ("Method", "Methods", "Materials and Methods", "Participants", "Measures", "Statistical analysis", "Results", "Sensitivity analyses", "Preregistration", "Appendices"):
        assert descriptive._section_tier(heading) == 0, heading
    for heading in ("References", "Acknowledgments", "Acknowledgements", "Conflicts of interest", "Declarations", "Author contributions", "Data availability", "Funding"):
        assert descriptive._section_tier(heading) == 3, heading
    for heading in ("Introduction", "Background", "Discussion"):
        assert descriptive._section_tier(heading) == 2, heading

    # Build a synthetic extraction whose Introduction + References blow past a tight budget while Methods & Results fit.
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, "budget-paper", add_paper=False)
    jats = tmp_path / "big_paper.jats.xml"
    intro_filler = " ".join(f"Background filler sentence number {i} discusses broad literature context." for i in range(60))
    refs_filler = " ".join(f"Reference entry number {i} Author et al. Journal of Examples 2020." for i in range(60))
    jats.write_text(
        f"""<article><front><article-meta><title-group><article-title>Budget Test</article-title></title-group></article-meta></front>
        <body>
          <sec id="s1"><title>Introduction</title><p>{intro_filler}</p></sec>
          <sec id="s2"><title>Materials and Methods</title><p>Participants completed the primary logistic regression model adjusting for age and region.</p></sec>
          <sec id="s3"><title>Results</title><p>Vaccination reduced hospitalisation with adjusted OR = 0.42.</p></sec>
          <sec id="s4"><title>References</title><p>{refs_filler}</p></sec>
        </body></article>""",
        encoding="utf-8",
    )
    ft = client.post(p + "/fulltexts", json={"path": str(jats)})
    assert ft.status_code == 201, ft.text
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text

    pv = client.post(p + "/descriptive:preview", json={"paper_budget": 1_600})
    assert pv.status_code == 200, pv.text
    prompt = pv.json()["prompt"]
    assert "Materials and Methods" in prompt and "primary logistic regression model" in prompt
    assert "Results" in prompt and "adjusted OR = 0.42" in prompt
    # the Introduction gets only the leftover budget, cut at a sentence boundary
    assert "Background filler sentence number 59 " not in prompt and "remainder of section omitted (budget)" in prompt
    assert "Reference entry number" not in prompt

    # Also check coverage callout wording when ONLY the paper is excerpted (no scripts omitted): must NOT claim "uninspected script".
    assert client.post(p + "/targets", json={"type": "number", "description": "OR", "expected": "0.42", "refs": [{"extraction": ex.json()["name"], "id": "sec3.p1.s1"}]}).status_code == 201
    client.put(p + "/original-code", json={
        "source_bundle": {"license_info": {"redistribution_allowed": "unknown"}},
        "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}],
        "mappings": [],
        "blockers": [{"code": "private_data", "detail": "Private", "target_ids": ["T001"]}],
    })
    assert client.put(p + "/report", json={}).status_code == 201
    _add_fake_profiles(monkeypatch)
    r = client.put(p + "/descriptive", json={"profile": "desc-ok", "paper_budget": 1_600})
    assert r.status_code == 201, r.text
    d = r.json()["descriptive"]
    assert d["coverage"]["paper_complete"] is False and d["coverage"]["omitted"] == [] and d["coverage"]["complete"] is False
    assert d["coverage"]["budgets"] == {"paper": 1_600, "code": 250_000, "script": 250_000}
    assert client.get(p + "/descriptive").json()["stale"] is False  # recomputed with the budgets it was made with
    html = (root / "report.html").read_text()
    assert "the paper text was excerpted to fit the prompt budget (1,600 characters)" in html
    assert "may reflect an uninspected script" not in html
    assert "may live in an omitted script" not in html


def test_notebook_cross_cell_citation_rejected_and_marker_excluded(client, tmp_path, monkeypatch):
    """Cross-cell notebook citations are refused at references stage; synthetic # --- cell k --- markers never verify as verbatim."""
    folder = tmp_path / "nb-cross"
    pkg_id = client.post("/v1/packages", json={"path": str(folder), "track": "original_code"}).json()["id"]
    p = f"/v1/packages/{pkg_id}"
    md = tmp_path / "p.md"
    md.write_text("# Methods\nWe ran a linear model predicting outcome y from predictor x.\n")
    assert client.post(p + "/fulltexts", json={"path": str(md)}).status_code == 201

    nb_path = tmp_path / "nb.ipynb"
    nb_path.write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"cell_type": "markdown", "source": ["# Intro\n"]},
            {"cell_type": "code", "source": ["x = 1\n", "y = x + 2\n"], "outputs": []},
            {"cell_type": "code", "source": ["z = y * 3\n", "print(z)\n"], "outputs": []},
        ],
    }))
    assert client.post(p + "/inputs", json={"path": str(nb_path), "role": "code"}).status_code == 201
    # Rendered lines: L1="# --- cell 2 ---", L2="x = 1", L3="y = x + 2", L4="# --- cell 3 ---", L5="z = y * 3", L6="print(z)"

    def make_payload(line_start: int, line_end: int, quote: str) -> dict:
        return {
            "summary": "Notebook test summary.",
            "reported_analyses": [{
                "title": "Main model",
                "paper_description": "Linear model of y on x.",
                "found_in_code": True,
                "summary": "Consistent.",
                "dimensions": [{"dimension": "test", "status": "consistent", "paper_says": "Linear model", "code_does": "Computes y from x"}],
                "paper_evidence": [{"extraction": None, "passage": None, "quote": "We ran a linear model predicting outcome y from predictor x."}],
                "code_evidence": [{"path": "inputs/nb.ipynb", "line_start": line_start, "line_end": line_end, "quote": quote}],
            }],
            "code_only": [],
        }

    # Cross-cell range (L2-L5 spans cell 2 and cell 3) -> 422 llm_output_invalid (references)
    _custom_profile(monkeypatch, "nb-cross", make_payload(2, 5, "x = 1"))
    data = problem(client.put(p + "/descriptive", json={"profile": "nb-cross"}), 422, "llm_output_invalid")
    assert data["stage"] == "references" and any("one code cell" in e for e in data["errors"])

    # Marker-only range (L1-L1) -> 422 llm_output_invalid (references)
    _custom_profile(monkeypatch, "nb-marker-only", make_payload(1, 1, "# --- cell 2 ---"))
    data2 = problem(client.put(p + "/descriptive", json={"profile": "nb-marker-only"}), 422, "llm_output_invalid")
    assert data2["stage"] == "references"

    # Synthetic markers never count as evidence. A unique code quote can repair a cross-cell range.
    _custom_profile(monkeypatch, "nb-marker-quote", make_payload(1, 2, "# --- cell 2 ---"))
    problem(client.put(p + "/descriptive", json={"profile": "nb-marker-quote"}), 422, "llm_output_invalid")
    _custom_profile(monkeypatch, "nb-repair", make_payload(2, 5, "z = y * 3"))
    r_ok = client.put(p + "/descriptive", json={"profile": "nb-repair"})
    assert r_ok.status_code == 201, r_ok.text
    ev = r_ok.json()["descriptive"]["reported_analyses"][0]["code_evidence"][0]
    assert ev["cell"] == 3 and ev["line_start"] == 1 and ev["line_end"] == 1 and ev["verbatim"]


def test_row_status_derivation_consistent_and_unclear(client, tmp_path, monkeypatch):
    """Matched rows need a judgement, and unresolved claims need a reason and evidence on both sides."""
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas import json_schema

    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, "derive-status")
    payload = {
        "summary": "A match and an unresolved claim.",
        "reported_analyses": [
            {
                "title": "Consistent analysis",
                "paper_description": "Logistic model.",
                "found_in_code": True,
                "summary": "All checked dimensions match.",
                "dimensions": [
                    {"dimension": "test", "status": "consistent", "paper_says": "Logistic", "code_does": "Logistic"},
                    {"dimension": "sample", "status": "consistent", "paper_says": "Adults", "code_does": "Adults"},
                ],
                "paper_evidence": [{"extraction": "ex-paper-jats", "passage": "sec2.p2.s1", "quote": "using logistic regression"}],
                "code_evidence": [{"path": "inputs/analysis.R", "line_start": 20, "line_end": 24, "quote": "model <- glm("}],
            },
            {
                "title": "Unclear due to dim",
                "paper_description": "Subgroup check.",
                "found_in_code": True,
                "summary": "One dimension unclear.",
                "dimensions": [
                    {"dimension": "test", "status": "consistent", "paper_says": "Logistic", "code_does": "Logistic"},
                    {
                        "dimension": "sample", "status": "unclear", "paper_says": "High missingness excluded", "code_does": "Takes an existing cohort",
                        "note": "The upstream cohort definition would show whether it applied the 20% threshold.",
                        "paper_evidence": [{"extraction": "ex-paper-jats", "passage": "sec2.p1.s2", "quote": "more than 20% missing responses"}],
                        "code_evidence": [{"path": "inputs/analysis.R", "line_start": 3, "line_end": 5, "quote": "function(raw_cohort)"}],
                    },
                ],
                "paper_evidence": [{"extraction": "ex-paper-jats", "passage": "sec2.p2.s1", "quote": "using logistic regression"}],
                "code_evidence": [{"path": "inputs/analysis.R", "line_start": 20, "line_end": 24, "quote": "model <- glm("}],
            },
        ],
        "code_only": [],
    }
    _custom_profile(monkeypatch, "derive-all", payload)
    r = client.put(p + "/descriptive", json={"profile": "derive-all"})
    assert r.status_code == 201, r.text
    d = r.json()["descriptive"]
    assert d["counts"] == {"consistent": 1, "differs": 0, "not_found_in_code": 0, "unclear": 1}
    assert [a["status"] for a in d["reported_analyses"]] == ["consistent", "unclear"]
    assert "dimension_counts" not in d

    saved = (root / "descriptive.json").read_bytes()
    monkeypatch.setattr(cli, "call", lambda method, path: client.request(method, "/v1" + path).json())
    shown = CliRunner().invoke(cli.app, ["descriptive", "show", "derive-status"])
    assert shown.exit_code == 0 and "Unclear (sample): The upstream cohort definition" in shown.output
    provider_schema = Draft202012Validator(json_schema("descriptive-llm-output"))
    stored_schema = Draft202012Validator(json_schema("descriptive"))
    provider_schema.validate(payload)
    stored_schema.validate(d)
    matched = payload["reported_analyses"][1]
    unclear = matched["dimensions"][1]
    for dims in ([], [unclear | {"note": None}], [unclear | {"note": " "}], [unclear | {"code_evidence": []}]):
        invalid = payload | {"reported_analyses": [matched | {"dimensions": dims}]}
        assert not provider_schema.is_valid(invalid)
        _custom_profile(monkeypatch, "ambiguous", invalid)
        err = problem(client.put(p + "/descriptive", json={"profile": "ambiguous"}), 422, "llm_output_invalid")
        assert err["stage"] == "schema"
        assert (root / "descriptive.json").read_bytes() == saved

    # Earlier policies permitted empty assessments and paper-only uncertainty. Keep them readable but stale.
    legacy = json.loads(saved)
    legacy["reported_analyses"][1]["dimensions"][-1].update(note=None, code_evidence=[])
    assert not stored_schema.is_valid(legacy)
    with pytest.raises(ValueError, match="an unclear dimension must cite"):
        descriptive.Descriptive.model_validate(legacy)
    legacy["reported_analyses"][0].update(dimensions=[], status="unclear")
    legacy["counts"].update(consistent=0, unclear=2)
    with pytest.raises(ValueError, match="at least one dimension"):
        descriptive.Descriptive.model_validate(legacy)
    legacy["policy"] = legacy["basis"]["policy"] = "reprocrowd-descriptive/2"
    stored_schema.validate(legacy)
    (root / "descriptive.json").write_text(json.dumps(legacy))
    old = client.get(p + "/descriptive").json()
    assert old["stale"] and "policy changed" in old["stale_reason"] and not old["in_report"]
    shown = CliRunner().invoke(cli.app, ["descriptive", "show", "derive-status"])
    assert shown.exit_code == 0 and "Unclear (sample): no note recorded" in shown.output

    from reprocrowd.schemas.descriptive import ReportedAnalysis

    row = d["reported_analyses"][0]
    row["dimensions"].append(row["dimensions"][0])
    with pytest.raises(ValueError, match="at most once"):
        ReportedAnalysis.model_validate(row)


def test_redaction_all_fields_path_order_and_rmd_prose(client, tmp_path, monkeypatch):
    """When quotes are withheld: all prose fields are redacted, redaction runs BEFORE local
    path stripping, genuine verbatim paper quotes stay intact, and .Rmd markdown prose is NOT falsely redacted."""
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, "redact-full", add_script=False)

    # Create an .Rmd file containing both markdown prose (similar to paper text) AND a code chunk with a local-path line.
    path_code_line = f'setwd("{root}/inputs") # private local author path line'
    chunk_code_line = "model_fit <- glm(hospitalised ~ vaccinated + age_c + sex, data = df, family = binomial())"
    rmd_prose_line = "Participants aged 18 or older were included in the cohort after excluding incomplete records."
    rmd = tmp_path / "analysis.Rmd"
    rmd.write_text(
        f"# Analysis Report\n\n{rmd_prose_line}\n\n```{{r setup}}\n{path_code_line}\n{chunk_code_line}\n```\n",
        encoding="utf-8",
    )
    assert client.post(p + "/inputs", json={"path": str(rmd), "role": "code"}).status_code == 201

    _custom_profile(monkeypatch, "redact-probe", {
        "summary": f"Summary repeats path line: {path_code_line} and keeps Rmd prose: {rmd_prose_line}",
        "reported_analyses": [{
            "title": f"Title leaks {chunk_code_line}",
            "paper_description": f"Paper desc leaks {chunk_code_line}",
            "found_in_code": True,
            "summary": f"Row summary leaks {chunk_code_line}",
            "dimensions": [{
                "dimension": "variable",
                "status": "differs",
                "paper_says": f"Paper says with Rmd prose: {rmd_prose_line}",
                "code_does": f"Code does leaks {chunk_code_line}",
                "note": f"Note leaks {path_code_line}",
                "paper_evidence": [
                    {"extraction": "ex-paper-jats", "passage": "sec1.p1.s1", "quote": f"Smuggled code in paper quote: {chunk_code_line}"},
                ],
                "code_evidence": [{"path": "inputs/analysis.Rmd", "line_start": 6, "line_end": 7, "quote": chunk_code_line}],
            }],
            "paper_evidence": [{"extraction": "ex-paper-jats", "passage": "sec2.p1.s1", "quote": "Eligible participants were adults aged 18 years or older."}],
            "code_evidence": [{"path": "inputs/analysis.Rmd", "line_start": 6, "line_end": 7, "quote": chunk_code_line}],
        }],
        "data_corrections": [{
            "description": f"Correction {chunk_code_line}", "question": f"Why {path_code_line}?",
            "code_evidence": [{"path": "inputs/analysis.Rmd", "line_start": 6, "line_end": 6, "quote": path_code_line}],
        }],
        "code_only": [{
            "title": f"Code only title {chunk_code_line}",
            "kind": "step",
            "dimension": "sample",
            "description": f"Code only desc {path_code_line}",
            "code_evidence": [{"path": "inputs/analysis.Rmd", "line_start": 6, "line_end": 6, "quote": path_code_line}],
        }],
    })

    r = client.put(p + "/descriptive", json={"profile": "redact-probe"})
    assert r.status_code == 201, r.text
    d = r.json()["descriptive"]
    stored_text = (root / "descriptive.json").read_text()

    # Neither code line (including the one with pkg.root!) may appear anywhere in descriptive.json
    assert chunk_code_line not in stored_text
    assert path_code_line not in stored_text
    assert "private local author path line" not in stored_text

    # Every leaked prose field was redacted
    row = d["reported_analyses"][0]
    dim = row["dimensions"][0]
    assert "[code not shown]" in d["summary"]
    assert "[code not shown]" in row["title"]
    assert "[code not shown]" in row["paper_description"]
    assert "[code not shown]" in row["summary"]
    assert "[code not shown]" in dim["code_does"]
    assert "[code not shown]" in (dim["note"] or "")
    assert not dim["paper_evidence"][0]["verbatim"]
    assert "[code not shown]" in dim["paper_evidence"][0]["quote"]
    question, = d["data_corrections"]
    assert "[code not shown]" in question["description"] and "[code not shown]" in question["question"]
    assert question["code_evidence"][0]["quote"] is None
    assert "[code not shown]" in d["code_only"][0]["title"]
    assert "[code not shown]" in d["code_only"][0]["description"]

    # Genuine verbatim paper quote AND .Rmd markdown prose survived untouched!
    assert row["paper_evidence"][0]["verbatim"] is True and "Eligible participants were adults aged 18 years or older." in row["paper_evidence"][0]["quote"]
    assert rmd_prose_line in d["summary"]
    assert rmd_prose_line in dim["paper_says"]


def test_symlinks_outside_paths_and_cp1252_stata_script(client, tmp_path, monkeypatch):
    """Symlinked scripts are omitted cleanly without reading external files; cp1252-encoded .do scripts decode cleanly."""
    pkg_id, root, p = _create_track_a_fixture_pkg(client, tmp_path, "enc-sym", add_script=False)

    # cp1252 Stata script with non-UTF-8 characters (em-dash \x97, accented é \xe9)
    do_path = tmp_path / "model.do"
    do_bytes = "* Analyse d\xe9mographique \x97 mod\xe8le principal\nlogit hospitalised vaccinated age\n".encode("latin-1")
    do_path.write_bytes(do_bytes)
    assert client.post(p + "/inputs", json={"path": str(do_path), "role": "code"}).status_code == 201

    # Add a second script, then replace the on-disk file with a symlink pointing outside the package!
    sym_src = tmp_path / "linked.R"
    sym_src.write_text("x <- 1\n")
    assert client.post(p + "/inputs", json={"path": str(sym_src), "role": "code"}).status_code == 201
    secret_outside = tmp_path / "outside_secret.R"
    secret_outside.write_text("SECRET_OUTSIDE_FILE_CONTENT <- 999\n")
    in_pkg_script = root / "inputs" / "linked.R"
    in_pkg_script.unlink()
    in_pkg_script.symlink_to(secret_outside)

    pv = client.post(p + "/descriptive:preview", json={})
    assert pv.status_code == 200, pv.text
    prompt = pv.json()["prompt"]
    # cp1252 decoded properly (no U+FFFD replacement char, proper em-dash and accents)
    assert "Analyse démographique — modèle principal" in prompt
    assert "\ufffd" not in prompt
    # Symlink omitted, external content never read
    assert "SECRET_OUTSIDE_FILE_CONTENT" not in prompt
    assert "inputs/linked.R" in prompt  # listed as omitted in coverage summary

    ctx = descriptive.build_context(Package(pkg_id, root))
    assert any(o.path == "inputs/linked.R" and "symbolic link" in o.reason for o in ctx.coverage.omitted)
    assert ctx.coverage.complete is False


def test_hardened_grounding_schema_and_script_edges(client, tmp_path, monkeypatch):
    """Unreadable extractions fail closed; symlinked fulltexts are rejected; malformed notebook sources and chunkless .Rmd
    files are omitted; .Rmd prose citations are rejected; shell scripts (.sh) are inspected; stored schemas enforce quote/range/coverage invariants."""
    from pydantic import ValidationError
    from reprocrowd.grounding import atomic_package_update
    from reprocrowd.schemas.descriptive import CodeCitation, Descriptive, DescriptiveCoverage, ReportedAnalysisLlm

    # 1. Unreadable paper extraction fails closed even when another extraction is readable (never reports paper_complete=True).
    _, root1, p1 = _create_track_a_fixture_pkg(client, tmp_path, "bad-ex")
    ft2 = tmp_path / "paper2.jats.xml"
    ft2.write_text((FIXTURE_DIR / "paper.jats.xml").read_text(encoding="utf-8").replace("observational cohort study", "supplemental cohort study"), encoding="utf-8")
    r_ft2 = client.post(p1 + "/fulltexts", json={"path": str(ft2)})
    assert r_ft2.status_code == 201
    r_ex2 = client.post(p1 + "/extractions", json={"method": "parse", "fulltext": r_ft2.json()["name"]})
    assert r_ex2.status_code == 201
    (root1 / r_ex2.json()["path"]).write_text("{corrupt extraction", encoding="utf-8")
    problem(client.post(p1 + "/descriptive:preview", json={}), 409, "descriptive_inputs_missing")

    # 2. Symlinked plain-text fulltext pointing outside the package is rejected (cannot read arbitrary local files).
    _, root2, p2 = _create_track_a_fixture_pkg(client, tmp_path, "sym-ft", add_paper=False)
    md = tmp_path / "local.md"
    md.write_text("# Methods\nReal text.\n")
    r_ft = client.post(p2 + "/fulltexts", json={"path": str(md)})
    assert r_ft.status_code == 201
    secret_ft = tmp_path / "etc_secret.txt"
    secret_ft.write_text("TOP_SECRET_HOST_FILE\n")
    in_pkg_ft = root2 / r_ft.json()["path"]
    in_pkg_ft.unlink()
    in_pkg_ft.symlink_to(secret_ft)
    problem(client.post(p2 + "/descriptive:preview", json={}), 409, "descriptive_inputs_missing")

    # 3. Malformed notebook source list ([123]), chunkless .Rmd, shell script (.sh), and .Rmd prose citation rejection.
    pkg3_id, root3, p3 = _create_track_a_fixture_pkg(client, tmp_path, "script-edges", add_script=False)
    bad_nb = tmp_path / "broken.ipynb"
    bad_nb.write_text(json.dumps({"nbformat": 4, "cells": [{"cell_type": "code", "source": [123, None]}]}))
    no_chunk_rmd = tmp_path / "notes.Rmd"
    no_chunk_rmd.write_text("# Just Markdown prose\nNo executable chunks here.\n")
    real_rmd = tmp_path / "run.Rmd"
    real_rmd.write_text("# Title\nProse line outside chunk.\n\n~~~{r}\nx <- glm(y ~ a, data = d)\n~~~\n\n```{r unterminated}\ny <- mean(d$x)\n")
    sh_script = tmp_path / "run_all.sh"
    sh_script.write_text("#!/usr/bin/env bash\nRscript run.R\n")
    for fp in (bad_nb, no_chunk_rmd, real_rmd, sh_script):
        assert client.post(p3 + "/inputs", json={"path": str(fp), "role": "code"}).status_code == 201

    ctx3 = descriptive.build_context(Package(pkg3_id, root3))
    included_paths = {s.path for s in ctx3.coverage.scripts}
    omitted_map = {o.path: o.reason for o in ctx3.coverage.omitted}
    assert "inputs/run.Rmd" in included_paths and "inputs/run_all.sh" in included_paths
    assert "inputs/broken.ipynb" in omitted_map and "invalid notebook" in omitted_map["inputs/broken.ipynb"]
    assert "inputs/notes.Rmd" in omitted_map and "no executable code chunks" in omitted_map["inputs/notes.Rmd"]

    # Citing Markdown prose (L2) in run.Rmd must be rejected at references stage.
    _custom_profile(monkeypatch, "rmd-prose-cite", {
        "summary": "Cites prose.",
        "reported_analyses": [{
            "title": "Model",
            "paper_description": "Logistic model.",
            "found_in_code": True,
            "summary": "Summary.",
            "dimensions": [{"dimension": "test", "status": "consistent", "paper_says": "Logistic", "code_does": "Logistic"}],
            "paper_evidence": [{"extraction": "ex-paper-jats", "passage": "sec2.p1.s1", "quote": "Eligible participants were adults aged 18 years or older."}],
            "code_evidence": [{"path": "inputs/run.Rmd", "line_start": 2, "line_end": 2, "quote": "Prose line outside chunk."}],
        }],
        "code_only": [],
    })
    err = problem(client.put(p3 + "/descriptive", json={"profile": "rmd-prose-cite"}), 422, "llm_output_invalid")
    assert err["stage"] == "references" and any("Markdown prose" in e for e in err["errors"])

    # 4. Schema validators: withheld quote rejection, CodeCitation range check, DescriptiveCoverage.complete check, found_in_code=False check.
    with pytest.raises(ValidationError):
        CodeCitation(path="inputs/a.R", sha256="sha256:abc", line_start=5, line_end=2, verbatim=True)
    with pytest.raises(ValidationError):
        CodeCitation(path="inputs/a.R", sha256="sha256:abc", line_start=1, line_end=250, verbatim=True)
    with pytest.raises(ValidationError):
        DescriptiveCoverage(paper_sources=["a"], paper_complete=False, scripts=[], omitted=[], complete=True)
    with pytest.raises(ValidationError):
        ReportedAnalysisLlm(
            title="t", paper_description="p", found_in_code=False, summary="s",
            paper_evidence=[{"extraction": "e", "passage": "p", "quote": "q"}],
            code_evidence=[{"path": "inputs/a.R", "line_start": 1, "line_end": 1, "quote": "x <- 1"}],
        )

    # Stored descriptive.json with withheld policy + non-null code quote must fail validation (409 descriptive_invalid on GET).
    _add_fake_profiles(monkeypatch)
    r_valid = client.put(p3 + "/descriptive", json={"profile": "desc-ok"})
    assert r_valid.status_code == 201, r_valid.text
    raw_desc = json.loads((root3 / "descriptive.json").read_text())
    raw_desc["reported_analyses"][0]["code_evidence"][0]["quote"] = "leaked_code <- 1"
    with pytest.raises(ValidationError):
        Descriptive.model_validate(raw_desc)
    (root3 / "descriptive.json").write_text(json.dumps(raw_desc))
    problem(client.get(p3 + "/descriptive"), 409, "descriptive_invalid")

    # 5. atomic_package_update restores datapackage.json byte-for-byte on failure.
    pkg3 = Package(pkg3_id, root3)
    before_manifest = (root3 / "datapackage.json").read_bytes()
    with pytest.raises(RuntimeError):
        with atomic_package_update(pkg3, ("descriptive.json",)):
            with pkg3.edit() as m:
                m.reprocrowd.descriptive_revision += 99
            raise RuntimeError("boom")
    assert (root3 / "datapackage.json").read_bytes() == before_manifest
    assert pkg3.last_saved() == before_manifest


@pytest.mark.parametrize("oversized", [False, True])
def test_table_coverage_and_citations_include_last_row_or_disclose_omission(client, tmp_path, monkeypatch, oversized):
    _add_fake_profiles(monkeypatch)
    pkg_id, root, p = _create_track_a_fixture_pkg(client, tmp_path, add_paper=False)
    rows = [f"Analysis number {i}" for i in range(1, 13)] + ["Last row regression"]
    if oversized:
        rows[0] = "x" * descriptive.budgets().paper
    body = "".join(f"<tr><td>{row}</td></tr>" for row in rows)
    table = f"<table-wrap><label>Table 1</label><table><tbody>{body}</tbody></table></table-wrap>"
    paper = tmp_path / "paper.jats.xml"
    paper.write_text((FIXTURE_DIR / paper.name).read_text().replace("</body>", table + "</body>"))
    ft = client.post(p + "/fulltexts", json={"path": str(paper)}).json()["name"]
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft}).json()["name"]
    prompt = client.post(p + "/descriptive:preview", json={}).json()["prompt"]
    assert ("Last row regression" in prompt) is not oversized
    assert ("13 table rows" in prompt) is oversized
    ctx = descriptive.build_context(Package(pkg_id, root))
    assert len(ctx.sent_paper_text) <= descriptive.budgets().paper
    assert any("Last row regression" in text for text in ctx.sent_passages.values()) is not oversized
    profile = "desc-ok"
    if not oversized:
        passage = next(pid for (name, pid), text in ctx.sent_passages.items() if name == ex and "Last row regression" in text)
        profile = "last-row"
        _custom_profile(monkeypatch, profile, {
            "summary": "Review last row.", "reported_analyses": [{
                "title": "Regression", "paper_description": "Regression", "found_in_code": False,
                "summary": "No corresponding code.", "dimensions": [],
                "paper_evidence": [{"extraction": ex, "passage": passage, "quote": "Last row regression"}],
                "code_evidence": [],
            }], "code_only": [],
        })
    response = client.put(p + "/descriptive", json={"profile": profile})
    assert response.status_code == 201, response.text
    stored = json.loads((root / "descriptive.json").read_text())
    assert stored["coverage"]["complete"] is not oversized
    assert stored["coverage"]["paper_complete"] is not oversized
    if not oversized:
        assert stored["reported_analyses"][0]["paper_evidence"][0]["verbatim"]


@pytest.mark.parametrize("paper_complete", [False, True])
@pytest.mark.parametrize("omitted", [[], [{"path": "inputs/model.R", "reason": "budget"}]])
def test_cli_descriptive_coverage_before_report(monkeypatch, paper_complete, omitted):
    coverage = {"paper_sources": ["extractions/paper.json"], "scripts": [{"path": "inputs/main.R"}],
                "omitted": omitted, "paper_complete": paper_complete,
                "complete": paper_complete and not omitted}
    view = {"stale": False, "in_report": False, "descriptive": {
        "coverage": coverage, "counts": {"consistent": 1, "differs": 0, "not_found_in_code": 0, "unclear": 0},
        "provenance": {"profile": "fake", "model": "sonnet", "model_used": "claude-sonnet-5-5"},
        "basis": {"code_quotes": "withheld"},
        "summary": "One analysis.", "reported_analyses": [], "code_only": [],
    }}
    monkeypatch.setattr(cli, "call", lambda *args: view)
    runner = CliRunner()
    args = ["descriptive", "show", "fixture"]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0
    assert f"1 script inspected, {len(omitted)} omitted" in result.stdout
    assert "extractions/paper.json" in result.stdout
    assert ("Partial coverage" in result.stdout) is not coverage["complete"]
    assert ("Only excerpts" in result.stdout) is not paper_complete
    assert ("may be in an omitted script" in result.stdout) is bool(omitted)
    assert "consistent in the material inspected" in result.stdout
    assert "claude-sonnet-5-5 (requested sonnet)" in result.stdout
    assert json.loads(runner.invoke(cli.app, args + ["--json"]).stdout) == view


def _add_jats(client, p: str, path: Path, body: str) -> str:
    path.write_text(f"<article><front><article-meta><title-group><article-title>{path.stem}</article-title></title-group></article-meta></front>"
                    f"<body>{body}</body></article>", encoding="utf-8")
    ft = client.post(p + "/fulltexts", json={"path": str(path)})
    assert ft.status_code == 201, ft.text
    ex = client.post(p + "/extractions", json={"method": "parse", "fulltext": ft.json()["name"]})
    assert ex.status_code == 201, ex.text
    return ex.json()["name"]


def test_small_supplement_outranks_tail_of_single_section_article(client, tmp_path):
    """An article parsed as one untitled section can't crowd out a small supplement: the cut falls on the article's end."""
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "supp-budget", add_paper=False)
    sentences = " ".join(f"Article sentence number {i} describes the study design at some length." for i in range(80))
    _add_jats(client, p, tmp_path / "article.jats.xml", f"<sec id='s1'><p>{sentences} Closing reference list entry.</p></sec>")
    _add_jats(client, p, tmp_path / "supplement.jats.xml", "<sec id='s1'><p>Robustness check with clustered standard errors.</p></sec>")

    full = client.post(p + "/descriptive:preview", json={}).json()["prompt"]
    assert "Robustness check with clustered" in full and "Closing reference list entry" in full and "(2, complete)" in full

    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 6_000}).json()["prompt"]
    assert "excerpted to the 6,000-character budget" in prompt
    assert "Robustness check with clustered standard errors." in prompt
    assert "Article sentence number 0 " in prompt and "remainder of section omitted (budget)" in prompt
    assert "Closing reference list entry" not in prompt


def test_small_supplement_kept_when_titled_methods_overflow(client, tmp_path):
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "supp-methods", add_paper=False)
    methods = " ".join(f"Methods sentence number {i} specifies the estimation procedure in detail." for i in range(80))
    _add_jats(client, p, tmp_path / "article.jats.xml", f"<sec id='s1'><title>Methods</title><p>{methods}</p></sec>"
              "<sec id='s2'><title>Results</title><p>The main effect was 0.42.</p></sec>")
    _add_jats(client, p, tmp_path / "supplement.jats.xml", "<sec id='s1'><p>Robustness check with clustered standard errors.</p></sec>")
    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 6_000}).json()["prompt"]
    assert "Robustness check with clustered standard errors." in prompt
    assert "Methods sentence number 0 " in prompt and "remainder of section omitted (budget)" in prompt


def test_a_section_is_cut_at_a_sentence_even_when_little_budget_is_left(client, tmp_path):
    """The last section that doesn't fit gets the leftover budget, however small, cut at a sentence boundary."""
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "small-rest", add_paper=False)
    results = " ".join(f"Results sentence number {i:02d} reports one estimate of the main model." for i in range(55))
    discussion = " ".join(f"Discussion sentence {i:02d} interprets the estimate." for i in range(60))
    _add_jats(client, p, tmp_path / "article.jats.xml", f"<sec id='s1'><title>Results</title><p>{results}</p></sec>"
              f"<sec id='s2'><title>Discussion</title><p>{discussion}</p></sec>")
    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 6_000}).json()["prompt"]
    assert "Results sentence number 54 " in prompt
    assert "Discussion sentence 00 " in prompt and "Discussion sentence 59 " not in prompt


def test_references_never_take_budget_from_a_body_section_that_is_cut(client, tmp_path):
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "refs-last", add_paper=False)
    body = " ".join(f"Body sentence number {i:03d} describes the vignette experiment in some detail." for i in range(150))
    refs = " ".join(f"Reference entry number {i} Author et al. Journal of Examples 2020." for i in range(25))
    _add_jats(client, p, tmp_path / "article.jats.xml", f"<sec id='s1'><p>{body}</p></sec><sec id='s2'><title>References</title><p>{refs}</p></sec>")
    _add_jats(client, p, tmp_path / "supplement.jats.xml", "<sec id='s1'><p>Robustness check with clustered standard errors.</p></sec>")
    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 6_000}).json()["prompt"]
    assert "Robustness check with clustered" in prompt and "Body sentence number 000 " in prompt
    assert "Reference entry number" not in prompt


def test_the_smallest_paper_budget_still_sends_paper_text(client, tmp_path):
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "tiny-budget", add_paper=False)
    methods = " ".join(f"Methods sentence {i:02d} gives one detail." for i in range(80))
    _add_jats(client, p, tmp_path / "article.jats.xml", f"<sec id='s1'><title>Methods</title><p>{methods}</p></sec>")
    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 1_000}).json()["prompt"]
    assert "Methods sentence 00 " in prompt and "remainder of section omitted (budget)" in prompt


def test_plain_text_fallback_keeps_small_files_whole(client, tmp_path):
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "md-budget", add_paper=False)
    big, small = tmp_path / "paper.md", tmp_path / "supplement.md"
    big.write_text("# Methods\n" + "Main text line describing the analysis.\n" * 300 + "Final reference line.\n")
    small.write_text("# Supplement\nSensitivity analysis excluding outliers.\n")
    for f in (big, small):
        assert client.post(p + "/fulltexts", json={"path": str(f)}).status_code == 201
    prompt = client.post(p + "/descriptive:preview", json={"paper_budget": 5_000}).json()["prompt"]
    assert "Sensitivity analysis excluding outliers." in prompt and "Main text line" in prompt
    assert "Final reference line." not in prompt and "trailing paper text omitted (budget)" in prompt
    root = next(r for r in client.get("/v1/packages").json() if r["path"].endswith("md-budget"))
    ctx = descriptive.build_context(Package(root["id"], Path(root["path"])), descriptive.budgets(paper=5_000))
    assert len(ctx.sent_paper_text) <= 5_000 and ctx.coverage.paper_complete is False


def test_code_budget_override_is_recorded_and_staleness_uses_it(client, tmp_path, monkeypatch):
    """A check made with a non-default code budget records it and stays current; the configured default doesn't matter."""
    _add_fake_profiles(monkeypatch)
    pkg_id, root, p = _create_track_a_fixture_pkg(client, tmp_path, "code-budget")
    extra = tmp_path / "zz_extra.R"
    extra.write_text("\n".join(f"value_{i} <- {i} * 2" for i in range(100)) + "\n")
    assert client.post(p + "/inputs", json={"path": str(extra), "role": "code"}).status_code == 201

    pv = client.post(p + "/descriptive:preview", json={"code_budget": 2_500}).json()["prompt"]
    assert "zz_extra.R (exceeds total code budget (2,500 characters))" in pv
    r = client.put(p + "/descriptive", json={"profile": "desc-ok", "code_budget": 2_500})
    assert r.status_code == 201, r.text
    cov = r.json()["descriptive"]["coverage"]
    assert cov["budgets"] == {"paper": 400_000, "code": 2_500, "script": 250_000}
    assert [o["path"] for o in cov["omitted"]] == ["inputs/zz_extra.R"] and cov["complete"] is False
    assert client.get(p + "/descriptive").json()["stale"] is False
    monkeypatch.setattr(settings(), "descriptive_code_budget", 1_000)
    assert client.get(p + "/descriptive").json()["stale"] is False

    # A file written before budgets were recorded is checked against the budgets then in the code (200,000 for code).
    saved = descriptive.load(Package(pkg_id, root))
    legacy = saved.model_copy(update={"coverage": saved.coverage.model_copy(update={"budgets": None})})
    stale, reason = descriptive.staleness(Package(pkg_id, root), legacy)
    assert stale and "author scripts" in reason


def test_descriptive_budget_settings(client, tmp_path):
    from reprocrowd.config import load_settings

    cfg = tmp_path / "budgets.toml"
    cfg.write_text("[descriptive]\npaper_budget = 250000\ncode_budget = 150000\nscript_budget = 50000\nmax_workers = 4\n")
    s = load_settings(cfg)
    assert (s.descriptive_paper_budget, s.descriptive_code_budget, s.descriptive_script_budget, s.descriptive_max_workers) == (250_000, 150_000, 50_000, 4)
    d = load_settings(tmp_path / "missing.toml")
    assert (d.descriptive_paper_budget, d.descriptive_code_budget, d.descriptive_script_budget, d.descriptive_max_workers) == (400_000, 250_000, 250_000, 6)
    assert client.get("/v1/descriptive-budgets").json() == {"paper": 400_000, "code": 250_000, "script": 250_000}
    _, _, p = _create_track_a_fixture_pkg(client, tmp_path, "budget-limits")
    assert client.post(p + "/descriptive:preview", json={"paper_budget": 10}).status_code == 422
    too_big = tmp_path / "too-big.toml"
    too_big.write_text("[descriptive]\npaper_budget = 6000000\n")
    with pytest.raises(ValidationError, match="paper_budget|descriptive_paper_budget"):
        load_settings(too_big)
    bad_workers = tmp_path / "bad-workers.toml"
    bad_workers.write_text("[descriptive]\nmax_workers = 20\n")
    with pytest.raises(ValidationError, match="max_workers|descriptive_max_workers"):
        load_settings(bad_workers)


def test_archive_scan_says_how_to_fix_a_descriptive_summary_that_repeats_the_paper():
    """The model's free-text summaries can't be paraphrased in place, so the refusal names the descriptive commands."""
    from reprocrowd import paper_export, publication_archive
    sentence = "participants who reported higher income were more likely to endorse the redistribution items in every wave"
    check = object.__new__(paper_export.VerbatimCheck)
    check.windows = {w for w, *_ in paper_export._windows(sentence)}
    check.licensed_windows = set()
    doc = json.dumps({"reported_analyses": [{"paper_description": f"The paper says {sentence}."}]})
    with pytest.raises(ApiError) as e:
        publication_archive._check_file(check, descriptive.FILE, doc)
    assert e.value.code == "verbatim_overlap" and "rc descriptive rm" in e.value.message
    with pytest.raises(ApiError) as e:
        publication_archive._check_file(check, "results.json", doc)
    assert "Paraphrase it" in e.value.message


def _correction_example(client, tmp_path):
    _, root, p = _create_track_a_fixture_pkg(client, tmp_path, add_script=False)
    script = tmp_path / "prepare.Rmd"
    script.write_text(
        "Prepare the cohort.\n```{r}\n"
        "# The exported age column is off by one year.\n"
        "age <- visit_year - birth_year\n"
        "adults <- age >= 18\nprint(adults)\nprint(adults)\n```\nEnd of analysis.\n"
    )
    assert client.post(p + "/inputs", json={"path": str(script), "role": "code"}).status_code == 201
    paper = [{"extraction": "ex-paper-jats", "passage": "sec2.p1.s1", "quote": "Eligible participants were adults"}]
    code = {"path": "inputs/prepare.Rmd", "line_start": 5, "line_end": 5, "quote": "adults <- age >= 18"}
    row = {
        "title": "Adult cohort", "paper_description": "Participants were at least 18.",
        "found_in_code": True, "summary": "The age threshold matches.",
        "paper_evidence": paper, "code_evidence": [code],
        "dimensions": [{"dimension": "sample", "status": "consistent", "paper_says": "Age 18 or older",
                        "code_does": "Selects adults"}],
    }
    return root, p, row, code


def test_partial_descriptive_evidence(client, tmp_path, monkeypatch):
    root, p, row, code = _correction_example(client, tmp_path)
    wide = code | {"line_start": 1, "line_end": 9}
    ambiguous = wide | {"line_end": 4, "quote": "print(adults)"}
    dim = {"dimension": "coding", "status": "differs", "paper_says": "Adults", "code_does": "Unsupported claim",
           "paper_evidence": row["paper_evidence"], "code_evidence": [ambiguous]}
    _custom_profile(monkeypatch, "partial", {
        "summary": "Unsupported claim", "reported_analyses": [
            row | {"code_evidence": [wide]},
            row | {"dimensions": [*row["dimensions"], dim], "summary": "Unsupported claim"},
            row | {"code_evidence": [ambiguous]},
        ],
    })
    response = client.put(p + "/descriptive", json={"profile": "partial"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    assert [a["status"] for a in d["reported_analyses"]] == ["consistent", "unclear"]
    ev, = d["reported_analyses"][0]["code_evidence"]
    assert (ev["line_start"], ev["line_end"]) == (3, 7) and ev["verbatim"]
    bad, good = d["reported_analyses"][1]["dimensions"]
    assert bad["status"] == "unverified" and "Markdown prose" in bad["note"]
    assert not bad["code_evidence"] and good["status"] == "consistent"
    assert d["coverage"]["repaired_citations"] == 1
    assert not d["coverage"]["complete"] and len(d["coverage"]["dropped"]) == 2
    assert "Unsupported claim" not in (root / "descriptive.json").read_text()


def test_repeated_dimension_keeps_the_analysis(client, tmp_path, monkeypatch):
    root, p, row, code = _correction_example(client, tmp_path)
    differs = {"dimension": "sample", "status": "differs", "paper_says": "Age 18 or older",
               "code_does": "Also keeps 17-year-olds", "paper_evidence": row["paper_evidence"], "code_evidence": [code]}
    later = {"dimension": "sample", "status": "consistent", "paper_says": "Adults", "code_does": "Selects adults"}
    _custom_profile(monkeypatch, "repeated", {
        "summary": "One sample difference", "reported_analyses": [
            row | {"dimensions": [*row["dimensions"], differs, later, differs | {"code_does": "Keeps everyone"}],
                   "summary": "The age threshold differs."},
        ],
    })
    response = client.put(p + "/descriptive", json={"profile": "repeated"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    analysis, = d["reported_analyses"]
    assert analysis["status"] == "differs" and analysis["differing_dimensions"] == ["sample"]
    dim, = analysis["dimensions"]
    assert dim["code_does"] == "Also keeps 17-year-olds"
    assert d["coverage"]["dropped"] == ["Repeated dimension checks omitted · 3"] and not d["coverage"]["complete"]


def test_repeated_dimension_with_unknown_status_never_wins():
    coverage = DescriptiveCoverage(paper_complete=True, complete=True)
    good = {"dimension": "sample", "status": "consistent"}
    for dims in ([{"dimension": "sample", "status": "bogus"}, good], [good, {"dimension": "sample"}],
                 [{"dimension": "sample", "status": ["differs"]}, good]):
        merged = descriptive._merge_repeated_dimensions({"reported_analyses": [{"dimensions": dims}]}, coverage)
        assert merged["reported_analyses"][0]["dimensions"] == [good]
    assert coverage.dropped == ["Repeated dimension checks omitted · 1"] * 3


def test_data_corrections_are_separate_questions(client, tmp_path, monkeypatch):
    from reprocrowd import badges

    root, p, row, code = _correction_example(client, tmp_path)
    assert client.post(p + "/targets", json=_or_target()).status_code == 201
    _spec_with_license(client, p)
    assert client.put(p + "/report", json={}).status_code == 201
    before = {f: (root / f).read_bytes() for f in ("comparison.json", "verdict.json") if (root / f).exists()}
    question = {
        "description": "A comment says the exported ages are off by one year. The script recalculates age from birth and visit years.",
        "question": "Which ages were used to determine eligibility?",
        "code_evidence": [code | {"line_start": 3, "line_end": 4,
                                  "quote": "# The exported age column is off by one year.\nage <- visit_year - birth_year"}],
    }
    _custom_profile(monkeypatch, "corrections", {
        "summary": "The age threshold matches.", "reported_analyses": [row], "data_corrections": [question],
    })
    response = client.put(p + "/descriptive", json={"profile": "corrections"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    assert d["counts"]["consistent"] == 1 and not d["code_only"]
    assert badges.descriptive(descriptive.Descriptive.model_validate(d)).level == "earned"
    item, = d["data_corrections"]
    assert item["code_evidence"][0]["verbatim"] and item["paper_disclosure"] == "Not described in the supplied paper text."
    html = (root / "report.html").read_text()
    for part in (item["question"], item["description"], item["paper_disclosure"], "inputs/prepare.Rmd:L3–L4"):
        assert part in html
    assert before == {f: (root / f).read_bytes() for f in ("comparison.json", "verdict.json") if (root / f).exists()}
    prompt = client.post(p + "/descriptive:preview", json={}).json()["prompt"]
    assert "data_corrections" in prompt and "routine cleaning" in prompt
    monkeypatch.setattr(cli, "call", lambda method, path: client.request(method, "/v1" + path).json())
    shown = CliRunner().invoke(cli.app, ["descriptive", "show", "desc-pkg"])
    assert item["question"] in shown.output and "inputs/prepare.Rmd:L3–L4" in shown.output
    item["code_evidence"][0]["verbatim"] = False
    with pytest.raises(ValidationError, match="only verified citations"):
        descriptive.Descriptive.model_validate(d)


def test_unverified_questions_do_not_lower_badge(client, tmp_path, monkeypatch):
    from reprocrowd import badges

    _, p, row, code = _correction_example(client, tmp_path)
    _custom_profile(monkeypatch, "bad-questions", {
        "summary": "The age threshold matches.", "reported_analyses": [row],
        "data_corrections": [
            {"description": "Unverified", "question": "Why?", "code_evidence": [code | {"quote": "Invented"}]},
            {"description": "Incomplete"},
        ],
    })
    response = client.put(p + "/descriptive", json={"profile": "bad-questions"})
    assert response.status_code == 201, response.text
    d = descriptive.Descriptive.model_validate(response.json()["descriptive"])
    assert not d.data_corrections and d.coverage.dropped_questions == 2
    assert d.coverage.complete and badges.descriptive(d).level == "earned"


def test_invalid_ranges_are_local_and_verified_differences_still_count(client, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas import json_schema

    _, p, row, code = _correction_example(client, tmp_path)
    bad = code | {"line_start": 0, "line_end": 999, "quote": "not in the script"}
    different = {"dimension": "sample", "status": "differs", "paper_says": "Age 18 or older",
                 "code_does": "Checks age", "paper_evidence": row["paper_evidence"], "code_evidence": [code]}
    _custom_profile(monkeypatch, "bad-ranges", {
        "summary": "Partial results.", "reported_analyses": [
            {"title": "Malformed"},
            row | {"dimensions": [different, different | {"dimension": "variable", "code_evidence": [bad]}]},
        ],
        "code_only": [{"kind": "step", "title": "Extra", "description": "A processing step.", "code_evidence": [bad]}],
    })
    response = client.put(p + "/descriptive", json={"profile": "bad-ranges"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    Draft202012Validator(json_schema("descriptive")).validate(d)
    checked, = d["reported_analyses"]
    assert checked["status"] == "differs" and checked["differing_dimensions"] == ["sample"]
    assert checked["dimensions"][0]["status"] == "unverified"
    assert not d["code_only"] and len(d["coverage"]["dropped"]) == 3


def test_mixed_citations_survive_on_every_item(client, tmp_path, monkeypatch):
    _, p, row, code = _correction_example(client, tmp_path)
    paper = row["paper_evidence"][0] | {"quote": "The participants were adults."}
    papers = [paper | {"passage": "missing"}, paper]
    codes = [{"path": "incomplete.R"}, code | {"quote": "Prepare the cohort.", "line_start": 1, "line_end": 9}, code]
    dim = row["dimensions"][0] | {"paper_evidence": papers, "code_evidence": codes}
    _custom_profile(monkeypatch, "mixed", {
        "summary": "The age threshold matches.",
        "reported_analyses": [row | {"dimensions": [dim], "code_evidence": codes, "paper_evidence": papers}],
        "code_only": [{"kind": "step", "title": "Filter", "description": "Filters records.", "code_evidence": codes}],
        "data_corrections": [{"question": "Which ages?", "description": "Recalculated.", "code_evidence": codes}],
    })
    response = client.put(p + "/descriptive", json={"profile": "mixed"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    assert d["coverage"]["complete"] and d["coverage"]["omitted_citations"] == 10
    assert not d["coverage"]["dropped"] and d["coverage"]["dropped_questions"] == 0
    kept, = d["reported_analyses"]
    check, = kept["dimensions"]
    assert kept["status"] == check["status"] == "consistent"
    for item in (kept, check, *d["code_only"], *d["data_corrections"]):
        citation, = item["code_evidence"]
        assert citation["line_start"] == citation["line_end"] == 5
    assert len(d["code_only"]) == len(d["data_corrections"]) == 1
    for item in (kept, check):
        citation, = item["paper_evidence"]
        assert citation["passage"] == paper["passage"] and not citation["verbatim"]


def test_two_chunks_and_prose_only_citation(client, tmp_path, monkeypatch):
    _, p, row, code = _correction_example(client, tmp_path)
    file = tmp_path / "chunks.qmd"
    file.write_text("Intro.\n```{r}\nfirst <- mean(age)\n```\nProse only.\n```{r}\nlast <- max(age)\n```\nEnd.\n")
    assert client.post(p + "/inputs", json={"path": str(file), "role": "code"}).status_code == 201
    both = code | {"path": "inputs/chunks.qmd", "line_start": 1, "line_end": 9,
                   "quote": "first <- mean(age) … last <- max(age)"}
    _custom_profile(monkeypatch, "chunks", {
        "summary": "Several summaries.",
        "reported_analyses": [row | {"code_evidence": [citation]} for citation in (
            both, both | {"line_start": 99, "line_end": 99}, both | {"quote": "Prose only."},
        )],
    })
    response = client.put(p + "/descriptive", json={"profile": "chunks"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    assert len(d["reported_analyses"]) == 2 and d["coverage"]["omitted_citations"] == 1
    assert d["coverage"]["repaired_citations"] == 2
    for kept in d["reported_analyses"]:
        citation, = kept["code_evidence"]
        assert (citation["line_start"], citation["line_end"]) == (3, 7)


def test_independent_dimensions_survive_failed_primary_evidence(client, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas import json_schema

    _, p, row, code = _correction_example(client, tmp_path)
    dim = row["dimensions"][0] | {"paper_evidence": row["paper_evidence"], "code_evidence": [code]}
    failed = {"dimension": "coding", "status": "consistent", "paper_says": "A", "code_does": "B",
              "code_evidence": [code | {"line_start": 99, "line_end": 99}],
              "paper_evidence": [row["paper_evidence"][0] | {"passage": "missing"}]}
    _custom_profile(monkeypatch, "independent", {
        "summary": "Results.", "reported_analyses": [row | {
            "paper_evidence": failed["paper_evidence"], "code_evidence": [code | {"path": "missing.R"}],
            "dimensions": [dim, failed],
        }],
    })
    response = client.put(p + "/descriptive", json={"profile": "independent"})
    assert response.status_code == 201, response.text
    d = response.json()["descriptive"]
    Draft202012Validator(json_schema("descriptive")).validate(d)
    checked, = d["reported_analyses"]
    assert checked["evidence_unverified"] and checked["status"] == "unclear"
    assert not checked["code_evidence"] and not checked["paper_evidence"]
    assert [dim["status"] for dim in checked["dimensions"]] == ["unverified", "consistent"]
    assert not d["coverage"]["complete"] and d["coverage"]["repaired_citations"] == 0

    # A row without its own evidence still needs a reason and a code location for every unclear dimension.
    vague = json.loads(json.dumps(d))
    vague["reported_analyses"][0]["dimensions"][1] |= {"status": "unclear", "note": None}
    assert not Draft202012Validator(json_schema("descriptive")).is_valid(vague)
    with pytest.raises(ValidationError, match="must explain the unresolved fact"):
        Descriptive.model_validate(vague)


@pytest.mark.parametrize("policy", [f"reprocrowd-descriptive/{n}" for n in range(1, 6)])
def test_paper_evidence_is_required_under_every_policy(client, tmp_path, monkeypatch, policy):
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas import json_schema

    _, p, row, _ = _correction_example(client, tmp_path)
    _custom_profile(monkeypatch, "supported", {"summary": "Results.", "reported_analyses": [row]})
    d = client.put(p + "/descriptive", json={"profile": "supported"}).json()["descriptive"]
    d["policy"] = d["basis"]["policy"] = policy
    validator = Draft202012Validator(json_schema("descriptive"))
    validator.validate(d)
    Descriptive.model_validate(d)
    d["reported_analyses"][0]["paper_evidence"] = []
    assert not validator.is_valid(d)
    with pytest.raises(ValidationError, match="missing analysis evidence"):
        Descriptive.model_validate(d)


def test_paper_locator_pair_required():
    from jsonschema import Draft202012Validator
    from reprocrowd.schemas import json_schema
    from reprocrowd.schemas.descriptive import PaperQuoteLlm

    validator = Draft202012Validator(json_schema("descriptive-llm-output")["$defs"]["PaperQuoteLlm"])
    for key in ("extraction", "passage"):
        data = {"quote": "A quote", key: "missing partner"}
        assert not validator.is_valid(data)
        with pytest.raises(ValidationError):
            PaperQuoteLlm.model_validate(data)


def _shared_example(client, tmp_path):
    pkg_id, root, p = _create_track_a_fixture_pkg(client, tmp_path, "shared", add_script=False, add_paper=False)
    paper = tmp_path / "paper.md"
    scoring = "We averaged two readings for each session."
    stats = "We reported the mean and variance of the scores and fitted a linear model by group."
    paper.write_text(f"# Methods\n\n{scoring} {stats}\n")
    assert client.post(p + "/fulltexts", json={"path": str(paper)}).status_code == 201
    script = tmp_path / "analysis.R"
    lines = ["score <- pmax(first, second)", "mean(score)", "lm(score ~ group)", "sd(score)"]
    script.write_text("\n".join(lines) + "\n")
    assert client.post(p + "/inputs", json={"path": str(script), "role": "code"}).status_code == 201

    def evidence(n):
        return {"paper_evidence": [{"quote": scoring if n == 1 else stats}],
                "code_evidence": [{"path": "inputs/analysis.R", "line_start": n, "line_end": n, "quote": lines[n - 1]}]}

    rule = {"id": 1, "dimension": "transformation", "paper_says": "Each session gets the average of its two readings.",
            "code_does": "Each session gets the higher reading.", **evidence(1)}
    analyses = []
    for n, (title, method, implementation) in enumerate([
        ("Mean score", "Mean", "Mean"), ("Group comparison", "Linear regression", "Linear regression"),
        ("Score variability", "Variance", "Standard deviation"),
    ], 2):
        check = {"dimension": "test", "paper_says": method, "code_does": implementation, "status": "consistent"}
        if method != implementation:
            check.update(status="differs", **evidence(n))
        analyses.append({"title": title, "paper_description": method, "summary": f"The code uses {implementation.lower()}.",
                         "found_in_code": True, "shared_difference_ids": [1], "dimensions": [check], **evidence(n)})
    return pkg_id, root, p, {"summary": "All three analyses use the same session scores. The measure of variability also differs.",
                             "reported_analyses": analyses, "shared_differences": [rule]}


def _shared_result(client, monkeypatch, p, output):
    _custom_profile(monkeypatch, "shared", output)
    response = client.put(p + "/descriptive", json={"profile": "shared"})
    assert response.status_code == 201, response.text
    return Descriptive.model_validate(response.json()["descriptive"])


def test_shared_difference_links_once_and_preserves_a_local_disagreement(client, tmp_path, monkeypatch):
    from reprocrowd import badges, descriptive_eval

    pkg_id, root, p, output = _shared_example(client, tmp_path)
    d = _shared_result(client, monkeypatch, p, output)
    assert d.coverage.complete and d.counts == {
        "consistent": 0, "differs": 3, "not_found_in_code": 0, "unclear": 0, "shared_differences": 1}
    [rule] = d.shared_differences
    assert rule.affected_analyses == ["D01", "D02", "D03"]
    assert [a.shared_difference_ids for a in d.reported_analyses] == [[1], [1], [1]]
    assert [a.differing_dimensions for a in d.reported_analyses] == [["transformation"], ["transformation"], ["test", "transformation"]]
    assert rule.paper_evidence[0].quote and rule.code_evidence[0].quote is None
    assert descriptive.for_export(d).shared_differences[0].paper_evidence[0].quote is None
    assert "1 shared difference affecting 3 analyses" in badges.descriptive(d).line
    citations = descriptive_eval._citations(d)
    assert [key for key in citations if key[0] == "S01"] == [("S01", "paper", None, 0), ("S01", "code", None, 0)]
    with pytest.raises(ValidationError, match="count must match"):
        Descriptive.model_validate(d.model_dump() | {"counts": {**d.counts, "differs": 1}})
    for change in ({"counts": {**d.counts, "shared_differences": 3}},
                   {"shared_differences": [rule.model_dump() | {"affected_analyses": ["D01", "D02"]}]}):
        with pytest.raises(ValidationError, match="shared difference"):
            Descriptive.model_validate(d.model_dump() | change)

    monkeypatch.setattr(cli, "call", lambda *_args, **_kw: client.get(p + "/descriptive").json())
    shown = CliRunner().invoke(cli.app, ["descriptive", "show", pkg_id])
    assert shown.exit_code == 0 and "· shared difference 1)" in shown.output
    assert "D01, D02, D03" in shown.output and "also affected by shared difference 1" in shown.output and "2 discrepancies affecting 3 of 3 analyses" in shown.output

    target = {"type": "number", "description": "Mean score", "expected": "4.2", "unreferenced": True, "note": "Synthetic"}
    assert client.post(p + "/targets", json=target).status_code == 201
    spec = {"source_bundle": {"license_info": {"redistribution_allowed": "unknown"}},
            "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}], "mappings": [],
            "blockers": [{"code": "private_data", "detail": "Readings unavailable", "target_ids": ["T001"]}]}
    assert client.put(p + "/original-code", json=spec).status_code in (200, 201)
    response = client.put(p + "/report", json={})
    assert response.status_code == 201, response.text
    html = (root / "report.html").read_text()
    assert html.count('id="desc-shared-1"') == 1 and html.count('href="#desc-shared-1"') == 6
    assert all(f'href="#desc-{a.id}">{a.id} · {a.title}' in html for a in d.reported_analyses)


@pytest.mark.parametrize("problem", [None, "bad_code", "bad_paper", "one_analysis", "duplicate", "dangling"])
def test_shared_difference_never_earns_a_clean_badge(client, tmp_path, monkeypatch, problem):
    from reprocrowd import badges

    _, _, p, output = _shared_example(client, tmp_path)
    rows = output["reported_analyses"]
    rows.pop()
    [rule] = output["shared_differences"]
    if problem == "bad_code":
        rule["code_evidence"][0]["quote"] = "missing <- 123"
    elif problem == "bad_paper":
        rule["paper_evidence"][0]["quote"] = "A sentence that does not occur in the paper."
    elif problem == "one_analysis":
        rows[1]["shared_difference_ids"] = []
    elif problem == "duplicate":
        output["shared_differences"].append(rule)
    elif problem == "dangling":
        output["shared_differences"] = []
    d = _shared_result(client, monkeypatch, p, output)
    # without the verified rule, nothing links the analyses to a difference
    assert badges.descriptive(d).level == ("partial" if problem else "not_earned") and d.counts["consistent"] == (2 if problem else 0)
    if problem:
        assert not d.coverage.complete and any("Shared difference 1" in warning for warning in d.coverage.dropped)
        assert not d.shared_differences and not any(a.shared_difference_ids for a in d.reported_analyses)
    else:
        assert d.coverage.complete and d.counts["shared_differences"] == 1


def test_single_call_covers_only_a_word_for_word_restatement(client, tmp_path, monkeypatch):
    """The first analysis repeats the shared difference in its own words. The second has another discrepancy that cites the
    same sentence and line, which must stay visible."""
    _, root, p, output = _shared_example(client, tmp_path)
    [rule] = output["shared_differences"]
    finding = {k: v for k, v in rule.items() if k != "id"} | {"status": "differs"}
    first, second, _ = output["reported_analyses"]
    first["dimensions"] = [finding]
    second["dimensions"].append(finding | {"paper_says": "Two readings per session.", "code_does": "Drops sessions with one reading."})
    d = _shared_result(client, monkeypatch, p, output)
    assert [[(c.dimension, c.shared_difference_id) for c in a.shared_dimensions] for a in d.reported_analyses] == [[("transformation", 1)], [], []]
    assert [[c.dimension for c in a.dimensions if c.status == "differs"] for a in d.reported_analyses] == [[], ["transformation"], ["test"]]
    assert d.counts == {"consistent": 0, "differs": 3, "not_found_in_code": 0, "unclear": 0, "shared_differences": 1}
    assert d.summary.startswith("3 discrepancies affecting 3 of 3 analyses (1 shared by several analyses, 2 specific to one analysis).\n\nAll three")

    spec = {"source_bundle": {"license_info": {"redistribution_allowed": "unknown"}},
            "entrypoints": [{"id": "E01", "path": "inputs/analysis.R", "runner": "r_script"}], "mappings": [],
            "blockers": [{"code": "private_data", "detail": "Readings unavailable", "target_ids": ["T001"]}]}
    target = {"type": "number", "description": "Mean score", "expected": "4.2", "unreferenced": True, "note": "Synthetic"}
    assert client.post(p + "/targets", json=target).status_code == 201
    assert client.put(p + "/original-code", json=spec).status_code in (200, 201)
    assert client.put(p + "/report", json={}).status_code == 201
    html = (root / "report.html").read_text()
    assert "<b>3</b> discrepancies affecting 3 of 3 analyses" in html and html.count("Reported under <a") == 1
    assert html.count(">S</span>") == 2  # the second analysis's own finding on that dimension takes precedence


def test_policy_5_keeps_an_analysis_consistent_apart_from_a_shared_difference(client, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator

    from reprocrowd import badges
    from reprocrowd.schemas import json_schema

    pkg_id, _, p, output = _shared_example(client, tmp_path)
    saved = _shared_result(client, monkeypatch, p, output).model_dump(mode="json")
    saved["policy"] = saved["basis"]["policy"] = "reprocrowd-descriptive/5"
    for row in saved["reported_analyses"][:2]:
        row.update(status="consistent", differing_dimensions=[])
    saved["reported_analyses"][2]["differing_dimensions"] = ["test"]
    saved["counts"].update(consistent=2, differs=1)
    Draft202012Validator(json_schema("descriptive")).validate(saved)
    old = Descriptive.model_validate(saved)
    assert badges.descriptive(old).level == "partial"
    assert badges.descriptive(old).line.startswith("2 of 3 analyses consistent on their own steps; 1 shared difference affecting 3 analyses")
    monkeypatch.setattr(cli, "call", lambda *_args, **_kw: {"descriptive": saved, "stale": False, "stale_reason": None})
    shown = CliRunner().invoke(cli.app, ["descriptive", "show", pkg_id])
    assert shown.exit_code == 0 and "D01 (consistent apart from shared difference 1)" in shown.output
    assert "2 consistent in the material inspected, 1 differs" in shown.output


def test_identical_citations_do_not_create_a_shared_difference(client, tmp_path, monkeypatch):
    _, _, p, output = _shared_example(client, tmp_path)
    rule, = output.pop("shared_differences")
    rule.pop("id")
    for row in output["reported_analyses"][:2]:
        row["shared_difference_ids"] = []
        row["dimensions"].append({**rule, "status": "differs"})
    output["reported_analyses"].pop()
    d = _shared_result(client, monkeypatch, p, output)
    assert d.coverage.complete and d.counts["differs"] == 2 and not d.shared_differences


def test_shared_links_agree_in_schema_and_python(client, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator

    from reprocrowd.schemas import json_schema

    _, _, p, output = _shared_example(client, tmp_path)
    saved = _shared_result(client, monkeypatch, p, output).model_dump(mode="json")
    validator = Draft202012Validator(json_schema("descriptive"))
    validator.validate(saved)

    def rejected(record):
        with pytest.raises(ValidationError):
            Descriptive.model_validate(record)
        assert not validator.is_valid(record)

    [rule] = saved["shared_differences"]
    reordered = saved | {"shared_differences": [rule | {"affected_analyses": rule["affected_analyses"][::-1]}]}
    Descriptive.model_validate(reordered)
    validator.validate(reordered)
    for ids in (["D01", "D01"], ["D01", "X02"], ["D01", "D2"], [f"D{i:02}" for i in range(1, 42)]):
        rejected(saved | {"shared_differences": [rule | {"affected_analyses": ids}]})
    for version in range(1, 5):  # 5 also allows shared differences
        old = f"reprocrowd-descriptive/{version}"
        rejected(saved | {"policy": old, "basis": saved["basis"] | {"policy": old}})
    rejected({k: v for k, v in saved.items() if k != "policy"})

    first, *others = saved["reported_analyses"]
    rejected(saved | {"reported_analyses": [first | {"shared_difference_ids": [1, 1]}, *others]})
    missing = first | {"status": "not_found_in_code", "dimensions": [], "code_evidence": []}
    rejected(saved | {"reported_analyses": [missing, *others],
                      "counts": saved["counts"] | {"consistent": 1, "not_found_in_code": 1}})


def test_check_eligibility_matches_build_context_coverage(client, tmp_path):
    """descriptive.check_eligibility agrees with build_context on backmatter skipping, paper budget, and omitted scripts."""
    from reprocrowd.schemas.descriptive import DescriptiveBudgets

    pid, folder, p = _create_track_a_fixture_pkg(client, tmp_path, name="elig-parity")
    pkg_obj = Package(pid, folder)
    # Add a second script larger than the first so we can force exactly one omission via code/script budget.
    first_len = len(descriptive._select_scripts(pkg_obj, DescriptiveBudgets(paper=200_000, code=200_000, script=200_000))[0][0].rendered_text)
    tight_code = max(1000, first_len + 500)
    big_script = tmp_path / "z_extra.py"
    big_script.write_text("# " + ("x" * (tight_code + 500)) + "\nprint(1)\n")
    assert client.post(p + "/inputs", json={"path": str(big_script), "role": "code"}).status_code == 201

    # Add a large standalone References (backmatter) section to the parsed extraction so total length exceeds the
    # tight budget below ONLY if backmatter were erroneously counted.
    ex_res = pkg_obj.load().by_kind("extraction")[0]
    ex_path = pkg_obj.path(ex_res.path)
    doc_data = json.loads(ex_path.read_text(encoding="utf-8"))
    doc_data["sections"].append({
        "id": "sec99",
        "title": "References",
        "level": 1,
        "paragraphs": [{
            "id": "sec99.p1",
            "sentences": [{"id": "sec99.p1.s1", "text": "Ref " * 1200}],
        }],
    })
    ex_path.write_text(json.dumps(doc_data, indent=2) + "\n", encoding="utf-8")
    with pkg_obj.edit() as m:
        pkg_obj.refresh(m, ex_res.name)

    # Measure exact non-backmatter paper length from build_context under generous budgets.
    full_ctx = descriptive.build_context(pkg_obj, DescriptiveBudgets(paper=200_000, code=200_000, script=200_000))
    non_bm_len = len(full_ctx.sent_paper_text)
    assert full_ctx.coverage.complete is True

    for limits in (
        DescriptiveBudgets(paper=200_000, code=200_000, script=200_000),              # fits easily
        DescriptiveBudgets(paper=non_bm_len + 10, code=200_000, script=200_000),     # fits only because backmatter is skipped
        DescriptiveBudgets(paper=max(1000, non_bm_len - 50), code=200_000, script=200_000),  # paper over budget
        DescriptiveBudgets(paper=200_000, code=tight_code, script=tight_code),       # second script omitted
        DescriptiveBudgets(paper=max(1000, non_bm_len - 50), code=tight_code, script=tight_code),  # both over budget
    ):
        ctx = descriptive.build_context(pkg_obj, limits)
        complete, omitted_count = descriptive.check_eligibility(pkg_obj, limits)
        assert (complete, omitted_count) == (ctx.coverage.complete, len(ctx.coverage.omitted)), limits

    # Plain-text fulltext fallback parity (under and over paper budget).
    pid_md, folder_md, p_md = _create_track_a_fixture_pkg(client, tmp_path, name="elig-md", add_paper=False)
    pkg_md = Package(pid_md, folder_md)
    md_file = tmp_path / "article.md"
    md_file.write_text("# Methods\n" + ("We fit a linear regression model. " * 60) + "\n")
    assert client.post(p_md + "/fulltexts", json={"path": str(md_file)}).status_code == 201
    for paper_limit in (20_000, 1000):
        limits = DescriptiveBudgets(paper=paper_limit, code=50_000, script=50_000)
        ctx = descriptive.build_context(pkg_md, limits)
        assert descriptive.check_eligibility(pkg_md, limits) == (ctx.coverage.complete, len(ctx.coverage.omitted))
