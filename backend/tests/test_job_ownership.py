"""A job is owned by the process that runs it: other processes see it running, can't start another job in its package or
cancel it, and close its record only once that process has ended (issue 253)."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reprocrowd import jobs
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry

# Runs a job in its own process until told to finish (a line on stdin) or killed.
OWNER = """
import os
import sys
from reprocrowd import jobs
from reprocrowd.package import Registry

pkg = Registry().get(sys.argv[1])

def worker(ctx):
    sys.stdin.readline()
    return "succeeded", 0

job = jobs.start_custom(pkg, jid=jobs.new_id(pkg), type="run", argv=[], stdin="", timeout_s=60, events_format="text",
                        profile=None, request={}, worker=worker, finish=lambda job: None)
print(job.id, os.getpid(), flush=True)  # its own pid: on Windows a virtualenv's python.exe is a launcher with a child
jobs.wait(pkg, job.id, timeout=60)
"""


def _owner(pkg_id: str) -> tuple[subprocess.Popen, str, int]:
    """The process running the job, the job's id, and the pid it records (not always the Popen's: see OWNER)."""
    p = subprocess.Popen([sys.executable, "-c", OWNER, pkg_id], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env=os.environ.copy())
    line = p.stdout.readline().split()
    assert line and line[0].startswith("job-"), p.communicate(timeout=30)
    return p, line[0], int(line[1])


def _start_here(package):
    return jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30, events_format="text",
                             profile=None, request={}, worker=lambda ctx: ("succeeded", 0), finish=lambda job: None)


def test_a_job_in_another_process_is_seen_running_and_left_alone(client, pkg):
    package = Registry().get(pkg)
    other, jid, pid = _owner(pkg)
    try:
        job = client.get(f"/v1/packages/{pkg}/jobs/{jid}").json()
        assert job["status"] == "running" and job["owner"]["pid"] == pid  # not closed as interrupted
        assert jobs.active(package).id == jid
        with pytest.raises(ApiError) as e:
            _start_here(package)
        assert e.value.code == "job_running"
        r = client.delete(f"/v1/packages/{pkg}/jobs/{jid}")
        assert r.status_code == 409 and r.json()["code"] == "job_elsewhere" and str(pid) in r.json()["detail"]
    finally:
        other.communicate("\n", timeout=30)
    assert other.returncode == 0
    assert jobs.load(package, jid).status == "succeeded"
    assert jobs.active(package) is None
    assert jobs.wait(package, _start_here(package).id).status == "succeeded"  # the slot is free again


def test_a_job_whose_process_died_is_closed_as_interrupted(client, pkg):
    package = Registry().get(pkg)
    other, jid, pid = _owner(pkg)
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)  # the interpreter itself (TerminateProcess on Windows)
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
    other, jid, _ = _owner(pkg)
    try:
        with pytest.raises(ApiError) as e:
            with package.edit():
                raise AssertionError("the block must not run")
        assert e.value.code == "job_running" and e.value.details == {"elsewhere": True}
        with pytest.raises(ApiError) as e:
            package.save(package.load())
        assert e.value.code == "job_running" and e.value.details == {"elsewhere": True}
    finally:
        other.communicate("\n", timeout=30)
    with package.edit():  # the job ended
        pass


SLOT_ONLY = """
import sys
from pathlib import Path
from reprocrowd import locks
held = locks.hold(locks.job_slot(Path(sys.argv[1])))
print("held" if held else "busy", flush=True)
sys.stdin.readline()
"""


def test_a_job_starting_in_another_process_keeps_the_package_busy(client, pkg):
    """Between taking the slot and writing the job's record, the other process's job is already starting."""
    package = Registry().get(pkg)
    other = subprocess.Popen([sys.executable, "-c", SLOT_ONLY, str(package.root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env=os.environ.copy())
    try:
        assert other.stdout.readline().strip() == "held"
        assert jobs.active(package) is None  # no record yet
        with pytest.raises(ApiError) as e:
            jobs.ensure_idle(package)
        assert e.value.code == "job_running" and e.value.details == {"job": None}
    finally:
        other.communicate("\n", timeout=30)
    jobs.ensure_idle(package)


def test_a_job_started_through_a_link_is_this_process_s_through_the_real_path(client, pkg, tmp_path):
    import threading

    from reprocrowd.package import Package

    package = Registry().get(pkg)
    link = tmp_path / "link"
    try:
        link.symlink_to(package.root, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    release = threading.Event()
    job = jobs.start_custom(Package(pkg, link), jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30,
                            events_format="text", profile=None, request={}, worker=lambda ctx: (release.wait(10), ("succeeded", 0))[1],
                            finish=lambda job: None)
    try:
        assert not jobs._elsewhere(package)
        with package.edit():  # not refused as another process's job
            pass
    finally:
        release.set()
    assert jobs.wait(Package(pkg, link), job.id).status == "succeeded"


def test_a_start_that_fails_after_taking_the_slot_lets_go_of_it(client, pkg, monkeypatch):
    from reprocrowd import locks

    package = Registry().get(pkg)
    slot = locks.job_slot(package.root)
    monkeypatch.setattr(jobs, "save", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    real_kill, held_while_killed = jobs._kill, []
    monkeypatch.setattr(jobs, "_kill", lambda proc, *a: (held_while_killed.append(locks.probe(slot, tries=1)), real_kill(proc, *a)))
    with pytest.raises(OSError):
        jobs.start(package, jid=jobs.new_id(package), type="run", argv=[sys.executable, "-c", "import time; time.sleep(30)"], stdin="",
                   timeout_s=30, events_format="text", profile=None, request={}, finish=lambda job: None)
    assert not any(k.startswith(f"{package.root}::") for k in jobs._procs)
    assert held_while_killed == [True]  # the package stays taken until the process that was started has ended
    assert locks.probe(slot) is False


@pytest.mark.skipif(os.name == "nt", reason="Windows can't rename a folder with open files in it")
def test_a_job_lets_go_of_its_slot_when_its_folder_was_renamed_meanwhile(client, pkg, tmp_path):
    import threading

    from reprocrowd import locks

    package = Registry().get(pkg)
    slot = locks.job_slot(package.root)
    release = threading.Event()
    job = jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30, events_format="text",
                            profile=None, request={}, worker=lambda ctx: (release.wait(10), ("succeeded", 0))[1], finish=lambda job: None)
    package.root.rename(tmp_path / "moved")
    release.set()
    end = time.monotonic() + 30
    while any(k.startswith(f"{package.root}::") for k in jobs._procs) and time.monotonic() < end:
        time.sleep(0.05)
    assert locks.probe(slot) is False and not jobs._claimed, job.id


def test_a_job_in_another_process_waits_for_an_edit_under_way(client, pkg):
    """A job takes the package's slot under the package lock, so it can't start halfway through an edit (whose save
    would then be refused after the block had changed files)."""
    import threading

    package = Registry().get(pkg)
    started = threading.Event()
    other = None
    with package.edit():
        other = subprocess.Popen([sys.executable, "-c", OWNER, pkg], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                 env=os.environ.copy())
        line: list[str] = []
        reader = threading.Thread(target=lambda: (line.append(other.stdout.readline()), started.set()), daemon=True)
        reader.start()
        assert not started.wait(1.5), "a job started during the edit"
    try:
        assert started.wait(30) and line[0].startswith("job-")
    finally:
        other.communicate("\n", timeout=30)
    assert other.returncode == 0
