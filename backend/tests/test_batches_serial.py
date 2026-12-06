"""The scheduler runs a serial batch's claims one after another in the backend, with no window open."""
import json
import time
from datetime import datetime, timedelta

import pytest

from reprocrowd import batches, jobs, report, scheduler
from reprocrowd.package import Registry

from test_claims_script import _claims

SETTINGS = {"template": "python", "profile": "ok", "allow_exec": False, "instructions": ""}
CLAIMS = ("C1", "C2", "C4")


@pytest.fixture(autouse=True)
def _batch_ends(client, pkg):
    """Whatever a test leaves, its batch ends before the service does: stopped (its running claim cancelled), so no
    runner thread or job outlives the test."""
    yield
    p = Registry().get(pkg)
    b = batches.active(p)
    if b is not None:
        client.post(f"/v1/packages/{pkg}/batches/{b.id}:stop")
        end = time.monotonic() + 20
        while batches.active(p) is not None and time.monotonic() < end:
            scheduler.kick(p, b.id)
            time.sleep(0.1)
    scheduler.shutdown()
    jobs.stop_all(grace=2)
    assert jobs.active_any(p) == [] and batches.active(p) is None


def _three(client, pkg):
    """C1, C2 and a manual C4 (evidence T001) ticked, the claims-mode script written (prepare.py has a TODO)."""
    P, root, claims_, _ = _claims(client, pkg, tick=("C1", "C2"))
    c1 = claims_["C1"]
    r = client.post(P + "/claims", json={"text": "third", "refs": c1["refs"], "method": c1["method"], "evidence": ["T001"]})
    assert r.status_code == 201 and r.json()["id"] == "C4"
    assert client.patch(P + "/claims/C4", json={"checked": True}).status_code == 200
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    return P, root


def _create(client, P, settings=SETTINGS, claims=CLAIMS):
    r = client.post(P + "/batches", json={"claims": list(claims), "settings": settings})
    assert r.status_code == 201, r.text
    return r.json()


def _until(client, P, bid, done=lambda b: b["status"] in ("done", "stopped"), timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        b = client.get(f"{P}/batches/{bid}").json()
        if done(b):
            return b
        time.sleep(0.1)
    raise TimeoutError(b)


def _run(client, P, rid):
    return client.get(f"{P}/claim-runs/{rid}").json()


def _jobs(root):
    return [json.loads(p.read_text()) for p in (root / "jobs").glob("job-*.json")]


def _job_claim(j):
    return j["request"].get("claim") or (j["request"].get("claims") or [None])[0]


def test_serial_batch_runs_all_in_order(client, pkg, monkeypatch):
    P, root = _three(client, pkg)
    built = []
    real = report.write_report
    monkeypatch.setattr(report, "write_report", lambda *a, **k: built.append(1) or real(*a, **k))
    b = _until(client, P, _create(client, P)["id"])
    assert b["status"] == "done" and b["finished_at"] and b["report_error"] is None, b
    assert [(c["claim"], c["state"], c["outcome"]) for c in b["claims"]] == [(c, "done", "succeeded") for c in CLAIMS]
    runs = [_run(client, P, c["run"]) for c in b["claims"]]
    assert all(r["status"] == "succeeded" and r["reported_at"] for r in runs), runs
    assert [r["claim"] for r in runs] == list(CLAIMS)
    at = lambda x: datetime.fromisoformat(x["created_at"])  # parsed: a whole-second stamp prints without a fraction
    assert [at(r) for r in runs] == sorted(at(r) for r in runs)
    js = sorted(_jobs(root), key=at)  # one after another: each claim's codegen, then its run
    assert [(j["type"], _job_claim(j)) for j in js] == [(t, c) for c in CLAIMS for t in ("codegen", "run")]
    rows = {r["id"] for r in json.loads((root / "outputs" / "results.json").read_text())["results"]}
    assert {"T001", "T005", "T006", "T007"} <= rows
    assert built == [1] and (root / "report.html").exists()
    assert client.patch(P + "/claims/C1", json={"checked": True}).status_code == 200  # the lock lifted


def test_failed_claim_moves_on(client, pkg, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL_CLAIMS", "C2")
    P, root = _three(client, pkg)
    b = _until(client, P, _create(client, P)["id"])
    assert b["status"] == "done", b
    assert [(c["claim"], c["outcome"]) for c in b["claims"]] == [("C1", "succeeded"), ("C2", "failed"), ("C4", "succeeded")]
    assert _run(client, P, b["claims"][1]["run"])["reported_at"] is None
    assert _run(client, P, b["claims"][2]["run"])["reported_at"]


def test_runs_without_a_window(client, pkg):
    """Nothing calls the API between the create and the end: the scheduler advances on its own."""
    P, root = _three(client, pkg)
    bid = _create(client, P)["id"]
    f = root / "jobs" / "claim-batches" / f"{bid}.json"
    end = time.monotonic() + 60
    while time.monotonic() < end and json.loads(f.read_text())["status"] != "done":
        time.sleep(0.2)
    b = client.get(f"{P}/batches/{bid}").json()
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b


def _ends(j):
    """When a job's process ended, at full precision: finished_at is stamped in whole seconds (and after the finish hook),
    so it can't order jobs started within the same second. created_at + duration_ms is never later than the real end."""
    return datetime.fromisoformat(j["created_at"]) + timedelta(milliseconds=j["duration_ms"])


def test_prepare_first(client, pkg):
    """C1 is the prepare claim (prepare.py has TODO markers) and runs alone: no job of C2 or C4 starts before C1's last
    job has ended. (In the package itself the one-job rule serializes claims anyway; the gate on its own is exercised by
    parallel batches.)"""
    P, root = _three(client, pkg)
    assert "TODO(LLM):" in (root / "prepare.py").read_text()
    bid = _create(client, P)["id"]
    b = _until(client, P, bid)
    assert b["status"] == "done" and b["prepare_claim"] == "C1", b
    js = _jobs(root)
    c1 = [j for j in js if _job_claim(j) == "C1"]
    later = [j for j in js if _job_claim(j) in ("C2", "C4")]
    assert sorted(j["type"] for j in c1) == ["codegen", "run"] and later
    c1_end = max(_ends(j) for j in c1)
    assert all(datetime.fromisoformat(j["created_at"]) > c1_end for j in later), (c1, later)
    assert "TODO(LLM):" not in (root / "prepare.py").read_text()


def test_prepare_failure_pauses(client, pkg, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL_CLAIMS", "C1")
    P, root = _three(client, pkg)
    b = _until(client, P, _create(client, P)["id"], done=lambda b: b["status"] != "running")
    assert (b["status"], b["pause_reason"], b["prepare_claim"]) == ("paused", "prepare_failed", "C1"), b
    assert [(c["claim"], c["state"], c["outcome"]) for c in b["claims"]] == [("C1", "done", "failed"), ("C2", "waiting", None), ("C4", "waiting", None)]
    time.sleep(1)
    assert not [j for j in _jobs(root) if _job_claim(j) in ("C2", "C4")]


def test_removing_the_last_waiting_claim_finishes(client, pkg, monkeypatch):
    P, root = _three(client, pkg)
    real = scheduler.kick
    monkeypatch.setattr(scheduler, "kick", lambda *a: None)
    bid = _create(client, P)["id"]
    for c in ("C1", "C2"):
        assert client.delete(f"{P}/batches/{bid}/claims/{c}").status_code == 200
    monkeypatch.setattr(scheduler, "kick", real)
    assert client.delete(f"{P}/batches/{bid}/claims/C4").status_code == 200
    b = _until(client, P, bid)
    assert b["status"] == "done" and all(c["state"] == "removed" for c in b["claims"]), b
    assert not (root / "report.html").exists()  # no run started: no report


def test_stop_stops_the_running_claim(client, pkg):
    P, root = _three(client, pkg)
    bid = _create(client, P, settings=SETTINGS | {"profile": "slow"})["id"]
    _until(client, P, bid, done=lambda b: b["claims"][0]["run"] and _run(client, P, b["claims"][0]["run"])["stage"] == "codegen")
    assert client.post(f"{P}/batches/{bid}:stop").json()["status"] == "stopping"
    b = _until(client, P, bid, timeout=20)
    assert b["status"] == "stopped", b
    assert [(c["state"], c["outcome"]) for c in b["claims"]] == [("done", "stopped"), ("waiting", None), ("waiting", None)]
    assert jobs.active_any(Registry().get(pkg)) == []


def _restart(client, P, pkg, root):
    """A batch whose C1 is in its (slow) coding agent when the service goes away and comes back."""
    bid = _create(client, P, settings=SETTINGS | {"profile": "slow"})["id"]
    live = lambda: {j.id for j in jobs.active_any(Registry().get(pkg))}
    b = _until(client, P, bid, done=lambda b: b["claims"][0]["run"] and _run(client, P, b["claims"][0]["run"])["codegen_job"] in live())
    rid = b["claims"][0]["run"]
    scheduler.shutdown()  # what the service's shutdown does: the scheduler first, then the jobs
    jobs.stop_all(grace=2)
    (root / "claims" / "C1.py").write_text((root / "claims" / "C1.py").read_text() + "# PARTIAL\n")  # the agent's partial work
    scheduler.startup()
    return bid, rid


def test_restart_reconciles(client, pkg):
    P, root = _three(client, pkg)
    bid, rid = _restart(client, P, pkg, root)
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"], b["resume_at"]) == ("paused", "restart", None), b
    assert [c["state"] for c in b["claims"]] == ["waiting"] * 3 and b["claims"][0]["runs"] == [rid]
    assert _run(client, P, rid)["status"] == "interrupted"
    time.sleep(1)
    assert client.get(f"{P}/batches/{bid}").json()["status"] == "paused"  # nothing starts unasked
    assert jobs.active_any(Registry().get(pkg)) == []


def test_restart_then_resume_restores_the_claim_file(client, pkg):
    P, root = _three(client, pkg)
    bid, rid = _restart(client, P, pkg, root)
    p = Registry().get(pkg)
    with p.locked():
        rec = batches.load(p, bid)
        rec.settings["profile"] = "ok"
        batches.save(p, rec)
    assert client.post(f"{P}/batches/{bid}:resume").json()["status"] == "running"
    b = _until(client, P, bid)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert len(b["claims"][0]["runs"]) == 2 and b["claims"][0]["run"] != rid
    assert "# PARTIAL" not in (root / "claims" / "C1.py").read_text()
