"""Parallel batches: after the prepare claim (in the package), claims run N at a time, each in its own git worktree, and
each finished claim is applied to the package in its own commit."""
import json
import re
import subprocess
import threading
import time
from datetime import datetime

import pytest

from reprocrowd import apply, batches, claimruns, gitrepo, jobs, scheduler, worktrees
from reprocrowd.package import Registry

from test_batches_serial import SETTINGS, _batch_ends, _create, _ends, _job_claim, _jobs, _run, _three, _until  # noqa: F401 (_batch_ends: autouse)
from test_claims_script import _evidence

CLAIMS = ("C1", "C2", "C4", "C5")
PARALLEL = {"mode": "parallel", "concurrency": 2}
TODO = re.compile(r"^(\s*)# TODO\(LLM\):.*$", re.M)


def _four(client, pkg, prepared=False):
    """C1, C2, C4 (evidence T001) and C5 (evidence T002) ticked, the script written, a git repository. prepared: prepare.py
    implemented beforehand (as the fake agent implements it), so there is no prepare claim and every claim runs in a worktree."""
    P, root = _three(client, pkg)
    c1 = _claim(client, P, "C1")
    r = client.post(P + "/claims", json={"text": "fifth", "refs": c1["refs"], "method": c1["method"], "evidence": ["T002"]})
    assert r.status_code == 201 and r.json()["id"] == "C5"
    assert client.patch(P + "/claims/C5", json={"checked": True}).status_code == 200
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    if prepared:
        f = root / "prepare.py"
        f.write_text(TODO.sub(r"\1# implemented", f.read_text()))
    gitrepo.ensure(Registry().get(pkg))
    return P, root


def _claim(client, P, cid):
    return next(i["item"] for i in client.get(P + "/claims").json() if i["item"]["id"] == cid)


def _parallel(client, P, claims=CLAIMS, settings=SETTINGS, **kw):
    r = client.post(P + "/batches", json={"claims": list(claims), "settings": settings, **(PARALLEL | kw)})
    assert r.status_code == 201, r.text
    return r.json()


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def _worktrees(root):
    return [line for line in _git(root, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]


def _claim_commits(root):
    """{claim: (hash, claim run id)} of the package's "Claim C… (claim run …)" commits, and the files each one changed."""
    out = {}
    for line in _git(root, "log", "--format=%h%x09%s").splitlines():
        sha, subject = line.split("\t", 1)
        m = re.fullmatch(r"Claim (C\d+) \(claim run (cr-[\w-]+)\)", subject)
        if m:
            out[m[1]] = (sha, m[2], [f for f in _git(root, "show", "--name-only", "--format=", sha).splitlines() if f])
    return out


def _rows(root):
    p = root / "outputs" / "results.json"
    return {r["id"] for r in json.loads(p.read_text())["results"]} if p.exists() else set()


def _overlap(intervals):
    """The most intervals (start, end) open at once."""
    events = sorted([(s, 1) for s, _ in intervals] + [(e, -1) for _, e in intervals])
    best = cur = 0
    for _, d in events:
        cur += d
        best = max(best, cur)
    return best


def test_two_at_a_time(client, pkg):
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    bid = _parallel(client, P)["id"]
    most_jobs = most_claims = 0
    end = time.monotonic() + 120
    while time.monotonic() < end:
        b = client.get(f"{P}/batches/{bid}").json()
        most_jobs = max(most_jobs, len(jobs.active_any(p)))
        most_claims = max(most_claims, sum(c["state"] == "running" for c in b["claims"]))
        if b["status"] in ("done", "stopped"):
            break
        time.sleep(0.05)
    assert b["status"] == "done" and b["prepare_claim"] is None, b
    assert [(c["claim"], c["outcome"]) for c in b["claims"]] == [(c, "succeeded") for c in CLAIMS]
    assert most_jobs <= 2 and most_claims == 2, (most_jobs, most_claims)
    js = _jobs(root)
    assert _overlap([(datetime.fromisoformat(j["created_at"]), _ends(j)) for j in js]) <= 2
    assert all((j.get("workdir") or "").startswith("jobs/worktrees/cr-") for j in js)
    assert {"T001", "T002", "T005", "T006", "T007"} <= _rows(root)
    commits = _claim_commits(root)
    assert sorted(commits) == sorted(CLAIMS)
    for claim, (sha, rid, changed) in commits.items():
        assert [f for f in changed if f.startswith("claims/")] == [f"claims/{claim}.py"], (claim, changed)
        assert not [f for f in changed if f.startswith("inputs/")]
        assert _run(client, P, rid)["commit"] == sha
        assert "# implemented" in (root / "claims" / f"{claim}.py").read_text()
    assert len(_worktrees(root)) == 1 and not list((root / "jobs" / "worktrees").iterdir())
    st = {s["claim"]: s["state"] for s in client.get(P + "/claims:status").json()}
    assert all(st[c] in ("reproduced", "partly", "not_reproduced", "not_computed") for c in CLAIMS), st  # recorded in the package (claims.json ran) with their results


def test_simultaneous_applies(client, pkg, monkeypatch):
    """Review Focus 2: two claims finished in worktrees are applied at the very same moment (two threads released together):
    applies are serialized, both land, each in its own commit with only its own claim file, both claims' rows in results.json."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    held = {}
    monkeypatch.setattr(apply, "apply_claim", lambda pkg_, wt, rec, prepare: held.setdefault(rec.claim, (wt, rec)) and None)
    b = _until(client, P, _parallel(client, P, claims=("C2", "C5"))["id"])
    assert b["status"] == "done" and sorted(held) == ["C2", "C5"], b
    monkeypatch.undo()
    assert _claim_commits(root) == {} and not {"T002", "T005"} & _rows(root)
    gate = threading.Barrier(2)
    results, errors = {}, []

    def go(claim):
        wt, rec = held[claim]
        gate.wait(timeout=10)
        try:
            results[claim] = apply.apply_claim(p, wt, claimruns.load(p, rec.id), False)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=go, args=(c,)) for c in held]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert not errors and all(r.applied for r in results.values()), (errors, results)
    commits = _claim_commits(root)
    assert sorted(commits) == ["C2", "C5"]
    for claim, (sha, rid, changed) in commits.items():
        assert [f for f in changed if f.startswith("claims/")] == [f"claims/{claim}.py"]
        assert results[claim].commit == sha == _run(client, P, rid)["commit"]
    c2 = set(_evidence(_claim(client, P, "C2")))
    assert {"T002"} | c2 <= _rows(root)
    assert len(_worktrees(root)) == 1


def test_prepare_first_in_parallel(client, pkg):
    """prepare.py has TODO markers: C1 implements it in the package, alone; no job of another claim starts (in its
    worktree), nor does its claim run begin, before C1's last job has ended. Without the prepare gate C2's claim run would
    begin next to C1 (it then waits in its script step for the package, so its jobs alone can't show it)."""
    P, root = _four(client, pkg)
    assert "TODO(LLM):" in (root / "prepare.py").read_text()
    b = _until(client, P, _parallel(client, P, claims=("C1", "C2", "C4"))["id"], timeout=120)
    assert b["status"] == "done" and b["prepare_claim"] == "C1", b
    assert all(c["outcome"] == "succeeded" for c in b["claims"]), b
    js = _jobs(root)
    c1 = [j for j in js if _job_claim(j) == "C1"]
    later = [j for j in js if _job_claim(j) in ("C2", "C4")]
    assert sorted(j["type"] for j in c1) == ["codegen", "run"] and all(j.get("workdir") is None for j in c1)
    assert later and all(j.get("workdir") for j in later)
    c1_end = max(_ends(j) for j in c1)
    assert all(datetime.fromisoformat(j["created_at"]) > c1_end for j in later), (c1, later)
    runs = [_run(client, P, r) for c in b["claims"][1:] for r in c["runs"]]  # nor did their claim runs begin
    assert all(datetime.fromisoformat(r["created_at"]) > c1_end for r in runs), (c1, runs)
    assert "TODO(LLM):" not in (root / "prepare.py").read_text()
    assert sorted(_claim_commits(root)) == ["C2", "C4"]  # the prepare claim ran in the package itself, as in Phase 1


def test_outside_changes_fail_the_claim(client, pkg, monkeypatch):
    monkeypatch.setenv("FAKE_TOUCH_PREPARE_CLAIMS", "C2")
    P, root = _four(client, pkg)
    b = _until(client, P, _parallel(client, P)["id"], timeout=120)
    assert b["status"] == "done" and b["prepare_claim"] == "C1", b
    assert [(c["claim"], c["outcome"]) for c in b["claims"]] == [("C1", "succeeded"), ("C2", "failed"), ("C4", "succeeded"), ("C5", "succeeded")]
    r = _run(client, P, b["claims"][1]["run"])
    assert r["error"] == "changed files outside its claim: prepare.py", r
    prep = (root / "prepare.py").read_text()
    assert "edited by the claim's agent" not in prep and "TODO(LLM):" not in prep
    assert "TODO(LLM):" in (root / "claims" / "C2.py").read_text()  # nothing of it applied
    assert sorted(_claim_commits(root)) == ["C4", "C5"]
    assert len(_worktrees(root)) == 1


def test_failed_claim_keeps_its_file_not_rows(client, pkg, monkeypatch):
    monkeypatch.setenv("FAKE_BREAK_CLAIMS", "C5")
    P, root = _four(client, pkg, prepared=True)
    b = _until(client, P, _parallel(client, P)["id"], timeout=120)
    assert b["status"] == "done", b
    assert [(c["claim"], c["outcome"]) for c in b["claims"]] == [("C1", "succeeded"), ("C2", "succeeded"), ("C4", "succeeded"), ("C5", "failed")]
    code = (root / "claims" / "C5.py").read_text()
    assert "broken claim" in code and "# implemented" in code  # its file is kept
    rows = _rows(root)
    assert "T002" not in rows and {"T001", "T005", "T006", "T007"} <= rows  # its rows are not
    commits = _claim_commits(root)
    assert sorted(commits) == sorted(CLAIMS) and "claims/C5.py" in commits["C5"][2]
    assert len(_worktrees(root)) == 1


def test_stopped_claim_applies_nothing(client, pkg):
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    bid = _parallel(client, P, settings=SETTINGS | {"profile": "slow"})["id"]
    live = lambda: {j.id for j in jobs.active_any(p)}
    _until(client, P, bid, done=lambda b: sum(1 for c in b["claims"] if c["run"] and _run(client, P, c["run"])["codegen_job"] in live()) == 2)
    assert len(_worktrees(root)) == 3
    head = gitrepo.head(p)
    snap = {f: (root / f).read_bytes() for f in _git(root, "ls-files").splitlines() if (root / f).is_file()}
    assert client.post(f"{P}/batches/{bid}:stop").json()["status"] == "stopping"
    b = _until(client, P, bid, timeout=30)
    assert b["status"] == "stopped", b
    assert [(c["state"], c["outcome"]) for c in b["claims"]] == [("done", "stopped")] * 2 + [("waiting", None)] * 2
    assert all(_run(client, P, c["run"])["status"] == "stopped" for c in b["claims"][:2])
    assert gitrepo.head(p) == head and _git(root, "status", "--porcelain") == ""
    assert {f: (root / f).read_bytes() for f in snap} == snap
    assert len(_worktrees(root)) == 1 and not list((root / "jobs" / "worktrees").iterdir())


def test_files_at_commit_still_work(client, pkg):
    P, root = _four(client, pkg, prepared=True)
    b = _until(client, P, _parallel(client, P, claims=("C1", "C2"))["id"], timeout=120)
    assert b["status"] == "done", b
    rec = _run(client, P, b["claims"][1]["run"])
    r = client.get(f"{P}/files/claims/C2.py", params={"at": rec["commit"]})
    assert r.status_code == 200 and r.text == (root / "claims" / "C2.py").read_text() and "# implemented" in r.text


def test_restart_prunes_worktrees(client, pkg):
    """Ruling 4: the service goes away with two worktree claims running: on start the batch is paused (restart), both
    records interrupted, no worktree left; Resume completes them."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    bid = _parallel(client, P, claims=("C1", "C2", "C4"), settings=SETTINGS | {"profile": "slow"})["id"]
    live = lambda: {j.id for j in jobs.active_any(p)}
    b = _until(client, P, bid, done=lambda b: sum(1 for c in b["claims"] if c["run"] and _run(client, P, c["run"])["codegen_job"] in live()) == 2)
    rids = [c["run"] for c in b["claims"][:2]]
    scheduler.shutdown()
    jobs.stop_all(grace=2)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "restart"), b
    assert [c["state"] for c in b["claims"]] == ["waiting"] * 3
    assert [_run(client, P, r)["status"] for r in rids] == ["interrupted"] * 2
    assert len(_worktrees(root)) == 1 and not list((root / "jobs" / "worktrees").iterdir())
    with p.locked():
        rec = batches.load(p, bid)
        rec.settings["profile"] = "ok"
        batches.save(p, rec)
    assert client.post(f"{P}/batches/{bid}:resume").json()["status"] == "running"
    b = _until(client, P, bid, timeout=120)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert [len(c["runs"]) for c in b["claims"]] == [2, 2, 1]
    assert sorted(_claim_commits(root)) == ["C1", "C2", "C4"]
    assert len(_worktrees(root)) == 1


def test_outputs_changes_are_allowed(client, pkg, monkeypatch):
    """An agent that runs its code changes outputs/ (results.json, a new file): allowed; the rows still come from the
    claim's run, and its new output file reaches the package."""
    monkeypatch.setenv("FAKE_OUTPUTS_CLAIMS", "C2,C5")
    P, root = _four(client, pkg, prepared=True)
    b = _until(client, P, _parallel(client, P)["id"], timeout=120)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    p = Registry().get(pkg)
    changed = {c: jobs.load(p, _run(client, P, c_["run"])["codegen_job"]).result.changed_files for c_ in b["claims"] for c in [c_["claim"]]}
    assert "outputs/agent-C2.txt" in changed["C2"] and "outputs/agent-C5.txt" in changed["C5"], changed
    assert (root / "outputs" / "agent-C2.txt").exists() and (root / "outputs" / "agent-C5.txt").exists()
    assert {"T001", "T002", "T005", "T006", "T007"} <= _rows(root)
    commits = _claim_commits(root)
    assert "outputs/agent-C2.txt" in commits["C2"][2] and "outputs/agent-C2.txt" not in commits["C5"][2]


def test_restart_applies_a_finished_claim(client, pkg, monkeypatch):
    """A worktree claim's run ends just as the service stops, before the runner applied it: startup applies it (its file,
    rows and commit reach the package) rather than leaving a succeeded record whose code isn't in the package."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    caught = []

    class Halted(Exception):
        pass

    def halt(pkg_, rec, cr, wt):  # the runner is halted at the moment it would apply the claim
        caught.append(cr.id)
        scheduler.shutdown()
        raise Halted

    monkeypatch.setattr(scheduler, "_apply", halt)
    bid = _parallel(client, P, claims=("C2", "C5"))["id"]
    end = time.monotonic() + 60
    while not caught and time.monotonic() < end:
        time.sleep(0.05)
    assert caught
    jobs.stop_all(grace=2)
    end = time.monotonic() + 20
    while jobs.active_any(p) and time.monotonic() < end:
        time.sleep(0.05)
    monkeypatch.undo()
    rid = caught[0]
    assert _run(client, P, rid)["status"] == "succeeded" and (root / "jobs" / "worktrees" / rid).exists()
    claim = _run(client, P, rid)["claim"]
    assert claim not in _claim_commits(root)
    scheduler.startup()
    b = client.get(f"{P}/batches/{bid}").json()
    assert (b["status"], b["pause_reason"]) == ("paused", "restart"), b
    item = next(c for c in b["claims"] if c["claim"] == claim)
    assert (item["state"], item["outcome"]) == ("done", "succeeded"), b
    commits = _claim_commits(root)
    assert commits[claim][1] == rid and _run(client, P, rid)["commit"] == commits[claim][0]
    assert "# implemented" in (root / "claims" / f"{claim}.py").read_text()
    assert set(_claim_targets(client, P, claim)) <= _rows(root)
    for c in b["claims"]:  # the other claim: applied likewise if its run had ended, else back in line
        r = _run(client, P, c["run"])
        assert (c["state"], r["status"]) in (("done", "succeeded"), ("waiting", "interrupted")), (c, r)
        if c["state"] == "done":
            assert c["claim"] in commits
    assert len(_worktrees(root)) == 1


def _claim_targets(client, P, cid):
    return _evidence(_claim(client, P, cid))


def test_failed_apply_leaves_the_package_as_it_was(client, pkg, monkeypatch):
    """Applying fails after the claim's files were copied and its rows merged (the commit fails): every path it touched is
    back as HEAD has it, the files it added are gone, the worktree too, and the error is raised."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    held = {}
    monkeypatch.setattr(apply, "apply_claim", lambda pkg_, wt, rec, prepare: held.setdefault(rec.claim, (wt, rec)) and None)
    monkeypatch.setenv("FAKE_OUTPUTS_CLAIMS", "C2")  # a new output file too, which the apply would add
    b = _until(client, P, _parallel(client, P, claims=("C2",))["id"])
    assert b["status"] == "done" and "C2" in held, b
    monkeypatch.undo()
    gitrepo.commit(p, "the package as it is")  # the batch's report: the package is committed before an apply, as in a batch
    head = gitrepo.head(p)
    snap = {f: (root / f).read_bytes() for f in _git(root, "ls-files").splitlines() if (root / f).is_file()}

    def boom(*a, **k):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(gitrepo, "commit_paths", boom)
    wt, rec = held["C2"]
    with pytest.raises(RuntimeError, match="commit failed"):
        apply.apply_claim(p, wt, claimruns.load(p, rec.id), False)
    assert gitrepo.head(p) == head and _git(root, "status", "--porcelain") == ""
    assert {f: (root / f).read_bytes() for f in snap} == snap
    assert not (root / "outputs" / "agent-C2.txt").exists() and "TODO(LLM):" in (root / "claims" / "C2.py").read_text()
    assert len(_worktrees(root)) == 1


def test_rerun_updates_its_figure(client, pkg, monkeypatch):
    """Review finding 1: outputs/ is tracked, so a worktree starts with the claim's old figure. A re-run whose run rewrites
    that figure brings the new one to the package (as serial mode, which rewrites it in place, does)."""
    monkeypatch.setenv("FAKE_FIGURE_CLAIMS", "C2")
    P, root = _four(client, pkg, prepared=True)
    fig = root / "outputs" / "fig_C2.png"
    b = _until(client, P, _parallel(client, P, claims=("C2", "C5"))["id"], timeout=120)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert fig.read_text() == "v1"
    monkeypatch.setenv("FAKE_FIGURE", "v2")  # the re-run's run draws a different figure
    b = _until(client, P, _parallel(client, P, claims=("C2", "C5"), settings=SETTINGS | {"skip_agent": True})["id"], timeout=120)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert fig.read_text() == "v2"
    rid = b["claims"][0]["run"]
    sha = _run(client, P, rid)["commit"]
    assert _git(root, "log", "-1", "--format=%s", sha).strip() == f"Claim C2 (claim run {rid})"
    assert "outputs/fig_C2.png" in _git(root, "show", "--name-only", "--format=", sha).splitlines()
    assert _git(root, "show", f"{sha}:outputs/fig_C2.png") == "v2"
    assert len(_worktrees(root)) == 1


def _one_run_each(client, P, b):
    """Every claim of the batch ran once, and no claim run of the package says interrupted."""
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert [len(c["runs"]) for c in b["claims"]] == [1] * len(b["claims"]), b
    runs = client.get(P + "/claim-runs").json()
    runs = runs.get("items", runs) if isinstance(runs, dict) else runs
    assert not [r for r in runs if (r.get("item", r))["status"] == "interrupted"], runs


def test_busy_package_holds_worktree_claims(client, pkg, monkeypatch):
    """Review finding 2: a job already runs in the package when a parallel batch starts. No worktree claim's run begins
    while it runs (its script step commits the package), and none is taken for abandoned: one run each, none interrupted."""
    from reprocrowd import codegen
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setattr(claimruns, "INTERRUPTED_GRACE_S", 1)
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    busy = codegen.start(p, profile="slow", allow_exec=False, instructions="")
    bid = _parallel(client, P, claims=("C2", "C5"))["id"]
    end = time.monotonic() + 4  # several grace periods while the package is busy
    while time.monotonic() < end:
        for c in client.get(f"{P}/batches/{bid}").json()["claims"]:
            for r in c["runs"]:
                assert _run(client, P, r)["status"] != "interrupted"
        time.sleep(0.2)
    jobs.cancel(p, busy.id)
    b = _until(client, P, bid, timeout=120)
    _one_run_each(client, P, b)
    busy_end = _ends(jobs.load(p, busy.id).model_dump(mode="json"))
    assert all(datetime.fromisoformat(j["created_at"]) > busy_end for j in _jobs(root) if j["id"] != busy.id)
    runs = [_run(client, P, c["run"]) for c in b["claims"]]  # nor did their claim runs begin while it ran
    assert all(datetime.fromisoformat(r["created_at"]) > busy_end for r in runs), (busy_end, runs)


def test_slow_script_step_is_not_abandoned(client, pkg, monkeypatch):
    """Review finding 2: a worktree claim's script step (the package commit and the worktree checkout) that outlasts the
    grace period is not taken for abandoned when its record is read meanwhile (as the app's poll reads it)."""
    monkeypatch.setattr(scheduler, "TICK_S", 0.5)
    monkeypatch.setattr(claimruns, "INTERRUPTED_GRACE_S", 1)
    real = worktrees.create
    monkeypatch.setattr(worktrees, "create", lambda pkg_, name: time.sleep(3) or real(pkg_, name))
    P, root = _four(client, pkg, prepared=True)
    bid = _parallel(client, P, claims=("C2", "C5"))["id"]

    def polled(b):
        for c in b["claims"]:
            for r in c["runs"]:
                _run(client, P, r)
        return b["status"] in ("done", "stopped")

    _one_run_each(client, P, _until(client, P, bid, done=polled, timeout=120))


def test_half_checked_out_worktree_deletes_nothing(client, pkg):
    """Review finding 4: applying a worktree whose checkout was cut short (the claim file missing on disk, never deleted by
    a commit there) leaves the package's claim file; one the worktree's commits deleted does leave the package."""
    P, root = _four(client, pkg, prepared=True)
    p = Registry().get(pkg)
    gitrepo.commit(p, "the package as it is")
    for claim, commit_it in (("C2", False), ("C5", True)):
        rec = claimruns.create(p, claim, {})
        wt = worktrees.create(p, rec.id)
        (wt.root / "claims" / f"{claim}.py").unlink()
        if commit_it:
            gitrepo.commit(wt, "the agent deleted it")
        claimruns.patch(p, rec.id, status="failed", error="test")
        assert apply.apply_claim(p, wt, claimruns.load(p, rec.id), False).applied
        assert (root / "claims" / f"{claim}.py").exists() == (not commit_it), claim
    assert "claims/C2.py" in _git(root, "ls-files", "claims").splitlines()
    assert "claims/C5.py" not in _git(root, "ls-files", "claims").splitlines()
    assert len(_worktrees(root)) == 1


def test_failed_checkout_fails_the_claim_cleanly(client, pkg, monkeypatch):
    """Review finding 4, through the scheduler: C2's worktree checkout dies; C2 fails, its half-made worktree is gone and
    the package keeps claims/C2.py; C5 still succeeds."""
    real = worktrees._git
    hit = []

    def dying(cwd, *args):  # the checkout dies after datapackage.json, before the claim files
        if args[0] == "checkout" and not hit:
            hit.append(cwd)
            real(cwd, *args)
            for f in (cwd / "claims").glob("*.py"):
                f.unlink()
            raise RuntimeError("git checkout failed: killed")
        return real(cwd, *args)

    monkeypatch.setattr(worktrees, "_git", dying)
    P, root = _four(client, pkg, prepared=True)
    b = _until(client, P, _parallel(client, P, claims=("C2", "C5"), concurrency=2)["id"], timeout=120)
    assert b["status"] == "done", b
    out = {c["claim"]: c["outcome"] for c in b["claims"]}
    failed = next(c for c, o in out.items() if o == "failed")
    assert sorted(out.values()) == ["failed", "succeeded"], out
    assert "checkout" in _run(client, P, next(c["run"] for c in b["claims"] if c["claim"] == failed))["error"]
    assert {f"claims/{c}.py" for c in ("C2", "C5")} <= set(_git(root, "ls-files", "claims").splitlines())
    assert _git(root, "log", "--diff-filter=D", "--name-only", "--format=", "--", "claims").strip() == ""  # no commit deleted one
    assert (root / "claims" / f"{failed}.py").exists()
    assert len(_worktrees(root)) == 1 and not list((root / "jobs" / "worktrees").iterdir())


def test_r_session_leftovers_are_not_outside(client, pkg, monkeypatch):
    """Review finding 7: an R agent that runs its code and plots leaves Rplots.pdf, .RData and .Rhistory at the package
    root. Not "outside its claim" (serial mode would succeed too); they are not copied to the package."""
    monkeypatch.setenv("FAKE_RPLOTS_CLAIMS", "C2")
    P, root = _four(client, pkg, prepared=True)
    b = _until(client, P, _parallel(client, P, claims=("C2", "C5"))["id"], timeout=120)
    assert b["status"] == "done" and all(c["outcome"] == "succeeded" for c in b["claims"]), b
    assert not any((root / f).exists() for f in ("Rplots.pdf", ".RData", ".Rhistory"))
    assert sorted(_claim_commits(root)) == ["C2", "C5"]
