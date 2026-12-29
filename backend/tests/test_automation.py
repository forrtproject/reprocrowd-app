"""The automated workflow (POST/GET/DELETE …/automation): both tracks, both modes, pauses, resume, retries and failures.
Offline: the fake LLM and agent of the paper scenario, synthetic author code."""
import errno
import io
import json
import re
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient

from reprocrowd import attempts, automation, deps, evidence, figure_check, figures, jobs, llm, passages, recipes, same_results
from reprocrowd.errors import ApiError, conflict
from reprocrowd.package import Registry
from reprocrowd.schemas.jobs import UnavailableDependency
from fake_snakemake import after_results, snakefile
from test_original_code_e2e import cell, py, writes
from test_original_code_stage1 import add_inputs, spec, target
from test_track_a_deps import Installer

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
EXE = sys.executable.replace("\\", "/")


def _p(path: Path) -> str:
    return path.resolve().as_posix()


@pytest.fixture
def client(tmp_path, monkeypatch):
    agent = lambda name, mode, extra="": (f'[agent.profiles.{name}]\nargv = ["{EXE}", "{_p(HERE / "fake_agent.py")}", "{mode}", "--model", "{{model}}", "--effort", "{{effort}}"{extra}]\n'
                                          f'model = "fake-agent-1"\neffort = "low"\nevents = "claude-stream-json"\ntimeout_s = 30\n')
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[server]\nregistry = "{_p(tmp_path / "registry.json")}"\n[openalex]\napi_key = ""\n'
        f'[llm]\ndefault_profile = "scenario"\n[llm.profiles.scenario]\nargv = ["{EXE}", "{_p(HERE / "fake_llm.py")}", "scenario", "--model", "{{model}}", "--effort", "{{effort}}"]\nmodel = "fake-1"\neffort = "low"\ntimeout_s = 30\n'
        f'[llm.profiles.fail]\nargv = ["{EXE}", "{_p(HERE / "fake_llm.py")}", "fail", "--model", "{{model}}", "--effort", "{{effort}}"]\nmodel = "fake-1"\neffort = "low"\ntimeout_s = 30\n'
        f'[llm.profiles.sleep]\nargv = ["{EXE}", "{_p(HERE / "fake_llm.py")}", "sleep", "--model", "{{model}}", "--effort", "{{effort}}"]\nmodel = "fake-1"\neffort = "low"\ntimeout_s = 30\n'
        '[agent]\ndefault_profile = "python"\n'
        + agent("python", "python-ok", ', "--tools", "{tools}"') + agent("fail", "fail", ', "--tools", "{tools}"')
        + "".join(agent(m, m, ', "--tools", "{tools}"') for m in ("targets-ok", "targets-fix"))
        + agent("slow", "slow", ', "--tools", "{tools}"') + agent("noexec", "python-ok"))
    monkeypatch.setenv("REPROCROWD_CONFIG", str(cfg))
    from reprocrowd.config import file_settings

    file_settings.cache_clear()
    from reprocrowd.api.app import app

    with TestClient(app) as c:
        yield c
    file_settings.cache_clear()


def new_package(client, tmp_path, name="pkg", track="recreation", paper=True, data=True) -> str:
    r = client.post("/v1/packages", json={"path": str(tmp_path / name), "track": track})
    assert r.status_code == 201, r.text
    url = f"/v1/packages/{r.json()['id']}"
    if paper:
        assert client.post(url + "/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")}).status_code == 201
        assert client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats"}).status_code == 201
    if data:
        assert client.post(url + "/inputs", json={"path": str(FIXTURES / "data.csv")}).status_code == 201
    return url


def post(client, url, expect=202, **body):
    r = client.post(url + "/automation", json=body)
    assert r.status_code == expect, r.text
    return r.json()


def settle(client, url, timeout=90) -> dict:
    """The state once the pass stopped running (paused, completed, failed …)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = client.get(url + "/automation").json()
        if s and s["status"] != "running":
            return s
        time.sleep(0.05)
    raise TimeoutError(url)


def runs(client, url, kind):
    return client.get(f"{url}/{kind}/runs").json()


def job_types(client, url):
    return [(j["type"], j["status"]) for j in client.get(url + "/jobs").json()]


@pytest.fixture
def no_correction(monkeypatch):
    """For checks of what stops a run: the agent's one correction turn would otherwise fix the code first."""
    monkeypatch.setattr(automation._Pass, "correction_feedback", lambda self, job: None)

def as_agent_output(client, url) -> None:
    """Register the edited code and record it as the last coding agent's output, as if that agent had written the edit: the
    automated workflow runs only code it produced. A stand-in for one fake agent mode per scenario."""
    client.post(url + ":sync")
    pkg = Registry().get(url.rsplit("/", 1)[1])
    with pkg.locked():
        f = attempts.load(pkg)
        f.attempts[-1].agent_jobs[-1].scripts_after = attempts.scripts(evidence.snapshot(pkg))
        attempts._save(pkg, f)


# ---------- recreation ----------


def test_recreation_full_run_needs_consent_and_reaches_the_report(client, tmp_path):
    url = new_package(client, tmp_path)
    assert client.get(url + "/automation").json() is None
    first = post(client, url, action="start", mode="full")
    assert first["status"] == "running" and first["mode"] == "full"
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"], s["problem"]["place"]) == ("paused", "consent", "execution_consent_required", "run")
    assert "The agent may use reported values and any comparison to revise the analysis, including repairs to a failed run. This pass allows at most 2 revisions in total." in s["problem"]["detail"]
    assert "applies these revisions without human review" in s["problem"]["detail"]
    # targets, actions, script and editing-only code generation happened; nothing was run
    assert len(runs(client, url, "targets")) == 1 and len(runs(client, url, "actions")) == 1
    assert job_types(client, url) == [("codegen", "succeeded")]
    codegen = client.get(url + "/jobs").json()[0]
    assert codegen["request"]["allow_exec"] is False and codegen["request"]["exec_restriction"] == "tool_allowlist"
    root = Path(client.get(url).json()["path"])
    assert "allow_execution" not in (root / "jobs" / "automation.json").read_text()  # consent is never stored
    # a second start while paused is refused; resume needs consent again
    assert client.post(url + "/automation", json={"action": "start"}).json()["code"] == "automation_paused"
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert (s["outcome"]["report"], s["outcome"]["run_status"], s["outcome"]["matched"]) == ("report.html", "succeeded", 3)
    run = client.get(url + "/jobs/" + s["outcome"]["run_job"]).json()
    assert run["request"]["runs"] == 2 and run["result"]["determinism"]["status"] == "identical"
    html = (root / "report.html").read_text()
    # Every call named its model: the agent's matches what it reports, the text-only extraction's is the request alone.
    assert "fake-agent-1" in html and "requested fake-1" in html and "CLI default" not in html
    code = client.get(url + "/evidence").json()["codegen"]
    assert (code["model"], code["model_used"]) == ("fake-agent-1", "fake-agent-1")
    # nothing was extracted twice, nothing deposited or archived
    assert len(runs(client, url, "targets")) == 1 and len(runs(client, url, "actions")) == 1
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]
    m = client.get(url + "/manifest").json()
    assert {r["name"] for r in m["resources"]} >= {"report", "comparison"} and not m["reprocrowd"].get("archive")
    assert "automation" not in {r["name"] for r in m["resources"]}  # bookkeeping, not a resource


def test_verbatim_target_pauses_before_actions_and_resumes_after_edit(client, tmp_path):
    url = new_package(client, tmp_path)
    excerpt = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
    tei = tmp_path / "overlap.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace("The effect was significant, t(38) = 2.31, p = .026.", excerpt))
    assert client.post(url + "/fulltexts", json={"path": str(tei)}).is_success
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    assert client.patch(url + "/targets/T001", json={"description": excerpt}).is_success
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"], state["problem"]["place"]) == ("paused", "verbatim_overlap", "targets")
    assert state["problem"]["data"]["file"] == "Target T001 description"
    assert runs(client, url, "actions") == [] and job_types(client, url) == []
    assert client.patch(url + "/targets/T001", json={"description": "Difference between groups"}).is_success
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state


def test_generated_target_returns_verbatim_finding_and_remains_editable(client, tmp_path, monkeypatch):
    from reprocrowd.recipes import extract

    url = new_package(client, tmp_path)
    excerpt = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
    tei = tmp_path / "overlap.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace("The effect was significant, t(38) = 2.31, p = .026.", excerpt))
    assert client.post(url + "/fulltexts", json={"path": str(tei)}).is_success
    generate = extract.extract

    def returned_copy(*args, **kwargs):
        answer = generate(*args, **kwargs)
        next(c.item for c in answer.candidates if c.item is not None).description = excerpt
        return answer

    monkeypatch.setattr(extract, "extract", returned_copy)
    with monkeypatch.context() as broken:
        broken.setattr(automation.paper_export, "workflow_text_findings",
                       Mock(side_effect=conflict("paper_scan_failed", "The source could not be scanned.")))
        failed = client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"})
        assert failed.status_code == 409 and failed.json()["code"] == "paper_scan_failed"
    assert runs(client, url, "targets") == []
    response = client.post(url + "/targets/runs", json={"extraction": "ex-scenario-jats"})
    assert response.status_code == 201, response.text
    found, = response.json()["verbatim_findings"]
    assert (found["item"], found["field"]) == ("T001", "description")
    assert client.get(url + "/targets/verbatim").json() == [found]
    blocked = client.post(url + "/actions/runs", json={"extraction": "ex-scenario-jats"})
    assert blocked.status_code == 409 and blocked.json()["code"] == "verbatim_overlap", blocked.text
    assert runs(client, url, "actions") == []
    assert client.patch(url + "/targets/T001", json={"description": "Difference between groups"}).is_success
    assert client.get(url + "/targets/verbatim").json() == []


def test_concurrent_action_is_linked_after_resolving_verbatim_pause(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    excerpt = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
    tei = tmp_path / "overlap.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace("The effect was significant, t(38) = 2.31, p = .026.", excerpt))
    assert client.post(url + "/fulltexts", json={"path": str(tei)}).is_success
    read = passages.read

    def returned_copy(cur, *args, **kwargs):
        result = read(cur, *args, **kwargs)
        if cur.spec.kind == "actions":
            actions = result[0].items
            actions[0].summary = excerpt
            for action in actions:
                action.produces = []
        return result

    monkeypatch.setattr(passages, "read", returned_copy)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"], state["problem"]["place"]) == ("paused", "verbatim_overlap", "actions")
    assert job_types(client, url) == []
    assert client.get(url + "/actions/verbatim").json()[0]["item"] == "A01"
    assert client.patch(url + "/actions/A01", json={"summary": "Compare the groups"}).is_success
    link_calls: list[tuple[bool, bool]] = []
    real_link = automation.curation.link_actions_to_targets
    scans: list[tuple[bool, bool]] = []
    scan = automation.paper_export.workflow_text_findings

    def record_link(*args, **kwargs):
        before = len(scans)
        link_calls.append((kwargs.get("preflight", True), before > 0 and scans[-1] == (True, True)))
        result = real_link(*args, **kwargs)
        assert len(scans) == before  # linking does not repeat the wording scan
        return result

    def record_scan(*args, **kwargs):
        scans.append((bool(kwargs.get("targets")), bool(kwargs.get("actions"))))
        return scan(*args, **kwargs)

    monkeypatch.setattr(automation.curation, "link_actions_to_targets", record_link)
    monkeypatch.setattr(automation.paper_export, "workflow_text_findings", record_scan)
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state
    assert link_calls == [(False, True)]
    assert not any(has_actions and not has_targets for has_targets, has_actions in scans)
    run, = runs(client, url, "actions")
    assert not run["request"].get("pending_link")
    assert {tid for entry in run["entries"] for tid in entry["base"]["produces"]} == {"T001", "T002", "T003"}


def test_review_mode_stops_before_actions_and_resumes_with_edited_targets(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"], s["problem"]["place"]) == ("paused", "review", "targets_review", "targets")
    assert runs(client, url, "actions") == [] and job_types(client, url) == []
    assert not (Path(client.get(url).json()["path"]) / "Snakefile").exists()
    # the person edits: disables one target
    targets = client.get(url + "/targets").json()
    assert len(targets) == 3
    assert client.patch(url + "/targets/T003", json={"disabled": True}, headers={"Content-Type": "application/merge-patch+json"}).status_code == 200
    # a repeated start (a retry, a second click) gets the pause, never passes it
    assert client.post(url + "/automation", json={"action": "start", "mode": "review_targets"}).json()["code"] == "automation_paused"
    resumed = post(client, url, action="resume", allow_execution=True)
    assert resumed["review_resumed_at"]
    s = settle(client, url)
    assert s["status"] == "completed", s
    frozen = json.loads((Path(client.get(url).json()["path"]) / "results_schema.json").read_text())
    assert [t["id"] for t in frozen["results"]] == ["T001", "T002"]
    assert len(runs(client, url, "targets")) == 1  # the disabled target was not extracted again
    from reprocrowd import history

    pkg = Registry().get("pkg")
    events = history.read_events(pkg).events
    assert events[0].action == "package_created"
    private = [f for e in events for f in e.files if f.path.startswith(("inputs/", "fulltext/", "extractions/"))]
    assert len(private) == 3 and all(f.after_sha256 and not f.after_blob for f in private)
    generated = next(e for e in events if e.action == "targets_generated")
    assert generated.actor == "model" and generated.llm_call_id == runs(client, url, "targets")[0]["call"]["id"]
    manual, = [e for e in events if e.action == "targets_edited"]
    assert manual.actor == "person" and manual.automation_id is None and manual.llm_call_id is None
    assert manual.files[0].before_blob == generated.files[0].after_blob
    code = next(e for e in events if e.actor == "agent" and any(f.path == "Snakefile" and f.after_blob for f in e.files))
    run = next(e for e in events if e.job_id == s["outcome"]["run_job"] and any(f.path == "outputs/results.json" and f.after_blob for f in e.files))
    report = next(e for e in events if e.action == "report_generated")
    assert report.job_id == s["outcome"]["run_job"]
    assert generated.seq < manual.seq < code.seq < run.seq < report.seq
    assert code.job_id == s["jobs"]["codegen"] and run.component == "run"
    assert history.read_blob(pkg, report.files[0].after_blob) == pkg.path("report.html").read_bytes()
    automated = [e for e in events if e.seq >= generated.seq and e != manual]
    assert generated.automation_id and all(e.automation_id == generated.automation_id for e in automated)
    assert {e.actor for e in automated} == {"automation", "agent", "model"}
    assert history.detect_external_edits(pkg) is None


@pytest.mark.parametrize("outputs_changed", [False, True])
def test_report_retry_reuses_only_the_recorded_results(client, tmp_path, monkeypatch, outputs_changed):
    url = new_package(client, tmp_path)
    write_report = automation.report.write_report

    def fail_report(*args):
        raise conflict("package_invalid", "simulated report failure")

    monkeypatch.setattr(automation.report, "write_report", fail_report)
    post(client, url, action="start", allow_execution=True)
    stopped = settle(client, url)
    assert stopped["stage"] == "report" and stopped["problem"]["code"] == "package_invalid"
    jid = stopped["jobs"]["run"]

    if outputs_changed:
        root = Path(client.get(url).json()["path"])
        (root / "outputs" / "results.json").write_text('{"results": []}')
    monkeypatch.setattr(automation.report, "write_report", write_report)
    post(client, url, action="resume")
    resumed = settle(client, url)

    if outputs_changed:
        assert resumed["problem"]["code"] == "execution_consent_required"
    else:
        assert resumed["status"] == "completed"
        assert resumed["outcome"]["run_job"] == jid
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]


def test_no_extraction_and_ambiguous_source_and_missing_data(client, tmp_path):
    url = new_package(client, tmp_path, paper=False)
    post(client, url, action="start")
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["place"]) == ("paused", "source_missing", "inputs")
    assert "rc fulltext add" in s["problem"]["hint"]
    assert client.delete(url + "/automation").status_code == 204  # discard the record
    client.post(url + "/fulltexts", json={"path": str(FIXTURES / "scenario.jats.xml")})
    client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats"})
    client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-second"})
    post(client, url, action="start")
    s = settle(client, url)
    assert (s["problem"]["code"], sorted(s["problem"]["data"]["extractions"])) == ("source_ambiguous", ["ex-scenario-jats", "ex-second"])
    post(client, url, action="resume", extraction="ex-scenario-jats", mode="review_targets")
    s = settle(client, url)
    assert (s["mode"], s["problem"]["code"]) == ("full", "execution_consent_required")
    assert runs(client, url, "targets")[0]["request"]["extraction"] == "ex-scenario-jats"

    nodata = new_package(client, tmp_path, name="nodata", data=False)
    post(client, nodata, action="start")
    assert settle(client, nodata)["problem"]["code"] == "inputs_missing"


def test_emptied_targets_are_not_extracted_again(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    settle(client, url)
    run = runs(client, url, "targets")[0]["id"]
    assert client.patch(f"{url}/targets/runs/{run}", json={"disabled": True}, headers={"Content-Type": "application/merge-patch+json"}).status_code == 200
    post(client, url, action="resume")
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["data"]["fresh"]) == ("paused", "targets_empty", False)
    assert len(runs(client, url, "targets")) == 1


def test_failed_extraction_appends_nothing_and_retry_extracts_once(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", llm_profile="fail")
    s = settle(client, url)
    # Targets and actions are extracted concurrently and both calls fail. Whichever fails first cancels the
    # other, so the failure is reported at that stage.
    assert (s["status"], s["problem"]["code"]) == ("failed", "llm_call_failed") and s["stage"] in ("targets", "actions")
    assert runs(client, url, "targets") == []
    post(client, url, action="resume", mode="review_targets", llm_profile="scenario")
    s = settle(client, url)
    assert s["mode"] == "full" and s["problem"]["code"] == "execution_consent_required"
    assert len(runs(client, url, "targets")) == 1


def test_resume_keeps_options_and_uses_an_explicit_override(client, tmp_path):
    url = new_package(client, tmp_path)
    assert client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-scenario-jats", "name": "ex-second"}).status_code == 201
    post(client, url, action="start", mode="review_targets", extraction="ex-second", template="targets", agent_profile="fail",
         llm_profile="scenario")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    post(client, url, action="resume")
    s = settle(client, url)
    assert s["problem"]["code"] == "codegen_failed"
    assert s["options"]["agent_profile"] == "fail" and s["options"]["llm_profile"] == "scenario"
    assert runs(client, url, "actions")[0]["request"]["extraction"] == "ex-second"
    assert client.get(url + "/script").json()["template"] == "targets"
    post(client, url, action="resume", agent_profile="noexec")
    assert settle(client, url)["problem"]["code"] == "exec_restriction_unsupported"


@pytest.mark.parametrize("shutdown", [False, True])
def test_stopping_the_workflow_terminates_an_active_extraction(client, tmp_path, monkeypatch, shutdown):
    url = new_package(client, tmp_path)
    other = new_package(client, tmp_path, name="other", paper=False, data=False) if shutdown else None
    started = Queue()
    release = Event()
    if os.name == "nt":
        communicate = llm.sandbox.communicate

        def observe(proc, prompt, *, timeout, stop):
            started.put((proc, stop))
            try:
                return communicate(proc, prompt, timeout=timeout, stop=stop)
            finally:
                if shutdown:
                    assert release.wait(10)

        monkeypatch.setattr(llm.sandbox, "communicate", observe)
    else:
        communicate = llm._communicate

        def observe(proc, prompt, timeout, cancel):
            started.put((proc, cancel.is_set))
            try:
                return communicate(proc, prompt, timeout, cancel)
            finally:
                if shutdown:
                    assert release.wait(10)

        monkeypatch.setattr(llm, "_communicate", observe)
    post(client, url, action="start", llm_profile="sleep")
    proc, cancelled = started.get(timeout=10)
    if shutdown:
        stop = Thread(target=automation.stop_all)
        stop.start()
        try:
            deadline = time.monotonic() + 10
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert cancelled()
            for target, action in [(other, "start"), (url, "resume")]:
                result = post(client, target, expect=503, action=action)
                assert result["code"] == "automation_stopping"
            assert client.get(other + "/automation").json() is None
        finally:
            release.set()
            stop.join(timeout=10)
        assert not stop.is_alive()
    else:
        assert client.post(url + "/automation:cancel").json()["cancel_requested"]
    state = settle(client, url, timeout=10)
    assert state["status"] == ("interrupted" if shutdown else "cancelled")
    assert proc.poll() is not None and runs(client, url, "targets") == [] and job_types(client, url) == []


def test_cancel_after_llm_exit_does_not_save_extracted_targets(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    responded, release = Event(), Event()
    target = (llm.sandbox, "communicate") if os.name == "nt" else (llm, "_communicate")
    communicate = getattr(*target)

    def wait_after_response(*args, **kwargs):
        response = communicate(*args, **kwargs)
        responded.set()
        assert release.wait(10)
        return response

    monkeypatch.setattr(*target, wait_after_response)
    post(client, url, action="start")
    try:
        assert responded.wait(10)
        assert client.get("/v1/jobs").json() == []  # it extracts outside a job, so stopping the service must ask for the pass too
        (running,) = client.get("/v1/running").json()
        assert running["package"] in url and running["kind"] == "automation"
        assert client.post(url + "/automation:cancel").json()["cancel_requested"]
    finally:
        release.set()
    assert settle(client, url, timeout=10)["status"] == "cancelled"
    assert client.get("/v1/running").json() == []
    assert runs(client, url, "targets") == []


def test_windows_cancellation_terminates_tree_and_keeps_partial_output(client, tmp_path, monkeypatch):
    from reprocrowd.errors import ApiError
    from reprocrowd.package import Registry

    url = new_package(client, tmp_path)
    pkg = Registry().get(url.rsplit("/", 1)[-1])
    proc = Mock()
    spawn, kill = Mock(return_value=proc), Mock()
    waits = []

    def communicate(p, prompt, *, timeout, stop):  # waits for the CLI, not its pipes; a cancel ends the Job Object
        waits.append((p, prompt, timeout))
        assert stop()
        raise llm.sandbox.Stopped("partial result", "")

    monkeypatch.setattr(llm, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(llm.sandbox, "popen", spawn)  # creates the CLI suspended inside its Job Object
    monkeypatch.setattr(llm.sandbox, "communicate", communicate)
    monkeypatch.setattr(llm.sandbox, "kill_process_tree", kill)
    cancel = Event()
    cancel.set()

    with pytest.raises(ApiError) as error:
        llm.run(pkg, "targets", "fixture prompt", profile_name=None, recipe=recipes.default("targets").use(), instructions="", cancel=cancel)
    assert error.value.code == "llm_call_cancelled"
    spawn.assert_called_once()
    assert waits[0][:2] == (proc, "fixture prompt")
    assert kill.call_args_list == [call(proc, grace_s=1)]  # and its Job Object is closed
    proc.communicate.assert_not_called()
    assert next(pkg.path("llm-calls").glob("*/stdout.txt")).read_text() == "partial result"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("stopped,code", [(llm._CallCancelled(), "llm_call_cancelled"),
                                          (subprocess.TimeoutExpired("cli", 1), "llm_timeout")])
def test_call_stopped_just_as_the_cli_exits_keeps_its_own_error(client, tmp_path, monkeypatch, stopped, code):
    pkg = Registry().get(new_package(client, tmp_path).rsplit("/", 1)[-1])

    def communicate(proc, *_):
        proc.stdin.close()
        proc.wait(timeout=30)
        raise stopped

    monkeypatch.setattr(llm, "_communicate", communicate)
    # What macOS does for a group whose processes have all exited.
    monkeypatch.setattr(llm.os, "killpg", Mock(side_effect=PermissionError(errno.EPERM, "Operation not permitted")))
    with pytest.raises(ApiError) as error:
        llm.run(pkg, "targets", "fixture prompt", profile_name=None, recipe=recipes.default("targets").use(), instructions="")
    assert error.value.code == code


def test_duplicate_submit_is_refused_atomically(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="full", agent_profile="slow")
    deadline = time.monotonic() + 30
    while client.get(url + "/automation").json()["stage"] != "codegen" and time.monotonic() < deadline:
        time.sleep(0.05)
    again = client.post(url + "/automation", json={"action": "start"})
    assert (again.status_code, again.json()["code"]) == (409, "automation_running")
    again = client.post(url + "/automation", json={"action": "resume"})
    assert again.json()["code"] == "automation_running"
    # cancel: the job is cancelled and the pass stops
    assert client.delete(url + "/automation").status_code == 409  # a running pass cannot be discarded
    cancelled = client.post(url + "/automation:cancel").json()
    assert cancelled["cancel_requested"]
    s = settle(client, url)
    assert s["status"] == "cancelled" and job_types(client, url) == [("codegen", "cancelled")]
    assert client.post(url + "/automation:cancel").json()["status"] == "cancelled"
    assert len(runs(client, url, "targets")) == 1 and len(runs(client, url, "actions")) == 1


def test_codegen_failure_and_unenforceable_profile_stop(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", agent_profile="noexec")
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["place"]) == ("paused", "exec_restriction_unsupported", "settings")
    assert job_types(client, url) == []  # never silently given command execution
    post(client, url, action="resume", agent_profile="fail")
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["place"]) == ("failed", "codegen_failed", "codegen")
    assert job_types(client, url) == [("codegen", "failed")]
    # resume with consent but the failed stage is retried, not skipped to the run
    post(client, url, action="resume", agent_profile="python", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    assert job_types(client, url) == [("codegen", "failed"), ("codegen", "succeeded"), ("run", "succeeded")]


def test_missing_and_edited_stale_script(client, tmp_path):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    # an implemented script whose targets changed is neither kept nor overwritten
    assert client.patch(url + "/targets/T003", json={"disabled": True}, headers={"Content-Type": "application/merge-patch+json"}).status_code == 200
    implemented = (root / "Snakefile").read_text()
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["data"]["targets_changed"]) == ("paused", "script_stale", True)
    assert "Snakefile" in s["problem"]["data"]["files"] and (root / "Snakefile").read_text() == implemented
    # undoing the change makes the script current again: it is reused, no new code generation
    client.delete(url + "/targets/T003/edit")
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    assert [t for t, _ in job_types(client, url)].count("codegen") == 1
    # a missing master script is generated and implemented again
    other = new_package(client, tmp_path, name="other")
    oroot = Path(client.get(other).json()["path"])
    post(client, other, action="start")
    assert settle(client, other)["problem"]["code"] == "execution_consent_required"
    (oroot / "Snakefile").unlink()
    post(client, other, action="resume")
    s = settle(client, other)
    assert s["problem"]["code"] == "execution_consent_required" and "TODO(LLM):" not in (oroot / "Snakefile").read_text()
    assert job_types(client, other) == [("codegen", "succeeded"), ("codegen", "succeeded")]


def test_code_edited_outside_the_workflow_is_neither_run_nor_overwritten(client, tmp_path):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    generated = (root / "Snakefile").read_text()
    edited = generated + "\n# tuned by hand\n"
    (root / "Snakefile").write_text(edited)
    for action in ("resume", "start"):  # a new pass doesn't make it automatic again either
        if action == "start":
            assert client.delete(url + "/automation").status_code == 204
        post(client, url, action=action, allow_execution=True)
        s = settle(client, url)
        assert (s["status"], s["stage"], s["problem"]["code"]) == ("paused", "script", "script_modified"), s
        assert (root / "Snakefile").read_text() == edited and job_types(client, url) == [("codegen", "succeeded")]
    # undone, it is the agent's output again: reused without new code generation
    (root / "Snakefile").write_text(generated)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert job_types(client, url) == [("codegen", "succeeded"), ("run", "succeeded")]


def test_files_the_analysis_writes_are_products_not_edits_of_the_code(client, tmp_path):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    settle(client, url)
    script = root / "Snakefile"
    script.write_text(after_results(script.read_text(), 'import pathlib\npathlib.Path("Rplots.pdf").write_bytes(b"%PDF-1.4")'))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed"
    kinds = {r["path"]: r["reprocrowd"]["kind"] for r in client.get(url + "/manifest").json()["resources"]}
    # Parallel repeats run in staged copies so stray files outside outputs/ are discarded rather than polluting code.
    assert not (root / "Rplots.pdf").exists() and "Rplots.pdf" not in kinds
    assert client.delete(url + "/automation").status_code == 204
    post(client, url, action="start", allow_execution=True)  # still the agent's code: reused and run again
    assert settle(client, url)["status"] == "completed"
    assert [t for t, _ in job_types(client, url)].count("codegen") == 1


def test_an_unregistered_file_next_to_the_agent_s_code_is_an_edit(client, tmp_path):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    settle(client, url)
    (root / "helper.py").write_text("print('not written by the agent')\n")  # never synced: the run's sync would register it
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["problem"]["code"] == "script_modified"
    assert job_types(client, url) == [("codegen", "succeeded")]


def test_an_agent_that_followed_someone_s_instructions_did_not_write_automatic_code(client, tmp_path):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    s = settle(client, url)
    record = root / "jobs" / f"{s['jobs']['codegen']}.json"
    job = json.loads(record.read_text())
    job["request"]["instructions"] = "Use a robust estimator"  # as if started in step 5 with the person's instructions
    record.write_text(json.dumps(job))
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["problem"]["code"] == "script_modified"
    assert job_types(client, url) == [("codegen", "succeeded")]


def test_reviewed_targets_changed_during_codegen_prevent_launch(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    start_codegen = automation.codegen.start

    def edit_target(pkg, **kwargs):
        job = start_codegen(pkg, **kwargs)
        automation.Curation(pkg, "targets").patch("T001", {"expected": "520.00"})
        return job

    monkeypatch.setattr(automation.codegen, "start", edit_target)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "script_stale", state["problem"]
    assert job_types(client, url) == [("codegen", "succeeded")]


def test_restart_reads_as_interrupted_and_resumes_explicitly(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    settle(client, url)
    from reprocrowd.package import Registry

    pkg = Registry().get(url.rsplit("/", 1)[1])
    state = automation._load(pkg)
    automation._save(pkg, state.model_copy(update={"status": "running", "stage": "codegen", "problem": None}))  # the service died mid-pass
    s = client.get(url + "/automation").json()
    assert (s["status"], s["problem"]["code"]) == ("interrupted", "automation_interrupted")
    assert json.loads(pkg.path(automation.FILE).read_text())["status"] == "running"  # GET writes nothing
    assert client.post(url + "/automation", json={"action": "start"}).json()["code"] == "automation_paused"
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "targets_review"  # resuming an interrupted pass doesn't pass the review


def test_numeric_table_bound_stops_automation_before_the_report(client, tmp_path, no_correction):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", max_revisions=0)
    assert settle(client, url)["stage"] == "consent"
    script = root / "Snakefile"
    script.write_text(script.read_text().replace("[group, value]", '[group, "<512.40"]'))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"]) == ("failed", "outputs_invalid")
    assert not (root / "report.html").exists()
    errors = client.get(url + "/jobs").json()[-1]["result"]["output_errors"]
    assert len(errors) == 1 and "T003" in errors[0] and "bound or approximation" in errors[0]
    assert client.get(url + "/comparison").json()["output_errors"] == errors


def test_original_figures_come_after_the_first_attempt_is_frozen(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    pkg = Registry().get(url.rsplit("/", 1)[1])
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    ids = [client.post(url + "/targets", json={"type": "figure", "description": d, "refs": [{"extraction": "ex-scenario-jats", "id": "tab1"}]}).json()["id"] for d in ("Group means", "Fig. 9 of the paper")]
    calls = []

    def original(pkg_, target_id, *_):
        first = attempts.load(pkg_).attempts[0]
        calls.append((target_id, first.frozen))
        if target_id == ids[1]:
            raise conflict("pdf_unknown", "no PDF names it")
        from PIL import Image

        res = figures._store(pkg_, target_id, figures._save(pkg_, target_id, Image.new("RGB", (4, 3))), "published", source="https://example.org/f")
        return {"resource": res, "page": None, "method": "published", "note": None}

    monkeypatch.setattr(figures, "_original", original)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert calls == [(ids[0], True), (ids[1], True)]  # once each, although revisions may write several reports
    assert [w for w in s["warnings"] if "original figures" in w] == [f"Could not get the original figures of {ids[1]} (no PDF names it)"]
    assert f'src="targets/figures/{ids[0]}.png"' in client.get(url + "/report").text

    calls.clear()
    post(client, url, action="start", allow_execution=True)  # what the package has is kept
    assert settle(client, url)["status"] == "completed" and [t for t, _ in calls] == [ids[1]]


def test_run_failure_stops_without_a_report(client, tmp_path, no_correction):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", max_revisions=0)
    settle(client, url)
    (root / "Snakefile").write_text(snakefile("raise SystemExit('broken on purpose')\n"))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"]) == ("failed", "run_failed") and not (root / "report.html").exists()


def _needs_rcdemo(client, url, monkeypatch, installer) -> Path:
    """A recreation paused for consent whose requirements.txt declares a package this computer doesn't have (a fake installer)."""
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    (root / "requirements.txt").write_text("rcdemo\n")
    as_agent_output(client, url)
    monkeypatch.setattr(deps, "_run", installer)
    monkeypatch.setattr(deps, "_check", lambda argv, cwd, env: installer(SimpleNamespace(stdout=io.BytesIO()), argv, cwd, env))
    return root


def test_recreation_installs_what_the_scripts_need_after_consent(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    _needs_rcdemo(client, url, monkeypatch, Installer(pypi=["rcdemo"]))
    post(client, url, action="resume")  # without consent: the request names what it will install
    s = settle(client, url)
    assert (s["problem"]["code"], s["problem"]["data"]["packages"]) == ("execution_consent_required", {"r": [], "python": ["rcdemo"]})
    assert "install the package the scripts need" in s["problem"]["detail"] and "rcdemo" in s["problem"]["detail"]
    assert job_types(client, url) == [("codegen", "succeeded")]  # nothing installed without consent
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed" and not s["warnings"], s
    assert job_types(client, url) == [("codegen", "succeeded"), ("install_deps", "succeeded"), ("run", "succeeded")]
    install = client.get(url + "/jobs/" + s["jobs"]["dependencies"]).json()
    assert install["request"]["python"] == ["rcdemo"] and install["result"]["installed"]["python"] == {"rcdemo": "3.0"}


def test_a_package_that_cant_be_installed_is_a_warning_and_the_run_goes_on(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    _needs_rcdemo(client, url, monkeypatch, Installer())  # no such package on its PyPI
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert len(s["warnings"]) == 1 and s["warnings"][0].startswith("could not install rcdemo (")
    assert job_types(client, url) == [("codegen", "succeeded"), ("install_deps", "failed"), ("run", "succeeded")]


def test_a_package_without_its_runtime_is_a_warning_even_with_nothing_to_install(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    _needs_rcdemo(client, url, monkeypatch, Installer(pypi=["rcdemo"]))
    no_r = UnavailableDependency(language="r", package="effectsize", reason="Rscript isn't installed, or ReproCrowd can't find it")
    monkeypatch.setattr(deps, "missing", lambda pkg: deps.Missing({"r": [], "python": []}, [no_r]))
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert s["warnings"] == ["could not install effectsize (Rscript isn't installed, or ReproCrowd can't find it)"]
    assert "install_deps" not in [t for t, _ in job_types(client, url)]


def test_an_installer_that_cant_work_stops_before_the_run(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    i = Installer(pypi=["rcdemo"])
    i.fail = (1, "/usr/bin/python3: No module named pip")
    _needs_rcdemo(client, url, monkeypatch, i)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"], s["problem"]["place"]) == ("failed", "dependencies", "dependency_install_failed", "run"), s
    assert "no pip" in s["problem"]["detail"]
    assert job_types(client, url) == [("codegen", "succeeded"), ("install_deps", "failed")]


FIRST_RUN_ONLY = """
import json as _json, os as _os, pathlib as _pl
_marker = _pl.Path("scratch-first-run-done")
if not _marker.exists() and "reprocrowd-run-2-" not in _os.environ.get("HOME", ""):
    _marker.write_text("1")
    _res = _pl.Path("outputs/results.json")
    _data = _json.loads(_res.read_text())
    _rows = _data["results"]
{change}
"""


@pytest.mark.parametrize("change,error", [
    ('    _rows.insert(0, {"id": "T001", "value": 1.0})\n    _res.write_text(_json.dumps(_data))', "duplicate id"),
    ("    _res.unlink()", "did not write outputs/results.json"),
    ('    _res.write_text("{not json")', "not valid JSON"),
], ids=["duplicate", "missing", "malformed"])
def test_an_invalid_first_run_stops_automation_even_if_the_second_is_valid(client, tmp_path, change, error, no_correction):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", max_revisions=0)
    assert settle(client, url)["stage"] == "consent"
    script = root / "Snakefile"
    script.write_text(after_results(script.read_text(), FIRST_RUN_ONLY.format(change=change)))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"]) == ("failed", "outputs_invalid"), s
    assert s["problem"]["detail"].startswith("Run 1 of the repeated analysis")
    assert s["problem"]["data"]["runs"] == [1] and any(error in e and e.startswith("run 1: ") for e in s["problem"]["data"]["errors"])
    assert not (root / "report.html").exists()
    res = client.get(url + "/jobs").json()[-1]["result"]
    det = res["determinism"]
    assert det["status"] == "failed" and det["invalid_runs"] == [1] and "Run 1" in det["summary"]
    assert any(error in e for e in det["run1_output_errors"]) and res["output_errors"] == []  # run 2 itself was valid
    # run 2's valid file is still on disk; resuming must not report from the same repeated run
    failed_job = s["problem"]["data"]["job"]
    if not (root / "scratch-first-run-done").exists():
        (root / "scratch-first-run-done").write_text("1")  # staged runs discard scratch files outside outputs/
        as_agent_output(client, url)  # registered as code by sync: part of what the workflow runs
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed" and s["outcome"]["run_job"] != failed_job  # a fresh pair, now valid both times


def test_resume_retries_invalid_first_run_with_clean_evidence(client, tmp_path, no_correction):
    """Even with no stray files or stale evidence (e.g. staged mode), resuming after outputs_invalid starts a new run."""
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", max_revisions=0)
    assert settle(client, url)["stage"] == "consent"
    script = root / "Snakefile"
    script.write_text(after_results(script.read_text(), FIRST_RUN_ONLY.format(change="    _res.unlink()")))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"]) == ("failed", "outputs_invalid"), s
    failed_job = s["problem"]["data"]["job"]
    (root / "scratch-first-run-done").unlink(missing_ok=True)
    client.post(url + ":sync")
    ev = client.get(url + "/evidence").json()
    assert ev["stale"] == [] and ev["added_since_run"] == [] and ev["results_match_run"] is True
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"]) == ("failed", "outputs_invalid"), s
    assert s["problem"]["data"]["job"] != failed_job


SECOND_RUN_DELETES = """
import os as _os, pathlib as _pl
if "reprocrowd-run-2-" in _os.environ.get("HOME", ""):
    _pl.Path("outputs/results.json").unlink()
"""


def test_an_invalid_second_run_is_named(client, tmp_path, no_correction):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", max_revisions=0)
    settle(client, url)
    script = root / "Snakefile"
    script.write_text(after_results(script.read_text(), SECOND_RUN_DELETES))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["data"]["runs"]) == ("failed", "outputs_invalid", [2]), s
    assert s["problem"]["detail"].startswith("Run 2 of the repeated analysis")
    assert s["problem"]["data"]["errors"] == ["run 2: did not write outputs/results.json"] and not (root / "report.html").exists()


def test_a_valid_but_different_first_run_is_reported_as_different(client, tmp_path, no_correction):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start")
    settle(client, url)
    script = root / "Snakefile"
    change = '    _rows[0]["value"] += 0.5\n    _res.write_text(_json.dumps(_data))'
    script.write_text(after_results(script.read_text(), FIRST_RUN_ONLY.format(change=change)))
    as_agent_output(client, url)
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    det = client.get(url + "/jobs/" + s["outcome"]["run_job"]).json()["result"]["determinism"]
    assert det["status"] == "different" and det["invalid_runs"] == [] and det["run1_output_errors"] == []
    assert [d["target"] for d in det["differences"]] == ["T001"]


# ---------- original code ----------


@pytest.fixture
def sandboxed(monkeypatch):
    """The automated precheck passes; runs record themselves as confined (confinement itself is tested in test_sandbox)."""
    from reprocrowd import original_code_run
    from reprocrowd.config import settings

    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    real = original_code_run._isolation
    monkeypatch.setattr(original_code_run, "_isolation", lambda meta, clean: real(meta, clean).model_copy(update={"confined": True}))


def original(client, tmp_path, code="1.23", expected="1.23", configure=True, name="orig", script=None):
    url = new_package(client, tmp_path, name=name, track="original_code", data=False)
    from reprocrowd.package import Registry

    pkg = Registry().get(url.rsplit("/", 1)[1])
    add_inputs(client, pkg, tmp_path, {"a.py": script or writes(res__csv=f"n\n{code}\n")}, name=name)
    assert client.post(url + "/targets", json=target(expected)).status_code == 201
    if configure:
        put = client.put(url + "/original-code", json=spec(author_root=f"inputs/{name}", entrypoints=[py()],
                                                           mappings=[cell(author="llm", confirmed_by="Tester")]))
        assert put.status_code == 201, put.text
    return url, pkg


def test_original_code_failed_attempt_still_gets_a_report(client, tmp_path, sandboxed):
    url, pkg = original(client, tmp_path, script="raise SystemExit(3)\n")
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert (s["outcome"]["run_status"], s["outcome"]["package_status"]) == ("failed", "blocked")
    assert pkg.path("report.html").exists() and json.loads(pkg.path("verdict.json").read_text())["package_status"] == s["outcome"]["package_status"]


def test_original_code_run_without_results_reports_what_is_missing(client, tmp_path, sandboxed):
    url, pkg = original(client, tmp_path)
    wrong = cell(file="other.csv", author="llm", confirmed_by="Tester")  # the script writes res.csv
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=[wrong]))
    assert put.status_code in (200, 201), put.text
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    o = s["outcome"]
    assert (o["run_status"], o["package_status"], o["unmapped"]) == ("succeeded", "inconclusive", [])
    assert o["not_extracted"] == [{"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "other.csv"}] and "run again" in o["hint"]
    assert pkg.path("report.html").exists() and not pkg.path("comparison.json").exists()
    recorded = json.loads(pkg.path("verdict.json").read_text())
    assert recorded["package_status"] == "inconclusive" and recorded["basis"].get("results_sha256") is None
    assert (recorded["claims"][0]["entrypoint"], recorded["claims"][0]["artifact_relpath"]) == ("E01", "other.csv")
    archived = client.put(url + "/archive")  # an inconclusive report without results stays local: no ZIP, so no submission
    assert (archived.status_code, archived.json()["code"]) == (409, "results_missing")

    post(client, url, expect=409, action="resume")  # a completed pass isn't resumed: the hint says to start again
    assert "rc automation start" in o["hint"]

    # no mapping at all: the outcome says so; after adding it, the workflow runs again (the old run is stale) and reports results
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=[]))
    assert put.status_code in (200, 201), put.text
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["outcome"]["unmapped"], s["outcome"]["not_extracted"]) == ("completed", ["T001"], []), s
    first = s["outcome"]["run_job"]
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=[cell(author="llm", confirmed_by="Tester")]))
    assert put.status_code in (200, 201), put.text
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert (s["outcome"]["package_status"], s["outcome"]["unmapped"], s["outcome"]["not_extracted"], s["outcome"]["hint"]) == (
        "reproduced_original", [], [], None)
    assert s["outcome"]["run_job"] != first and pkg.path("comparison.json").exists()


def test_a_pass_that_failed_reporting_a_run_without_results_resumes_to_its_report(client, tmp_path, sandboxed, monkeypatch):
    """As before the fix: the pass failed at the report (results_missing). Resuming reuses the finished run and writes the report."""
    from reprocrowd import report as report_mod

    url, pkg = original(client, tmp_path)
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()],
                                                       mappings=[cell(file="other.csv", author="llm", confirmed_by="Tester")]))
    assert put.status_code in (200, 201), put.text
    real = report_mod.write_report
    monkeypatch.setattr(report_mod, "write_report", lambda *a, **k: (_ for _ in ()).throw(conflict("results_missing", "outputs/results.json doesn't exist")))
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"]) == ("failed", "report", "results_missing"), s
    first = s["problem"]["data"]["run_job"]
    monkeypatch.setattr(report_mod, "write_report", real)
    post(client, url, action="resume")
    s = settle(client, url)
    assert s["status"] == "completed", s
    assert (s["outcome"]["run_job"], s["outcome"]["package_status"], [x["target_id"] for x in s["outcome"]["not_extracted"]]) == (first, "inconclusive", ["T001"])
    assert pkg.path("report.html").exists() and len([j for j in client.get(url + "/jobs").json() if j["type"] == "run"]) == 1


def test_original_code_run_that_never_started_scripts_gets_no_report(client, tmp_path, sandboxed):
    url, pkg = original(client, tmp_path)
    pkg.path("inputs/orig/a.py").write_text("print('changed after it was registered')\n")  # the runner refuses before any script runs
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"]) == ("failed", "run", "run_failed"), s
    assert "differs from its manifest hash" in s["problem"]["detail"] and s["problem"]["data"]["job"] == client.get(url + "/jobs").json()[-1]["id"]
    assert not pkg.path("report.html").exists() and s["outcome"] is None


def test_original_code_setup_review_and_mapping_approval(client, tmp_path, sandboxed):
    url, pkg = original(client, tmp_path, configure=False)
    post(client, url, action="start", mode="review_targets")
    s = settle(client, url)
    assert s["problem"]["code"] == "targets_review"
    post(client, url, action="resume")
    s = settle(client, url)
    assert (s["status"], s["problem"]["code"], s["problem"]["place"]) == ("paused", "execution_consent_required", "run")
    assert pkg.path("results_schema.json").exists()  # targets frozen and ready
    put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=[cell(author="llm", confirmed_by="Tester")]))
    assert put.status_code == 201 and put.json()["mappings"][0]["confirmed_by"] == "Tester"
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    # an edited target invalidates the confirmation: an actionable mapping review, never a fabricated approval
    assert client.patch(url + "/targets/T001", json={"description": "mean RT (ms)"}, headers={"Content-Type": "application/merge-patch+json"}).status_code == 200
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["stage"], s["problem"]["code"], s["problem"]["data"]["targets"]) == (
        "paused", "mappings", "mapping_review_required", ["T001"])
    assert client.get(url + "/original-code").json()["mappings"][0]["confirmed_by"] is None
    assert job_types(client, url) == []
    # resuming without re-confirming runs, and the verdict reports the unconfirmed mapping honestly
    post(client, url, action="resume", allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed" and s["outcome"]["judged_by"] == "Judged by AI"
    v = json.loads(pkg.path("verdict.json").read_text())
    assert v["claims"][0]["judged_by"] == "Judged by AI"


def test_original_code_in_a_real_sandbox(client, tmp_path, monkeypatch):
    from reprocrowd.config import settings

    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    from reprocrowd import sandbox

    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    url, _ = original(client, tmp_path)
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url, timeout=120)
    assert (s["status"], s["outcome"]["package_status"]) == ("completed", "reproduced_original"), s


# ---------- rc automation ----------


def test_cli_follows_pauses_and_completes_with_exit_codes(client, tmp_path, monkeypatch):
    import typer
    from typer.testing import CliRunner

    from reprocrowd import cli

    def call(method, path, body=None, **kw):
        r = client.request(method, "/v1" + path, json=body)
        if r.status_code >= 400:
            typer.echo(f"error {r.status_code} {r.json()['code']}", err=True)
            raise typer.Exit(1)
        return r.json() if r.status_code != 204 else None

    monkeypatch.setattr(cli, "call", call)
    url = new_package(client, tmp_path)
    pid = url.rsplit("/", 1)[1]
    runner = CliRunner()
    r = runner.invoke(cli.app, ["automation", "status", pid])
    assert r.exit_code == 1 and r.stdout.strip() == "null" and "Full AI has not run" in r.stderr
    r = runner.invoke(cli.app, ["automation", "start", pid, "--max-revisions", "6"])
    usage = re.sub(r"\x1b\[[0-9;]*m|[│╭╮╰╯─\s]", "", r.output)  # rich colours and wraps it in a terminal
    assert r.exit_code == 2 and "--max-revisions" in usage
    r = runner.invoke(cli.app, ["automation", "start", pid, "--mode", "review-targets", "--max-revisions", "0"])
    assert r.exit_code == 3, r.output
    state = json.loads(r.stdout)
    assert (state["status"], state["problem"]["code"]) == ("paused", "targets_review")
    assert state["options"]["max_revisions"] == 0
    assert "next: Review: rc target list" in r.stderr
    r = runner.invoke(cli.app, ["automation", "start", pid])
    assert r.exit_code == 1 and "automation_paused" in r.stderr
    r = runner.invoke(cli.app, ["automation", "resume", pid])  # not a terminal: no question, pauses for consent
    assert r.exit_code == 3 and json.loads(r.stdout)["problem"]["code"] == "execution_consent_required"
    assert "including repairs to a failed run" not in json.loads(r.stdout)["problem"]["detail"]
    r = runner.invoke(cli.app, ["automation", "resume", pid, "--allow-execution"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["outcome"]["report"] == "report.html" and "completed: report.html; 3/3 reproduced" in r.stderr
    r = runner.invoke(cli.app, ["automation", "status", pid])
    assert r.exit_code == 0 and json.loads(r.stdout)["status"] == "completed"
    r = runner.invoke(cli.app, ["automation", "cancel", pid])
    assert r.exit_code == 0 and json.loads(r.stdout)["status"] == "completed"
    r = runner.invoke(cli.app, ["automation", "discard", pid])
    assert r.exit_code == 0 and client.get(url + "/automation").json() is None


@pytest.mark.parametrize("version", (automation._OLDER[0], automation._OLDER[-1]))
def test_older_state_records_still_read_as_stopped(tmp_path, version):
    # A record written before the last bump must keep its status: read as absent, a failed workflow looked "in progress".
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "automation.json").write_text(json.dumps({
        "schema_version": version, "mode": "full", "status": "failed", "stage": "dependencies", "track": "recreation",
        "problem": {"code": "dependency_install_failed", "detail": "this Python has no pip.", "place": "run"},
        "started_at": "2026-12-21T20:10:00Z", "updated_at": "2026-12-21T20:17:03Z"}))
    pkg = SimpleNamespace(path=lambda rel: tmp_path / rel, read_json=lambda rel: json.loads((tmp_path / rel).read_text()))
    state = automation.status(pkg)
    assert state is not None and (state.status, state.stage, state.problem.code) == ("failed", "dependencies", "dependency_install_failed")
    assert state.options.max_revisions == 0 and state.revision_jobs == []


@pytest.fixture(scope="module")
def r_targets():
    rscript = shutil.which("Rscript")
    if not rscript or subprocess.run([rscript, "-e", "library(targets); library(jsonlite)"], capture_output=True).returncode:
        pytest.skip("Rscript with targets and jsonlite is required")


@pytest.mark.parametrize("agent", ["targets-ok", "targets-fix"])
def test_the_targets_pipeline_reaches_the_report(client, tmp_path, r_targets, agent):
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", template="targets", agent_profile=agent, allow_execution=True)
    s = settle(client, url)
    assert s["status"] == "completed", s
    done = [j for j in client.get(url + "/jobs").json() if j["type"] == "run"]
    if agent == "targets-fix":  # the failed step reached the results, and with it the correction
        first, second = sorted(done, key=lambda j: j["id"])
        assert first["status"] == "failed"
        problems = json.loads((root / "jobs" / first["id"] / "problems.json").read_text())[0]
        assert set(problems["step"]) == {"T001", "T002", "T003"}
        log = (root / "jobs" / first["id"] / "stdout.log").read_text()
        assert "STEP_ERROR: A01 no such column" in log and "STEP_ERROR: A02 not run, because it needs A01" in log
        assert "correction" in s["jobs"]
        done = [second]
    assert [j["status"] for j in done] == ["succeeded"] and done[0]["result"]["determinism"]["status"] == "identical"
    results = {r["id"]: r for r in json.loads((root / "outputs/results.json").read_text())["results"]}
    assert set(results) == {"T001", "T002", "T003"} and s["outcome"]["matched"]


def test_a_run_never_starts_from_stored_targets_results(client, tmp_path, r_targets):
    """Results of steps already run in the package (someone ran the pipeline there) are computed again, in both repeats."""
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", template="targets", agent_profile="targets-ok")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    subprocess.run(["Rscript", "-e", "targets::tar_make()"], cwd=root, check=True, capture_output=True)
    assert (root / "_targets").is_dir()
    shutil.rmtree(root / "outputs")
    job = client.post(url + "/jobs", json={"type": "run", "runs": 2}).json()["id"]
    end = time.monotonic() + 60
    while (rec := client.get(f"{url}/jobs/{job}").json())["status"] in ("queued", "running") and time.monotonic() < end:
        time.sleep(0.1)
    assert rec["status"] == "succeeded", rec
    log = (root / "jobs" / job / "stdout.log").read_text()
    assert "skipped" not in log.replace("0 skipped", "") and "a02 completed" in log


def test_an_unknown_template_is_refused_before_any_model_call(client, tmp_path):
    url = new_package(client, tmp_path)
    r = client.post(url + "/automation", json={"action": "start", "template": "nope"})
    assert r.status_code == 400 and r.json()["code"] == "unknown_template"
    assert client.get(url + "/automation").json() is None and not runs(client, url, "targets")


@pytest.mark.parametrize("removed", ["python", "r"])
def test_a_pass_started_with_a_removed_template_resumes_only_with_a_new_choice(client, tmp_path, removed):
    """Passes saved before the monolithic templates were removed name one of them. Resuming such a pass is refused with
    the reason rather than translated to whatever this computer defaults to; resuming with a template continues it."""
    from reprocrowd.package import Registry

    url = new_package(client, tmp_path)
    post(client, url, action="start", template="snakemake")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    pkg = Registry().get("pkg")
    record = json.loads(pkg.path(automation.FILE).read_text())
    record["options"]["template"] = removed
    pkg.path(automation.FILE).write_text(json.dumps(record))
    refused = post(client, url, expect=400, action="resume", allow_execution=True)
    assert refused["code"] == "unknown_template" and f"started with the {removed} script template" in refused["detail"]
    assert client.get(url + "/automation").json()["options"]["template"] == removed  # nothing changed
    post(client, url, action="resume", allow_execution=True, template="snakemake")
    resumed = settle(client, url)
    assert resumed["status"] == "completed" and resumed["options"]["template"] == "snakemake", resumed


@pytest.mark.parametrize("has_r, default", [(True, "targets"), (False, "snakemake")])
def test_without_a_choice_the_template_follows_the_computer(client, tmp_path, monkeypatch, real_default_template, has_r, default):
    from reprocrowd import run

    find = run.find_program
    monkeypatch.setattr(run, "find_program", lambda name: ["Rscript"] if name == "Rscript" and has_r else None if name == "Rscript" else find(name))
    listed = {t["id"]: t for t in client.get("/v1/templates").json()}
    assert [t for t in listed if listed[t]["automatic"]] == [default] and listed["targets"]["usable"] is has_r
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    s = settle(client, url)
    assert s["problem"]["code"] == "targets_review" and s["options"]["template"] == default


def test_an_existing_script_needs_no_template_choice(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", template="targets", agent_profile="fail")
    assert settle(client, url)["problem"]["code"] == "codegen_failed"
    client.delete(url + "/automation")
    post(client, url, action="start", agent_profile="fail")
    s = settle(client, url)
    assert s["options"]["template"] is None and not [w for w in s["warnings"] if "template" in w]
    assert client.get(url + "/script").json()["template"] == "targets"


def _shown(client, url, kind):
    return [r["request"]["shown"] for r in client.get(f"{url}/{kind}/runs").json()]


def _selections(root: Path) -> int:
    calls = [json.loads(p.read_text()) for p in (root / "llm-calls").glob("*/call.json")]
    return sum((c["recipe"] or {}).get("name", "").startswith("passages/") for c in calls)


@pytest.mark.parametrize("mode", ["full", "review_targets"])
def test_a_pass_selects_what_each_extraction_reads(client, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    url = new_package(client, tmp_path)
    root = Path(client.get(url).json()["path"])
    post(client, url, action="start", mode=mode, allow_execution=True)
    s = settle(client, url)
    if mode == "review_targets":
        assert s["problem"]["code"] == "targets_review"
        post(client, url, action="resume", allow_execution=True)
        s = settle(client, url)
    assert s["status"] == "completed" and s["outcome"]["matched"] == 3 and not any("select" in w for w in s["warnings"]), s
    targets, actions = _shown(client, url, "targets"), _shown(client, url, "actions")
    assert {x["selected_by"] for x in targets + actions} == {"selection"} and _selections(root) == 1  # the resumed pass reuses it
    assert not any(i.startswith("sec2") for x in targets for i in x["passages"]) and not any(i.startswith("sec3") for x in actions for i in x["passages"])
    assert targets[0]["selection"]["left_out"] == [{"id": "sec2", "title": "Methods", "reason": "only the methods"}]
    assert client.get(url + "/validation").json()["valid"]


_SEARCHES = {"link_same_results": same_results, "find_step_settings": automation.step_settings,
             "find_main_claims": automation.main_claims}


def _mock_searches(monkeypatch) -> dict[str, Mock]:
    monkeypatch.setattr(automation.main_claims, "keep", Mock())
    mocks = {name: Mock() for name in _SEARCHES}
    for name, module in _SEARCHES.items():
        monkeypatch.setattr(module, "search" if name == "find_main_claims" else "find", mocks[name])
    return mocks


@pytest.mark.parametrize("off", [None, *_SEARCHES])
def test_optional_searches_run_unless_switched_off(client, tmp_path, monkeypatch, off):
    mocks = _mock_searches(monkeypatch)
    url = new_package(client, tmp_path)
    post(client, url, action="start", allow_execution=True, **({off: False} if off else {}))
    state = settle(client, url)
    assert state["status"] == "completed", state
    for name, mock in mocks.items():
        assert state["options"][name] is (name != off)
        assert mock.call_count == (0 if name == off else 1)


@pytest.mark.parametrize("mode", ["full", "review_targets"])
def test_a_pass_stopped_while_linking_same_results_links_them_when_resumed(client, tmp_path, monkeypatch, mode):
    real, calls = same_results.find, []

    def find(*args, cancel, **kw):
        calls.append(1)
        if len(calls) == 1:
            cancel.set()
            raise conflict("llm_call_cancelled", "The LLM call was cancelled.")
        return real(*args, cancel=cancel, **kw)

    monkeypatch.setattr(same_results, "find", find)
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode=mode, allow_execution=True)
    assert settle(client, url)["status"] == "cancelled"
    for _ in range(2):  # the second resume, after the review or the completed pass, searches no more
        if client.get(url + "/automation").json()["status"] == "completed":
            break
        post(client, url, action="resume", allow_execution=True)
        settle(client, url)
    state = client.get(url + "/automation").json()
    assert state["status"] == "completed", state
    assert len(calls) == 2 and client.get(url + "/same-results").json()["search"]


@pytest.mark.parametrize(("link", "edit", "searches"), [(True, False, 1), (True, True, 2), (False, True, 0)])
def test_targets_edited_in_the_review_are_searched_for_same_results_again(client, tmp_path, monkeypatch, link, edit, searches):
    find = Mock(side_effect=same_results.find)
    monkeypatch.setattr(same_results, "find", find)
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets", link_same_results=link)
    assert settle(client, url)["problem"]["code"] == "targets_review"
    if edit:
        added = {"type": "number", "unreferenced": True, "note": "added", "description": "Mean B", "expected": "498.10"}
        assert client.post(url + "/targets", json=added).status_code == 201
    if not link:  # a file that can't be read is none of this pass's business
        Path(client.get(url).json()["path"], "same_results.json").write_text("{}")
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    assert find.call_count == searches


def test_a_computational_pass_searches_only_for_the_main_claims(client, tmp_path, sandboxed, monkeypatch):
    mocks = _mock_searches(monkeypatch)
    url, _ = original(client, tmp_path)
    post(client, url, action="start", allow_execution=True)
    assert settle(client, url)["status"] == "completed"
    assert {name: mock.call_count for name, mock in mocks.items()} == {
        "link_same_results": 0, "find_step_settings": 0, "find_main_claims": 1}


def test_version_9_resumes_with_all_searches_on(client, tmp_path):
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets")
    assert settle(client, url)["problem"]["code"] == "targets_review"
    path = Path(client.get(url).json()["path"]) / "jobs" / "automation.json"
    record = json.loads(path.read_text())
    record["schema_version"] = "9"
    for name in _SEARCHES:
        del record["options"][name]
    path.write_text(json.dumps(record))
    assert all(client.get(url + "/automation").json()["options"][name] for name in _SEARCHES)
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and state["schema_version"] == "12"
    assert all(state["options"][name] for name in _SEARCHES)


def test_cli_can_choose_actions_recipe_and_switch_off_searches(monkeypatch):
    from typer.testing import CliRunner

    from reprocrowd import cli

    submit = Mock()
    paper = Mock(return_value={"paper": "pkg"})
    monkeypatch.setattr(cli, "_auto_submit", submit)
    monkeypatch.setattr(cli, "_paper_run", paper)
    for command, run in [(["automation", "start"], submit), (["automation", "resume"], submit), (["paper", "run"], paper)]:
        result = CliRunner().invoke(cli.app, [*command, "pkg", "--actions-recipe", "actions/mossy-lantern",
                                                      "--no-link-same-results", "--no-find-step-settings", "--no-find-main-claims"])
        assert result.exit_code == 0, result.output
        body = run.call_args.args[1]
        assert body["actions_recipe"] == "actions/mossy-lantern"
        assert all(body[name] is False for name in _SEARCHES)


def test_a_pass_can_read_the_whole_paper(client, tmp_path, monkeypatch):
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    url = new_package(client, tmp_path)
    post(client, url, action="start", select_passages=False)
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    assert {x["selected_by"] for kind in ("targets", "actions") for x in _shown(client, url, kind)} == {"whole_document"}
    assert _selections(Path(client.get(url).json()["path"])) == 0


def test_a_failed_selection_is_a_warning(client, tmp_path, monkeypatch):
    monkeypatch.setattr(passages, "MIN_CHARS", 0)
    real = llm.run

    def run(pkg, task, prompt, *, recipe=None, profile_name=None, **kw):
        failing = recipe is not None and recipe.name.startswith("passages/")
        return real(pkg, task, prompt, recipe=recipe, profile_name="fail" if failing else profile_name, **kw)

    monkeypatch.setattr(llm, "run", run)
    url = new_package(client, tmp_path)
    post(client, url, action="start")
    s = settle(client, url)
    assert s["problem"]["code"] == "execution_consent_required"
    assert sum("read the whole document" in w for w in s["warnings"]) == 1
    assert {x["selected_by"] for kind in ("targets", "actions") for x in _shown(client, url, kind)} == {"fallback"}


def test_a_pass_compares_figures_only_when_asked_and_never_fails_for_it(client, tmp_path, monkeypatch):
    asked = []

    def compare(pkg, *, profile, model, cancel, in_workflow):
        assert in_workflow and pkg.path("report.html").is_file()  # the report comes first
        asked.append(profile)
        return figure_check.FigureComparisons(skipped=[figure_check.SkippedFigure(target="T004", reason="No reproduced figure is available.")])

    monkeypatch.setattr(figures, "crop_all", lambda pkg, **kw: [])

    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets", allow_execution=True)
    settle(client, url)
    assert client.post(url + "/targets", json={"type": "figure", "description": "A plot", "refs": [{"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}]}).status_code == 201

    def run(action="start", **options):
        post(client, url, action=action, allow_execution=True, **options)
        s = settle(client, url)
        assert s["status"] == "completed" and s["outcome"]["report"], s
        return [w for w in s["warnings"] if "compared" in w]

    with monkeypatch.context() as patch:
        patch.setattr(figure_check, "compare", compare)
        assert run("resume") == [] and asked == []
    assert "codex exec" in run(compare_figures=True)[0]  # the test profile isn't a Codex one
    monkeypatch.setattr(figure_check, "compare", compare)
    assert run(compare_figures=True) == ["Figures not compared: T004 (No reproduced figure is available.)"] and asked == ["scenario"]


@pytest.mark.parametrize("track", ["recreation", "original_code"])
def test_a_pass_stopped_while_comparing_figures_resumes_without_another_run(client, tmp_path, sandboxed, monkeypatch, track):
    if track == "recreation":
        url = new_package(client, tmp_path)
    else:
        url, _ = original(client, tmp_path)
        put = client.put(url + "/original-code", json=spec(author_root="inputs/orig", entrypoints=[py()], mappings=[cell(author="llm", confirmed_by="Tester")]))
        assert put.status_code in (200, 201), put.text
    stops = [True, False]

    def compare_figures(self):
        self.stage("figures")
        if stops.pop(0):
            self.cancelled.set()
        self.check_cancel()

    monkeypatch.setattr(automation._Pass, "compare_figures", compare_figures)
    post(client, url, action="start", allow_execution=True)
    s = settle(client, url)
    assert (s["status"], s["stage"]) == ("cancelled", "figures") and s["outcome"]["report"], s
    first = s["outcome"]["run_job"]
    post(client, url, action="resume")
    s = settle(client, url)
    assert s["status"] == "completed" and s["outcome"]["run_job"] == first and len(runs := [j for j in client.get(url + "/jobs").json() if j["type"] == "run"]) == 1, (s, runs)


def test_a_cancel_after_the_last_figure_still_cancels(client, tmp_path, monkeypatch):
    def compare(pkg, *, cancel, **kw):
        cancel.set()
        return figure_check.FigureComparisons()

    monkeypatch.setattr(figures, "crop_all", lambda pkg, **kw: [])
    monkeypatch.setattr(figure_check, "compare", compare)
    url = new_package(client, tmp_path)
    post(client, url, action="start", mode="review_targets", allow_execution=True, compare_figures=True)
    settle(client, url)
    assert client.post(url + "/targets", json={"type": "figure", "description": "A plot", "refs": [{"extraction": "ex-scenario-jats", "id": "sec3.p1.s1"}]}).status_code == 201
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["status"] == "cancelled"


def test_resume_refuses_stale_pass_identity_or_updated_at(client, tmp_path, monkeypatch):
    from reprocrowd import cli

    url = new_package(client, tmp_path)
    # Client A reviews pass 1 (max_revisions=0).
    post(client, url, action="start", max_revisions=0)
    p1 = settle(client, url)
    assert p1["problem"]["code"] == "execution_consent_required"
    assert p1["options"]["max_revisions"] == 0

    # Client B discards pass 1 and starts pass 2 (max_revisions=3).
    assert client.delete(url + "/automation").status_code == 204
    post(client, url, action="start", max_revisions=3)
    p2 = settle(client, url)
    assert p2["problem"]["code"] == "execution_consent_required"
    assert p2["options"]["max_revisions"] == 3
    assert p2["started_at"] != p1["started_at"]

    # Client A's resume bound to pass 1 is refused and does not resume pass 2.
    r = client.post(url + "/automation", json={
        "action": "resume",
        "allow_execution": True,
        "expected_started_at": p1["started_at"],
        "expected_updated_at": p1["updated_at"],
    })
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "automation_stale"
    assert client.get(url + "/automation").json()["status"] == "paused"

    # Resume pass 2 without execution consent so updated_at advances on the same pass.
    post(client, url, action="resume", allow_execution=False)
    p2_again = settle(client, url)
    assert p2_again["started_at"] == p2["started_at"]
    assert p2_again["updated_at"] != p2["updated_at"]

    # Stale expected_updated_at for the same pass is refused.
    r = client.post(url + "/automation", json={
        "action": "resume",
        "allow_execution": True,
        "expected_started_at": p2["started_at"],
        "expected_updated_at": p2["updated_at"],
    })
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "automation_stale"
    assert client.get(url + "/automation").json()["status"] == "paused"

    # Matching both timestamps succeeds.
    post(client, url, action="resume", allow_execution=True,
         expected_started_at=p2_again["started_at"], expected_updated_at=p2_again["updated_at"])
    assert settle(client, url)["status"] == "completed"

    # CLI _auto_drive binds resume consent to the paused state's started_at and updated_at.
    calls: list[dict] = []
    paused_state = {"status": "paused", "stage": "consent", "started_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:01:00Z",
                    "problem": {"code": "execution_consent_required", "detail": "run?"}}
    done_state = {"status": "completed", "stage": "done", "started_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:02:00Z"}
    answers = iter([paused_state, done_state])
    monkeypatch.setattr(cli, "_auto_wait", lambda pkg, state, stop=None: next(answers))
    monkeypatch.setattr(cli, "_consent_asked", lambda state: state["status"] == "paused")
    monkeypatch.setattr(cli, "call", lambda method, path, body, params=None: calls.append(body) or done_state)
    result = cli._auto_drive("pkg", {"action": "start"}, state=paused_state)
    assert result == done_state
    assert calls == [{"action": "resume", "allow_execution": True,
                      "expected_started_at": "2026-01-01T00:00:00Z", "expected_updated_at": "2026-01-01T00:01:00Z"}]


@pytest.mark.parametrize("tamper", ["hand_edit", "revert_template"])
def test_recreation_run_rejects_script_modified_during_dependencies(client, tmp_path, monkeypatch, tamper):
    url = new_package(client, tmp_path)
    pkg_root = Path(client.get(url).json()["path"])
    saved_template: list[str] = []
    run_calls: list[object] = []

    real_code = automation._Pass.code

    def capture_template(self, tpl, *args, **kwargs):
        if not saved_template:
            saved_template.append((pkg_root / "Snakefile").read_text())
        return real_code(self, tpl, *args, **kwargs)

    def tamper_during_deps(self, scan):
        assert self.state.revision_jobs == []
        script_path = pkg_root / "Snakefile"
        if tamper == "hand_edit":
            script_path.write_text(script_path.read_text() + "\n# hand edit during deps\n")
        else:
            script_path.write_text(saved_template[0])

    def forbid_run(*args, **kwargs):
        run_calls.append(args)
        raise AssertionError("run.start must not be called on modified or reverted scripts")

    monkeypatch.setattr(automation._Pass, "code", capture_template)
    monkeypatch.setattr(automation._Pass, "dependencies", tamper_during_deps)
    monkeypatch.setattr(automation.run, "start", forbid_run)

    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "paused", state
    assert state["problem"]["code"] == "script_modified", state
    assert state["problem"]["place"] == "script", state
    assert run_calls == []


def _setup_pending_link_package(client, tmp_path, monkeypatch):
    url = new_package(client, tmp_path)
    excerpt = "Under the violet lamp a patient observer recorded each group before assigning the final condition."
    tei = tmp_path / "overlap.tei.xml"
    tei.write_text((FIXTURES / "paper.tei.xml").read_text().replace("The effect was significant, t(38) = 2.31, p = .026.", excerpt))
    assert client.post(url + "/fulltexts", json={"path": str(tei)}).is_success
    read = passages.read

    def returned_copy(cur, *args, **kwargs):
        result = read(cur, *args, **kwargs)
        if cur.spec.kind == "actions":
            actions = result[0].items
            actions[0].summary = excerpt
            for action in actions:
                action.kind = "analysis"
                action.produces = []
        return result

    monkeypatch.setattr(passages, "read", returned_copy)
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert (state["status"], state["problem"]["code"], state["problem"]["place"]) == ("paused", "verbatim_overlap", "actions")
    assert client.patch(url + "/actions/A01", json={"summary": "Compare the groups"}).is_success
    return url


@pytest.mark.parametrize("stopper", ["cancel", "stop_all"])
def test_deferred_action_linking_releases_package_lock_for_cancel_and_stop_all(client, tmp_path, monkeypatch, stopper):
    url = _setup_pending_link_package(client, tmp_path, monkeypatch)
    pkg = Registry().get("pkg")
    entered = Event()

    def slow_llm_run(p, task, prompt, *, cancel=None, **kw):
        if "Match each reproduction target" not in prompt:
            raise AssertionError(f"unexpected llm.run call before linking: {prompt[:80]!r}")
        entered.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise ApiError(409, "llm_call_cancelled", "Cancelled.")
            time.sleep(0.01)
        raise AssertionError("linking LLM call did not observe cancellation promptly")

    monkeypatch.setattr(automation.curation.llm, "run", slow_llm_run)
    post(client, url, action="resume", allow_execution=True)
    assert entered.wait(timeout=5.0), "deferred action linking never reached llm.run"

    t0 = time.monotonic()
    try:
        if stopper == "cancel":
            automation.cancel(pkg)
        else:
            automation.stop_all()
        elapsed = time.monotonic() - t0
    finally:
        if stopper == "stop_all":
            automation.start_accepting()

    assert elapsed < 0.5, f"{stopper} was blocked for {elapsed:.3f}s"
    state = settle(client, url)
    assert state["status"] == ("cancelled" if stopper == "cancel" else "interrupted"), state
    run, = runs(client, url, "actions")
    assert run["request"].get("pending_link") is True
    assert all(entry["base"]["produces"] == [] for entry in run["entries"])


def test_deferred_action_linking_refuses_concurrent_curation_change(client, tmp_path, monkeypatch):
    url = _setup_pending_link_package(client, tmp_path, monkeypatch)
    pkg = Registry().get("pkg")
    cur = automation.curation.Curation(pkg, "actions")

    def mutating_llm_run(p, task, prompt, *, cancel=None, **kw):
        assert "Match each reproduction target" in prompt
        # Simulate a user editing an action while the linking call runs outside pkg.locked().
        automation.curation.Curation(p, "actions").patch("A01", {"summary": "Edited while linking"})
        raise ValueError("force fallback to verify token check runs even without valid JSON")

    monkeypatch.setattr(automation.curation.llm, "run", mutating_llm_run)
    with pytest.raises(ApiError) as exc_info:
        cur.finish_pending_action_links(profile=None, model=None, cancel=Event(), preflight=False)
    assert exc_info.value.code == "curation_changed"
    run, = runs(client, url, "actions")
    assert run["request"].get("pending_link") is True
    assert all(entry["base"]["produces"] == [] for entry in run["entries"])


@pytest.mark.parametrize("when", ["before_report", "after_report"])
def test_breaking_edit_during_final_run_pauses_instead_of_completing(client, tmp_path, monkeypatch, when):
    from reprocrowd import Workspace

    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    ws.add_paper_input(root, FIXTURES / "data.csv")
    ext_url = "/v1/packages/study-extraction"
    rec_url = "/v1/packages/study-recreation"
    real_write_report = automation.report.write_report
    edited = False

    def edit_extraction():
        nonlocal edited
        if edited:
            return
        edited = True
        r = client.patch(ext_url + "/targets/T001", params={"breaking": True}, json={"description": "Changed during final run"})
        assert r.status_code == 200, r.text

    def patched_write_report(pkg, settings):
        if when == "before_report":
            edit_extraction()
            raise AssertionError("report.write_report should not run after extraction became outdated")
        out = real_write_report(pkg, settings)
        edit_extraction()
        return out

    if when == "before_report":
        real_report = automation._Pass.report

        def patched_report(self, run_job):
            edit_extraction()
            return real_report(self, run_job)

        monkeypatch.setattr(automation._Pass, "report", patched_report)
    monkeypatch.setattr(automation.report, "write_report", patched_write_report)
    post(client, rec_url, action="start", allow_execution=True)
    state = settle(client, rec_url)
    assert state["status"] == "paused", state
    assert state["problem"]["code"] == "extraction_outdated", state["problem"]
    assert edited


def test_extraction_automation_clears_stale_direct_extraction_failure(client, tmp_path):
    from reprocrowd import Workspace

    ws = Workspace()
    root = tmp_path / "study"
    ws.create_paper(root)
    ws.add_paper_fulltext(root, FIXTURES / "scenario.jats.xml")
    with pytest.raises(ApiError):
        ws.extract_paper(root, profile="fail")
    assert ws.paper(root).extraction.status == "failed"
    ext_id = ws.paper(root).extraction.package_id

    def ext_activity():
        rows = client.get("/v1/packages").json()
        return next(r for r in rows if r["id"] == ext_id)["activity"]

    assert ext_activity()["extraction_status"] == "failed"
    ext_url = f"/v1/packages/{ext_id}"
    assert client.patch(ext_url + "/ai-settings", params={"breaking": True}, json={"tasks": {"extraction": {"profile": "scenario"}}}).status_code == 200
    post(client, ext_url, action="start", mode="extraction")
    state = settle(client, ext_url)
    assert state["status"] == "completed", state
    assert ws.paper(root).extraction.status == "completed"
    act = ext_activity()
    assert act["extraction_status"] is None and act["automation_status"] == "completed"


def test_start_job_persists_revision_job_before_wait(client, tmp_path, monkeypatch):
    from reprocrowd.schemas.automation import AutomationState
    from reprocrowd.schemas.common import now
    from reprocrowd.schemas.jobs import Job

    pkg = Registry().create(tmp_path / "rev-persist", None, track="recreation")
    state = AutomationState(mode="full", status="running", track="recreation", started_at=now(), updated_at=now(), stage="revision")
    p = automation._Pass(pkg, state, allow_execution=True, key="rev-persist", slot=None)
    seen = []

    def fake_wait(stage, job):
        saved = automation.status(pkg)
        seen.append((stage, job.id, saved.revision_jobs))
        return job

    monkeypatch.setattr(p, "wait", fake_wait)
    job = Job(id="job-rev-1", type="codegen", status="running", argv=["true"], events_format="text", created_at=now(), stdout="jobs/job-rev-1/stdout.log", stderr="jobs/job-rev-1/stderr.log")
    p.start_job("revision", lambda: job)
    assert seen == [("revision", "job-rev-1", ["job-rev-1"])]
