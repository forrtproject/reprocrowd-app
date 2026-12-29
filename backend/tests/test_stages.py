"""Where each stage of a workflow stands: one answer, worked out from what the package records."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from reprocrowd import ai_settings, automation, jobs, stages
from reprocrowd.package import Registry
from reprocrowd.schemas.automation import AutomationOptions, AutomationState
from reprocrowd.schemas.jobs import Job
from reprocrowd.schemas.manifest import OtherMeta
from test_papers import client, rc  # noqa: F401
from test_shared_extraction import A, B, EXT, study, url  # noqa: F401


def ran(pkg, name, type, status, profile=None, **request):  # noqa: A002
    at = datetime.now(timezone.utc)
    pkg.path(f"jobs/{name}").mkdir(parents=True)
    jobs.save(pkg, Job(id=name, type=type, status=status, argv=["x"], profile=profile, request=request, created_at=at,
                       finished_at=None if status == "running" else at + timedelta(milliseconds=1),
                       stdout=f"jobs/{name}/stdout.log", stderr=f"jobs/{name}/stderr.log", events_format="text"))


def workflow(pkg, status, stage="codegen", **options):
    at = datetime.now(timezone.utc)
    state = AutomationState(mode="full", status=status, stage=stage, track=pkg.load().reprocrowd.track, options=AutomationOptions(**options),
                            started_at=at, updated_at=at)
    pkg.path("jobs").mkdir(exist_ok=True)
    pkg.path("jobs/automation.json").write_text(state.model_dump_json())


def states(pkg):
    return [s.state for s in stages.stages(pkg)]


def test_the_states_come_from_what_is_recorded(client, pkg, rc):  # noqa: F811
    p = Registry().get(pkg)
    before = {f: f.stat().st_mtime_ns for f in p.root.rglob("*") if f.is_file()}
    listed = client.get(url(pkg) + "/stages").json()
    assert [s["stage"] for s in listed] == list(stages.RECREATION) and all(s["reason"] is None for s in listed)
    assert json.loads(rc("stages", pkg).stdout) == listed
    assert {f: f.stat().st_mtime_ns for f in p.root.rglob("*") if f.is_file()} == before  # reading writes nothing
    ran(p, "job-1", "codegen", "failed")
    ran(p, "job-2", "codegen", "succeeded")
    ran(p, "job-3", "run", "timeout")
    assert states(p)[4:6] == ["done", "stopped"]  # the latest job of each kind counts


def test_code_written_by_hand_has_no_state_once_it_ran(client, pkg):  # noqa: F811
    p = Registry().get(pkg)
    assert states(p)[4] == "todo"
    ran(p, "job-1", "run", "failed")
    assert states(p)[4:6] == [None, "failed"]


def test_original_code_and_the_extraction_have_their_own_stages(client, study):  # noqa: F811
    ws, root = study
    a, ext = Registry().get(A), Registry().get(EXT)
    ran(a, "job-1", "original_code_assist", "failed")
    assert [(s.stage, s.state) for s in stages.stages(a)] == [
        ("inputs", "done"), ("targets", "todo"), ("actions", None), ("original_code", "failed"), ("mappings", None), ("run", "todo"), ("report", "todo")]
    assert [s.stage for s in stages.stages(ext)] == list(stages.EXTRACTION) and states(ext)[1] == "todo"
    ws.extract_paper(root)
    assert states(ext) == ["done", "done"] and states(a)[1] == "done"
    # Setting up the authors' code failed before the check took any extraction: taking its first one leaves that as it is.
    assert client.post(url(A) + "/targets:freeze").status_code == 200
    assert states(a)[3] == "failed"


@pytest.mark.parametrize(("pid", "coding"), [(A, "original_code_assist"), (B, "codegen")])
def test_everything_below_a_stage_that_is_out_of_date_is_too(client, study, pid, coding):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    pkg = Registry().get(pid)
    assert client.post(url(pid) + "/targets:freeze").status_code == 200
    ran(pkg, "job-1", coding, "failed")
    ran(pkg, "job-2", "run", "timeout")
    k = 3 if coding == "original_code_assist" else 4
    assert states(pkg)[k] == "failed" and states(pkg)[5:] == ["stopped", "todo"]
    assert client.patch(url(EXT) + "/targets/T003", params={"breaking": True}, json={"disabled": True}).status_code == 200
    now = stages.stages(pkg)
    assert [now[1].state, now[k].state, now[5].state, now[6].state] == ["outdated", "outdated", "outdated", "todo"]  # what never ran stays
    assert "extraction changed" in now[5].reason and now[6].reason is None
    assert client.patch(url(EXT) + "/targets/T003", json={"disabled": False}).status_code == 200
    assert states(pkg)[k] == "failed" and states(pkg)[5] == "stopped"


def test_a_failure_before_anything_was_frozen_does_not_come_back(client, study):  # noqa: F811
    """The history tells a check's first extraction from one that replaced another."""
    ws, root = study
    ws.extract_paper(root)
    ws.select_checks(root, ["recreation"])
    pkg = Registry().get(B)
    action = {"kind": "analysis", "summary": "Compare", "produces": ["T001"], "unreferenced": True, "note": "by hand"}
    assert client.post(url(B) + "/actions", json=action).status_code == 201
    workflow(pkg, "failed", "actions")
    assert not pkg.path("results_schema.json").exists() and ws.paper(root).checks["recreation"].status == "failed"
    assert client.patch(url(EXT) + "/targets/T003", params={"breaking": True}, json={"disabled": True}).status_code == 200
    assert client.post(url(B) + "/extraction:use").status_code == 200
    assert ws.paper(root).checks["recreation"].status == "stale" and ws.package(B).activity().automation_outdated
    workflow(pkg, "failed", "actions")
    assert ws.paper(root).checks["recreation"].status == "failed" and not ws.package(B).activity().automation_outdated


def test_a_new_attempt_with_the_changed_ai_settings_counts(client, study):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    ws.select_checks(root, ["recreation"])
    pkg = Registry().get(B)
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    choice = ai_settings.view(pkg).tasks["coding"].choice
    earlier = {"model": "earlier", "effort": choice.effort}
    ran(pkg, "job-1", "codegen", "succeeded", choice.profile, **earlier)
    ran(pkg, "job-2", "run", "failed")
    llm = ai_settings.view(pkg).tasks["extraction"].choice
    options = dict(llm_profile=llm.profile, llm_model=llm.model, agent_profile=choice.profile)
    workflow(pkg, "failed", "run", agent_model="earlier", **options)
    assert ws.package(B).activity().outdated and states(pkg)[4:6] == ["outdated", "outdated"]
    assert ws.package(B).activity().automation_outdated and ws.paper(root).checks["recreation"].status == "stale"
    # Made again with the settings as they are now, and that failed. The run is still the earlier code's.
    ran(pkg, "job-3", "codegen", "failed", choice.profile, model=choice.model, effort=choice.effort)
    workflow(pkg, "failed", agent_model=choice.model, **options)
    assert states(pkg)[4:6] == ["failed", "outdated"]
    a = ws.package(B).activity()
    assert not a.automation_outdated and not a.last_job.outdated and a.last_run.outdated
    assert ws.paper(root).checks["recreation"].status == "failed"
    # An older report doesn't hide it, and one written since supersedes it.
    pkg.path("report.html").write_text("<p>report</p>")
    for days, status in ((-1, "failed"), (1, "stale")):
        m = pkg.load()
        pkg.put(m, pkg.describe("report", "report.html", type="file", format="html", mediatype="text/html",
                                meta=OtherMeta(kind="report", added_at=datetime.now(timezone.utc) + timedelta(days=days))))
        pkg.save(m)
        assert ws.paper(root).checks["recreation"].status == status


def test_running_work_shows_whatever_changed(client, study, monkeypatch):  # noqa: F811
    ws, root = study
    ws.extract_paper(root)
    pkg = Registry().get(B)
    assert client.post(url(B) + "/targets:freeze").status_code == 200
    workflow(pkg, "running", "run")
    monkeypatch.setattr(automation, "_elsewhere", lambda _: True)  # as if another process ran it
    assert client.patch(url(EXT) + "/targets/T003", params={"breaking": True}, json={"disabled": True}).status_code == 200
    assert states(pkg)[1] == "outdated" and states(pkg)[5] == "running"
