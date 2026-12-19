"""A job is owned by the process that runs it: other processes see it running, can't start another job in its package or
cancel it, and close its record only once that process has ended (issue 253)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reprocrowd import jobs
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry

# Runs a job in its own process until told to finish (a line on stdin) or killed.
OWNER = """
import sys
from reprocrowd import jobs
from reprocrowd.package import Registry

pkg = Registry().get(sys.argv[1])

def worker(ctx):
    sys.stdin.readline()
    return "succeeded", 0

job = jobs.start_custom(pkg, jid=jobs.new_id(pkg), type="run", argv=[], stdin="", timeout_s=60, events_format="text",
                        profile=None, request={}, worker=worker, finish=lambda job: None)
print(job.id, flush=True)
jobs.wait(pkg, job.id, timeout=60)
"""


def _owner(pid: str) -> tuple[subprocess.Popen, str]:
    p = subprocess.Popen([sys.executable, "-c", OWNER, pid], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env=os.environ.copy())
    jid = p.stdout.readline().strip()
    assert jid.startswith("job-"), p.communicate(timeout=30)
    return p, jid


def _start_here(package):
    return jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30, events_format="text",
                             profile=None, request={}, worker=lambda ctx: ("succeeded", 0), finish=lambda job: None)


def test_a_job_in_another_process_is_seen_running_and_left_alone(client, pkg):
    package = Registry().get(pkg)
    other, jid = _owner(pkg)
    try:
        job = client.get(f"/v1/packages/{pkg}/jobs/{jid}").json()
        assert job["status"] == "running" and job["owner"]["pid"] == other.pid  # not closed as interrupted
        assert jobs.active(package).id == jid
        with pytest.raises(ApiError) as e:
            _start_here(package)
        assert e.value.code == "job_running"
        r = client.delete(f"/v1/packages/{pkg}/jobs/{jid}")
        assert r.status_code == 409 and r.json()["code"] == "job_elsewhere" and str(other.pid) in r.json()["detail"]
    finally:
        other.communicate("\n", timeout=30)
    assert other.returncode == 0
    assert jobs.load(package, jid).status == "succeeded"
    assert jobs.active(package) is None
    assert jobs.wait(package, _start_here(package).id).status == "succeeded"  # the slot is free again


def test_a_job_whose_process_died_is_closed_as_interrupted(client, pkg):
    package = Registry().get(pkg)
    other, jid = _owner(pkg)
    other.kill()
    other.wait(30)
    assert jobs.load(package, jid).status == "interrupted"
    assert jobs.active(package) is None


def test_starting_a_job_closes_the_records_ended_processes_left_running(client, pkg):
    package = Registry().get(pkg)
    root = package.root
    (root / "jobs").mkdir(exist_ok=True)
    rec = {"id": "job-old-1", "type": "run", "status": "running", "argv": ["x"], "created_at": "2026-01-01T00:00:00Z",
           "stdout": "jobs/job-old-1/stdout.log", "stderr": "jobs/job-old-1/stderr.log", "events_format": "text"}
    (root / "jobs" / "job-old-1.json").write_text(json.dumps(rec))
    jobs.wait(package, _start_here(package).id)
    # Read from disk, not through load(): the start itself closed it, so another process never takes it for the new job's.
    assert json.loads((root / "jobs" / "job-old-1.json").read_text())["status"] == "interrupted"


def test_while_another_process_runs_a_job_only_it_changes_the_manifest(client, pkg):
    """An original-code run's check takes a manifest change it didn't make for the agent's, so other processes are refused."""
    package = Registry().get(pkg)
    other, jid = _owner(pkg)
    try:
        with pytest.raises(ApiError) as e:
            with package.edit():
                raise AssertionError("the block must not run")
        assert e.value.code == "job_running" and e.value.details == {"elsewhere": True}
        with pytest.raises(ApiError):
            package.save(package.load())
    finally:
        other.communicate("\n", timeout=30)
    with package.edit():  # the job ended
        pass
