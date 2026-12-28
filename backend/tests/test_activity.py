"""The package list's `activity`: what the library sorts and filters by, read only from what is recorded."""
import json
from datetime import datetime, timedelta, timezone

from reprocrowd import history, jobs
from reprocrowd.package import Registry
from reprocrowd.schemas.jobs import Job
from reprocrowd.schemas.manifest import OtherMeta, ZenodoDeposit


def listed(client, pid):
    return next(p for p in client.get("/v1/packages").json() if p["id"] == pid)["activity"]


def test_activity_follows_the_recorded_run_comparison_report_and_deposit(client, pkg):
    p = Registry().get(pkg)
    t0, t1 = datetime(2026, 3, 1, tzinfo=timezone.utc), datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
    for jid, typ, status, created, finished in [("job-a", "run", "failed", t0, t0), ("job-b", "codegen", "succeeded", t1, t1),
                                                 ("job-c", "run", "succeeded", t0.replace(hour=5), t1)]:
        p.path(f"jobs/{jid}").mkdir(parents=True)
        jobs.save(p, Job(id=jid, type=typ, status=status, argv=["x"], created_at=created, finished_at=finished,
                         stdout=f"jobs/{jid}/stdout.log", stderr=f"jobs/{jid}/stderr.log", events_format="text"))
    m = p.load()
    meta = OtherMeta(kind="report", added_at=t1)
    rows = [{"type": "number", "status": st} for st in ["match"] * 3 + ["partial", "deviation", "deviation"]]
    rows += [{"type": "figure", "status": "figure"}, {"type": "figure", "status": "missing"}]  # a missing figure is a figure too
    p.path("comparison.json").write_text(json.dumps({"summary": {}, "rows": rows}))
    p.put(m, p.describe("comparison", "comparison.json", type="json", format="json", mediatype="application/json", meta=meta))
    p.path("report.html").write_text("<p>report</p>")
    # report.html rewritten later (an opt-in section withdrawn) still reports the results recorded with comparison.json
    p.put(m, p.describe("report", "report.html", type="file", format="html", mediatype="text/html", meta=OtherMeta(kind="report", added_at=t1.replace(hour=23))))
    dep = dict(server="http://zenodo.test", deposition_id=1, title="t", url="u", file="f.zip", sha256="0" * 64, archive_sha256="0" * 64, creators=[], created_at=t1)
    m.reprocrowd.deposits = [ZenodoDeposit(id="zen-1", sandbox=False, status="published", **dep),
                             ZenodoDeposit(id="zen-2", sandbox=True, status="draft", **dep),
                             ZenodoDeposit(id="zen-3", sandbox=False, status="discarded", **dep)]
    p.save(m)

    a = listed(client, pkg)
    # The latest run by start time, even though a later codegen job exists; it is dated by when it ended.
    assert a["last_run"]["status"] == "succeeded" and a["last_run"]["at"].startswith("2026-03-02T12")
    # Within-tolerance results are exploratory: not counted as matches. Figures are not compared numerically.
    assert a["compared"] == {"matched": 3, "total": 6}
    assert a["report_at"].startswith("2026-03-02T12")
    # zenodo.org's published record outranks a later sandbox draft; discarded deposits don't count
    assert a["deposit"] == {"status": "published", "sandbox": False}
    m = p.load()
    m.reprocrowd.deposits = [d for d in m.reprocrowd.deposits if d.sandbox]
    p.save(m)
    assert listed(client, pkg)["deposit"] == {"status": "draft", "sandbox": True}
    # A report that is recorded but gone from the folder is not a report.
    p.path("report.html").unlink()
    assert listed(client, pkg)["report_at"] is None


def test_unreadable_records_leave_the_fact_unknown(client, pkg):
    p = Registry().get(pkg)
    p.path("jobs").mkdir(exist_ok=True)
    p.path("jobs/job-bad.json").write_text("{not json")
    p.path("jobs/job-z").mkdir()
    jobs.save(p, Job(id="job-z", type="run", status="succeeded", argv=["x"], created_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                     finished_at=datetime(2026, 3, 1, 1, tzinfo=timezone.utc), stdout="jobs/job-z/stdout.log", stderr="jobs/job-z/stderr.log", events_format="text"))
    m = p.load()
    p.path("verdict.json").write_text("[]")
    p.put(m, p.describe("verdict", "verdict.json", type="json", format="json", mediatype="application/json",
                        meta=OtherMeta(kind="report", added_at=datetime.now(timezone.utc))))
    p.path("comparison.json").write_text(json.dumps({"summary": {}, "rows": {}}))  # rows that aren't a list
    p.put(m, p.describe("comparison", "comparison.json", type="json", format="json", mediatype="application/json",
                        meta=OtherMeta(kind="report", added_at=datetime.now(timezone.utc))))
    p.save(m)
    a = listed(client, pkg)
    # the readable run still shows, flagged because an unreadable record may be a later one
    assert a["last_run"]["status"] == "succeeded" and a["runs_unreadable"] is True
    assert a["verdict"] is None and a["compared"] is None
    assert a["automation_status"] is None and a["provenance_mode"] is None


def test_last_activity_automation_and_provenance_are_read_only(client, pkg):
    p = Registry().get(pkg)
    # The package_created event follows the initial file writes, which can cross a second boundary.
    base = history.read_events(p).events[-1].at
    a0 = listed(client, pkg)
    assert datetime.fromisoformat(a0["created_at"].replace("Z", "+00:00")) == p.load().reprocrowd.created_at
    assert datetime.fromisoformat(a0["last_activity_at"].replace("Z", "+00:00")) == base
    assert a0["last_job"] is None and a0["extraction_status"] is None
    assert a0["automation_status"] is None and a0["provenance_mode"] is None

    # Non-run job advances last_activity_at
    t_job = base + timedelta(hours=1)
    p.path("jobs/job-cg").mkdir(parents=True)
    jobs.save(p, Job(id="job-cg", type="codegen", status="succeeded", argv=["x"], created_at=t_job, finished_at=t_job,
                     stdout="jobs/job-cg/stdout.log", stderr="jobs/job-cg/stderr.log", events_format="text"))
    a1 = listed(client, pkg)
    assert a1["last_job"]["status"] == "succeeded" and a1["last_run"] is None
    assert a1["last_job"]["at"] == a1["last_activity_at"]
    assert datetime.fromisoformat(a1["last_activity_at"].replace("Z", "+00:00")) == t_job

    # automation.json updates status and last_activity_at
    t_auto = base + timedelta(hours=2)
    p.path("jobs/automation.json").write_text(json.dumps({
        "status": "paused", "started_at": t_job.isoformat(), "updated_at": t_auto.isoformat(),
    }))
    a2 = listed(client, pkg)
    assert a2["automation_status"] == "paused"
    assert datetime.fromisoformat(a2["last_activity_at"].replace("Z", "+00:00")) == t_auto

    # provenance.json exposes mode read-only
    hist = p.path(".reprocrowd/history")
    hist.mkdir(parents=True, exist_ok=True)
    (hist / "provenance.json").write_text(json.dumps({"mode": "pure_ai"}))
    assert listed(client, pkg)["provenance_mode"] == "pure_ai"

    # events.jsonl tail ignores corrupt lines and picks latest valid timestamp
    t_evt = base + timedelta(hours=3)
    (hist / "events.jsonl").write_text(
        json.dumps({"at": t_evt.isoformat()}) + "\n"
        + "{corrupt json\n"
        + json.dumps({"at": "not-a-date"}) + "\n"
    )
    a3 = listed(client, pkg)
    assert datetime.fromisoformat(a3["last_activity_at"].replace("Z", "+00:00")) == t_evt

    # Reading repeatedly never changes last_activity_at or rewrites any package file
    before_files = {str(x.relative_to(p.root)): x.read_bytes() for x in p.root.rglob("*") if x.is_file()}
    a4 = listed(client, pkg)
    assert a4["last_activity_at"] == a3["last_activity_at"]
    after_files = {str(x.relative_to(p.root)): x.read_bytes() for x in p.root.rglob("*") if x.is_file()}
    assert after_files == before_files

    # Corrupt automation/provenance JSON safely returns None
    p.path("jobs/automation.json").write_text("{broken")
    (hist / "provenance.json").write_text(json.dumps({"mode": "invalid_mode"}))
    a5 = listed(client, pkg)
    assert a5["automation_status"] is None and a5["provenance_mode"] is None


def test_standalone_extraction_activity(client, pkg, monkeypatch):
    from reprocrowd import extraction_stage

    p = Registry().get(pkg)
    assert not listed(client, pkg)["has_target_history"]
    for status in ("running", "failed", "cancelled"):
        monkeypatch.setitem(extraction_stage._progress, p.root, (status, "targets", ""))
        assert listed(client, pkg)["extraction_status"] == status
    monkeypatch.delitem(extraction_stage._progress, p.root)
    target = {"type": "number", "description": "Mean", "expected": "3.00", "unreferenced": True, "note": "Test"}
    assert client.post(f"/v1/packages/{pkg}/targets", json=target).status_code == 201
    assert listed(client, pkg)["has_target_history"]


def test_abandoned_automation_is_interrupted_in_list(client, pkg):
    from reprocrowd.schemas.automation import AutomationState

    p = Registry().get(pkg)
    p.path("jobs").mkdir(exist_ok=True)
    now = datetime.now(timezone.utc)
    state = AutomationState(mode="full", stage="targets", status="running", started_at=now, updated_at=now)
    record = p.path("jobs/automation.json")
    record.write_text(state.model_dump_json())
    assert listed(client, pkg)["automation_status"] == "interrupted"
    assert json.loads(record.read_text())["status"] == "running"
