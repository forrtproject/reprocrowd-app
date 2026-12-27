"""The unattended Recreation workflow can debug once before it reveals anything."""
import json
from hashlib import sha256
from pathlib import Path

import pytest

from reprocrowd import attempts, automation, blinding, codegen, correction
from reprocrowd.config import settings
from reprocrowd.errors import conflict
from reprocrowd.package import Package
from reprocrowd.schemas.common import now
from reprocrowd.schemas.jobs import Job, RunResult
from reprocrowd.schemas.manifest import OtherMeta
from reprocrowd.schemas import SCHEMAS
from fake_snakemake import snakefile
from test_automation import client, job_types, new_package, post, settle
from test_recreation_access import unconfined


def setup(client, tmp_path, mode):
    args = settings().agent_profiles["python"].argv
    args[1:3] = [str(Path(__file__).with_name("fake_correction.py")), mode]
    url = new_package(client, tmp_path, paper=mode != "mixed", data=False)
    data = tmp_path / "data.csv"
    # The computed means will equal the expected values, but those values aren't present in the input.
    if mode == "mixed":
        data.write_text("score,part,rate,word\n510.4,32,0.01612,north\n514.4,41,0.02145,pine\n")
    else:
        data.write_text("group,rt\nA,510.4\nA,514.4\nB,497.1\nB,499.1\n")
    assert client.post(url + "/inputs", json={"path": str(data)}).status_code == 201
    return url


@pytest.mark.parametrize("mode", ["fail", "first", "error", "unknown", "bound"])
def test_correct_before_reveal(client, tmp_path, monkeypatch, mode):
    unconfined(monkeypatch)
    url = setup(client, tmp_path, mode)
    real = correction.feedback

    def poison(pkg, job, target_ids):
        with pkg.edit() as manifest:
            pkg.write_json(manifest, "comparison", "comparison.json", {"schema_version": SCHEMAS["comparison"].version, "status": "deviation", "value": "MATCH_STATUS_CANARY"},
                           schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        job.result.output_errors.append("MATCH_STATUS_CANARY")
        job.result.output_warnings.append("MATCH_STATUS_CANARY")
        return real(pkg, job, target_ids)

    monkeypatch.setattr(correction, "feedback", poison)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state
    jobs = client.get(url + "/jobs").json()
    assert [j["type"] for j in jobs] == ["codegen", "run"] * 2
    assert state["jobs"]["correction"] == jobs[2]["id"] and state["outcome"]["matched"] == 3
    assert all(not job["request"]["allow_exec"] for job in jobs[::2])
    assert all(job["request"]["runs"] == 2 for job in jobs[1::2])
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["frozen"] and len(first["runs"]) == 2 and first["outcome"]["run_job"] == jobs[-1]["id"]
    initial, second = first["agent_jobs"]
    assert initial["job"] == jobs[0]["id"] and second["job"] == jobs[2]["id"]
    assert attempts.CORRECTION in [f["path"] for f in second["blinding"]["provided"]]
    assert "before the comparison was revealed" in second["blinding"]["summary"]
    html = (tmp_path / "pkg" / "report.html").read_text(encoding="utf-8")
    assert html.count("one turn to correct the script") == 1 and "plot code unclear" not in html


def test_failed_script_blinds_notes_and_stderr_before_corrected_run(client, tmp_path, monkeypatch):
    """The offline editor checks its actual prompt and all readable files before it writes the fix."""
    unconfined(monkeypatch)
    url = setup(client, tmp_path, "mixed")
    source = {"unreferenced": True, "note": "Synthetic example"}
    for desc, value in [("Mean score", "512.4"), ("Total count", "73"), ("Joined name", "northpine"), ("Mean rate", "<0.03757")]:
        kind = "categorical" if desc == "Joined name" else "number"
        target = dict(source, type=kind, description=desc, expected=value)
        assert client.post(url + "/targets", json=target).status_code == 201
    plan = dict(source, kind="analysis", summary="Compute each quantity", produces=["T001", "T002", "T003", "T004"])
    assert client.post(url + "/actions", json=plan).status_code == 201
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 4, state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed"), ("codegen", "succeeded"), ("run", "succeeded")]
    first = client.get(url + "/jobs").json()[1]
    log = (tmp_path / "pkg" / first["stdout"]).read_bytes()
    assert "sha256:" + sha256(log).hexdigest() == first["result"]["log_sha256"]
    assert b"ValueError: 512.4 73 northpine <0.03757" in log
    first_attempt, = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first_attempt["frozen"] and len(first_attempt["runs"]) == 2


def test_feedback_ignores_comparison_messages_and_unverified_text(tmp_path):
    pkg = Package("test", tmp_path)
    directory = pkg.path("jobs/job-test")
    directory.mkdir(parents=True)
    log = "jobs/job-test/stdout.log"
    result = RunResult(command="test", log=log, results_file=True, log_sha256="sha256:" + sha256(b"").hexdigest(),
                       output_errors=["MATCH_STATUS_CANARY"], output_warnings=["MATCH_STATUS_CANARY"])
    job = Job(id="job-test", type="run", argv=[], created_at=now(), status="succeeded", stdout=log,
              stderr="jobs/job-test/stderr.log", events_format="text", result=result)
    for path in (job.stdout, job.stderr):
        pkg.path(path).write_text("STEP_ERROR: secret\nNameError: secret")
    assert correction.feedback(pkg, job, {"T001"}) is None
    # A resumed run accepts only recognised error types and the frozen target ids.
    (directory / "problems.json").write_text(json.dumps([{"secret": [], "missing": ["T001", "secret"]}]))
    assert correction.feedback(pkg, job, {"T001"}) == "Run succeeded\nFirst run: No value: T001"


def test_validation_error_cannot_echo_a_field_name(tmp_path):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    output = {"results": [{"id": "T001", "secret field": "secret value"}]}
    pkg.path("outputs/results.json").write_text(json.dumps(output))
    assert correction.problems(pkg, {"T001": "categorical"}, {}) == {"schema": []}


@pytest.mark.parametrize("mode", ["absent", "wrong"])
def test_absent_data_and_disagreement_do_not_trigger_correction(client, tmp_path, mode):
    url = setup(client, tmp_path, mode)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] < 3, state
    # Both can prompt an informed edit. Here the agent leaves the script unchanged.
    assert "correction" not in state["jobs"] and len(state["revision_jobs"]) == 1
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded"), ("codegen", "succeeded")]
    assert len(client.get(url + "/attempts").json()["record"]["attempts"]) == 1


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("when", ["before_start", "before_correction"])
def test_readable_withheld_value_is_recorded_and_the_correction_still_runs(client, tmp_path, monkeypatch, when, staged):
    """The first attempt goes ahead with a withheld value in a readable file (recorded as a leak), so its correction does too:
    skipping it would not make the attempt more blind, only leave the crashed run uncorrected. A value that only the correction
    could read still lowers the attempt's blinding status."""
    if staged:
        unconfined(monkeypatch)
    url = setup(client, tmp_path, "null")
    planted = tmp_path / "pkg/planted_leak.txt"
    if when == "before_start":
        planted.write_text("Prior estimate 512.4")
    else:
        real = correction.feedback

        def plant(pkg, job, target_ids):
            planted.write_text("Prior estimate 512.4")
            return real(pkg, job, target_ids)

        monkeypatch.setattr(correction, "feedback", plant)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    assert not any("Skipped the correction" in w for w in state["warnings"])
    assert "512.4" not in str(state["warnings"])
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed"), ("codegen", "succeeded"), ("run", "succeeded")]
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    initial, second = first["agent_jobs"]
    assert any(hit["where"] == "planted_leak.txt" for hit in second["blinding"]["leaks"]), second
    assert any(hit["where"] == "planted_leak.txt" for hit in initial["blinding"]["leaks"]) == (when == "before_start")
    assert "before the comparison was revealed" in second["blinding"]["summary"]
    assert second["blinding"]["status"] != "blinded" and first["blinding_status"] == second["blinding"]["status"]


@pytest.mark.parametrize("mode", ["recover", "never"])
def test_without_revisions_a_failed_correction_stops(client, tmp_path, mode):
    url = setup(client, tmp_path, mode)
    post(client, url, action="start", max_revisions=0, allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"]) == ("failed", "run_failed"), state
    assert "T001" in state["problem"]["detail"] and "an error instead of a value" in state["problem"]["detail"]
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    assert len(first["agent_jobs"]) == 2 and not first["frozen"] and not (tmp_path / "pkg/report.html").exists()


@pytest.mark.parametrize("mode", ["recover", "twice", "editor_failed", "persistent", "invalid"])
def test_failed_attempt_can_be_repaired_after_freezing(client, tmp_path, mode):
    url = setup(client, tmp_path, mode)
    root = tmp_path / "pkg"
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    first, *edits = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["frozen"] and not first["outcome"]["statuses"]
    assert first["outcome"]["run_status"] == ("outputs_invalid" if mode == "invalid" else "run_failed")
    if mode in ("recover", "twice"):
        assert "correction" in state["jobs"] and not any("Skipped the correction" in w for w in state["warnings"])
    if mode == "editor_failed":
        assert len(first["runs"]) == 1 and first["agent_jobs"][-1]["status"] == "failed"
    if mode == "twice":
        assert edits[0]["outcome"]["run_status"] == "run_failed" and not edits[0]["outcome"]["statuses"]
    assert len(edits) == (2 if mode == "twice" else 1)
    assert all(a["rationale"] and a["blinding_status"] == "not_blinded" for a in edits)
    assert edits[-1]["outcome"]["matched"] == 3
    html = (root / "report.html").read_text(encoding="utf-8")
    assert state["outcome"]["headline"] in html and "The first attempt produced no valid comparison" in html
    assert "what the description alone supports" not in html
    assert "Only valid runs provide a comparison" in html
    if mode != "invalid":
        assert f"): run failed. After {len(edits)} informed revision" in html


@pytest.mark.parametrize("mode,edits", [("never", 2), ("no_fix", 0)])
def test_no_valid_revision_means_no_report(client, tmp_path, mode, edits):
    url = setup(client, tmp_path, mode)
    root = tmp_path / "pkg"
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"]) == ("failed", "run_failed"), state
    assert "Informed revisions were tried" in state["problem"]["detail"] and "T001" in state["problem"]["detail"]
    assert len(state["revision_jobs"]) == max(1, edits)
    history = client.get(url + "/attempts").json()["record"]["attempts"]
    assert len(history) == 1 + edits and all(a["outcome"]["run_status"] == "run_failed" for a in history)
    assert not (root / "report.html").exists() and not (root / "comparison.json").exists()


@pytest.mark.parametrize("mode,limit", [("retry_literal", 2), ("retry_literal", 1), ("refuse_again", 5), ("retry_broken", 2)])
def test_literal_refusal_after_a_failed_first_attempt(client, tmp_path, mode, limit):
    url = setup(client, tmp_path, mode)
    root = tmp_path / "pkg"
    post(client, url, action="start", allow_execution=True, max_revisions=limit)
    state = settle(client, url)
    _, _, _, failed, refused, *rest = client.get(url + "/jobs").json()
    assert failed["status"] == "failed" and refused["status"] == "failed", state
    reason = refused["result"]["revision_refusal"]
    assert "literal expected value for T002" in reason and reason in state["warnings"]
    assert len(state["revision_jobs"]) == min(limit, 2)
    first, *edits = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["frozen"] and first["outcome"]["run_status"] == "run_failed" and not first["outcome"]["statuses"]
    if limit > 1:
        retry = rest[0]
        assert retry["request"]["revision_of"] == failed["id"]
        assert reason in (root / "jobs" / retry["id"] / "stdin.txt").read_text(encoding="utf-8")
    if mode == "retry_literal" and limit == 2:
        assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
        assert len(edits) == 1 and edits[0]["outcome"]["run_status"] == "succeeded"
        assert not retry["result"]["revision_warning"]
        html = (root / "report.html").read_text(encoding="utf-8")
        assert reason in html and "run failed. After 1 informed revision: 3 of 3 matched." in html
    else:
        assert (state["status"], state["problem"]["code"]) == ("failed", "run_failed"), state
        assert "Informed revisions were tried" in state["problem"]["detail"]
        assert not (root / "report.html").exists() and not (root / "comparison.json").exists()
        if mode == "retry_broken":
            assert len(edits) == 1 and edits[0]["outcome"]["run_status"] == "run_failed"
        else:
            assert not edits
            if mode == "refuse_again":
                assert retry["result"]["revision_refusal"] in state["warnings"]


@pytest.mark.parametrize("changed_log", [False, True])
def test_resume_before_revising_a_failed_run(client, tmp_path, monkeypatch, changed_log):
    url = setup(client, tmp_path, "recover")
    start = codegen.start

    def pause(pkg, **kwargs):
        if kwargs.get("revise"):
            raise conflict("model_missing", "Test interruption")
        return start(pkg, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(codegen, "start", pause)
        post(client, url, action="start", allow_execution=True)
        state = settle(client, url)
    assert state["stage"] == "revision" and state["problem"]["code"] == "model_missing", state
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["frozen"] and first["outcome"]["run_status"] == "run_failed"
    if changed_log:
        (tmp_path / "pkg/jobs" / first["outcome"]["run_job"] / "stdout.log").write_text("STEP_ERROR: edited log")
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    _, _, _, failed, editor = client.get(url + "/jobs").json()
    prompt = (tmp_path / "pkg/jobs" / editor["id"] / "stdin.txt").read_text(encoding="utf-8")
    assert ("unavailable or changed" in prompt) == changed_log and "edited log" not in prompt
    hint, = failed["result"]["failure_hints"]
    assert all(hint[key] in prompt for key in ("kind", "detail", "suggestion"))
    if changed_log:
        assert (tmp_path / "pkg" / failed["stdout"]).read_text() == "STEP_ERROR: edited log"
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2 + [("codegen", "succeeded"), ("run", "succeeded")]


@pytest.mark.parametrize("mode", ["wrong", "null"])
def test_resume_between_run_and_report_reuses_current_results(client, tmp_path, monkeypatch, mode):
    url = setup(client, tmp_path, mode)

    def interrupt(self, job):
        raise automation._pause("automation_interrupted", "Test interruption", status="interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(automation._Pass, "report", interrupt)
        post(client, url, action="start", allow_execution=True, max_revisions=0)
        stopped = settle(client, url)
    assert stopped["status"] == "interrupted" and stopped["stage"] == "run"
    before = job_types(client, url)
    post(client, url, action="resume")
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["run_job"] == stopped["jobs"]["run"], state
    assert job_types(client, url) == before


@pytest.mark.parametrize("row,missing", [
    (["A", 0], False), (["A", 0, None], False), (["A", 0, " "], False),
    (["A"], True), (["A", ""], True), (["A", "   "], True), (["A", None], True), ([], True),
])
def test_table_diagnostics_use_only_blinded_positions(tmp_path, row, missing):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    layout = blinding._layout([["Group", "Count", "Other"], ["A", "314.159", ""]], str)
    assert layout[1] == ["A", None, ""]
    output = {"results": [{"id": "T001", "table": [layout[0], row]}]}
    pkg.path("outputs/results.json").write_text(json.dumps(output))
    notes = correction.problems(pkg, {"T001": "table"}, {"T001": layout})
    assert bool(notes) == missing and "314.159" not in str(notes)


@pytest.mark.parametrize("table,code", [
    ([["", ""], [None, " "]], "empty_table"),  # rows, but no cell holds anything
    ([["Group", "M", "SD"], ["A", None, ""]], "empty_table"),  # labels only: no value slot holds a value
    ([["Group", "M", "SD"], ["A", 1.5, None]], "blank_cells"),  # the paper's layout with a value left out
    ([["A", 1.5, 0.2]], "table"),  # another layout: coverage, not an error
    ([["Group", "M", "SD"], ["A", 1.5, 0.2]], None),
])
def test_tables_without_values_are_told_apart_from_other_layouts(tmp_path, table, code):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    pkg.path("outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "table": table}]}))
    layout = [["Group", "M", "SD"], ["A", None, None]]
    assert correction.problems(pkg, {"T001": "table"}, {"T001": layout}) == ({code: ["T001"]} if code else {})


@pytest.mark.parametrize("note,issues", [
    ("KeyError: 'mo_adm'", {"step": ["T001"], "KeyError": ["T001"]}),  # a value next to an exception is not a result
    ("STEP_ERROR: A01 failed; the data are not available", {"step": ["T001"]}),  # an error is never excused
    ("DATA_UNAVAILABLE: item scores are not in the shared data", {}),
])
def test_a_reported_error_is_never_excused(tmp_path, note, issues):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    pkg.path("outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.5, "note": note}]}))
    assert correction.problems(pkg, {"T001": "number"}, {}) == issues


@pytest.mark.parametrize("line,error", [
    ("STEP_ERROR: A01 no data", True), ("A01 failed", True), ("step A01: error", True), ("A01: failed: KeyError", True), ("A01 failed; no SD", True),
    ("A01: failed to read data.csv", True), ("A01 failed because a column is missing", True), ("A01 - error in the model", True), ("A01 failed (KeyError)", True),
    ("A01: error reading data.csv", True), ("A01 failed no such column", True), ("A01 error occurred", True), ("A01: error: 5 rows are missing", True),
    ("A01: error reading input; got x = 1", True), ("A01: error code = 1", True), ("A01 failed at line: 22", True), ("A01: error in step = 3", True),
    ("A01: error reading data.csv (encoding=utf-8)", True), ("A01: error loading file=input.csv", True), ("A01: failed convergence", True), ("A01: failed import: 2 modules are missing", True),
    ("A01: failed for group B", True), ("A01: failed to pass the data to lm", True), ("A01: failed to respond = 14", False),
    ("A01: failed screening = 22", False), ("A01: failed screening: 22 excluded", False),
    ("A01: failed attention = 22, under 18 = 26", False), ("A01: failed attention check: 22 excluded", False), ("A02: failed manipulation check = 4", False),
    ("A05: error variance = 0.31", False), ("A05: error df = 268", False), ("A03: failed = 12", False),
])
def test_a_result_named_failed_or_error_is_no_step_error(tmp_path, line, error):
    """A log line about exclusions used to send a run with every result in place back for a correction."""
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    pkg.path("outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 2.5, "note": line}]}))
    assert ("step" in correction.problems(pkg, {"T001": "number"}, {})) is error


def test_a_reported_error_counts_next_to_a_table_in_another_layout(tmp_path):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    row = {"id": "T001", "table": [["A", 1.5, 0.2]], "note": "A02 failed; data not available for the SD"}
    pkg.path("outputs/results.json").write_text(json.dumps({"results": [row]}))
    issues = correction.problems(pkg, {"T001": "table"}, {"T001": [["Group", "M", "SD"], ["A", None, None]]})
    assert issues == {"table": ["T001"], "step": ["T001"]}
    from reprocrowd import run
    assert run.no_value([issues]) == ["T001"]


@pytest.mark.parametrize("cell,invalid", [
    ("<0.08", True), ("≥ 8", True), ("≈9", True), ("~1.23", True), ("(≤0.07)", True),
    ("3.2 (<0.7)", True), ("3.2 (0.7)", False), ("= 8", False), ("Group <20", False),
])
def test_complete_table_requires_measured_values(tmp_path, cell, invalid):
    pkg = Package("test", tmp_path)
    pkg.path("outputs").mkdir()
    layout = [["Group", "Estimate"], ["Age <20", None]]
    output = {"results": [{"id": "T001", "table": [layout[0], ["Age <20", cell]]}]}
    pkg.path("outputs/results.json").write_text(json.dumps(output))
    assert correction.problems(pkg, {"T001": "table"}, {"T001": layout}) == ({"bound": ["T001"]} if invalid else {})


def test_failed_correction_is_not_retried_and_a_manual_repair_is_not_automatic(client, tmp_path):
    url = setup(client, tmp_path, "editor_failed")
    for action in ("start", "resume"):
        post(client, url, action=action, allow_execution=True, max_revisions=0)
        state = settle(client, url)
        assert state["stage"] == "correction" and state["problem"]["code"] == "codegen_failed", state
        assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed"), ("codegen", "failed")]
        assert not (tmp_path / "pkg/report.html").exists()
    repaired = snakefile(Path(__file__).with_name("scenario_analysis.py").read_text())
    (tmp_path / "pkg/Snakefile").write_text(repaired)
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert (state["stage"], state["problem"]["code"], state["problem"]["place"]) == ("script", "script_modified", "script"), state
    assert (tmp_path / "pkg/Snakefile").read_text() == repaired and not (tmp_path / "pkg/report.html").exists()
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run", "codegen"]


def test_a_new_pass_continues_from_an_earlier_pass_s_code_and_corrects_it(client, tmp_path, monkeypatch):
    """A pass that stopped after code generation (here: discarded at the consent pause) leaves the agent's code. A new start
    reuses it as this pass's code generation, so the one correction before the reveal still applies."""
    unconfined(monkeypatch)
    url = setup(client, tmp_path, "null")
    post(client, url, action="start")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    assert client.delete(url + "/automation").status_code == 204
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    jobs = client.get(url + "/jobs").json()
    assert [j["type"] for j in jobs] == ["codegen", "run"] * 2
    assert (state["jobs"]["codegen"], state["jobs"]["correction"]) == (jobs[0]["id"], jobs[2]["id"])


def test_one_turn_even_if_run_still_fails_after_resume(client, tmp_path):
    url = setup(client, tmp_path, "persistent")
    post(client, url, action="start", max_revisions=0, allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "run_failed", state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["problem"]["code"] == "run_failed"
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2 + [("run", "failed")]


@pytest.mark.parametrize("mode,matched", [("null", 3), ("unchanged", None)])
def test_resume_at_correction_and_renew_consent(client, tmp_path, monkeypatch, mode, matched):
    url = setup(client, tmp_path, mode)
    start = codegen.start

    def pause(pkg, **kwargs):
        if kwargs.get("correction"):
            raise conflict("model_missing", "Test interruption")
        return start(pkg, **kwargs)

    monkeypatch.setattr(codegen, "start", pause)
    post(client, url, action="start", max_revisions=0, allow_execution=True)
    state = settle(client, url)
    assert state["stage"] == "correction" and state["problem"]["code"] == "model_missing", state
    monkeypatch.setattr(codegen, "start", start)
    post(client, url, action="resume")
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required", state
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run", "codegen"]
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    if matched is None:  # the correction left the value out again: the run fails, no report
        assert (state["problem"]["code"], state["problem"]["detail"].count("an error instead of a value")) == ("run_failed", 1), state
    else:
        assert state["outcome"]["matched"] == matched
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run"] * 2


def test_reveal_cannot_turn_correction_into_informed_job(client, tmp_path, monkeypatch):
    url = setup(client, tmp_path, "null")
    original = automation._Pass.code

    def reveal(self, tpl, *, correction=None):
        if correction:
            attempts.reveal(self.pkg, "comparison_revealed")
        return original(self, tpl, correction=correction)

    monkeypatch.setattr(automation._Pass, "code", reveal)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "blinding_leak", state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")]
