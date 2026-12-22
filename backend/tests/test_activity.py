"""The package list's `activity`: what the library sorts and filters by, read only from what is recorded."""
import json
from datetime import datetime, timezone

from reprocrowd import jobs
from reprocrowd.package import Registry
from reprocrowd.schemas.jobs import Job
from reprocrowd.schemas.manifest import OtherMeta, ZenodoDeposit


def listed(client, pid):
    return next(p for p in client.get("/v1/packages").json() if p["id"] == pid)["activity"]


def test_a_new_package_reports_nothing_it_has_not_done(client, pkg):
    a = listed(client, pkg)
    assert a["created_at"] and a["last_run"] is None and a["compared"] is None
    assert a["verdict"] is None and a["report_at"] is None and a["deposit"] is None and a["runs_unreadable"] is False
    assert "activity" not in client.get(f"/v1/packages/{pkg}").json() or client.get(f"/v1/packages/{pkg}").json()["activity"] is None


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


def test_a_recorded_verdict_is_listed(client, pkg):
    p = Registry().get(pkg)
    m = p.load()
    p.path("verdict.json").write_text(json.dumps({"package_status": "partial_reproduction"}))
    p.put(m, p.describe("verdict", "verdict.json", type="json", format="json", mediatype="application/json",
                        meta=OtherMeta(kind="report", added_at=datetime.now(timezone.utc))))
    p.save(m)
    assert listed(client, pkg)["verdict"] == "partial_reproduction"
    # A blocked original-code report has a verdict but no comparison.json; a later rewrite of report.html alone
    # (an opt-in section withdrawn after a run) doesn't make it newer than the verdict it reports.
    t = datetime(2026, 4, 1, tzinfo=timezone.utc)
    m = p.load()
    p.put(m, p.describe("verdict", "verdict.json", type="json", format="json", mediatype="application/json", meta=OtherMeta(kind="report", added_at=t)))
    p.path("report.html").write_text("<p>blocked</p>")
    p.put(m, p.describe("report", "report.html", type="file", format="html", mediatype="text/html", meta=OtherMeta(kind="report", added_at=t.replace(day=9))))
    p.save(m)
    assert listed(client, pkg)["report_at"].startswith("2026-04-01")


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
