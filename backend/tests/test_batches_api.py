"""Claim batches: the record, its routes, and the edit lock while one is active."""
import pytest

from reprocrowd import gitrepo

from test_api import problem  # noqa: F401
from test_claim_scoped_run import _two_claims
from test_claims_script import _claims


@pytest.fixture(autouse=True)
def _no_scheduler(monkeypatch):
    """These tests are about the record, its routes and the lock: nothing runs (the scheduler: test_batches_serial)."""
    from reprocrowd import scheduler
    monkeypatch.setattr(scheduler, "kick", lambda *a: None)


def _batch(client, P, claims=("C1", "C2"), **kw):
    return client.post(P + "/batches", json={"claims": list(claims), **kw})


def _snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and "jobs" not in p.parts}


def test_create_and_read_batch(client, pkg):
    P, root, _ = _two_claims(client, pkg)
    r = _batch(client, P, settings={"template": "python"})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["id"].startswith("bt-") and r.headers["location"] == f"{P}/batches/{b['id']}"
    assert (b["mode"], b["concurrency"], b["status"], b["pause_reason"]) == ("serial", 1, "running", None)
    assert b["claims"] == [{"claim": c, "state": "waiting", "run": None, "runs": [], "outcome": None} for c in ("C1", "C2")]
    assert b["settings"] == {"template": "python"}
    assert client.get(f"{P}/batches/{b['id']}").json() == b
    assert [x["id"] for x in client.get(P + "/batches").json()] == [b["id"]]
    assert (root / "jobs" / "claim-batches" / f"{b['id']}.json").exists()
    problem(client.get(f"{P}/batches/bt-20200101-000000-abcd"), 404, "not_found")


def test_second_batch_refused(client, pkg):
    P, _, _ = _two_claims(client, pkg)
    assert _batch(client, P).status_code == 201
    problem(_batch(client, P), 409, "batch_running")


def test_claim_must_be_runnable(client, pkg):
    P, *_ = _claims(client, pkg, tick=("C1",))  # C2 not ticked, C3 not testable, C9 unknown
    for c in ("C2", "C3", "C9"):
        problem(_batch(client, P, claims=("C1", c)), 409, "claim_not_runnable")
    assert client.get(P + "/batches").json() == []


def test_parallel_needs_git(client, pkg, monkeypatch):
    P, root, _ = _two_claims(client, pkg)
    monkeypatch.setattr(gitrepo, "available", lambda: False)
    assert client.get(P + "/batches:options").json()["git"] is False
    problem(_batch(client, P, mode="parallel"), 409, "git_unavailable")


def test_options_and_parallel_with_a_repository(client, pkg):
    P, root, _ = _two_claims(client, pkg)
    assert client.get(P + "/batches:options").json()["git"] is False  # no repository yet, and a GET doesn't make one
    assert not (root / ".git").exists()
    problem(_batch(client, P, mode="parallel"), 409, "git_unavailable")
    from reprocrowd.package import Registry
    gitrepo.ensure(Registry().get(pkg))
    assert client.get(P + "/batches:options").json() == {"git": True, "concurrency": {"min": 1, "max": 8, "default": 3}}
    r = _batch(client, P, mode="parallel", concurrency=2)
    assert r.status_code == 201 and (r.json()["mode"], r.json()["concurrency"]) == ("parallel", 2)


@pytest.mark.parametrize("n", [0, 9])
def test_concurrency_bounds(client, pkg, n):
    P, _, _ = _two_claims(client, pkg)
    problem(_batch(client, P, concurrency=n), 422, "request_invalid")


LOCKED = [
    ("PATCH", "/claims/C1", {"checked": False}),
    ("POST", "/targets", {"description": "x"}),
    ("PUT", "/compare-settings", {"rounding": "reported", "threshold": 1}),
    ("PUT", "/script", {"template": "python"}),
    ("POST", "/jobs", {"type": "run"}),
    ("PUT", "/report", {}),
    ("POST", "/inputs", {"path": "/nonexistent"}),
    ("POST", ":sync", None),
    ("POST", "/claim-runs", {"claim": "C1"}),
]


@pytest.mark.parametrize("method,path,body", LOCKED)
def test_lock_refuses_every_write(client, pkg, method, path, body):
    P, root, _ = _two_claims(client, pkg)
    assert _batch(client, P).status_code == 201
    before = _snapshot(root)
    r = client.request(method, P + path, json=body) if body is not None else client.request(method, P + path)
    body409 = problem(r, 409, "batch_running")
    assert body409["detail"] == "A batch is in progress — stop it to edit."
    assert _snapshot(root) == before
    assert client.get(P + "/claims").status_code == 200


def test_lock_refuses_delete_package(client, pkg):
    P, root, _ = _two_claims(client, pkg)
    assert _batch(client, P).status_code == 201
    problem(client.delete(P), 409, "batch_running")
    assert client.get(P).status_code == 200


def test_lock_allows_reported_patch_and_batch_routes(client, pkg):
    P, _, _ = _two_claims(client, pkg)
    rid = client.post(P + "/claim-runs", json={"claim": "C1"}).json()["id"]  # before the batch
    b = _batch(client, P).json()
    assert client.patch(f"{P}/claim-runs/{rid}", json={"reported": True}).status_code == 200
    problem(client.patch(f"{P}/claim-runs/{rid}", json={"reported": True, "status": "stopped"}), 409, "batch_running")
    problem(client.patch(f"{P}/claim-runs/{rid}", json={"status": "stopped"}), 409, "batch_running")
    assert client.post(f"{P}/batches/{b['id']}:pause").status_code == 200
    assert client.post(f"{P}/batches/{b['id']}:resume").status_code == 200
    assert client.delete(f"{P}/batches/{b['id']}/claims/C2").status_code == 200
    assert client.post(f"{P}/batches/{b['id']}:stop").status_code == 200


def test_lock_lifts_when_stopped(client, pkg):
    P, _, _ = _two_claims(client, pkg)
    b = _batch(client, P).json()
    problem(client.patch(P + "/claims/C1", json={"checked": False}), 409, "batch_running")
    r = client.post(f"{P}/batches/{b['id']}:stop")
    assert r.status_code == 200 and r.json()["status"] == "stopped" and r.json()["finished_at"]
    assert client.patch(P + "/claims/C1", json={"checked": True}).status_code == 200
    problem(client.post(f"{P}/batches/{b['id']}:pause"), 409, "batch_finished")
    problem(client.post(f"{P}/batches/{b['id']}:resume"), 409, "batch_finished")
    assert _batch(client, P).status_code == 201  # a new one may start


def test_pause_and_resume(client, pkg):
    P, _, _ = _two_claims(client, pkg)
    b = _batch(client, P).json()
    r = client.post(f"{P}/batches/{b['id']}:pause").json()
    assert (r["status"], r["pause_reason"]) == ("paused", "user")
    problem(_batch(client, P), 409, "batch_running")  # still the package's batch
    problem(client.patch(P + "/claims/C1", json={"checked": True}), 409, "batch_running")  # paused is active: locked
    r = client.post(f"{P}/batches/{b['id']}:resume").json()
    assert (r["status"], r["pause_reason"]) == ("running", None)


def test_remove_waiting_claim(client, pkg):
    from reprocrowd import batches
    from reprocrowd.package import Registry
    P, _, _ = _two_claims(client, pkg)
    b = _batch(client, P).json()
    r = client.delete(f"{P}/batches/{b['id']}/claims/C2")
    assert r.status_code == 200 and [(c["claim"], c["state"]) for c in r.json()["claims"]] == [("C1", "waiting"), ("C2", "removed")]
    problem(client.delete(f"{P}/batches/{b['id']}/claims/C2"), 409, "claim_not_waiting")
    problem(client.delete(f"{P}/batches/{b['id']}/claims/C7"), 404, "not_found")
    p = Registry().get(pkg)
    with p.locked():
        rec = batches.load(p, b["id"])
        rec.claims[0].state = "running"
        batches.save(p, rec)
    problem(client.delete(f"{P}/batches/{b['id']}/claims/C1"), 409, "claim_not_waiting")
    rec.claims[0].state = "done"
    with p.locked():
        batches.save(p, rec)
    problem(client.delete(f"{P}/batches/{b['id']}/claims/C1"), 409, "claim_not_waiting")


def test_stop_with_a_running_claim_goes_through_stopping(client, pkg):
    from reprocrowd import batches
    from reprocrowd.package import Registry
    P, _, _ = _two_claims(client, pkg)
    b = _batch(client, P).json()
    p = Registry().get(pkg)
    with p.locked():
        rec = batches.load(p, b["id"])
        rec.claims[0].state = "running"
        batches.save(p, rec)
    assert client.post(f"{P}/batches/{b['id']}:stop").json()["status"] == "stopping"
    problem(client.patch(P + "/claims/C1", json={"checked": True}), 409, "batch_running")
