"""The unattended Recreation workflow can debug once before it reveals anything."""
import json
from pathlib import Path

import pytest

from reprocrowd import attempts, automation, blinding, codegen, correction
from reprocrowd.config import settings
from reprocrowd.errors import conflict
from reprocrowd.package import Package
from reprocrowd.schemas.common import now
from reprocrowd.schemas.manifest import OtherMeta
from reprocrowd.schemas import SCHEMAS
from test_automation import client, job_types, new_package, post, settle
from test_recreation_access import unconfined


def setup(client, tmp_path, mode):
    args = settings().agent_profiles["python"].argv
    args[1:3] = [str(Path(__file__).with_name("fake_correction.py")), mode]
    url = new_package(client, tmp_path, data=False)
    data = tmp_path / "data.csv"
    # The computed means will equal the expected values, but those values aren't present in the input.
    data.write_text("group,rt\nA,510.4\nA,514.4\nB,497.1\nB,499.1\n")
    assert client.post(url + "/inputs", json={"path": str(data)}).status_code == 201
    return url


@pytest.mark.parametrize("mode", ["null", "fail", "first", "error"])
def test_correct_before_reveal(client, tmp_path, monkeypatch, mode):
    unconfined(monkeypatch)
    url = setup(client, tmp_path, mode)
    real = correction.feedback

    def poison(pkg, job):
        with pkg.edit() as manifest:
            pkg.write_json(manifest, "comparison", "comparison.json", {"schema_version": SCHEMAS["comparison"].version, "status": "deviation", "value": "MATCH_STATUS_CANARY"},
                           schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        job.result.output_errors.append("MATCH_STATUS_CANARY")
        job.result.output_warnings.append("MATCH_STATUS_CANARY")
        return real(pkg, job)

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


@pytest.mark.parametrize("mode", ["absent", "wrong"])
def test_absent_data_and_disagreement_do_not_trigger_correction(client, tmp_path, mode):
    url = setup(client, tmp_path, mode)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] < 3, state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]


def test_readable_withheld_value_skips_correction_and_reports(client, tmp_path):
    url = setup(client, tmp_path, "null")
    (tmp_path / "pkg/notes.txt").write_text("Prior estimate 512.4")
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    assert any("Skipped the correction" in w for w in state["warnings"])
    assert "512.4" not in str(state["warnings"])
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    agent, = first["agent_jobs"]
    assert first["frozen"] and any(hit["where"] == "notes.txt" for hit in agent["blinding"]["leaks"])
    assert (tmp_path / "pkg/comparison.json").is_file()
    assert "one turn to correct the script" not in (tmp_path / "pkg/report.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["wrong", "null"])
def test_resume_between_run_and_report_reuses_current_results(client, tmp_path, monkeypatch, mode):
    url = setup(client, tmp_path, mode)

    def interrupt(self, job):
        raise automation._pause("automation_interrupted", "Test interruption", status="interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(automation._Pass, "report", interrupt)
        post(client, url, action="start", allow_execution=True)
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
    assert bool(notes) == missing and "314.159" not in notes


def test_one_turn_even_if_run_still_fails_after_resume(client, tmp_path):
    url = setup(client, tmp_path, "persistent")
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "run_failed", state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["problem"]["code"] == "run_failed"
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "failed")] * 2 + [("run", "failed")]


@pytest.mark.parametrize("mode,matched", [("null", 3), ("unchanged", 2)])
def test_resume_at_correction_and_renew_consent(client, tmp_path, monkeypatch, mode, matched):
    url = setup(client, tmp_path, mode)
    start = codegen.start

    def pause(pkg, **kwargs):
        if kwargs.get("correction"):
            raise conflict("model_missing", "Test interruption")
        return start(pkg, **kwargs)

    monkeypatch.setattr(codegen, "start", pause)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["stage"] == "correction" and state["problem"]["code"] == "model_missing", state
    monkeypatch.setattr(codegen, "start", start)
    post(client, url, action="resume")
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required", state
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run", "codegen"]
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["outcome"]["matched"] == matched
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
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]
