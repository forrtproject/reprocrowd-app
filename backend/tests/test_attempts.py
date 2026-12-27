"""Track B: the blinded first attempt, its freeze when the comparison is revealed, and informed revisions (#90)."""
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest
from fake_snakemake import snakefile
from test_api import problem
from test_jobs import wait
from test_run import REF, package_with_targets

from reprocrowd import blinding, recreation, report
from reprocrowd.attempts import _result_words, record_revision, summarize
from reprocrowd.package import Registry
from reprocrowd.schemas.attempts import AgentJob, Attempt, AttemptBrief, AttemptOutcome, AttemptsFile, Blinding, RevisionChange
from reprocrowd.schemas.common import now
from reprocrowd.schemas.comparison import MATCHING
from reprocrowd.schemas.curation import Target

MASKED = ("macos_sandbox_exec", "linux_bwrap")
EXPECTED = ("2.31", "512.4")


def P(pkg):
    return f"/v1/packages/{pkg}"


def attempts(client, pkg):
    return client.get(P(pkg) + "/attempts").json()


def run(client, pkg, runs=1):
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "run", "runs": runs}).json()["id"])
    return job


def first_attempt(client, pkg) -> Path:
    """A package whose blinded first attempt the probe agent wrote; returns the package root."""
    root = package_with_targets(client, pkg)
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    assert job["status"] == "succeeded", job
    return root


def test_the_first_attempt_gets_no_expected_values(client, pkg):
    root = package_with_targets(client, pkg)
    preview = client.post(P(pkg) + "/jobs:preview", json={"type": "codegen", "profile": "probe"}).json()
    assert "first, blinded attempt" in preview["prompt"] and "jobs/blind/targets.json" in preview["prompt"]
    assert "results_schema.json: the reproduction targets" not in preview["prompt"]
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    assert job["status"] == "succeeded", job

    sent = (root / "jobs" / job["id"] / "stdin.txt").read_text()
    blind_files = {k: (root / v).read_text() for k, v in blinding.FILES.items()}
    for text in (sent, *blind_files.values()):
        assert not any(v in text for v in EXPECTED), text
    targets = {t["id"]: t for t in json.loads(blind_files["targets"])["results"]}
    assert set(targets) == {"T001", "T002", "T003", "T004"}
    assert all("expected" not in t and "printed" not in t and "refs" not in t for t in targets.values())
    assert targets["T003"]["table_layout"] == [["Group", "M"], ["A", None]]
    # The master script's source-text comments withhold the passage the targets cite.
    assert "[withheld: reports T001" in (root / "Snakefile").read_text() or "[withheld" in sent

    rec = attempts(client, pkg)
    assert rec["stage"] == "first"
    first = rec["record"]["attempts"][0]
    b = first["agent_jobs"][0]["blinding"]
    assert first["kind"] == "first" and not first["frozen"]
    assert b["provided"] and {d["path"] for d in b["provided"]} == set(blinding.FILES.values())
    assert b["limits"] and "prompt" in {d["path"] for d in b["scanned"]}
    probe = json.loads((root / "probe.json").read_text())
    if b["file_mask"] in MASKED:
        assert b["status"] in ("blinded", "partial") and "results_schema.json" in b["withheld_files"]
        assert probe["jobs/blind/targets.json"] and not probe["results_schema.json"] and not probe["targets.json"]
    else:  # no OS file mask: never called blinded
        assert b["status"] == "unverified"


def test_reveal_freezes_the_first_attempt_and_repeat_runs_stay_in_it(client, pkg):
    root = first_attempt(client, pkg)
    # The agent wrote outputs/results.json itself, without a run: not comparable in the first attempt.
    problem(client.get(P(pkg) + "/comparison"), 409, "run_required")
    job = run(client, pkg)
    assert job["status"] == "succeeded", job
    if job["request"]["code_context"] in MASKED:  # analysis runs never read the expected values
        assert (root / "outputs" / "probe.txt").read_text() == "hidden"
    job2 = run(client, pkg, runs=2)
    assert job2["status"] == "succeeded"
    first = attempts(client, pkg)["record"]["attempts"][0]
    assert [r["repeat"] for r in first["runs"]] == [False, True] and not first["frozen"]

    c = client.get(P(pkg) + "/comparison").json()
    assert c["summary"] == {"match": 3, "missing": 1}
    rec = attempts(client, pkg)
    first = rec["record"]["attempts"][0]
    assert first["frozen"] and first["outcome"]["reason"] == "comparison_revealed"
    assert first["outcome"]["matched"] == 3 and first["outcome"]["total"] == 3 and first["outcome"]["run_job"] == job2["id"]
    assert first["edited_outside_agent"] is False
    assert rec["stage"] == "revision" and rec["summary"]["headline"].endswith("3 of 3 matched. No informed revisions.")
    # Now a coding agent is informed: no blinded prompt.
    preview = client.post(P(pkg) + "/jobs:preview", json={"type": "codegen", "profile": "probe"}).json()
    assert "results_schema.json: the reproduction targets" in preview["prompt"]
    # An unchanged run after the freeze is a repeat run, not a revision.
    run(client, pkg)
    rec = attempts(client, pkg)["record"]
    assert len(rec["attempts"]) == 1 and rec["attempts"][0]["runs"][-1]["repeat"]
    # Going back to a draft the first attempt ran before the freeze is a revision, not a repeat of the frozen attempt.
    script = root / "Snakefile"
    frozen_code = script.read_text()
    script.write_text(frozen_code + "\n# draft\n")
    run(client, pkg)
    script.write_text(frozen_code + "\n# draft\n# again\n")
    run(client, pkg)
    script.write_text(frozen_code + "\n# draft\n")
    run(client, pkg)
    kinds = [(a["kind"], len(a["runs"])) for a in attempts(client, pkg)["record"]["attempts"]]
    assert kinds == [("first", 3), ("revision", 1), ("revision", 1), ("revision", 1)]


def test_revisions_show_gains_losses_scope_and_rationale(client, pkg):
    root = first_attempt(client, pkg)
    run(client, pkg)
    client.get(P(pkg) + "/comparison")
    script = root / "Snakefile"
    script.write_text(script.read_text().replace("2.3149", "2.5"))
    assert run(client, pkg)["status"] == "succeeded"
    s = attempts(client, pkg)["summary"]
    assert s["revisions"] == 1 and s["rationale_missing"] == [2]
    assert s["headline"].endswith("After 1 informed revision: 2 of 3 matched.")
    lost = {c["target"]: c for c in s["changes"] if c["change"] != "unchanged"}
    assert lost == {"T001": lost["T001"]} and lost["T001"]["change"] == "lost" and lost["T001"]["changed_in"] == 2
    problem(client.put(P(pkg) + "/attempts/1/rationale", json={"rationale": "x"}), 409, "first_attempt")
    problem(client.put(P(pkg) + "/attempts/2/rationale", json={"rationale": "x", "changes": [{"basis": "ambiguity", "targets": ["T999"], "note": "n"}]}),
            422, "invalid_reference")
    r = client.put(P(pkg) + "/attempts/2/rationale", json={"rationale": "The paper does not say how the CI is computed.",
                                                          "changes": [{"basis": "ambiguity", "targets": ["T001"], "note": "Wald instead of profile CI"}]})
    assert r.status_code == 200 and r.json()["changes"][0]["basis"] == "ambiguity"
    assert script.read_text().count("2.5") and attempts(client, pkg)["record"]["attempts"][1]["outcome"]["script_diff"].count("+")

    # A changed target set is a scope change, shown with its own denominator.
    assert client.post(P(pkg) + "/targets", json={"type": "number", "description": "extra", "expected": 9.99, "decimals": 2,
                                                  "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]}).status_code == 201
    assert client.put(P(pkg) + "/script", json={"template": "snakemake", "on_modified": "keep"}).is_success
    run(client, pkg)
    s = attempts(client, pkg)["summary"]
    assert s["scope_changed"] and s["added"] == ["T005"] and "scope changed: 1 target added" in s["headline"]

    # An explicit revision with its rationale; the coding agent joins it, informed.
    a = client.post(P(pkg) + "/attempts", json={"rationale": "Try the stated exclusion rule", "changes": [
        {"basis": "departure", "targets": ["T001"], "note": "drops outliers although the paper keeps them"}]})
    assert a.status_code == 201 and a.json()["number"] == 4
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    rec = attempts(client, pkg)["record"]["attempts"]
    assert rec[3]["agent_jobs"][0]["job"] == job["id"] and rec[3]["blinding_status"] == "not_blinded"
    run(client, pkg)

    rep = client.put(P(pkg) + "/report", json={})
    assert rep.is_success, rep.text
    assert rep.json()["attempts"]["first"]["matched"] == 3
    # T001 matches again in the latest, but its regression in revision 1 stays visible.
    t001, = [c for c in rep.json()["attempts"]["changes"] if c["target"] == "T001"]
    assert t001["change"] == "unchanged" and t001["lost_in"] == [2]
    html = (root / "report.html").read_text()
    assert "First attempt and revisions" in html and "Departs from a method the paper states" in html
    assert "After 3 informed revisions" in html and "added to the targets" in html
    assert "Stopped matching in revision 1; matches again in the latest" in html
    archive = client.put(P(pkg) + "/archive")
    assert archive.is_success, archive.text
    with zipfile.ZipFile(root / archive.json()["path"]) as z:
        shared = json.loads(z.read("attempts.json"))
        assert len(shared["attempts"]) == 4 and "First attempt and revisions" in z.read("report.html").decode()
        # The shared diffs show analysis code only: never the local agent prompt, notes or data the agent left.
        diffs = "".join(a["outcome"].get("script_diff") or "" for a in shared["attempts"] if a.get("outcome"))
        assert "Snakefile" in diffs and "probe.json" not in diffs and "AGENT_PROMPT.md" not in diffs
    # The record changed after the report: the report must be regenerated first.
    client.put(P(pkg) + "/attempts/2/rationale", json={"rationale": "edited later"})
    problem(client.put(P(pkg) + "/archive"), 409, "report_stale")


def test_a_failed_first_attempt_is_preserved(client, pkg):
    root = first_attempt(client, pkg)
    (root / "Snakefile").write_text(snakefile("raise SystemExit('boom')\n"))
    assert run(client, pkg)["status"] == "failed"
    problem(client.get(P(pkg) + "/comparison"), 409, "results_missing")
    assert client.post(P(pkg) + "/attempts", json={"rationale": "fix the crash", "changes": [
        {"basis": "correction", "note": "the script exited early"}]}).status_code == 201
    s = attempts(client, pkg)["summary"]
    assert s["first"]["run_status"] == "run_failed" and s["first"]["matched"] is None
    assert "): run failed." in s["headline"]
    assert attempts(client, pkg)["record"]["attempts"][0]["frozen"]


def test_a_leak_in_the_prompt_is_refused_and_unblinded_runs_are_recorded(client, pkg):
    package_with_targets(client, pkg)
    err = problem(client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe", "instructions": "Aim for 512.4 ms."}), 409, "blinding_leak")
    assert err["leaks"][0]["where"] == "prompt" and err["leaks"][0]["target"] == "T003"
    compact = {"type": "codegen", "profile": "probe", "instructions": "95% CI [512.4,530.1]"}
    assert problem(client.post(P(pkg) + "/jobs", json=compact), 409, "blinding_leak")["leaks"][0]["target"] == "T003"
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe", "blind": False,
                                                                "instructions": "Aim for 512.4 ms."}).json()["id"])
    assert job["request"]["blind"] == "not_blinded"
    first = attempts(client, pkg)["record"]["attempts"][0]
    assert first["blinding_status"] == "not_blinded"


def test_without_an_os_mask_the_attempt_is_never_called_blinded(client, pkg, monkeypatch):
    package_with_targets(client, pkg)
    monkeypatch.setattr("reprocrowd.codegen.recreation.access", lambda pkg: recreation.Access("data_only", [], []))
    wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    b = attempts(client, pkg)["record"]["attempts"][0]["agent_jobs"][0]["blinding"]
    assert b["status"] == "unverified" and b["withheld_files"] == [] and "not called blinded" in b["summary"]


def test_a_staged_first_attempt_holds_the_blinded_files_and_not_the_originals(client, pkg, monkeypatch):
    """No OS sandbox (Windows): the agent and the runs work in staged copies. The agent's copy holds the blinded files and
    not the originals, and is searched like a masked view; the attempt is still not called blinded, since the originals
    stay readable on the computer. The first reveal freezes the attempt as usual."""
    from reprocrowd import sandbox

    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    stages = lambda: set(Path(__import__("tempfile").gettempdir()).glob("reprocrowd-stage-*"))  # noqa: E731
    before = stages()
    root = first_attempt(client, pkg)
    probe = json.loads((root / "probe.json").read_text())  # what the agent could read, copied back from its staged copy
    assert probe["jobs/blind/targets.json"] and not probe["results_schema.json"] and not probe["targets.json"]
    b = attempts(client, pkg)["record"]["attempts"][0]["agent_jobs"][0]["blinding"]
    assert (b["status"], b["file_mask"]) == ("unverified", "staged") and "results_schema.json" in b["withheld_files"]
    assert "staged copy" in b["summary"] and "not called blinded" in b["summary"]
    job = run(client, pkg)
    assert job["status"] == "succeeded" and job["request"]["code_context"] == "staged", job
    assert (root / "outputs" / "probe.txt").read_text() == "hidden"  # the run's copy had no expected values either
    c = client.get(P(pkg) + "/comparison").json()
    assert c["summary"] == {"match": 3, "missing": 1}
    first = attempts(client, pkg)["record"]["attempts"][0]
    assert first["frozen"] and first["outcome"]["reason"] == "comparison_revealed"
    assert stages() - before == set()  # every staged copy this test made was removed


def test_code_written_without_the_agent_is_not_recorded_as_blinded(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "Snakefile").write_text(snakefile((Path(__file__).with_name("probe_analysis.py")).read_text()))
    run(client, pkg)
    assert attempts(client, pkg)["record"]["recorded_from_start"]  # the run being recorded is not earlier history
    client.get(P(pkg) + "/comparison")
    s = attempts(client, pkg)["summary"]
    assert s["first"]["blinding_status"] == "not_recorded" and "blinding not recorded" in s["headline"]


def test_any_comparison_freezes_the_first_attempt_even_without_recorded_work(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs" / "results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.31}]}))
    assert client.get(P(pkg) + "/comparison").is_success  # results written by hand, no job at all
    rec = attempts(client, pkg)
    assert rec["stage"] == "revision" and rec["record"]["attempts"][0]["frozen"]
    assert rec["record"]["attempts"][0]["blinding_status"] == "not_recorded"
    # A coding agent after it is informed, never a blinded first attempt.
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    rec = attempts(client, pkg)["record"]
    assert rec["attempts"][-1]["kind"] == "revision" and rec["attempts"][-1]["agent_jobs"][0]["job"] == job["id"]
    assert rec["attempts"][-1]["blinding_status"] == "not_blinded"
    assert rec["attempts"][0]["outcome"]["run_status"] == "no_run"
    assert run(client, pkg)["status"] == "succeeded"
    assert client.put(P(pkg) + "/report", json={}).is_success
    html = (root / "report.html").read_text(encoding="utf-8")
    assert "No run was recorded for the first attempt" in html and "Its failure alone" not in html


def test_results_subsections_are_withheld():
    from types import SimpleNamespace as NS

    doc = NS(sections=[NS(id="sec1", level=1, title="Methods"), NS(id="sec2", level=1, title="Results"),
                       NS(id="sec3", level=2, title="Study 1"), NS(id="sec4", level=3, title="Primary outcome"),
                       NS(id="sec5", level=1, title="General Discussion"), NS(id="sec6", level=2, title="Implications"),
                       NS(id="sec7", level=1, title="Data availability")])
    view = blinding.BlindView.__new__(blinding.BlindView)
    view.passages, view._results = NS(doc=lambda name: doc), {}
    assert view.results_sections("ex") == {"sec2", "sec3", "sec4", "sec5", "sec6"}


def test_values_are_matched_as_printed_numbers():
    ref = [{"extraction": "ex", "id": "sec1.p1.s1"}]
    targets = [Target(id="T001", type="number", description="m", expected=0.17, printed=".170", refs=ref),
               Target(id="T002", type="number", description="p", expected=0.001, comparator="<", refs=ref),
               Target(id="T003", type="table", description="t", expected=[["Group", "M", "N"], ["A", "512.40", "12"]], refs=ref)]
    values = {v.printed: v for v in blinding.withheld_values(targets)}
    assert values[".170"].distinctive and values["512.40"].distinctive
    assert not values["0.001"].distinctive and not values["12"].distinctive
    r = blinding.Redactor(list(values.values()))
    assert r("M = 0.17 (SD = 2), RT 512.4 ms, R 4.2.1, T001, n = 12") == "M = [withheld] (SD = 2), RT [withheld] ms, R 4.2.1, T001, n = 12"
    assert r.short_seen == {"12"} and r.redacted == {".170", "512.40"}
    assert [v.value for v in r.find("value −0.170 and 1,234")] == [Decimal("0.170")]
    assert r("RT 512.4ms, 512.40ms") == "RT [withheld]ms, [withheld]ms"  # a unit attached to the number
    # The same value printed twice, once padded: trailing zeros add no digits, so neither printing is searched for.
    same = blinding.withheld_values([Target(id="T004", type="table", description="t", expected=[["G", "M"], ["A", "1"], ["B", "1.00"]], refs=ref)])
    assert [(v.printed, v.distinctive) for v in same] == [("1", False)]
    assert blinding.Redactor(same).find("Rules: 1. Write JSON") == []
    # Each number of a compound cell, and of a row label, is withheld.
    compound = blinding.withheld_values([Target(id="T005", type="table", description="t",
                                                expected=[["G", "M (SD)"], ["A (n = 123)", "512.4 (12.3)"]], refs=ref)])
    assert {v.printed for v in compound if v.distinctive} == {"123", "512.4", "12.3"}


@pytest.mark.parametrize("text,numbers", [
    ("[2.31,0.5]", "2.31 0.5"), ("T001,2.31,.04", "2.31 .04"), ("c(1,2.31)", "2.31"), ("[−0.09,0.16]", "0.09 0.16"),
    ("1.2e-3,4.5", "1.2e-3 4.5"),
    ("1,234.5,0.3 1,234,567.8", "1234.5 0.3 1234567.8"),  # thousands
    ("Smith 2012,196.2,8,467.4,90.1", "196.2 467.4 90.1"),  # columns, not 8,467.4
    ("1,234 F(2,145) 512,530", "1234 2145 512530"),  # ambiguous: read as thousands
    ("12,34 T001,512", ""), ("R 4.2.1,0.5.2 v4.2.1", ""),
])
def test_commas_beside_decimals_separate_values(text, numbers):
    assert [d for *_, d in blinding.numbers_in(text)] == [Decimal(n) for n in numbers.split()]


def test_each_number_of_an_interval_without_a_space_is_withheld():
    t = Target(id="T001", type="table", description="t", expected=[["G", "b [CI]"], ["A", "0.52 [0.123,0.456]"]],
               refs=[{"extraction": "ex", "id": "sec1.p1.s1"}])
    values = blinding.withheld_values([t])
    assert {v.printed for v in values} == {"0.52", "0.123", "0.456"}
    assert blinding.Redactor(values)("b = 0.52, CI [0.123,0.456]") == "b = [withheld], CI [[withheld],[withheld]]"


def test_trailing_zeros_are_formatting_not_digits():
    ref = [{"extraction": "ex", "id": "sec1.p1.s1"}]

    def distinctive(printed):
        t = Target(id="T001", type="number", description="v", expected=float(printed), printed=printed, refs=ref)
        return blinding.withheld_values([t])[0].distinctive

    for printed in ("0.00", "1.0", "1.00", "2.00", "15.0", "95.0", "100", "1000", "0.50", "0.050", "1.0e-3", "25"):
        assert not distinctive(printed), printed
    for printed in (".170", "512.40", "512.00", "512", "123", "2.31", "2.5", "1.2e-3", "2020"):
        assert distinctive(printed), printed
    # A padded integer still finds the integer, and targets sharing a value are all named.
    two = [Target(id="T001", type="number", description="n", expected=512, printed="512", refs=ref),
           Target(id="T002", type="number", description="m", expected=512.0, printed="512.00", refs=ref)]
    r = blinding.Redactor(blinding.withheld_values(two))
    assert sorted(v.target for v in r.find("N = 512")) == ["T001", "T002"]
    assert r("N = 512, M = 512.0") == "N = [withheld], M = [withheld]"


def test_reproCrowds_own_wording_and_schemas_are_not_searched(client, pkg):
    root = package_with_targets(client, pkg)
    # A year matches the bundled JSON schemas' "draft/2020-12"; 7.00 matches the prompt's numbered rule "7.".
    for t in ({"type": "number", "description": "year", "expected": 2020, "decimals": 0},
              {"type": "number", "description": "count", "expected": 7.0, "printed": "7.00", "decimals": 2}):
        assert client.post(P(pkg) + "/targets", json=t | {"refs": REF}).status_code == 201
    assert client.put(P(pkg) + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).status_code in (200, 201)
    assert "2020" in (root / "schemas/results-output.schema.json").read_text()
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    assert job["status"] == "succeeded", job
    b = attempts(client, pkg)["record"]["attempts"][0]["agent_jobs"][0]["blinding"]
    assert not [x for x in b["leaks"] if x["where"].startswith("schemas/") or x["where"] in ("prompt", "AGENT_PROMPT.md")]
    assert any(n.startswith("prompt: ReproCrowd's own wording") for n in b["not_scanned"])
    assert "7.00" not in b["short_values_visible"], b["short_values_visible"]
    if b["file_mask"] in MASKED:
        assert any(n.startswith("schemas/") for n in b["not_scanned"])
        assert any(n.startswith("AGENT_PROMPT.md") for n in b["not_scanned"])


def test_a_stale_or_edited_agent_prompt_is_searched(client, pkg, tmp_path):
    root = package_with_targets(client, pkg)
    from test_api import FIXTURES

    def searched():
        return "AGENT_PROMPT.md" in {p.name for p in blinding._readable(recreation_pkg(pkg), [])[0]}

    assert not searched() and not any(p.parts[-2] == "schemas" for p in blinding._readable(recreation_pkg(pkg), [])[0])
    # A note added after the prompt was written: the saved copy no longer matches what the search covers.
    assert client.post(P(pkg) + "/inputs", json={"path": str(FIXTURES / "data.csv"), "note": "raw RTs"}).is_success
    assert searched()
    assert client.put(P(pkg) + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).status_code in (200, 201)
    assert not searched()
    (root / "AGENT_PROMPT.md").write_text((root / "AGENT_PROMPT.md").read_text() + "\nAim for 512.4 ms.\n")
    assert searched()
    # A note pasted on Windows (CRLF) still counts as generated once the prompt is rewritten.
    (tmp_path / "more.csv").write_text("rt\n1\n")
    r = client.post(P(pkg) + "/inputs", json={"path": str(tmp_path / "more.csv"), "note": "two\r\nlines"})
    assert r.is_success, r.json()
    assert client.put(P(pkg) + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).status_code in (200, 201)
    assert not searched()


def test_an_input_path_is_searched_with_the_prompt(client, pkg, tmp_path):
    package_with_targets(client, pkg)
    data = tmp_path / "rt-512.4.csv"
    data.write_text("rt\n1\n")
    assert client.post(P(pkg) + "/inputs", json={"path": str(data)}).is_success
    err = problem(client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}), 409, "blinding_leak")
    assert err["leaks"][0]["where"] == "prompt" and err["leaks"][0]["target"] == "T003"


def test_an_input_note_is_still_searched(client, pkg):
    package_with_targets(client, pkg)
    from test_api import FIXTURES
    assert client.post(P(pkg) + "/inputs", json={"path": str(FIXTURES / "data.csv"), "note": "RTs; the mean is 512.4 ms"}).is_success
    err = problem(client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}), 409, "blinding_leak")
    assert err["leaks"][0]["where"] == "prompt" and err["leaks"][0]["target"] == "T003"


def test_a_cited_caption_withholds_its_table(client, pkg):
    root = package_with_targets(client, pkg)
    doc = json.loads((root / "extractions/ex-paper-tei.json").read_text())
    table = doc["tables"][0]
    caption = table["caption"][0]["id"]
    assert client.patch(P(pkg) + "/targets/T003", json={"refs": [{"extraction": "ex-paper-tei", "id": caption}]}).is_success
    view = blinding.BlindView(recreation_pkg(pkg))
    assert f"[withheld: reports T003]" in view.paper().split(f"[{table['id']}]")[1].split("\n## ")[0]


def recreation_pkg(pkg):
    return Registry().get(pkg)


def test_original_code_packages_have_no_attempts(client, pkg):
    with Registry().get(pkg).edit() as m:
        m.reprocrowd.track = "original_code"
    problem(client.get(P(pkg) + "/attempts"), 409, "track_mismatch")


def test_bubblewrap_hides_single_files(tmp_path):
    (tmp_path / "inputs").mkdir()
    secret = tmp_path / "results_schema.json"
    secret.write_text("{}")
    argv = recreation.Access("linux_bwrap", [], [tmp_path / "inputs", secret]).wrap(["agent"])
    i = argv.index(str(secret))
    assert argv[i - 2:i + 1] == ["--ro-bind", "/dev/null", str(secret)]


def test_automated_revision_after_a_report_that_predates_attempts(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "report.html").write_text("<html>an older version's report</html>")
    agent = AgentJob(job="editor", started_at=now(), allow_exec=False, status="succeeded",
                     blinding=Blinding(status="not_blinded", summary="After comparison"))
    change = RevisionChange(basis="correction", targets=["T001"], note="Correct the subtraction order.")
    record_revision(Registry().get(pkg), agent, change.note, [change])
    rec = attempts(client, pkg)["record"]
    first, latest = rec["attempts"]
    assert not rec["recorded_from_start"] and first["frozen"] and first["blinding_status"] == "not_recorded"
    assert latest["kind"] == "revision" and latest["rationale"] == change.note and latest["agent_jobs"][0]["job"] == agent.job


def test_a_package_reported_before_the_record_has_no_blinded_first_attempt(client, pkg):
    root = package_with_targets(client, pkg)
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs" / "results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.31}]}))
    package = Registry().get(pkg)
    with package.edit() as manifest:
        report._put_report(package, manifest, "<html>an older version's report</html>")
    assert client.get(P(pkg) + "/comparison").is_success
    assert not (root / "attempts.json").exists()  # viewing it changes nothing, so the older report stays current
    rec = attempts(client, pkg)
    assert rec["stage"] == "revision" and rec["record"] is None
    job = wait(client, pkg, client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    rec = attempts(client, pkg)
    first, latest = rec["record"]["attempts"][0], rec["record"]["attempts"][-1]
    assert first["frozen"] and first["blinding_status"] == "not_recorded" and not rec["record"]["recorded_from_start"]
    assert latest["kind"] == "revision" and latest["agent_jobs"][0]["job"] == job["id"]
    assert "comparisons were shown before this record began" in rec["summary"]["headline"]
    run(client, pkg)  # the revision's outcome is reported, with no first-attempt counts to compare against
    s = attempts(client, pkg)["summary"]
    assert s["revisions"] == 1 and "After 1 informed revision: 3 of 3 matched." in s["headline"] and not s["changes"]
    assert client.put(P(pkg) + "/report", json={}).is_success
    html = (root / "report.html").read_text(encoding="utf-8")
    assert "does not establish that the first attempt was fully blinded" in html
    assert "what the description alone supports" not in html


def test_a_cli_refused_inside_the_sandbox_is_refused_before_blinding(client, pkg, monkeypatch):
    import sys
    package_with_targets(client, pkg)
    # The probe agent stands in for a CLI that keeps its sign-in in the keyring (agy).
    monkeypatch.setitem(recreation.KEYRING_LOGIN, Path(sys.executable).stem.lower(), ("Probe", "PROBE_KEY"))
    monkeypatch.delenv("PROBE_KEY", raising=False)
    monkeypatch.setattr("reprocrowd.codegen.recreation.access", lambda pkg: recreation.Access("linux_bwrap", [], []))
    def prepare(*a, **kw): raise AssertionError("blinding prepared for a CLI that is refused")
    monkeypatch.setattr("reprocrowd.codegen.blinding.prepare", prepare)
    problem(client.post(P(pkg) + "/jobs", json={"type": "codegen", "profile": "probe"}), 409, "isolation_unavailable")
    assert not (attempts(client, pkg).get("record") or {}).get("attempts")


def test_counts_recorded_under_the_earlier_rule_say_so():
    brief = dict(number=2, kind="revision", blinding_status=None, run_status="succeeded", matched=26, partial=None, within=13, total=44, frozen=True, rationale=None)
    assert _result_words(AttemptBrief.model_construct(**brief)) == "26 of 44 matched under the earlier comparison rule"
    assert _result_words(AttemptBrief.model_construct(**brief | {"within": None})) == "26 of 44 matched"


def test_a_target_that_matched_and_then_became_a_rounding_match_was_gained_when_it_first_matched():
    def attempt(number, status, targets=("T001",)):
        outcome = AttemptOutcome(recorded_at=now(), reason="run", run_status="succeeded", targets=list(targets), statuses={t: status for t in targets},
                                 matched=status in MATCHING, total=len(targets))
        return Attempt(number=number, kind="first" if number == 1 else "revision", opened_at=now(), frozen=True, blinding_status="not_blinded", outcome=outcome)

    for statuses, change in ((["deviation", "match", "rounding_match"], ("gained", 2)), (["rounding_match", "partial", "deviation"], ("lost", 2)),
                             (["match", "deviation", "rounding_match"], ("unchanged", None))):
        f = AttemptsFile(recorded_from_start=True, attempts=[attempt(n, s) for n, s in enumerate(statuses, 1)])
        [c] = summarize(None, f).changes
        assert (c.change, c.changed_in) == change
    f = AttemptsFile(recorded_from_start=True, attempts=[attempt(1, "match", ()), attempt(2, "deviation"), attempt(3, "match")])
    [c] = summarize(None, f).changes
    assert (c.change, c.changed_in) == ("added", 2)  # its later results are no change of scope
