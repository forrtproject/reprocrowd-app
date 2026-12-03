"""Claim runs: a stored record linking a claim's script, code-generation and run steps, kept accurate by the backend."""
import time

from test_api import problem
from test_claims_results import _write_claim
from test_claims_script import _claims
from test_jobs import wait

SETTINGS = {"template": "python", "profile": "ok", "allow_exec": False, "instructions": ""}


def _new(client, P, claim="C1", settings=SETTINGS):
    r = client.post(P + "/claim-runs", json={"claim": claim, "settings": settings})
    assert r.status_code == 201, r.text
    return r.json()


def _get(client, P, rid):
    r = client.get(f"{P}/claim-runs/{rid}")
    assert r.status_code == 200, r.text
    return r.json()


def _scripted(client, pkg):
    P, root, claims_, _ = _claims(client, pkg)
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    return P, root, claims_


def _start(client, P, body):
    r = client.post(P + "/jobs", json=body)
    assert r.status_code == 202, r.text
    return r.json()


def test_claim_run_lifecycle(client, pkg):
    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    assert cr["status"] == "running" and cr["stage"] == "script" and cr["claim"] == "C1"
    assert cr["id"].startswith("cr-") and cr["settings"] == SETTINGS
    assert cr["codegen_job"] is None and cr["run_job"] is None and cr["finished_at"] is None
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200

    cg = _start(client, P, {"type": "codegen", "claim": "C1", "allow_exec": False, "claim_run": cr["id"]})
    mid = _get(client, P, cr["id"])
    assert mid["stage"] == "codegen" and mid["codegen_job"] == cg["id"]
    cg = wait(client, pkg, cg["id"])
    assert cg["status"] == "succeeded", cg
    mid = _get(client, P, cr["id"])
    assert mid["status"] == "running" and mid["stage"] == "codegen"  # the app starts the run next
    assert mid["commit"] == cg["result"]["commit_after"] and mid["commit"]

    rj = _start(client, P, {"type": "run", "claim": "C1", "claim_run": cr["id"]})
    assert _get(client, P, cr["id"])["run_job"] == rj["id"]
    rj = wait(client, pkg, rj["id"])
    assert rj["status"] == "succeeded", rj
    done = _get(client, P, cr["id"])
    assert done["status"] == "succeeded" and done["stage"] == "done", done
    assert done["codegen_job"] == cg["id"] and done["run_job"] == rj["id"]
    assert done["commit"] == cg["result"]["commit_after"]
    assert done["finished_at"] and done["error"] is None
    assert (root / "jobs" / "claim-runs" / f"{cr['id']}.json").exists()
    # a finished record can't be attached to another job
    problem(client.post(P + "/jobs", json={"type": "run", "claim": "C1", "claim_run": cr["id"]}), 409, "claim_run_finished")


def test_record_finished_by_backend_alone(client, pkg):
    """Nobody reads the record while the job runs: its finish hook alone ends it."""
    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    job = _start(client, P, {"type": "codegen", "claim": "C1", "profile": "fail", "claim_run": cr["id"]})
    job = wait(client, pkg, job["id"])
    assert job["status"] == "failed"
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "failed" and rec["stage"] == "codegen" and rec["error"] == "exit 2" and rec["finished_at"]


def test_cancelled_job_stops_record(client, pkg):
    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    job = _start(client, P, {"type": "codegen", "claim": "C1", "profile": "slow", "claim_run": cr["id"]})
    assert client.delete(f"{P}/jobs/{job['id']}").status_code == 202
    assert wait(client, pkg, job["id"])["status"] == "cancelled"
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "stopped" and rec["finished_at"] and rec["error"]

    cr = _new(client, P)  # a timeout is a failure, not a stop
    job = wait(client, pkg, _start(client, P, {"type": "codegen", "claim": "C1", "profile": "short", "claim_run": cr["id"]})["id"])
    assert job["status"] == "timeout"
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "failed" and rec["error"] == "timed out"


def test_stuck_record_becomes_interrupted(client, pkg, monkeypatch):
    from reprocrowd import claimruns

    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    assert _get(client, P, cr["id"])["status"] == "running"  # within the grace
    monkeypatch.setattr(claimruns, "INTERRUPTED_GRACE_S", 0)
    time.sleep(1.1)  # updated_at has one-second precision
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "interrupted" and rec["finished_at"]
    assert [r["status"] for r in client.get(P + "/claim-runs").json()] == ["interrupted"]

    # a record whose stage's job is still running is not interrupted
    cr = _new(client, P)
    job = _start(client, P, {"type": "codegen", "claim": "C1", "profile": "slow", "claim_run": cr["id"]})
    time.sleep(1.1)
    assert _get(client, P, cr["id"])["status"] == "running"
    client.delete(f"{P}/jobs/{job['id']}")
    wait(client, pkg, job["id"])
    assert _get(client, P, cr["id"])["status"] == "stopped"


def test_unchanged_code_records_commit_before(client, pkg):
    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    job = wait(client, pkg, _start(client, P, {"type": "codegen", "claim": "C1", "profile": "fail", "claim_run": cr["id"]})["id"])
    assert job["result"]["commit_after"] is None and job["result"]["commit_before"]
    assert _get(client, P, cr["id"])["commit"] == job["result"]["commit_before"]


def test_run_without_codegen_records_the_runs_commit(client, pkg):
    """The agent skipped (the user's own code): the record's commit is the claim-scoped run's."""
    P, root, claims_ = _scripted(client, pkg)
    (root / "prepare.py").write_text("")
    _write_claim(root, client, P, "C1", claims_["C1"], lambda t: True)
    cr = _new(client, P)
    rj = wait(client, pkg, _start(client, P, {"type": "run", "claim": "C1", "claim_run": cr["id"]})["id"])
    assert rj["status"] == "succeeded", rj
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "succeeded" and rec["codegen_job"] is None
    assert rec["commit"] and rec["commit"] == rj["result"]["commit_after"]


def test_list_newest_first_and_patch(client, pkg):
    P, root, _ = _scripted(client, pkg)
    a = _new(client, P)
    b = _new(client, P)
    c = _new(client, P, claim="C2")
    assert [r["id"] for r in client.get(P + "/claim-runs", params={"claim": "C1"}).json()] == [b["id"], a["id"]]
    assert [r["id"] for r in client.get(P + "/claim-runs").json()] == [c["id"], b["id"], a["id"]]

    r = client.patch(f"{P}/claim-runs/{a['id']}", json={"status": "failed", "error": "could not write the script"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed" and r.json()["error"] == "could not write the script" and r.json()["finished_at"]
    problem(client.patch(f"{P}/claim-runs/{a['id']}", json={"status": "stopped"}), 409, "claim_run_finished")

    r = client.patch(f"{P}/claim-runs/{a['id']}", json={"reported": True})
    assert r.status_code == 200 and r.json()["reported_at"] and r.json()["status"] == "failed"
    assert client.patch(f"{P}/claim-runs/{b['id']}", json={"status": "running"}).status_code == 422
    problem(client.get(f"{P}/claim-runs/cr-nope"), 404, "not_found")
    problem(client.post(P + "/jobs", json={"type": "codegen", "claim": "C1", "claim_run": "cr-nope"}), 404, "not_found")
    # a record is attached to jobs of its own claim only
    problem(client.post(P + "/jobs", json={"type": "codegen", "claim": "C2", "claim_run": b["id"]}), 409, "claim_run_mismatch")


def test_record_not_interrupted_while_its_job_is_starting(client, pkg, monkeypatch):
    """Between attach and jobs.start (sync, git commit) no job is active yet: the reconcile must leave the record alone,
    so the job's real outcome lands."""
    import threading

    from reprocrowd import claimruns, files

    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    entered, release = threading.Event(), threading.Event()
    sync = files.sync

    def slow_sync(p):
        if not release.is_set():
            entered.set()
            release.wait(30)
        return sync(p)

    monkeypatch.setattr(files, "sync", slow_sync)
    monkeypatch.setattr(claimruns, "INTERRUPTED_GRACE_S", 0)
    started = {}
    t = threading.Thread(target=lambda: started.update(r=client.post(P + "/jobs", json={
        "type": "codegen", "claim": "C1", "profile": "fail", "claim_run": cr["id"]})))
    t.start()
    assert entered.wait(30)
    time.sleep(1.1)  # past the (zero) grace: updated_at has one-second precision
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "running" and rec["stage"] == "codegen", rec
    release.set()
    t.join(30)
    assert started["r"].status_code == 202, started["r"].text
    assert wait(client, pkg, started["r"].json()["id"])["status"] == "failed"
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "failed" and rec["error"] == "exit 2", rec


def test_patch_error_only_while_running(client, pkg):
    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    job = wait(client, pkg, _start(client, P, {"type": "codegen", "claim": "C1", "profile": "fail", "claim_run": cr["id"]})["id"])
    assert job["status"] == "failed"
    problem(client.patch(f"{P}/claim-runs/{cr['id']}", json={"error": "something else"}), 409, "claim_run_finished")
    assert _get(client, P, cr["id"])["error"] == "exit 2"
    cr = _new(client, P)
    r = client.patch(f"{P}/claim-runs/{cr['id']}", json={"error": "noted"})
    assert r.status_code == 200 and r.json()["error"] == "noted" and r.json()["status"] == "running"


def test_job_start_failure_fails_record(client, pkg, monkeypatch):
    from reprocrowd import jobs
    from reprocrowd.errors import ApiError

    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)

    def broken(*a, **kw):
        raise ApiError(502, "job_start_failed", "could not start fake-agent: no such file")

    monkeypatch.setattr(jobs, "start", broken)
    problem(client.post(P + "/jobs", json={"type": "codegen", "claim": "C1", "claim_run": cr["id"]}), 502, "job_start_failed")
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "failed" and rec["finished_at"]
    assert rec["error"] == "could not start the job: could not start fake-agent: no such file"


def test_service_death_interrupts_record(client, pkg, monkeypatch):
    """The service died while the stage's job ran: its job file still says running, with no process."""
    import json

    from reprocrowd import claimruns

    P, root, _ = _scripted(client, pkg)
    cr = _new(client, P)
    jid = "job-20260101-000000-dead"
    job = {"id": jid, "type": "codegen", "status": "running", "argv": ["x"], "created_at": "2026-01-01T00:00:00Z",
           "stdout": f"jobs/{jid}/stdout.log", "stderr": f"jobs/{jid}/stderr.log", "events_format": "text"}
    (root / "jobs" / f"{jid}.json").write_text(json.dumps(job))
    path = root / "jobs" / "claim-runs" / f"{cr['id']}.json"
    rec = json.loads(path.read_text())
    path.write_text(json.dumps(rec | {"stage": "codegen", "codegen_job": jid}))
    assert _get(client, P, cr["id"])["status"] == "running"  # within the grace
    monkeypatch.setattr(claimruns, "INTERRUPTED_GRACE_S", 0)
    time.sleep(1.1)
    rec = _get(client, P, cr["id"])
    assert rec["status"] == "interrupted" and rec["stage"] == "codegen" and rec["finished_at"], rec
    assert client.get(f"{P}/jobs/{jid}").json()["status"] == "interrupted"
