"""Offline informed editing after the first Recreation report."""
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from reprocrowd import automation, blinding, revision as informed
from reprocrowd.config import settings
from reprocrowd.errors import ApiError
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
    assert revision["agent_jobs"][0]["scripts_after"]["Snakefile"] == jobs[3]["result"]["snapshot"]["Snakefile"]
    change, = revision["changes"]
    if mode == "shared":
        assert change["basis"] == "ambiguity" and change["refs"][0]["id"] == "sec2.p1.s1"
        assert len(change["targets"]) == 3
    else:
        assert change["basis"] == "correction" and change["targets"] == ["T002"]
    assert "RC_REVISION" not in (tmp_path / "pkg/Snakefile").read_text()
    html = (tmp_path / "pkg/report.html").read_text(encoding="utf-8")
    assert state["outcome"]["headline"] in html and "No rationale recorded" not in html


@pytest.mark.parametrize("mode,reason,limit", [
    ("missing", "rationale", 5), ("todo", "unfinished", 1), ("uncited", "passage", 2),
    ("unknown", "unknown targets", 2), ("literal", "literal expected value for T001", 2), ("declared", "literal expected value for T003", 2),
])
def test_refused_edit_preserves_first_report_and_code(client, tmp_path, monkeypatch, mode, reason, limit):
    comparison = tmp_path / "pkg/comparison.json"
    snapshots = []
    report = automation._Pass.recreation_report

    def capture(self, job):
        counts = report(self, job)
        snapshots.append(comparison.read_bytes())
        return counts

    monkeypatch.setattr(automation._Pass, "recreation_report", capture)
    url, state = start(client, tmp_path, mode, max_revisions=limit)
    assert state["status"] == "completed" and not state["problem"], state
    _, run, *refused = client.get(url + "/jobs").json()
    assert state["outcome"]["run_job"] == run["id"]
    assert len(refused) == min(limit, 2)
    assert all(j["status"] == "failed" and reason in j["error"] for j in refused)
    root = tmp_path / "pkg"
    if limit > 1:
        assert refused[0]["error"] in (root / "jobs" / refused[1]["id"] / "stdin.txt").read_text()
        assert not refused[1]["request"]["instructions"]
    html = (root / "report.html").read_text(encoding="utf-8")
    for job in refused:
        assert job["id"] in job["error"]
        assert job["error"] in state["warnings"]
        assert job["error"] in html
    assert snapshots == [comparison.read_bytes()]
    first, = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["outcome"]["matched"] == state["outcome"]["matched"]
    assert first["outcome"]["statuses"] == {r["target"]: r["status"] for r in json.loads(comparison.read_bytes())["rows"]}
    assert ('means["B"] - means["A"]' if mode == "declared" else 'row["other"]') in (root / "Snakefile").read_text()


def test_refusal_after_applied_revision_keeps_latest_report(client, tmp_path):
    url, state = start(client, tmp_path, "late", max_revisions=2)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    _, _, _, run, refused = client.get(url + "/jobs").json()
    assert state["outcome"]["run_job"] == run["id"] and refused["status"] == "failed"
    assert len(client.get(url + "/attempts").json()["record"]["attempts"]) == 2
    html = (tmp_path / "pkg/report.html").read_text(encoding="utf-8")
    assert state["outcome"]["headline"] in html and refused["error"] in html


def test_matched_undeclared_literal_is_flagged_on_job_and_attempt(client, tmp_path):
    url, state = start(client, tmp_path, "coincidence")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    _, _, editor, _ = client.get(url + "/jobs").json()
    first, revision = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["outcome"]["matched"] == 2
    warning = editor["result"]["revision_warning"]
    assert "512.40 (T001)" in warning and "512.40 (T003)" in warning and warning in revision["rationale"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_retry_can_apply_but_uses_remaining_budget(client, tmp_path, monkeypatch, interrupt):
    gate = automation._Pass.needs_revision

    def stop_after_refusal(self, counts):
        if self.refusals:
            raise automation._pause("automation_interrupted", "Test interruption", status="interrupted")
        return gate(self, counts)

    with monkeypatch.context() as patch:
        if interrupt:
            patch.setattr(automation._Pass, "needs_revision", stop_after_refusal)
        url, state = start(client, tmp_path, "retry", max_revisions=2)
    if interrupt:
        assert state["status"] == "interrupted", state
        post(client, url, action="resume", allow_execution=True)
        state = settle(client, url)
    assert state["status"] == "completed" and state["outcome"]["matched"] == 2, state
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded"), ("codegen", "failed"),
                                     ("codegen", "succeeded"), ("run", "succeeded")]
    refused = client.get(url + "/jobs").json()[2]
    assert refused["error"] in state["warnings"]
    report = tmp_path / "pkg/report.html"
    assert refused["error"] in report.read_text(encoding="utf-8")
    if not interrupt:
        # Regenerating the same report needs no automation state. A new pass starts its own history.
        assert client.delete(url + "/automation").is_success
        assert client.put(url + "/report", json={}).is_success
        assert refused["error"] in report.read_text(encoding="utf-8")
        post(client, url, action="start", allow_execution=True, max_revisions=0)
        last = settle(client, url)
        assert last["status"] == "completed" and last["revision_jobs"] == []
        assert refused["error"] not in report.read_text(encoding="utf-8")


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
        master = tmp_path / "pkg/Snakefile"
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


def test_failed_editor_uses_revision_budget_on_resume(client, tmp_path):
    url, state = start(client, tmp_path, "editor_failure", max_revisions=1)
    assert state["problem"]["code"] == "codegen_failed" and len(state["revision_jobs"]) == 1
    post(client, url, action="resume", allow_execution=True)
    resumed = settle(client, url)
    assert resumed["status"] == "completed" and resumed["revision_jobs"] == state["revision_jobs"]
    assert client.get(url + "/report").is_success


def test_failed_revision_after_a_valid_comparison_can_be_repaired(client, tmp_path):
    url, state = start(client, tmp_path, "regression")
    assert state["status"] == "completed" and state["outcome"]["matched"] == 3, state
    first, failed, final = client.get(url + "/attempts").json()["record"]["attempts"]
    assert first["outcome"]["statuses"] and final["outcome"]["matched"] == 3
    assert failed["frozen"] and failed["outcome"]["run_status"] == "run_failed" and not failed["outcome"]["statuses"]
    changes = client.get(url + "/attempts").json()["summary"]["changes"]
    assert not any(c["lost_in"] for c in changes)
    assert [(c["target"], c["changed_in"]) for c in changes if c["change"] == "gained"] == [("T002", 3)]
    report = client.get(url + "/report").text
    assert state["outcome"]["headline"] in report and "<td>failed</td>" in report
    assert "Stopped matching in revision" not in report


def test_failed_revision_retires_the_previous_report(client, tmp_path):
    url, state = start(client, tmp_path, "regression", max_revisions=1)
    assert state["status"] == "failed" and state["problem"]["code"] == "run_failed", state
    assert state["outcome"] is None and not (tmp_path / "pkg/report.html").exists()
    summary = client.get(url + "/attempts").json()["summary"]
    assert summary["latest"]["run_status"] == "run_failed" and not summary["changes"]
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


def test_revision_baseline_ignores_legacy_notes_but_requires_a_snapshot(monkeypatch):
    launched = {"Snakefile": "code", "inputs/README.md": "data"}
    monkeypatch.setattr(informed.evidence, "snapshot", lambda pkg: launched)
    result = SimpleNamespace(snapshot=launched | {"README.md": "old"}, output_errors=[], results_file=True, determinism=None)
    job = SimpleNamespace(status="succeeded", result=result)
    assert informed.baseline(None, job) == launched
    result.snapshot = None
    with pytest.raises(ApiError, match="no launch snapshot"):
        informed.baseline(None, job)


def test_python_documentation_is_not_a_literal_even_without_a_comparison():
    values = [blinding.Value("T071", "0.15", Decimal("0.15"), True)]

    def check(script):
        added = "\n".join(informed._code(script, python=True))
        return informed._check_literals(values, added, set())

    assert not check('''"""Model notes.
statsmodels >= 0.15 no longer attaches a patsy DesignInfo to model.data.
"""
class Model:
    "0.15"
    def compute(self):
        "0.15"
        result = estimate()  # statsmodels >= 0.15
        ("statsmodels " "0.15")
        return result
''')
    for literal in ("0.15", 'float("0.15")', '"0.15"'):
        with pytest.raises(informed.Refused, match="T071"):
            check(f'results["T071"] = {literal}')
    with pytest.raises(informed.Refused, match="T071"):
        check("result = (0.15")  # tokenization failed, fall back to checking the lines


def test_conventional_power_effect_is_flagged_only_for_matched_undeclared_target():
    values = [blinding.Value("T031", "0.25", Decimal("0.25"), True)]
    assert "0.25 (T031)" in informed._check_literals(values, "f_in = 0.25", {"T031"})
    with pytest.raises(informed.Refused, match="T031"):
        informed._check_literals(values, 'results["T031"] = 0.25', set())


def test_literal_search_in_compact_lists_and_short_values():
    values = [blinding.Value("T001", "512.40", Decimal("512.4"), True),
              blinding.Value("T002", "42", Decimal(42), False)]
    with pytest.raises(ValueError, match="T001"):
        informed._check_literals(values, "answers = [0,512.400]", set())
    with pytest.raises(ValueError, match="T001"):  # not only as the thousands of 1,512.4
        informed._check_literals(values, "answers = [1,512.4]", set())
    assert "42" in informed._check_literals(values, "sample = records[:42]", set())
    assert not informed._check_literals(values, "sample = records[1:]", set())


@pytest.mark.parametrize("status", ["partial", "unparsable", "missing", "deviation", "figure", "match"])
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
