from datetime import datetime, timedelta
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FIXTURES
from reprocrowd import jobs
from test_api import problem


def ready_package(client, pkg) -> Path:
    """A package with targets, actions and R's targets pipeline."""
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    client.post(P + "/inputs", json={"path": str(FIXTURES / "data.csv"), "note": "reaction times"})
    client.post(P + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]})
    client.post(P + "/actions", json={"kind": "analysis", "summary": "Run the t-test", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}],
                                      "inputs": ["in-data.csv"], "produces": ["T001"]})
    assert client.put(P + "/script", json={"template": "targets"}).status_code == 201
    return Path(client.get(P).json()["path"])


def wait(client, pkg, jid, timeout=30):
    """The finished job, once it has also let go of the package: its record says finished a moment before that, and a
    request in between is refused with job_running."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        j = client.get(f"/v1/packages/{pkg}/jobs/{jid}").json()
        if j["status"] != "running" and j.get("finished_at") and jid not in {running for _, running in jobs.running()}:
            return j
        time.sleep(0.05)
    raise TimeoutError(jid)


def test_service_shutdown_ends_running_jobs(client, pkg):
    ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    job = client.post(P + "/jobs", json={"type": "codegen", "profile": "slow"}).json()
    with jobs._guard:
        proc = next(p for k, p in jobs._procs.items() if k.endswith(job["id"]))
    jobs.stop_all(grace=2)
    assert proc.poll() is not None  # the agent's process group is gone, not orphaned
    done = client.get(f"{P}/jobs/{job['id']}").json()
    assert done["status"] == "interrupted" and done["finished_at"], done
    assert client.get("/v1/jobs").json() == []


def test_codegen_job(client, pkg, benchmark_provenance):
    root = ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    problem(client.post(P + "/jobs", json={"type": "codegen", "argv": ["sh"]}), 422, "request_invalid")
    problem(client.post(P + "/jobs", json={"type": "codegen", "profile": "nope"}), 400, "unknown_profile")
    r = client.post(P + "/jobs", json={"type": "codegen", "allow_exec": False, "instructions": "Use base R only.", "model": "fake-alias"})
    assert r.status_code == 202, r.text
    job = r.json()
    assert r.headers["location"] == f"{P}/jobs/{job['id']}" and job["status"] == "running"
    assert "Bash(Rscript:*)" not in job["argv"][-1] and job["argv"][-1] == "Read,Write,Edit,Glob,Grep"
    job = wait(client, pkg, job["id"])
    assert job["status"] == "succeeded" and job["exit_code"] == 0, job
    assert (job["request"]["model"], job["model_used"]) == ("fake-alias", "fake-agent-1")  # asked for; what the CLI's session-start event says ran
    assert job["vetting"] == {
        **benchmark_provenance,
        "requested": "fake-alias", "reported": "fake-agent-1", "mismatch": True, "effort": "low", "status": "unknown"}  # the reported model is checked, and differs from the request
    assert client.get(P + "/evidence").json().get("codegen") is None  # no run yet: no code ran, so no job it rests on
    record = root / "jobs" / f"{job['id']}.json"
    later = datetime.fromisoformat(job["finished_at"].replace("Z", "+00:00")) + timedelta(seconds=1)
    (root / "jobs" / "job-29990101-000000-0run.json").write_text(json.dumps(  # a run after it (its own result doesn't matter here)
        json.loads(record.read_text()) | {"id": "job-29990101-000000-0run", "type": "run", "created_at": later.isoformat(),
                                          "finished_at": later.isoformat(), "result": None, "vetting": None}))
    assert client.get(P + "/evidence").json()["codegen"]["vetting"] == job["vetting"]
    older = {k: v for k, v in json.loads(record.read_text()).items() if k != "vetting"}  # a job recorded before the list
    record.write_text(json.dumps(older))
    assert "vetting" not in client.get(P + "/evidence").json()["codegen"]
    record.write_text(json.dumps({**older, "vetting": job["vetting"]}))

    res = job["result"]
    # the fake agent leaves the package-loading marker and the last step
    assert res["type"] == "codegen" and res["todo"]["remaining"] == 2
    assert [("packages" in t["text"], "OUT" in t["text"]) for t in res["todo"]["files"][0]["lines"]] == [(True, False), (False, True)]
    assert set(res["changed_files"]) >= {"_targets.R", "R/helpers.R", "install.R"}
    assert not (root / ".git").exists() and not (root / ".gitignore").exists()  # the app keeps no history in the package
    stdin = (root / "jobs" / job["id"] / "stdin.txt").read_text()
    assert "Use base R only." in stdin and "TODO(LLM):" in stdin

    events = client.get(f"{P}/jobs/{job['id']}/events").json()
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "result"
    assert {"text": "Read _targets.R", "kind": "tool_use"}.items() <= next(e for e in events if e["kind"] == "tool_use").items()
    assert any(e["kind"] == "tool_result" and e["is_error"] and "R not installed" in e["text"] for e in events)
    assert [e["seq"] for e in client.get(f"{P}/jobs/{job['id']}/events", params={"after": 5}).json()] == list(range(6, len(events) + 1))

    # SSE replays a finished job and ends with the job record
    with client.stream("GET", f"{P}/jobs/{job['id']}/events", headers={"Accept": "text/event-stream", "Last-Event-ID": "6"}) as s:
        body = "".join(s.iter_text())
    assert s.headers["content-type"].startswith("text/event-stream")
    assert "id: 6\n" not in body and "id: 7\n" in body and "event: end\n" in body
    end = json.loads(body.split("event: end\ndata: ")[1])
    assert end["status"] == "succeeded"

    # the manifest followed the agent: edited script refreshed, new files registered, package valid
    files = {f["path"]: f for f in client.get(f"{P}/files").json()}
    assert files["R/helpers.R"]["kind"] == "code" and files["_targets.R"]["kind"] == "script"
    assert client.get(f"{P}/validation").json()["valid"]
    # the implemented script is protected from being regenerated; "keep" updates everything else
    problem(client.put(f"{P}/script", json={"template": "targets"}), 409, "script_modified")
    client.post(f"{P}/targets", json={"type": "number", "description": "new", "expected": 1, "unreferenced": True, "note": "n"})
    r = client.put(f"{P}/script", json={"template": "targets", "on_modified": "keep"}).json()
    assert r["kept"] == ["_targets.R"] and "_targets.R" not in r["files"]
    assert "x <- read.csv" in (root / "_targets.R").read_text()
    assert [t["id"] for t in json.loads((root / "results_schema.json").read_text())["results"]] == ["T001", "T002"]


def test_codegen_live_stream_cancel_and_timeout(client, pkg):
    ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    problem(client.delete(P + "/jobs/job-nope"), 404, "not_found")
    job = client.post(P + "/jobs", json={"type": "codegen", "profile": "slow"}).json()
    problem(client.post(P + "/jobs", json={"type": "codegen"}), 409, "job_running")
    problem(client.put(P + "/script", json={"template": "snakemake"}), 409, "job_running")
    problem(client.post(f"/v1/packages/{pkg}:sync"), 409, "job_running")
    # live: the first events arrive while the agent still runs
    deadline = time.monotonic() + 10
    while len(client.get(f"{P}/jobs/{job['id']}/events").json()) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert client.get(f"{P}/jobs/{job['id']}").json()["status"] == "running"
    running = client.get("/v1/jobs").json()
    assert [(r["package"], r["job"]["id"], r["job"]["status"]) for r in running] == [(pkg, job["id"], "running")]
    assert client.get("/v1/running").json() == [{"package": pkg, "kind": "codegen"}]
    # Finding 11: unregistering the package while work runs must not hide it from /v1/running.
    pkg_root = Path(client.get(P).json()["path"])
    assert client.delete(P).status_code == 204
    try:
        assert client.get("/v1/running").json() == [{"package": f"(unregistered) {pkg_root.name}", "kind": "codegen"}]
    finally:
        # Re-register so the cancel below can address it cleanly.
        re_reg = client.post("/v1/packages", json={"path": str(pkg_root), "adopt": True})
        assert re_reg.status_code in (200, 201)
        pkg = re_reg.json()["id"]
        P = f"/v1/packages/{pkg}"
    assert client.delete(f"{P}/jobs/{job['id']}").status_code == 202
    job = wait(client, pkg, job["id"])
    assert job["status"] == "cancelled" and job["model_used"] == "fake-agent-1"
    assert client.get("/v1/jobs").json() == []
    problem(client.delete(f"{P}/jobs/{job['id']}"), 409, "job_finished")

    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "codegen", "profile": "short"}).json()["id"])
    assert job["status"] == "timeout"
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "codegen", "profile": "fail"}).json()["id"])
    assert job["status"] == "failed" and job["exit_code"] == 2 and job["model_used"] == "fake-agent-1"
    assert "agent crashed" in (Path(client.get(P).json()["path"]) / job["stderr"]).read_text()
    assert [j["status"] for j in client.get(P + "/jobs").json()] == ["cancelled", "timeout", "failed"]


def test_interrupted_legacy_agent_job_is_shown_without_rewriting_the_record(client, pkg):
    version = "1.0"
    url = f"/v1/packages/{pkg}"
    root = Path(client.get(url).json()["path"])
    record = root / "jobs/job-old-3.json"
    record.parent.mkdir(exist_ok=True)
    data = json.loads((FIXTURES / f"versions/job-{version}/job-old-3.json").read_bytes())
    data["status"] = "running"
    data.pop("finished_at")
    data.pop("vetting")
    record.write_text(json.dumps(data))
    before = record.read_bytes()
    assert client.get(url).json()["version"]["access"] == "read_only"
    job = client.get(url + "/jobs/job-old-3").json()
    assert job["status"] == "interrupted" and job["finished_at"] == job["created_at"]
    assert job.get("vetting") is None
    assert record.read_bytes() == before


def test_codegen_needs_script_and_interrupted_jobs(client, pkg, tmp_path, monkeypatch, benchmark_provenance):
    problem(client.post(f"/v1/packages/{pkg}/jobs", json={"type": "codegen"}), 409, "script_missing")
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    (root / "jobs").mkdir()
    rec = {"schema_version": "1.4", "id": "job-old-1", "type": "codegen", "status": "running", "argv": ["x"], "created_at": "2026-01-01T00:00:00Z",
           "stdout": "jobs/job-old-1/stdout.log", "stderr": "jobs/job-old-1/stderr.log", "events_format": "text"}
    (root / "jobs" / "job-old-1.json").write_text(json.dumps(rec))
    assert client.get(f"/v1/packages/{pkg}/jobs/job-old-1").json()["status"] == "interrupted"
    agent = {**rec, "id": "job-old-2", "profile": "claude-opus", "request": {"model": "claude-opus-5-5"}, "events_format": "claude-stream-json",
             "stdout": "jobs/job-old-2/stdout.log"}
    (root / "jobs" / "job-old-2").mkdir()
    (root / "jobs" / "job-old-2" / "stdout.log").write_text(json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"}) + "\n")
    (root / "jobs" / "job-old-2.json").write_text(json.dumps(agent))
    job = client.get(f"/v1/packages/{pkg}/jobs/job-old-2").json()  # an agent job the service died under is vetted from its log when closed
    assert job["status"] == "interrupted" and job["model_used"] == "claude-sonnet-5-5"
    assert job["vetting"] == {
        **benchmark_provenance, "requested": "claude-opus-5-5", "reported": "claude-sonnet-5-5",
        "mismatch": True, "effort": None, "status": "unknown",
    }
    (root / "jobs" / "job-old-4.json").write_text(json.dumps({**agent, "id": "job-old-4"}))
    saved = []
    real_save = jobs.save
    monkeypatch.setattr(jobs, "save", lambda pkg_, job_: (saved.append((job_.status, job_.vetting is not None)), real_save(pkg_, job_)))
    assert client.get(f"/v1/packages/{pkg}/jobs/job-old-4").json()["status"] == "interrupted"
    assert saved == [("interrupted", True)]  # one write: never interrupted without its vetting
    monkeypatch.undo()
    (root / "jobs" / "job-old-3.json").write_text(json.dumps({**agent, "id": "job-old-3", "stdout": "../outside.log"}))
    job = client.get(f"/v1/packages/{pkg}/jobs/job-old-3").json()  # an unsafe recorded log path costs only the reported model
    assert job["status"] == "interrupted" and job["model_used"] is None and job["vetting"]["requested"] == "claude-opus-5-5"


def test_sync_registers_outside_changes(client, pkg):
    root = ready_package(client, pkg)
    (root / "outputs").mkdir()
    (root / "outputs" / "results.json").write_text('{"results": [{"id": "T001", "value": 2.3}]}')
    (root / "notes.R").write_text("# scratch\n")
    r = client.post(f"/v1/packages/{pkg}:sync").json()
    assert sorted(r["added"]) == ["notes.R", "outputs/results.json"]
    res = {x["path"]: x for x in client.get(f"/v1/packages/{pkg}/manifest").json()["resources"]}
    assert res["outputs/results.json"]["reprocrowd"]["kind"] == "output" and res["outputs/results.json"]["jsonSchema"]
    assert client.get(f"/v1/packages/{pkg}/validation").json()["valid"]
    (root / "outputs" / "results.json").write_text('{"results": [{"value": 2.3}]}')  # invalid output, then synced
    client.post(f"/v1/packages/{pkg}:sync")
    report = client.get(f"/v1/packages/{pkg}/validation").json()
    assert not report["valid"] and {e["stage"] for e in report["errors"]} >= {"jsonschema", "model"}


def test_preparation_runs_after_the_request_returns(client, pkg):
    """#130: a slow git snapshot of a large package doesn't hold up POST …/jobs; if it fails, the job fails."""
    import threading

    from reprocrowd import jobs
    from reprocrowd.package import Registry

    package = Registry().get(pkg)
    release, finished = threading.Event(), []

    def start(prepare):
        return jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30, events_format="text",
                                 profile=None, request={}, prepare=prepare, worker=lambda ctx: ("succeeded", 0),
                                 finish=lambda job: finished.append(job.id))

    job = start(lambda: release.wait(10))
    assert job.status == "running" and not finished  # returned while preparing
    release.set()
    assert jobs.wait(package, job.id).status == "succeeded" and finished == [job.id]

    def broken():
        raise RuntimeError("git commit failed")

    job = jobs.wait(package, start(broken).id)
    assert (job.status, job.error) == ("failed", "could not prepare: git commit failed") and len(finished) == 1  # no finish after a failed preparation
    assert jobs.active(package) is None

    # Preparation holds the package lock, and a cancellation that arrives meanwhile is kept.
    preparing, release = threading.Event(), threading.Event()

    def interrupted():
        preparing.set()
        release.wait(10)
        raise RuntimeError("stopped")

    job = start(interrupted)
    assert preparing.wait(10)
    assert not package._lock.acquire(blocking=False)  # held by the preparing thread
    jobs.cancel(package, job.id)
    release.set()
    job = jobs.wait(package, job.id)
    assert (job.status, job.error) == ("cancelled", None) and len(finished) == 1

    # A preparation that completes after a cancellation doesn't go on to the worker or finish.
    preparing.clear()
    release.clear()
    job = start(lambda: (preparing.set(), release.wait(10)))
    assert preparing.wait(10)
    jobs.cancel(package, job.id)
    release.set()
    job = jobs.wait(package, job.id)
    assert (job.status, job.error) == ("cancelled", None) and len(finished) == 1


@pytest.mark.skipif(not Path("/dev/zero").exists(), reason="no /dev/zero")
def test_a_record_an_agent_linked_to_a_device_is_never_read(tmp_path):
    """An agent without an OS mask could plant jobs/job-link.json -> /dev/zero: reading it would never end. It is listed (so it
    is seen as created) but never read, and the original-code assistant's check removes it."""
    import os
    from reprocrowd import original_code_agent as oca
    from reprocrowd.package import Package

    pkg = Package("p", tmp_path / "pkg")
    (pkg.root / "jobs/job-real").mkdir(parents=True)
    (pkg.root / "jobs/job-real/attempt.json").write_text("{}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "attempt.json").write_text("{}")
    b = oca.Before(jid="job-x", backup=None, before_tree={}, manifest=None, fingerprint="", trees={}, records=oca._records(pkg, "job-x"),
                   libs={}, ports=set(), spec=None, repairs=None)
    os.symlink("/dev/zero", pkg.root / "jobs/job-link.json")
    os.symlink(outside, pkg.root / "jobs/job-linked", target_is_directory=True)
    listed = jobs.records(pkg, "job-x")
    assert [p.relative_to(pkg.root).as_posix() for p in listed] == ["jobs/job-link.json", "jobs/job-linked", "jobs/job-real/attempt.json"]
    assert oca._records(pkg, "job-x") == {"jobs/job-link.json": "link:/dev/zero", "jobs/job-linked": f"link:{outside}",
                                          "jobs/job-real/attempt.json": b"{}"}
    with pytest.raises(ValueError, match="not a regular file"):
        jobs.load(pkg, "job-link")
    oca._undo_records(pkg, b)
    assert sorted(b.violations) == ["jobs/job-link.json was created", "jobs/job-linked was created"]
    assert not os.path.lexists(pkg.root / "jobs/job-link.json") and not os.path.lexists(pkg.root / "jobs/job-linked")
    assert (outside / "attempt.json").read_text() == "{}" and (pkg.root / "jobs/job-real/attempt.json").read_text() == "{}"


@pytest.mark.skipif(__import__("os").name == "nt", reason="symbolic links need privileges on Windows")
def test_hardlinked_record_and_symlinked_jobs_dir_are_rejected(tmp_path):
    import os
    from reprocrowd.package import Package

    pkg = Package("p", tmp_path / "pkg")
    (pkg.root / "jobs").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.json"
    secret.write_text('{"id":"job-hard","status":"succeeded"}')
    hard = pkg.root / "jobs/job-hard.json"
    os.link(secret, hard)
    assert not jobs.regular(hard)
    with pytest.raises(ValueError, match="not a regular file"):
        jobs.load(pkg, "job-hard")

    pkg2 = Package("p2", tmp_path / "pkg2")
    pkg2.root.mkdir(parents=True)
    (outside / "job-other.json").write_text('{"id":"job-other"}')
    os.symlink(outside, pkg2.root / "jobs", target_is_directory=True)
    assert jobs.records(pkg2, "job-x") == [pkg2.root / "jobs"]


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX process-group cleanup")
@pytest.mark.parametrize("exit_code", [0, 3])
def test_direct_job_reaps_surviving_process_group_child_on_exit(client, pkg, tmp_path, exit_code):
    """A direct job whose leader exits (0 or nonzero) leaves no surviving child in its process group."""
    from reprocrowd.package import Registry

    package = Registry().get(pkg)
    sentinel = tmp_path / f"child-survived-{exit_code}"
    ready = tmp_path / f"child-ready-{exit_code}"
    child_code = f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('ok'); time.sleep(0.6); pathlib.Path({str(sentinel)!r}).write_text('alive')"
    leader_code = (
        f"import pathlib, subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"end = time.monotonic() + 5; "
        f"ready = pathlib.Path({str(ready)!r}); "
        f"\nwhile not ready.exists() and time.monotonic() < end:\n    time.sleep(0.01)\n"
        f"raise SystemExit({exit_code})"
    )
    job = jobs.start(package, jid=jobs.new_id(package), type="run", argv=[sys.executable, "-c", leader_code],
                     stdin="", timeout_s=15, events_format="text", profile=None, request={}, finish=lambda j: None)
    done = jobs.wait(package, job.id, timeout=15)
    assert done.status == ("succeeded" if exit_code == 0 else "failed")
    assert done.exit_code == exit_code
    assert ready.exists()
    time.sleep(1.0)
    assert not sentinel.exists()


def test_direct_job_timeout_bounds_blocked_stdin_write(client, pkg):
    """A 1 MiB stdin prompt to a child that never reads stdin still times out on schedule and frees the slot."""
    from reprocrowd.package import Registry

    package = Registry().get(pkg)
    big_stdin = "x" * (1024 * 1024)
    t0 = time.monotonic()
    job = jobs.start(package, jid=jobs.new_id(package), type="run",
                     argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                     stdin=big_stdin, timeout_s=1, events_format="text", profile=None, request={}, finish=lambda j: None)
    done = jobs.wait(package, job.id, timeout=15)
    elapsed = time.monotonic() - t0
    assert done.status == "timeout", done
    assert elapsed < 10, f"timed-out job with blocked stdin took {elapsed:.2f}s"
    assert jobs.active(package) is None


def test_direct_job_cancel_bounds_blocked_stdin_write(client, pkg, tmp_path):
    """Cancelling a direct job blocked writing a 1 MiB stdin prompt terminates cleanly and frees the slot."""
    from reprocrowd.package import Registry

    package = Registry().get(pkg)
    started = tmp_path / "started"
    big_stdin = "y" * (1024 * 1024)
    code = f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('1'); time.sleep(30)"
    job = jobs.start(package, jid=jobs.new_id(package), type="run",
                     argv=[sys.executable, "-c", code],
                     stdin=big_stdin, timeout_s=30, events_format="text", profile=None, request={}, finish=lambda j: None)
    end = time.monotonic() + 10
    while not started.exists() and time.monotonic() < end:
        time.sleep(0.02)
    assert started.exists()
    t0 = time.monotonic()
    jobs.cancel(package, job.id)
    done = jobs.wait(package, job.id, timeout=15)
    elapsed = time.monotonic() - t0
    assert done.status == "cancelled", done
    assert elapsed < 10, f"cancelled job with blocked stdin took {elapsed:.2f}s"
    assert jobs.active(package) is None


def test_local_job_blocks_package_mutations(client, pkg, monkeypatch):
    from threading import Event
    from reprocrowd.package import Registry

    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    package = Registry().get(pkg)
    before = package.manifest_bytes()
    done = Event()

    def worker(ctx):
        done.wait(20)
        return "succeeded", 0

    job = jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30,
                            events_format="text", profile=None, request={}, worker=worker, finish=lambda job: None)
    ensure_idle = jobs.ensure_idle

    def check_locked(p, **kwargs):
        assert p._lock.held_by_current_thread()
        ensure_idle(p, **kwargs)

    monkeypatch.setattr(jobs, "ensure_idle", check_locked)
    try:
        for response in (
            client.post(url + ":sync"),
            client.post(url + "/inputs", files={"file": ("fresh.csv", b"a,b")}),
            client.patch(url + "/inputs/in-data.csv", json={"note": "change"}),
            client.delete(url + "/inputs/in-data.csv"),
            client.post(url + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")}),
            client.delete(url + "/fulltexts/ft-paper-tei"),
            client.post(url + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"}),
            client.delete(url + "/extractions/ex-paper-tei"),
            client.put(url + "/metadata"),
            client.patch(url + "/targets/T001", json={"description": "changed"}),
            client.delete(url + "/actions/A001"),
            client.post(url + "/targets:freeze"),
        ):
            problem(response, 409, "job_running")
        assert package.manifest_bytes() == before
        assert not (root / "inputs/fresh.csv").exists()
    finally:
        done.set()
        jobs.wait(package, job.id)


def test_sse_invalid_last_event_id(client, pkg):
    for value in ("bad", "-1", "2.5", "1_0", "", "9" * 5000):
        response = client.get(f"/v1/packages/{pkg}/jobs/job-example/events",
                              headers={"Accept": "text/event-stream", "Last-Event-ID": value})
        problem(response, 422, "request_invalid")


def test_sse_polls_off_event_loop():
    import asyncio
    import threading
    from reprocrowd.api.app import _sse

    def poll():
        assert threading.get_ident() != loop_thread
        return []

    loop_thread = threading.get_ident()
    progress = SimpleNamespace(poll=poll, final=SimpleNamespace(model_dump_json=lambda **kw: "{}"))
    assert asyncio.run(anext(_sse(progress))).startswith("event: end")


def test_cli_follow_surfaces_http_error(monkeypatch, capsys):
    import httpx
    import respx
    from reprocrowd import cli

    monkeypatch.setitem(cli._state, "url", "http://localhost/v1")
    error = {"status": 404, "code": "not_found", "detail": "unknown job"}
    with respx.mock() as mock:
        mock.get("http://localhost/v1/packages/p/jobs/j/events").respond(404, json=error)
        with pytest.raises(cli.ProblemExit) as exc:
            cli.follow("p", "j")
    assert exc.value.problem == error
    assert "404 not_found" in capsys.readouterr().err
