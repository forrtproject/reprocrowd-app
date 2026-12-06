"""A run of one claim: prepare plus that claim only, merged into outputs/results.json."""
import json
import shutil
import subprocess

import pytest

from test_api import problem  # noqa: F401
from test_claims_results import _run, _status, _write_claim
from test_claims_script import _claims, _evidence
from test_jobs import wait


def _rows(root):
    return {r["id"]: r for r in json.loads((root / "outputs" / "results.json").read_text())["results"]}


def _run_claim(client, P, pkg, cid):
    r = client.post(P + "/jobs", json={"type": "run", "claim": cid})
    assert r.status_code == 202, r.text
    return wait(client, pkg, r.json()["id"])


def _two_claims(client, pkg, template="python"):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1", "C2"))
    assert client.put(P + "/script", json={"template": template}).status_code == 200
    assert not set(_evidence(claims_["C1"])) & set(_evidence(claims_["C2"]))  # the tests below rely on it
    return P, root, claims_


def test_scoped_run_runs_one_claim(client, pkg):
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    for cid in ("C1", "C2"):
        _write_claim(root, client, P, cid, claims_[cid], lambda t: True)
    _run(client, P, pkg)
    before = _rows(root)
    c1, c2 = _evidence(claims_["C1"]), _evidence(claims_["C2"])

    _write_claim(root, client, P, "C2", claims_["C2"], lambda t: False)
    job = _run_claim(client, P, pkg, "C2")
    assert job["status"] == "succeeded", job
    assert job["request"]["claims"] == ["C2"]
    after = _rows(root)
    assert {t: after[t] for t in c1} == {t: before[t] for t in c1}
    assert all(after[t] != before[t] for t in c2)
    assert set(after) == set(before)
    st = _status(client, P)
    assert st["C1"]["state"] == "reproduced" and st["C2"]["state"] == "not_reproduced"


@pytest.mark.parametrize("broken", ["claim", "prepare"])
def test_failed_scoped_run_drops_its_rows(client, pkg, broken):
    """A claim (or prepare.py) that raises fails a scoped run: the job and its claim run record fail with the error, and
    the claim's rows are gone; the other claims' rows stay."""
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    for cid in ("C1", "C2"):
        _write_claim(root, client, P, cid, claims_[cid], lambda t: True)
    _run(client, P, pkg)
    before = _rows(root)

    (root / ("claims/C2.py" if broken == "claim" else "prepare.py")).write_text("raise RuntimeError('boom')\n")
    cr = client.post(P + "/claim-runs", json={"claim": "C2", "settings": {}}).json()
    r = client.post(P + "/jobs", json={"type": "run", "claim": "C2", "claim_run": cr["id"]})
    assert r.status_code == 202, r.text
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "failed", job
    rec = client.get(f"{P}/claim-runs/{cr['id']}").json()
    assert rec["status"] == "failed" and rec["stage"] == "run" and "boom" in rec["error"], rec
    after = _rows(root)
    assert {t: after[t] for t in _evidence(claims_["C1"])} == {t: before[t] for t in _evidence(claims_["C1"])}
    assert not set(_evidence(claims_["C2"])) & set(after)


def test_full_run_with_a_failing_claim_still_succeeds(client, pkg):
    """Unscoped runs keep their behaviour: a claim that raises is reported not computed, the run succeeds."""
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    _write_claim(root, client, P, "C1", claims_["C1"], lambda t: True)
    (root / "claims" / "C2.py").write_text("raise RuntimeError('boom')\n")
    job = _run(client, P, pkg)
    assert job["status"] == "succeeded"
    after = _rows(root)
    assert all(after[t].get("value", after[t].get("table", after[t].get("file"))) is None for t in _evidence(claims_["C2"]))


def test_failed_job_removes_the_claims_rows(client, pkg):
    """A scoped run whose job fails (prepare.py exits the interpreter here) leaves no row of the claim behind."""
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    for cid in ("C1", "C2"):
        _write_claim(root, client, P, cid, claims_[cid], lambda t: True)
    _run(client, P, pkg)
    (root / "prepare.py").write_text("import os\nos._exit(3)\n")
    job = _run_claim(client, P, pkg, "C2")
    assert job["status"] == "failed", job
    after = _rows(root)
    assert not set(_evidence(claims_["C2"])) & set(after)
    assert set(_evidence(claims_["C1"])) <= set(after)


def _good_run_then_slow_prepare(client, pkg):
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    for cid in ("C1", "C2"):
        _write_claim(root, client, P, cid, claims_[cid], lambda t: True)
    _run(client, P, pkg)
    (root / "prepare.py").write_text("import time\ntime.sleep(1.5)\n")
    return P, root, claims_


def test_scoped_run_strips_its_rows_before_running(client, pkg):
    """The claim's old rows are gone as soon as the run starts: a run that never finishes can't leave them as current."""
    P, root, claims_ = _good_run_then_slow_prepare(client, pkg)
    r = client.post(P + "/jobs", json={"type": "run", "claim": "C2"})
    assert r.status_code == 202, r.text
    during = _rows(root)
    assert client.get(f"{P}/jobs/{r.json()['id']}").json()["status"] == "running"
    assert not set(_evidence(claims_["C2"])) & set(during)
    assert set(_evidence(claims_["C1"])) <= set(during)
    assert wait(client, pkg, r.json()["id"])["status"] == "succeeded"
    assert set(_evidence(claims_["C2"])) <= set(_rows(root))


def test_bad_row_does_not_stop_the_strip(client, pkg):
    """A malformed row (an unhashable id) in an existing results.json is dropped; the claim's rows are still stripped
    before the run and replaced by it."""
    P, root, claims_ = _good_run_then_slow_prepare(client, pkg)
    out = root / "outputs" / "results.json"
    data = json.loads(out.read_text())
    data["results"].append({"id": ["x"], "value": 1, "step": "A"})
    out.write_text(json.dumps(data))
    before = {r["id"]: r for r in data["results"] if isinstance(r["id"], str)}
    _write_claim(root, client, P, "C2", claims_["C2"], lambda t: False)
    r = client.post(P + "/jobs", json={"type": "run", "claim": "C2"})
    assert r.status_code == 202, r.text
    during = json.loads(out.read_text())["results"]
    assert not set(_evidence(claims_["C2"])) & {r["id"] for r in during if isinstance(r["id"], str)}
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    after = json.loads(out.read_text())["results"]
    assert all(isinstance(r["id"], str) for r in after)
    after = {r["id"]: r for r in after}
    c1 = _evidence(claims_["C1"])
    assert {t: after[t] for t in c1} == {t: before[t] for t in c1}
    assert all(after[t] != before[t] for t in _evidence(claims_["C2"]))


def test_scoped_run_of_unrunnable_claim_refused(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "prepare.py").write_text("")
    _write_claim(root, client, P, "C1", claims_["C1"], lambda t: True)
    r = client.post(P + "/jobs", json={"type": "run", "claim": "C2"})
    problem(r, 409, "claim_not_runnable")


def test_unscoped_run_replaces_results(client, pkg):
    """Without a claim a run still starts from an empty results.json."""
    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    _write_claim(root, client, P, "C1", claims_["C1"], lambda t: True)
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs" / "results.json").write_text(json.dumps({"results": [{"id": "stale", "value": 1, "step": "A"}]}))
    job = _run(client, P, pkg)
    assert "claims" in job["request"] and job["request"]["claims"] == ["C1"]
    assert "stale" not in _rows(root)


def test_r_runner_reads_the_claim_and_merges(client, pkg):
    P, root, claims_ = _two_claims(client, pkg, template="r")
    text = (root / "analysis.R").read_text()
    assert "REPROCROWD_CLAIM" in text and 'Sys.getenv("REPROCROWD_CLAIM"' in text
    assert "jsonlite::read_json" in text or "jsonlite::fromJSON" in text  # an existing results.json is read, then merged


def _r_ready() -> bool:
    """Rscript with jsonlite, which the R runner reads and writes results.json with."""
    if shutil.which("Rscript") is None:
        return False
    return subprocess.run(["Rscript", "-e", "library(jsonlite)"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _r_ready(), reason="needs Rscript with the jsonlite package")
def test_r_runner_scoped(client, pkg):
    P, root, claims_ = _two_claims(client, pkg, template="r")
    (root / "prepare.R").write_text("")
    targets = {i["item"]["id"]: i["item"] for i in client.get(P + "/targets").json()}

    def write(cid, good):
        lines = []
        for t in _evidence(claims_[cid]):
            exp = targets[t]["expected"]
            val = exp if good else (exp * 3 + 100 if isinstance(exp, (int, float)) else "zzz")
            lines.append(f"record({json.dumps(t)}, {json.dumps(val)}, \"A\")")
        (root / "claims" / f"{cid}.R").write_text("\n".join(lines) + "\n")

    write("C1", True), write("C2", True)
    _run(client, P, pkg)
    before = _rows(root)
    write("C2", False)
    job = _run_claim(client, P, pkg, "C2")
    assert job["status"] == "succeeded", job
    assert job["request"]["claims"] == ["C2"]
    after = _rows(root)
    c1 = _evidence(claims_["C1"])
    assert {t: after[t] for t in c1} == {t: before[t] for t in c1}
    assert all(after[t] != before[t] for t in _evidence(claims_["C2"]))
    st = _status(client, P)
    assert st["C1"]["state"] == "reproduced" and st["C2"]["state"] == "not_reproduced"


# ---------- in a working copy (worktree) ----------

def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def _codegen_in_worktree(client, pkg, name="w1"):
    from reprocrowd import codegen, gitrepo, worktrees
    from reprocrowd.package import Package

    P, root, claims_ = _two_claims(client, pkg)
    (root / "prepare.py").write_text("")
    package = Package(pkg, root)
    assert gitrepo.commit(package, "script")
    cr = client.post(P + "/claim-runs", json={"claim": "C1", "settings": {}}).json()
    wt = worktrees.create(package, name)
    head = _git(root, "rev-parse", "--short", "HEAD")
    c1_before = (root / "claims" / "C1.py").read_text()
    job = codegen.start(package, profile="ok", allow_exec=False, instructions="", claim="C1", claim_run=cr["id"], work=wt)
    job = wait(client, pkg, job.id)
    assert job["status"] == "succeeded", job
    return P, root, claims_, package, wt, cr, job, head, c1_before


def test_codegen_in_worktree_leaves_package_untouched(client, pkg):
    P, root, _, _, wt, cr, job, head, c1_before = _codegen_in_worktree(client, pkg)
    assert (wt.root / "claims" / "C1.py").read_text() != c1_before
    assert (root / "claims" / "C1.py").read_text() == c1_before
    assert _git(root, "rev-parse", "--short", "HEAD") == head
    assert _git(root, "status", "--porcelain") == ""
    assert "claims/C1.py" in job["result"]["changed_files"]
    assert job["workdir"].endswith("jobs/worktrees/w1") or "w1" in job["workdir"]
    assert (root / "jobs" / job["id"] / "stdout.log").exists()  # the logs stay in the package
    rec = client.get(f"{P}/claim-runs/{cr['id']}").json()
    assert rec["stage"] == "codegen" and rec["codegen_job"] == job["id"]
    assert rec["commit"] == job["result"]["commit_after"] == _git(wt.root, "rev-parse", "--short", "HEAD")


def test_scoped_run_in_worktree(client, pkg):
    from reprocrowd import run

    P, root, claims_, package, wt, cr, cg, _, _ = _codegen_in_worktree(client, pkg)
    before = (root / "outputs" / "results.json").read_text() if (root / "outputs" / "results.json").exists() else None
    head = _git(root, "rev-parse", "--short", "HEAD")
    job = wait(client, pkg, run.start(package, "C1", cr["id"], work=wt).id)
    assert job["status"] == "succeeded", job
    assert set(_evidence(claims_["C1"])) <= set(_rows(wt.root))
    after = (root / "outputs" / "results.json").read_text() if (root / "outputs" / "results.json").exists() else None
    assert after == before
    assert _git(root, "rev-parse", "--short", "HEAD") == head
    rec = client.get(f"{P}/claim-runs/{cr['id']}").json()
    assert rec["status"] == "succeeded" and rec["run_job"] == job["id"]
    assert rec["commit"] == cg["result"]["commit_after"]  # the claim run keeps the codegen commit, as in the package
