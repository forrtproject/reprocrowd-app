"""Jobs: long-running processes started by the API and followed asynchronously.

A job is a configured command run in a working copy of the package (the package folder itself, or a worktree
under jobs/worktrees/, see worktrees.py) in its own process group, with stdout and stderr written to jobs/<id>/ in the
package. Its record (jobs/<id>.json in the package, schema "job"; ``workdir`` names a worktree) is written when it
starts and when it ends. A ``finish`` hook (sync files, git commit, count TODOs, check outputs) produces the job's result.

At most one job runs per working copy: jobs change the copy's files. Jobs in different working copies of a package
run at once. When the service shuts down it ends its running jobs (stop_all), which are recorded as "interrupted";
so is a job whose service died without that.
"""
from __future__ import annotations

import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from .errors import ApiError, conflict, not_found
from .package import Package, atomic_write, dump_json
from .schemas.common import now
from .schemas.jobs import Job, JobType

log = logging.getLogger("reprocrowd.jobs")
_procs: dict[str, subprocess.Popen] = {}  # "<package root>::<working-copy root>::<job id>" → process
_cancelled: set[str] = set()
_interrupted: set[str] = set()  # ended by stop_all
_guard = threading.Lock()
KILL_GRACE_S = 5


def _prefix(pkg: Package, work: Package | None = None) -> str:
    """The _procs key prefix of the jobs running in this working copy of the package."""
    return f"{pkg.root}::{(work or pkg).root}::"


def _key(pkg: Package, jid: str, work: Package | None = None) -> str:
    return _prefix(pkg, work) + jid


def _registered(pkg: Package, jid: str) -> str | None:
    """The _procs key of a job of this package running in any of its working copies (hold _guard)."""
    return next((k for k in _procs if k.startswith(f"{pkg.root}::") and k.endswith(f"::{jid}")), None)


def _workdir(pkg: Package, work: Package | None) -> str | None:
    if work is None or work.root.resolve() == pkg.root.resolve():
        return None
    return work.root.resolve().relative_to(pkg.root.resolve()).as_posix()


def new_id() -> str:
    return f"job-{time.strftime('%Y%m%d-%H%M%S').lower()}-{secrets.token_hex(2)}"


def _record_path(pkg: Package, jid: str) -> Path:
    return pkg.path(f"jobs/{jid}.json")


def save(pkg: Package, job: Job) -> None:
    atomic_write(_record_path(pkg, job.id), dump_json(job))


def load(pkg: Package, jid: str) -> Job:
    p = _record_path(pkg, jid)
    if not jid.startswith("job-") or not p.exists():
        raise not_found("job", jid)
    job = Job.model_validate_json(p.read_bytes())
    if job.status == "running":
        with _guard:
            if _registered(pkg, jid) is None:
                job = Job.model_validate_json(p.read_bytes())  # it may have just ended: the watcher saves before it deregisters
                if job.status == "running":
                    job.status, job.finished_at = "interrupted", now()  # the service stopped while it ran
                    save(pkg, job)
    return job


def list_jobs(pkg: Package) -> list[Job]:
    d = pkg.path("jobs")
    if not d.exists():
        return []
    return sorted((load(pkg, p.stem) for p in d.glob("job-*.json")), key=lambda j: j.created_at)


def active(pkg: Package, work: Package | None = None) -> Job | None:
    """The job running in this working copy of the package (the package folder itself by default)."""
    prefix = _prefix(pkg, work)
    with _guard:
        keys = [k for k in _procs if k.startswith(prefix)]
    return load(pkg, keys[0].rsplit("::", 1)[1]) if keys else None


def active_any(pkg: Package) -> list[Job]:
    """Every job running in any working copy of the package, oldest first."""
    with _guard:
        keys = [k for k in _procs if k.startswith(f"{pkg.root}::")]
    return sorted((load(pkg, k.rsplit("::", 1)[1]) for k in keys), key=lambda j: j.created_at)


def running() -> list[tuple[Path, str]]:
    """(package folder, job id) of every job running in this service now."""
    with _guard:
        keys = list(_procs)
    return [(Path(root), jid) for root, _work, jid in (k.rsplit("::", 2) for k in keys)]


def ensure_idle(pkg: Package, work: Package | None = None) -> None:
    if job := active(pkg, work):
        where = "this package" if work is None else "this working copy"
        raise conflict("job_running", f"{job.id} ({job.type}) is running in {where}; wait for it or cancel it", {"job": job.id})


def job_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The service's environment minus its own virtualenv: jobs run the user's tools (python3, Rscript, …), not the
    interpreter ReproCrowd happens to be installed in."""
    env = dict(os.environ)
    own = Path(sys.prefix)
    if own != Path(sys.base_prefix):  # running inside a virtualenv
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).parent != own)
        if Path(env.get("VIRTUAL_ENV", "/nonexistent")) == own:
            env.pop("VIRTUAL_ENV")
    return env | (extra or {})


def start(pkg: Package, *, jid: str, type: JobType, argv: list[str], stdin: str, timeout_s: int, events_format: str,
          profile: str | None, request: dict[str, Any], finish: Callable[[Job], BaseModel | None], merge_stderr: bool = False, env: dict[str, str] | None = None,
          work: Package | None = None, on_exit: Callable[[Job], None] | None = None) -> Job:
    """merge_stderr: write stderr into stdout too (pipeline runs: errors belong in the log, in order).
    env: extra environment variables. work: the working copy to run in (a worktree of pkg; default the package
    itself); the record and the logs stay in the package either way.
    on_exit: called once the job has ended completely (finish hook run, record saved, the working copy free for the
    next job), in the watcher thread; a failure of it is logged (the batch scheduler's wake-up)."""
    folder = pkg.path(f"jobs/{jid}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stdin.txt").write_text(stdin, encoding="utf-8")
    job = Job(id=jid, type=type, status="running", profile=profile, argv=argv, request=request, created_at=datetime.now(timezone.utc),  # full precision: orders jobs
              stdout=f"jobs/{jid}/stdout.log", stderr=f"jobs/{jid}/stderr.log", events_format=events_format, workdir=_workdir(pkg, work))
    key = _key(pkg, jid, work)
    with _guard:
        if any(k.startswith(_prefix(pkg, work)) for k in _procs):
            raise conflict("job_running", f"another job is running in this {'package' if work is None else 'working copy'}")
        out, err = open(pkg.path(job.stdout), "wb"), open(pkg.path(job.stderr), "wb")
        try:
            proc = subprocess.Popen(argv, cwd=(work or pkg).root, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT if merge_stderr else err,
                                    start_new_session=True, env=job_env(env))
        except OSError as e:
            out.close(), err.close()
            job.status, job.finished_at, job.error = "failed", now(), f"could not start: {e}"
            save(pkg, job)
            raise ApiError(502, "job_start_failed", f"could not start {argv[0]}: {e}", {"job": jid})
        _procs[key] = proc
        save(pkg, job)
    threading.Thread(target=_watch, args=(pkg, key, job, proc, stdin, timeout_s, finish, out, err, on_exit), daemon=True).start()
    return job


def _watch(pkg: Package, key: str, job: Job, proc: subprocess.Popen, stdin: str, timeout_s: int, finish, out, err, on_exit=None) -> None:
    t0 = time.monotonic()
    try:
        try:
            proc.stdin.write(stdin.encode())
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass  # the process exited early; its exit code says why
        try:
            code = proc.wait(timeout=timeout_s)
            status = "interrupted" if key in _interrupted else "cancelled" if key in _cancelled else ("succeeded" if code == 0 else "failed")
        except subprocess.TimeoutExpired:
            _kill(proc)
            code, status = proc.wait(), "timeout"
        out.close(), err.close()
        job.status, job.exit_code = status, code
        job.duration_ms = int((time.monotonic() - t0) * 1000)
        try:
            job.result = finish(job)
        except Exception as e:  # the job ran; report the bookkeeping failure without losing the record
            log.exception("job %s: finishing failed", job.id)
            job.error = f"after the job: {type(e).__name__}: {e}"
    except Exception as e:  # never leave a record that says "running" for a job that ended
        log.exception("job %s: watcher failed", job.id)
        job.status = "failed" if job.status == "running" else job.status
        job.error = job.error or f"{type(e).__name__}: {e}"
    finally:
        job.finished_at = now()
        try:
            save(pkg, job)
        finally:
            with _guard:
                _procs.pop(key, None)
                _cancelled.discard(key)
                _interrupted.discard(key)
            if on_exit is not None:
                try:
                    on_exit(job)
                except Exception:
                    log.exception("job %s: on_exit failed", job.id)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return

    def hard():
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    threading.Timer(KILL_GRACE_S, hard).start()


def stop_all(grace: float = KILL_GRACE_S, settle: float = 3) -> None:
    """Service shutdown: end every running job, so none outlives the service (jobs run in their own process
    group, so they wouldn't get the service's signal). SIGTERM to each process group, SIGKILL after `grace`
    seconds; then up to `settle` seconds for the watchers to record them as interrupted."""
    with _guard:
        procs = dict(_procs)
        _interrupted.update(procs)
    if not procs:
        return
    log.info("stopping %d running job(s)", len(procs))
    for proc in procs.values():
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    end = time.monotonic() + grace
    for proc in procs.values():
        try:
            proc.wait(timeout=max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    end = time.monotonic() + settle
    while time.monotonic() < end:
        with _guard:
            if not any(k in _procs for k in procs):
                return
        time.sleep(0.05)


def cancel(pkg: Package, jid: str) -> Job:
    job = load(pkg, jid)
    with _guard:
        key = _registered(pkg, jid)
        proc = _procs.get(key) if key else None
        if job.status != "running" or proc is None:
            raise conflict("job_finished", f"{jid} is not running (status {job.status})")
        _cancelled.add(key)
    _kill(proc)
    return job


def wait(pkg: Package, jid: str, timeout: float = 60) -> Job:
    """Block until the job has finished (tests, CLI convenience)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = load(pkg, jid)
        if job.status != "running" and job.finished_at:
            return job
        time.sleep(0.05)
    raise TimeoutError(jid)
