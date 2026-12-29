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


def test_messages_about_an_extraction_do_not_call_it_full_ai(pkg):
    package = Registry().get(pkg)
    for mode, name in (("extraction", "the extraction"), ("full", "the Full AI run")):
        stamp = automation.now()
        automation._save(package, automation.AutomationState(mode=mode, status="running", stage="targets", started_at=stamp, updated_at=stamp))
        assert automation.status(package).problem.detail == f"The process running {name} stopped."
        with pytest.raises(ApiError) as e:
            automation.submit(package, automation.AutomationRequest(action="start", mode=mode))
        assert e.value.code == "automation_paused" and str(e.value).startswith(f"{name} is interrupted")


@pytest.mark.parametrize("alias", ["symlink", "separator"])
def test_local_job_identity(client, pkg, tmp_path, alias):
    package = Registry().get(pkg)
    if alias == "symlink":
        link = tmp_path / "alias"
        try:
            link.symlink_to(package.root, target_is_directory=True)
        except OSError as e:
            pytest.skip(f"directory symlinks unavailable: {e}")
        other = Package(pkg, link)
    else:
        if os.name == "nt":
            pytest.skip("Windows forbids colons in folder names")
        root = package.root.rename(tmp_path / "study::copy")
        package = other = Package(pkg, root)

    done = threading.Event()

    def worker(ctx):
        done.wait(10)
        return "succeeded", 0

    job = jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=[], stdin="", timeout_s=30,
                            events_format="text", profile=None, request={}, worker=worker, finish=lambda job: None)
    try:
        assert jobs.load(other, job.id).status == "running"
        assert jobs.active(other).id == job.id
        with pytest.raises(ApiError) as e:
            jobs.ensure_idle(other)
        assert e.value.code == "job_running"
        jobs.cancel(other, job.id)
    finally:
        done.set()
        result = jobs.wait(package, job.id)
    assert result.status == "cancelled"
