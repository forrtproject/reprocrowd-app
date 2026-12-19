"""Windows process lifecycle: cancellation, timeouts and shutdown end every descendant (#113).

These run on Windows only (the windows-lifecycle CI job). They check process cleanup, not confinement: Windows children still
run with the user's file and network access, and the OS sandbox reports itself inactive there.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reprocrowd import jobs, sandbox

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")

# A leader that starts a grandchild, records its pid, and then waits or (exit) leaves it behind.
LEADER = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print("leader started", flush=True)
open(sys.argv[1], "w").write(str(child.pid))
if sys.argv[2] == "wait":
    time.sleep(120)
"""


def _alive(pid: int) -> bool:
    w = sandbox._win32()
    handle = w.k.OpenProcess(0x1000 | 0x00100000, False, pid)  # query, synchronize
    if not handle:
        return False
    try:
        return w.k.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
    finally:
        w.k.CloseHandle(handle)


def _gone(pid: int, timeout: float = 10) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def _grandchild(pidfile: Path, timeout: float = 30) -> int:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pidfile.is_file() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.05)
    raise TimeoutError("the leader never started its child")


def _leader(tmp_path: Path, mode: str) -> tuple[list[str], Path]:
    script = tmp_path / "leader.py"
    script.write_text(LEADER)
    pidfile = tmp_path / "grandchild.pid"
    return [sys.executable, str(script), str(pidfile), mode], pidfile


def test_the_os_sandbox_reports_itself_inactive():
    """Lifecycle cleanup is not confinement: nothing here may claim that Windows runs are confined."""
    capability = sandbox.probe_sandbox()
    assert (capability.platform, capability.backend, capability.available, capability.active_on_platform) == ("windows", "none", False, False)
    _, meta = sandbox.wrap_command(["cmd"], scratch=Path.cwd(), read_allow=[], read_deny=[])
    assert (meta["confined"], meta["fs_write_confined"], meta["home_read_denied"], meta["sandbox_inactive_platform"]) == (False, False, False, "windows")


def test_job_object_ends_the_grandchild(tmp_path):
    argv, pidfile = _leader(tmp_path, "wait")
    proc = sandbox.popen(argv)
    assert proc._reprocrowd_job  # created suspended, resumed only inside its Job Object
    grandchild = _grandchild(pidfile)
    sandbox.kill_process_tree(proc, grace_s=1)
    assert proc.poll() is not None and _gone(grandchild)


def test_a_child_windows_will_not_contain_never_runs(tmp_path, monkeypatch):
    """#126: a refused Job Object can't be made up for later (once an intermediate exits, its descendants can't be traced by
    parent), so the suspended child is ended before it starts anything."""
    monkeypatch.setattr(sandbox, "assign_to_job_object", lambda proc: False)
    argv, pidfile = _leader(tmp_path, "wait")
    with pytest.raises(OSError, match="Job Object"):
        sandbox.popen(argv)
    time.sleep(1)
    assert not pidfile.exists()


def test_a_child_that_cannot_be_resumed_safely_never_runs(tmp_path, monkeypatch):
    """The documented resume path must find exactly one suspended thread; otherwise the child is ended unstarted."""
    monkeypatch.setattr(sandbox, "_resume", lambda pid: False)
    argv, pidfile = _leader(tmp_path, "wait")
    with pytest.raises(OSError, match="Job Object"):
        sandbox.popen(argv)
    time.sleep(1)
    assert not pidfile.exists()


def test_a_missing_process_api_refuses_only_that_launch(tmp_path, monkeypatch):
    """An API absent or failing on this Windows blocks the one launch, with an actionable error; the next one works."""
    def missing(pid):
        raise AttributeError("function 'Thread32First' not found")

    monkeypatch.setattr(sandbox, "_resume", missing)
    argv, pidfile = _leader(tmp_path, "wait")
    with pytest.raises(sandbox.UncontainedProcessError, match="was not started.*The rest of ReproCrowd still works"):
        sandbox.popen(argv)
    time.sleep(1)
    assert not pidfile.exists()
    monkeypatch.undo()
    proc = sandbox.popen(argv)  # recovery: nothing was left broken
    try:
        _grandchild(pidfile)
    finally:
        sandbox.kill_process_tree(proc, grace_s=1)


def test_the_service_starts_without_its_own_job_object(monkeypatch, tmp_path):
    """contain_service never stops the service; children are still contained one by one."""
    monkeypatch.setattr(sandbox, "_service_job", None)
    real = sandbox._new_job
    monkeypatch.setattr(sandbox, "_new_job", lambda: (_ for _ in ()).throw(OSError("no jobs here")))
    assert sandbox.contain_service() is False
    monkeypatch.setattr(sandbox, "_new_job", real)
    argv, pidfile = _leader(tmp_path, "wait")
    proc = sandbox.popen(argv)  # a child is still contained on its own
    grandchild = _grandchild(pidfile)
    sandbox.kill_process_tree(proc, grace_s=1)
    assert _gone(grandchild)


def test_a_stopped_call_ends_its_tree_and_keeps_its_output(tmp_path):
    """Model CLIs and Docling: a cancel ends the Job Object; the output written so far is kept, not waited for."""
    argv, pidfile = _leader(tmp_path, "wait")
    proc = sandbox.popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    grandchild = _grandchild(pidfile)
    with pytest.raises(sandbox.Stopped) as stopped:
        sandbox.communicate(proc, timeout=60, stop=lambda: True)
    assert proc.poll() is not None and _gone(grandchild)
    assert "leader started" in stopped.value.output


def test_a_refused_job_fails_with_the_reason_and_the_next_job_runs(package, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "assign_to_job_object", lambda proc: False)
    argv, _ = _leader(tmp_path, "exit")
    with pytest.raises(Exception):
        jobs.start(package, jid=jobs.new_id(package), type="run", argv=argv, stdin="", timeout_s=60, events_format="text",
                   profile=None, request={}, finish=lambda job: None)
    failed = [j for j in jobs.list_jobs(package) if j.status == "failed"]
    assert failed and "Job Object" in failed[-1].error
    monkeypatch.undo()
    job, grandchild = _job(package, tmp_path, "exit", 120)
    assert jobs.wait(package, job.id, 30).status == "succeeded" and _gone(grandchild)


def test_a_probe_leaves_nothing_behind(tmp_path):
    """sandbox.run (runtime probes, discovery): what the program started ends with it, even without the service's Job Object."""
    argv, pidfile = _leader(tmp_path, "exit")
    result = sandbox.run(argv, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and "leader started" in result.stdout
    assert _gone(_grandchild(pidfile))


def test_a_timed_out_probe_ends_its_tree(tmp_path):
    argv, pidfile = _leader(tmp_path, "wait")
    with pytest.raises(subprocess.TimeoutExpired) as timed_out:
        sandbox.run(argv, capture_output=True, timeout=8)
    assert b"leader started" in timed_out.value.output  # what it wrote before the timeout is kept
    assert _gone(_grandchild(pidfile))


def _job(pkg, tmp_path, mode: str, timeout_s: int):
    argv, pidfile = _leader(tmp_path, mode)
    jid = jobs.new_id(pkg)
    job = jobs.start(pkg, jid=jid, type="run", argv=argv, stdin="", timeout_s=timeout_s, events_format="text", profile=None,
                     request={}, finish=lambda job: None)
    return job, _grandchild(pidfile)


@pytest.fixture
def package(client, pkg):
    from reprocrowd.package import Registry

    return Registry().get(pkg)


def test_cancelled_job_ends_its_tree(package, tmp_path):
    job, grandchild = _job(package, tmp_path, "wait", 120)
    jobs.cancel(package, job.id)
    assert jobs.wait(package, job.id, 30).status == "cancelled" and _gone(grandchild)


def test_timed_out_job_ends_its_tree(package, tmp_path):
    job, grandchild = _job(package, tmp_path, "wait", 3)
    assert jobs.wait(package, job.id, 30).status == "timeout" and _gone(grandchild)


def test_finished_job_leaves_no_descendant(package, tmp_path):
    job, grandchild = _job(package, tmp_path, "exit", 120)
    assert jobs.wait(package, job.id, 30).status == "succeeded" and _gone(grandchild)


def test_service_shutdown_ends_job_trees(package, tmp_path):
    job, grandchild = _job(package, tmp_path, "wait", 120)
    jobs.stop_all(grace=1)
    assert jobs.wait(package, job.id, 30).status == "interrupted" and _gone(grandchild)


SERVICE = """
import subprocess, sys, time
from reprocrowd import sandbox
assert sandbox.contain_service()
leader = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2], "wait"])
time.sleep(120)
"""


def test_an_abruptly_ended_service_takes_its_children_along(tmp_path):
    """The Desktop app's stop is TerminateProcess on Windows: no shutdown hook runs, yet nothing the service started survives."""
    argv, pidfile = _leader(tmp_path, "wait")
    service = tmp_path / "service.py"
    service.write_text(SERVICE)
    with subprocess.Popen([sys.executable, str(service), argv[1], argv[2]]) as proc:
        grandchild = _grandchild(pidfile)
        proc.kill()
    assert _gone(grandchild)


def test_a_job_probe_returns_when_its_program_exits(package, tmp_path):
    """JobContext.run (Track A's runtime probes): a grandchild holding the pipes no longer keeps the probe waiting for its
    timeout; the output comes back and the grandchild ends with the probe's Job Object."""
    argv, pidfile = _leader(tmp_path, "exit")
    seen = {}

    def worker(ctx):
        t0 = time.monotonic()
        result = ctx.run(argv, timeout=60)
        seen.update(seconds=time.monotonic() - t0, out=result.stdout, code=result.returncode)
        return "succeeded", 0

    job = jobs.start_custom(package, jid=jobs.new_id(package), type="run", argv=argv, stdin="", timeout_s=120,
                            events_format="text", profile=None, request={}, worker=worker, finish=lambda job: None)
    assert jobs.wait(package, job.id, 90).status == "succeeded"
    assert seen["code"] == 0 and b"leader started" in seen["out"] and seen["seconds"] < 30, seen
    assert _gone(_grandchild(pidfile))
