from datetime import datetime, timedelta
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FIXTURES
from reprocrowd import jobs
from test_api import problem


def ready_package(client, pkg) -> Path:
    """A package with targets, actions and an R master script."""
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    client.post(P + "/inputs", json={"path": str(FIXTURES / "data.csv"), "note": "reaction times"})
    client.post(P + "/targets", json={"type": "number", "description": "t", "expected": 2.31, "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]})
    client.post(P + "/actions", json={"kind": "analysis", "summary": "Run the t-test", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}],
                                      "inputs": ["in-data.csv"], "produces": ["T001"]})
    assert client.put(P + "/script", json={"template": "r"}).status_code == 201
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


def test_an_agent_job_that_cannot_start_is_still_vetted(client, pkg, monkeypatch, benchmark_provenance):
    ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"

    def no_such_cli(*args, **kwargs):
        raise FileNotFoundError("no such CLI")

    monkeypatch.setattr(jobs, "_spawn", no_such_cli)
    problem(client.post(P + "/jobs", json={"type": "codegen", "model": "claude-opus-5-5"}), 502, "job_start_failed")
    job, = client.get(P + "/jobs").json()
    assert job["status"] == "failed" and job["vetting"] == {
        **benchmark_provenance,
        "requested": "claude-opus-5-5", "reported": None, "mismatch": None, "effort": "low", "status": "below"}


def test_todo_count_skips_header(client, pkg):
    root = ready_package(client, pkg)
    script = (root / "analysis.R").read_text()
    assert "Every TODO(LLM) block must be implemented" in script  # the explanatory header line
    st = client.get(f"/v1/packages/{pkg}/script").json()
    # L01, A01, OUT (+ the "load required packages" marker); the header is not counted
    lines = [line["text"] for line in st["todo"]["files"][0]["lines"]]
    assert st["todo"]["remaining"] == len(lines) == 4
    assert not any("Every" in t for t in lines)
    assert st["template"] == "r" and st["agent_prompt"] == "AGENT_PROMPT.md"
    prompt = (root / "AGENT_PROMPT.md").read_text()
    assert "inputs/data.csv: reaction times" in prompt and "Implement each step section of analysis.R" in prompt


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
    assert set(res["changed_files"]) >= {"analysis.R", "R/helpers.R", "install.R"}
    log = subprocess.run(["git", "log", "--format=%s"], cwd=root, capture_output=True, text=True).stdout.splitlines()
    assert log[0].startswith(f"Code generated by the agent ({job['id']}, succeeded") and log[1].startswith("Before code generation")
    stdin = (root / "jobs" / job["id"] / "stdin.txt").read_text()
    assert "Use base R only." in stdin and "TODO(LLM):" in stdin

    events = client.get(f"{P}/jobs/{job['id']}/events").json()
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "result"
    assert {"text": "Read analysis.R", "kind": "tool_use"}.items() <= next(e for e in events if e["kind"] == "tool_use").items()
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
    assert files["R/helpers.R"]["kind"] == "code" and files["analysis.R"]["kind"] == "script"
    assert client.get(f"{P}/validation").json()["valid"]
    # the implemented script is protected from being regenerated; "keep" updates everything else
    problem(client.put(f"{P}/script", json={"template": "r"}), 409, "script_modified")
    client.post(f"{P}/targets", json={"type": "number", "description": "new", "expected": 1, "unreferenced": True, "note": "n"})
    r = client.put(f"{P}/script", json={"template": "r", "on_modified": "keep"}).json()
    assert r["kept"] == ["analysis.R"] and "analysis.R" not in r["files"]
    assert "x <- read.csv" in (root / "analysis.R").read_text()
    assert [t["id"] for t in json.loads((root / "results_schema.json").read_text())["results"]] == ["T001", "T002"]


def test_codegen_preview(client, pkg):
    P = f"/v1/packages/{pkg}"
    problem(client.post(P + "/jobs:preview", json={"type": "codegen"}), 409, "script_missing")
    root = ready_package(client, pkg)
    problem(client.post(P + "/jobs:preview", json={"type": "codegen", "profile": "nope"}), 400, "unknown_profile")
    body = {"type": "codegen", "allow_exec": False, "instructions": "Use base R only."}
    r = client.post(P + "/jobs:preview", json=body)
    assert r.status_code == 200, r.text
    preview = r.json()
    assert preview["profile"] == "ok" and preview["model"] == "fake-agent-1" and preview["output_schema"] is None
    assert "inputs/data.csv: reaction times" in preview["prompt"] and preview["prompt"].rstrip().endswith("Use base R only.")
    assert client.get(P + "/jobs").json() == []  # nothing started
    assert "--tools" in preview["argv"] and "Bash(Rscript:*)" not in preview["argv"][-1]
    assert "Bash(Rscript:*)" in client.post(P + "/jobs:preview", json={"type": "codegen"}).json()["argv"][-1]

    job = client.post(P + "/jobs", json=body).json()
    assert job["argv"] == preview["argv"]
    wait(client, pkg, job["id"])


def test_codegen_live_stream_cancel_and_timeout(client, pkg):
    ready_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    problem(client.delete(P + "/jobs/job-nope"), 404, "not_found")
    job = client.post(P + "/jobs", json={"type": "codegen", "profile": "slow"}).json()
    problem(client.post(P + "/jobs", json={"type": "codegen"}), 409, "job_running")
    problem(client.put(P + "/script", json={"template": "python"}), 409, "job_running")
    problem(client.post(f"/v1/packages/{pkg}:sync"), 409, "job_running")
    # live: the first events arrive while the agent still runs
    deadline = time.monotonic() + 10
    while len(client.get(f"{P}/jobs/{job['id']}/events").json()) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert client.get(f"{P}/jobs/{job['id']}").json()["status"] == "running"
    running = client.get("/v1/jobs").json()
    assert [(r["package"], r["job"]["id"], r["job"]["status"]) for r in running] == [(pkg, job["id"], "running")]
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


@pytest.mark.parametrize("version", ["1.0", "1.2"])
def test_interrupted_legacy_agent_job_is_shown_without_rewriting_the_record(client, pkg, version):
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
    rec = {"schema_version": "1.3", "id": "job-old-1", "type": "codegen", "status": "running", "argv": ["x"], "created_at": "2026-01-01T00:00:00Z",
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


def test_poll_overlapping_the_end_of_a_job_keeps_its_outcome(tmp_path, monkeypatch):
    """A poll holding a "running" copy while the job ends must not report it interrupted, or save that over the outcome."""
    pkg = SimpleNamespace(root=tmp_path, path=lambda rel: tmp_path / rel)
    jid = jobs.new_id(pkg)
    key = jobs._key(pkg, jid)
    read = jobs._read

    def read_then_job_ends(data):
        job = read(data)
        end = time.monotonic() + 30
        while job.status == "running" and key in jobs._procs and time.monotonic() < end:
            time.sleep(0.01)
        return job

    monkeypatch.setattr(jobs, "_read", read_then_job_ends)
    jobs.start(pkg, jid=jid, type="run", argv=[sys.executable, "-c", "raise SystemExit(0)"], stdin="", timeout_s=30, events_format="text",
               profile=None, request={}, finish=lambda job: None)
    polled = jobs.load(pkg, jid)
    monkeypatch.undo()
    assert polled.status == "succeeded" and polled.exit_code == 0
    assert jobs.load(pkg, jid).status == "succeeded"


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


def test_jobs_in_the_same_second_get_their_own_ids(tmp_path, monkeypatch):
    """Two jobs started in the same second must not share a record and logs."""
    from reprocrowd.package import Package, init_package

    init_package(tmp_path / "pkg", "pkg", None)
    pkg = Package("pkg", tmp_path / "pkg")
    monkeypatch.setattr(jobs.time, "strftime", lambda fmt: "20260101-000000")
    suffixes = iter(["abcd", "abcd", "ef01", "9999", "abcd", "ef01", "2345"])
    monkeypatch.setattr(jobs.secrets, "token_hex", lambda n: next(suffixes))
    first = jobs.new_id(pkg)
    assert pkg.path(f"jobs/{first}").is_dir()  # reserved by its folder
    second = jobs.new_id(pkg)  # abcd is taken by first's folder
    pkg.path("jobs/job-20260101-000000-9999.json").write_text("{}")  # a record whose folder is gone
    third = jobs.new_id(pkg)  # 9999 has a record, abcd and ef01 folders
    assert (first, second, third) == ("job-20260101-000000-abcd", "job-20260101-000000-ef01", "job-20260101-000000-2345")
    assert next(suffixes, None) is None  # every draw was needed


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
