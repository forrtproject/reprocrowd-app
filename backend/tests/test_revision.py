"""Offline informed editing after the first Recreation report."""
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from reprocrowd import automation, blinding, revision as informed
from reprocrowd.config import settings
from test_automation import as_agent_output, client, job_types, new_package, post, settle


def start(client, tmp_path, mode, **options):
    settings().agent_profiles["python"].argv[1:3] = [str(Path(__file__).with_name("fake_revision.py")), mode]
    url = new_package(client, tmp_path, data=False)
    data = tmp_path / "data.csv"
    data.write_text("group,rt,other\nA,510.4,30\nA,514.4,38\nB,497.1,25\nB,499.1,29\n")
    assert client.post(url + "/inputs", json={"path": str(data)}).status_code == 201
    post(client, url, action="start", allow_execution=True, **options)
    return url, settle(client, url)


@pytest.mark.parametrize("mode,first_count", [("shared", 0), ("local", 2)])
def test_informed_recovery(client, tmp_path, mode, first_count):
    url, state = start(client, tmp_path, mode)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    jobs = client.get(url + "/jobs").json()
    assert [j["type"] for j in jobs] == ["codegen", "run"] * 2
    assert all(j["request"]["runs"] == 2 for j in jobs[1::2])
    assert jobs[2]["request"]["blind"] == "not_blinded" and not jobs[2]["request"]["allow_exec"]
    assert not jobs[2]["request"]["instructions"]
    assert state["jobs"]["revision"] == jobs[2]["id"]
    first, revision = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["frozen"] and first["outcome"]["matched"] == first_count
    assert revision["outcome"]["matched"] == 3 and revision["rationale"]
    assert revision["agent_jobs"][0]["scripts_after"]["analysis.py"] == jobs[3]["result"]["snapshot"]["analysis.py"]
    change, = revision["changes"]
    if mode == "shared":
        assert change["basis"] == "ambiguity" and change["refs"][0]["id"] == "sec2.p1.s1"
        assert len(change["targets"]) == 3
    else:
        assert change["basis"] == "correction" and change["targets"] == ["T002"]
    assert "RC_REVISION" not in (tmp_path / "pkg/analysis.py").read_text()
    html = (tmp_path / "pkg/report.html").read_text(encoding="utf-8")
    assert state["outcome"]["headline"] in html and "No rationale recorded" not in html


@pytest.mark.parametrize("mode,reason", [("missing", "rationale"), ("todo", "unfinished"), ("uncited", "passage"), ("literal", "literal expected value")])
def test_refused_edit_preserves_first_report_and_code(client, tmp_path, mode, reason):
    url, state = start(client, tmp_path, mode)
    assert state["status"] == "failed" and state["stage"] == "revision", state
    assert reason in state["problem"]["detail"]
    assert len(client.get(url + "/attempts").json()["record"]["attempts"]) == 1
    assert 'row["other"]' in (tmp_path / "pkg/analysis.py").read_text()
    assert (tmp_path / "pkg/report.html").is_file()
    post(client, url, action="resume", max_revisions=0)
    assert settle(client, url)["status"] == "completed"
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded"), ("codegen", "failed")]


@pytest.mark.parametrize("mode,limit,edits,runs", [("shared", 0, 0, 1), ("noop", 5, 1, 1), ("same", 2, 1, 2),
                                                   ("two", 1, 1, 2), ("two", 2, 2, 3)])
def test_revision_stopping_rules(client, tmp_path, mode, limit, edits, runs):
    url, state = start(client, tmp_path, mode, max_revisions=limit)
    assert state["status"] == "completed", state
    assert len(state["revision_jobs"]) == edits and len(job_types(client, url)) == 1 + edits + runs
    assert len(client.get(url + "/attempts").json()["record"]["attempts"]) == runs
    if mode == "noop":
        assert state["outcome"] and client.get(url + "/report").is_success
    if mode == "same":
        assert "Departs from a method" in (tmp_path / "pkg/report.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("edit", [None, "hand", "todo"])
def test_resume_after_editor_before_run(client, tmp_path, monkeypatch, edit):
    run = automation._Pass.recreation_run

    def stop(self, tpl):
        if self.state.revision_jobs:
            raise automation._pause("automation_interrupted", "Test interruption", status="interrupted")
        return run(self, tpl)

    with monkeypatch.context() as patch:
        patch.setattr(automation._Pass, "recreation_run", stop)
        url, state = start(client, tmp_path, "two", max_revisions=1)
    assert state["status"] == "interrupted" and state["outcome"] is None, state
    assert not (tmp_path / "pkg/report.html").exists()
    editor = state["jobs"]["revision"]
    if edit:
        master = tmp_path / "pkg/analysis.py"
        edited = master.read_text() + "\n# TODO(LLM): implement remaining steps\n"
        master.write_text(edited)
        if edit == "todo":
            as_agent_output(client, url)  # simulate a previously accepted unfinished script
        post(client, url, action="resume", allow_execution=True)
        state = settle(client, url)
        expected = ("failed", "todo_remaining") if edit == "todo" else ("paused", "script_modified")
        assert (state["status"], state["problem"]["code"]) == expected, state
        assert master.read_text() == edited
        assert [t for t, _ in job_types(client, url)] == ["codegen", "run", "codegen"]
        return
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    assert state["revision_jobs"] == [editor] and state["jobs"]["revision"] == editor
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run"] * 2


def test_failed_revision_after_a_valid_comparison_can_be_repaired(client, tmp_path):
    url, state = start(client, tmp_path, "regression")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    first, failed, final = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["outcome"]["statuses"] and final["outcome"]["matched"] == 3
    assert failed["frozen"] and failed["outcome"]["run_status"] == "run_failed" and not failed["outcome"]["statuses"]
    assert state["outcome"]["headline"] in client.get(url + "/report").text


def test_failed_revision_retires_the_previous_report(client, tmp_path):
    url, state = start(client, tmp_path, "regression", max_revisions=1)
    assert state["status"] == "failed" and state["problem"]["code"] == "run_failed", state
    assert state["outcome"] is None and not (tmp_path / "pkg/report.html").exists()
    assert (tmp_path / "pkg/comparison.json").is_file()
    response = client.get(url + "/report")
    assert response.status_code == 409 and response.json()["code"] == "report_missing"


def test_edit_during_revision_dependency_check_is_not_run(client, tmp_path, monkeypatch):
    dependencies = automation._Pass.dependencies

    def edit_after_check(self, scan):
        dependencies(self, scan)
        if self.state.revision_jobs:
            self.pkg.path("helper.py").write_text("# added outside the workflow")

    monkeypatch.setattr(automation._Pass, "dependencies", edit_after_check)
    url, state = start(client, tmp_path, "shared")
    assert (state["status"], state["problem"]["code"]) == ("paused", "script_modified"), state
    assert [t for t, _ in job_types(client, url)] == ["codegen", "run", "codegen"]


def test_literal_search_in_compact_lists_and_short_values():
    values = [blinding.Value("T001", "512.40", Decimal("512.4"), True),
              blinding.Value("T002", "42", Decimal(42), False)]
    with pytest.raises(ValueError, match="T001"):
        informed._check_literals(values, "answers = [0,512.400]")
    assert "42" in informed._check_literals(values, "sample = records[:42]")
    assert not informed._check_literals(values, "sample = records[1:]")


@pytest.mark.parametrize("status", ["within", "unparsable", "missing", "deviation", "figure", "match"])
def test_revision_gate_and_prompt_agree(monkeypatch, status):
    state = SimpleNamespace(track="recreation", options=automation.AutomationOptions(), revision_jobs=[], stage="report")
    workflow = automation._Pass(None, state, False, "", None)
    step = SimpleNamespace(id="A01", produces=["T002"])
    monkeypatch.setattr(automation.run, "load_plan", lambda pkg: SimpleNamespace(steps=[step]))
    comparison = SimpleNamespace(rows=[SimpleNamespace(target="T002", status=status)])
    expected = status not in ("match", "figure")
    assert workflow.needs_revision({status: 1}) is expected
    prompt = informed.instructions(None, comparison, None)
    assert ('"A01": ["T002"]' in prompt) is expected


@pytest.mark.parametrize("limit", [-1, 6, 0.5, True])
def test_revision_limit_requires_an_integer_from_zero_to_five(client, tmp_path, limit):
    url = new_package(client, tmp_path, paper=False, data=False)
    post(client, url, expect=422, action="start", max_revisions=limit)
