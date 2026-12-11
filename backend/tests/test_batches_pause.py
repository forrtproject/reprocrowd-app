"""Pause, resume and stop, and the usage limit: the batch pauses, its running claims go back in line ("interrupted", never
failed) and it resumes on its own at the reset time (or on Resume when the time is unknown)."""
import time
from datetime import datetime, timedelta, timezone

from reprocrowd import jobs, scheduler
from reprocrowd.package import Registry

from test_batches_parallel import _four, _parallel, _worktrees
from test_batches_serial import SETTINGS, _batch_ends, _create, _job_claim, _jobs, _run, _three, _until  # noqa: F401 (_batch_ends: autouse)

THREE = ("C1", "C2", "C4")
LIMIT = SETTINGS | {"profile": "limit"}
RESTART = "Paused: will restart"


def _limited(monkeypatch, tmp_path, reset):
    """While the returned file exists the limit profile's agent reports the usage limit (reset: epoch seconds or "none")."""
    flag = tmp_path / "usage-limit"
    flag.write_text("")
    monkeypatch.setenv("FAKE_LIMIT_FILE", str(flag))
    monkeypatch.setenv("FAKE_RESET", reset)
    return flag


def _codegen(root, claim):
    return [j for j in _jobs(root) if j["type"] == "codegen" and _job_claim(j) == claim]


def test_usage_limit_pauses_and_resumes(client, pkg, monkeypatch, tmp_path):
    """Review Focus 3. C2's agent reports the limit while C1's and C4's are still running: all three are interrupted
    (C1's and C4's agents stopped), back in line in their order, their worktrees gone; at the reset the batch resumes and
    all three run again, now succeeding."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setattr(scheduler, "RESUME_FLOOR_S", 10, raising=False)  # the agent's reset (a minute away) is the later one
    reset = int(time.time()) + 60  # far enough that a suspended host can't reach it before the pause is seen
    flag = _limited(monkeypatch, tmp_path, str(reset))
    monkeypatch.setenv("FAKE_WAIT", "3")  # every agent is started before C2's reports the limit
    monkeypatch.setenv("FAKE_SLOW_CLAIMS", "C1,C4")  # their agents are still running then
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    bid = _parallel(client, P, claims=THREE, settings=LIMIT, concurrency=3)["id"]
    b = _until(client, P, bid, done=lambda b: b["status"] != "running" and all(c["state"] == "waiting" for c in b["claims"]), timeout=60)
    assert (b["status"], b["pause_reason"]) == ("paused", "usage_limit"), b
    assert [(c["claim"], c["state"], c["outcome"]) for c in b["claims"]] == [(c, "waiting", "interrupted") for c in THREE]
    runs = {c["claim"]: _run(client, P, c["run"]) for c in b["claims"]}
    # the agent's reset time, unless a suspended host reached the limit past it: then RESUME_FLOOR_S after the limit
    limited_at = min(datetime.fromisoformat(r["finished_at"]) for r in runs.values())
    expected = max(datetime.fromtimestamp(reset, timezone.utc), limited_at + timedelta(seconds=10))
    assert abs(datetime.fromisoformat(b["resume_at"]) - expected) <= timedelta(seconds=2), (b["resume_at"], expected)
    assert all((r["status"], r["error"]) == ("interrupted", RESTART) for r in runs.values()), runs  # none failed
    assert [j["status"] for j in _codegen(root, "C2")] == ["failed"]
    assert [j["status"] for c in ("C1", "C4") for j in _codegen(root, c)] == ["cancelled", "cancelled"]
    assert jobs.active_any(p) == []
    assert len(_worktrees(root)) == 1 and not list((root / "jobs" / "worktrees").iterdir())
    flag.unlink()  # the plan's limit has reset: the agents work again
    monkeypatch.setenv("FAKE_WAIT", "0")
    b = _until(client, P, bid, done=lambda b: b["status"] != "paused", timeout=90)
    assert b["status"] in ("running", "done") and b["pause_reason"] is None and b["resume_at"] is None, b
    b = _until(client, P, bid, timeout=90)
    assert b["status"] == "done", b
    assert [(c["claim"], c["outcome"]) for c in b["claims"]] == [(c, "succeeded") for c in THREE]
    for c in b["claims"]:
        assert len(c["runs"]) == 2 and c["run"] == c["runs"][1], c
        assert [_run(client, P, r)["status"] for r in c["runs"]] == ["interrupted", "succeeded"]


def test_usage_limit_without_time_waits_for_resume(client, pkg, monkeypatch, tmp_path):
    """Serial (the claim runs in the package itself): no reset time, so the batch stays paused until Resume."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    flag = _limited(monkeypatch, tmp_path, "none")
    P, root = _three(client, pkg)
    bid = _create(client, P, settings=LIMIT)["id"]
    b = _until(client, P, bid, done=lambda b: b["status"] != "running" and b["claims"][0]["state"] == "waiting")
    assert (b["status"], b["pause_reason"], b["resume_at"]) == ("paused", "usage_limit", None), b
    assert [(c["claim"], c["state"]) for c in b["claims"]] == [(c, "waiting") for c in ("C1", "C2", "C4")]
    assert (_run(client, P, b["claims"][0]["run"])["status"], _run(client, P, b["claims"][0]["run"])["error"]) == ("interrupted", RESTART)
    time.sleep(2)  # several ticks
    assert client.get(f"{P}/batches/{bid}").json()["status"] == "paused"
    assert [_job_claim(j) for j in _jobs(root)] == ["C1"]  # nothing else started
    flag.unlink()
    assert client.post(f"{P}/batches/{bid}:resume").json()["status"] == "running"
    b = _until(client, P, bid, timeout=90)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert len(b["claims"][0]["runs"]) == 2


def _paused_during_c1(client, pkg, monkeypatch):
    """A serial batch paused by the user while C1's agent runs, once C1 has finished."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setenv("FAKE_WAIT", "2")
    P, root = _three(client, pkg)
    bid = _create(client, P)["id"]
    _until(client, P, bid, done=lambda b: b["claims"][0]["run"] and _run(client, P, b["claims"][0]["run"])["stage"] == "codegen")
    r = client.post(f"{P}/batches/{bid}:pause").json()
    assert (r["status"], r["pause_reason"], r["resume_at"]) == ("paused", "user", None), r
    b = _until(client, P, bid, done=lambda b: b["claims"][0]["state"] == "done")
    return P, root, bid, b


def test_user_pause_lets_running_finish(client, pkg, monkeypatch):
    P, root, bid, b = _paused_during_c1(client, pkg, monkeypatch)
    assert b["status"] == "paused" and b["claims"][0]["outcome"] == "succeeded", b
    assert _run(client, P, b["claims"][0]["run"])["status"] == "succeeded"
    time.sleep(1.5)  # several ticks: nothing new starts
    b = client.get(f"{P}/batches/{bid}").json()
    assert b["status"] == "paused" and [(c["state"], c["run"]) for c in b["claims"][1:]] == [("waiting", None)] * 2, b
    assert {_job_claim(j) for j in _jobs(root)} == {"C1"}
    monkeypatch.setenv("FAKE_WAIT", "0")
    assert client.post(f"{P}/batches/{bid}:resume").json()["status"] == "running"
    b = _until(client, P, bid)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b


def test_stop_while_paused(client, pkg, monkeypatch):
    P, root, bid, b = _paused_during_c1(client, pkg, monkeypatch)
    r = client.post(f"{P}/batches/{bid}:stop").json()
    assert r["status"] == "stopped" and r["finished_at"], r
    assert [(c["claim"], c["state"]) for c in r["claims"]] == [("C1", "done"), ("C2", "waiting"), ("C4", "waiting")]
    time.sleep(1)
    assert {_job_claim(j) for j in _jobs(root)} == {"C1"} and jobs.active_any(Registry().get(pkg)) == []


def test_usage_limit_with_a_past_reset_waits(client, pkg, monkeypatch, tmp_path):
    """Review finding 3: the agent names a reset time already past. The batch doesn't resume at once into the same limit
    (every claim failing again and adding a run): it stays paused RESUME_FLOOR_S at least."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setattr(scheduler, "RESUME_FLOOR_S", 600)  # far beyond any suspension of the host during the test
    _limited(monkeypatch, tmp_path, str(int(time.time()) - 100))
    P, root = _three(client, pkg)
    bid = _create(client, P, settings=LIMIT)["id"]
    b = _until(client, P, bid, done=lambda b: b["status"] != "running" and b["claims"][0]["state"] == "waiting")
    assert (b["status"], b["pause_reason"]) == ("paused", "usage_limit"), b
    limited_at = datetime.fromisoformat(_run(client, P, b["claims"][0]["run"])["finished_at"])  # when the limit was seen
    assert datetime.fromisoformat(b["resume_at"]) >= limited_at + timedelta(seconds=599), b
    time.sleep(3)  # several ticks
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "usage_limit"), b
    assert len(b["claims"][0]["runs"]) == 1 and [_job_claim(j) for j in _jobs(root)] == ["C1"], b


def test_parallel_pause_and_resume(client, pkg, monkeypatch):
    """The e2e's parallel scenario, backend-side: paused while two worktree claims run, those two finish and the third
    waits (no claim run of its own) until Resume; after it the third's single record is seen running, then succeeds.
    No record ends interrupted and every claim runs once."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setenv("FAKE_WAIT", "1")
    P, root = _four(client, pkg, prepared=True)
    bid = _parallel(client, P, claims=THREE)["id"]
    _until(client, P, bid, done=lambda b: sum(c["state"] == "running" for c in b["claims"]) == 2)
    assert client.post(f"{P}/batches/{bid}:pause").json()["status"] == "paused"
    b = _until(client, P, bid, done=lambda b: not any(c["state"] == "running" for c in b["claims"]))
    assert b["status"] == "paused" and [c["state"] for c in b["claims"]] == ["done", "done", "waiting"], b
    assert b["claims"][2]["runs"] == [] and len(client.get(P + "/claim-runs").json()) == 2
    time.sleep(1)  # several ticks: nothing starts while paused
    assert client.get(f"{P}/batches/{bid}").json()["claims"][2]["runs"] == []
    assert client.post(f"{P}/batches/{bid}:resume").json()["status"] == "running"
    seen = set()
    end = time.monotonic() + 60
    while time.monotonic() < end:
        b = client.get(f"{P}/batches/{bid}").json()
        if b["claims"][2]["run"]:
            seen.add(_run(client, P, b["claims"][2]["run"])["status"])
        if b["status"] == "done":
            break
        time.sleep(0.05)
    assert b["status"] == "done" and [c["outcome"] for c in b["claims"]] == ["succeeded"] * 3, b
    assert "running" in seen and [len(c["runs"]) for c in b["claims"]] == [1, 1, 1], (seen, b)
    assert all(r["status"] == "succeeded" for r in client.get(P + "/claim-runs").json())
