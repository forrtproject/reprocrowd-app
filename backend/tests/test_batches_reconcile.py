"""Service start (scheduler.startup): an already-paused batch keeps its reason, and a reconcile that fails part-way
never leaves a batch "running" with no runner."""
from datetime import datetime, timedelta, timezone

import pytest

from reprocrowd import batches, jobs, scheduler, worktrees
from reprocrowd.package import Registry

from test_batches_parallel import _four, _parallel, _worktrees
from test_batches_pause import _paused_during_c1
from test_batches_serial import SETTINGS, _batch_ends, _run, _until  # noqa: F401 (_batch_ends: autouse)


def test_restart_keeps_a_user_pause(client, pkg, monkeypatch):
    """Review finding 5: a batch the user paused comes back paused by the user, not "restart"."""
    P, root, bid, b = _paused_during_c1(client, pkg, monkeypatch)
    scheduler.shutdown()
    jobs.stop_all(grace=2)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "user"), b


def test_restart_drops_a_usage_limit_resume_time(client, pkg, monkeypatch):
    """A batch paused at the usage limit keeps that reason across a restart but not its resume time: nothing resumes on
    its own after a restart (the spec's "comes back paused"), so the bar must not promise "resumes at …"."""
    P, root, bid, b = _paused_during_c1(client, pkg, monkeypatch)
    p = Registry().get(pkg)
    with p.locked():
        rec = batches.load(p, bid)
        rec.pause_reason, rec.resume_at = "usage_limit", datetime.now(timezone.utc) + timedelta(hours=1)
        batches.save(p, rec)
    scheduler.shutdown()
    jobs.stop_all(grace=2)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"], b["resume_at"]) == ("paused", "usage_limit", None), b


def _two_running(client, pkg):
    """A parallel batch with two worktree claims in their (slow) agents, the service then stopped."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    bid = _parallel(client, P, claims=("C1", "C2", "C4"), settings=SETTINGS | {"profile": "slow"})["id"]
    live = lambda: {j.id for j in jobs.active_any(p)}
    _until(client, P, bid, done=lambda b: sum(1 for c in b["claims"] if c["run"] and _run(client, P, c["run"])["codegen_job"] in live()) == 2)
    scheduler.shutdown()
    jobs.stop_all(grace=2)
    return P, root, p, bid


def test_reconcile_survives_a_failing_claim(client, pkg, monkeypatch):
    """Review finding 6: discarding one claim's worktree raises; the other claims are still reconciled and the batch is
    paused (restart), its claims back in line, no worktree left."""
    P, root, p, bid = _two_running(client, pkg)
    real, calls = scheduler._apply, []

    def boom(pkg_, rec, cr, wt):
        calls.append(cr.claim)
        if len(calls) == 1:
            raise RuntimeError("reject failed")
        return real(pkg_, rec, cr, wt)

    monkeypatch.setattr(scheduler, "_apply", boom)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "restart"), b
    assert len(calls) == 2 and [c["state"] for c in b["claims"]] == ["waiting"] * 3, (calls, b)
    assert len(_worktrees(root)) == 1


def test_reconcile_failure_still_pauses_the_batch(client, pkg, monkeypatch):
    """Review finding 6: the reconcile fails outside a claim (pruning the worktrees): the batch is still forced paused
    (restart), never left "running" with no runner."""
    P, root, p, bid = _two_running(client, pkg)

    def boom(pkg_):
        raise RuntimeError("prune failed")

    monkeypatch.setattr(worktrees, "prune", boom)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "restart"), b
    assert all(c["state"] != "running" for c in b["claims"]), b
    monkeypatch.undo()
    worktrees.prune(p)
