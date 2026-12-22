"""A job or an automated workflow is owned by the process that runs it: other processes see it running, can't start another
in its package or cancel it, and take it for interrupted only once that process has ended (issue 253)."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from reprocrowd import automation, jobs, locks
from reprocrowd.errors import ApiError
from reprocrowd.package import Package, Registry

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
    rec = {"schema_version": "1.3", "id": "job-old-1", "type": "run", "status": "running", "argv": ["x"], "created_at": "2026-01-01T00:00:00Z",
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


def test_a_finished_job_has_ended_once_its_process_lets_go_of_the_package(client, pkg):
    """Its record is final a moment before: whoever waited for it could not start the next job yet."""
    package = Registry().get(pkg)
    job = _start_here(package)
    jobs.wait(package, job.id, timeout=30)
    other = subprocess.Popen([sys.executable, "-c", SLOT_ONLY, str(package.root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env=os.environ.copy())
    try:
        assert other.stdout.readline().strip() == "held"
        progress = jobs.Progress(package, job.id)
        progress.poll()
        assert jobs.ended(package, job.id) is None and progress.final is None
    finally:
        other.communicate("\n", timeout=30)
    progress.poll()
    assert jobs.ended(package, job.id) == progress.final and progress.final.status == "succeeded"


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


# ---------- automated workflows ----------

# Runs a pass that waits, between its jobs, until told to finish (a line on stdin) or killed.
PASS_OWNER = """
import os
import sys
import time
from reprocrowd import automation
from reprocrowd.package import Registry

pkg = Registry().get(sys.argv[1])

def recreation(self):
    self.stage("script")
    print("running", os.getpid(), flush=True)
    sys.stdin.readline()

automation._Pass.recreation = recreation
automation.submit(pkg, automation.AutomationRequest(action="start"))
while automation._passes:
    time.sleep(0.02)
"""


@pytest.fixture
def pass_elsewhere(client, pkg):
    """A pass of this package running in another process: (the process, its pid)."""
    p = subprocess.Popen([sys.executable, "-c", PASS_OWNER, pkg], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    line = p.stdout.readline().split()
    assert line and line[0] == "running", p.communicate(timeout=30)
    yield p, int(line[1])
    if p.poll() is None:
        p.communicate("\n", timeout=30)


def test_an_automated_workflow_in_another_process_is_seen_running_and_left_alone(client, pkg, pass_elsewhere):
    other, _ = pass_elsewhere
    url = f"/v1/packages/{pkg}/automation"
    state = client.get(url).json()
    assert (state["status"], state["stage"]) == ("running", "script")  # between its jobs, so nobody holds the job slot
    assert jobs.active(Registry().get(pkg)) is None
    r = client.post(url, json={"action": "start"})
    assert (r.status_code, r.json()["code"], r.json()["elsewhere"]) == (409, "automation_running", True)
    r = client.post(url + ":cancel")
    assert (r.status_code, r.json()["code"]) == (409, "automation_elsewhere")
    r = client.delete(url)
    assert (r.status_code, r.json()["code"]) == (409, "automation_running")
    assert client.get(url).json() == state  # none of it touched the record
    other.communicate("\n", timeout=30)
    assert client.get(url).json()["status"] == "completed"
    assert client.delete(url).status_code == 204 and client.get(url).json() is None  # the slot is free again


def test_an_automated_workflow_whose_process_died_can_be_resumed(client, pkg, pass_elsewhere):
    other, pid = pass_elsewhere
    url = f"/v1/packages/{pkg}/automation"
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    other.kill()
    other.wait(30)
    state = client.get(url).json()
    assert (state["status"], state["problem"]["code"]) == ("interrupted", "automation_interrupted")
    assert client.post(url, json={"action": "start"}).json()["code"] == "automation_paused"  # not started over silently
    assert client.post(url, json={"action": "resume"}).status_code == 202


def test_a_refused_or_failed_start_lets_go_of_the_automation_slot(client, pkg, monkeypatch):
    package = Registry().get(pkg)

    def slot_is_free() -> bool:
        held = locks.hold(locks.automation_slot(package.root))
        if held:
            held.release()
        return held is not None

    with pytest.raises(ApiError) as e:
        automation.submit(package, automation.AutomationRequest(action="resume"))
    assert e.value.code == "automation_not_resumable" and slot_is_free()

    with monkeypatch.context() as m:
        def no_thread(*args, **kwargs):
            raise RuntimeError("can't start new thread")

        m.setattr(automation.threading, "Thread", no_thread)
        with pytest.raises(RuntimeError):
            automation.submit(package, automation.AutomationRequest(action="start"))
    assert slot_is_free() and not automation._passes
    assert automation.status(package).status == "interrupted"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_a_pass_is_found_through_another_spelling_of_the_folder(client, pkg, tmp_path, monkeypatch):
    package = Registry().get(pkg)
    link = tmp_path / "link"
    link.symlink_to(package.root)
    go = threading.Event()
    monkeypatch.setattr(automation._Pass, "recreation", lambda self: go.wait(10))
    automation.submit(package, automation.AutomationRequest(action="start"))
    try:
        assert automation.status(Package(pkg, link)).status == "running"
        with pytest.raises(ApiError) as e:
            automation.submit(Package(pkg, link), automation.AutomationRequest(action="start"))
        assert e.value.code == "automation_running" and "elsewhere" not in e.value.details
    finally:
        go.set()


def test_a_pass_started_while_its_record_is_read_is_not_taken_for_interrupted(client, pkg, monkeypatch):
    package = Registry().get(pkg)
    go, started = threading.Event(), threading.Event()
    monkeypatch.setattr(automation._Pass, "recreation", lambda self: go.wait(10))
    with monkeypatch.context() as m:  # a record a stopped process left running
        m.setattr(automation.threading, "Thread", lambda *a, **k: pytest.fail("not started"))
        with pytest.raises(BaseException, match="not started"):
            automation.submit(package, automation.AutomationRequest(action="start"))

    def resume():
        automation.submit(package, automation.AutomationRequest(action="resume"))
        started.set()

    real, during = automation._elsewhere, []

    def probe(p):
        if not during:
            threading.Thread(target=resume).start()
            during.append(started.wait(0.5))  # it has to wait until the reading is done
        return real(p)

    monkeypatch.setattr(automation, "_elsewhere", probe)
    try:
        assert automation.status(package).status == "interrupted" and during == [False]
        assert started.wait(10) and automation.status(package).status == "running"
    finally:
        go.set()
