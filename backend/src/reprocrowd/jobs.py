"""Jobs: long-running processes started by the API and followed asynchronously.

A job is a configured command run in the package folder in its own process group, with stdout and stderr
written to jobs/<id>/. Its record (jobs/<id>.json, schema "job") is written when it starts and when it ends.
A ``finish`` hook (check protected files, sync files, list changed files, count TODOs, check outputs) produces the job's result.

At most one job runs per package: jobs change the package's files. That holds across processes (the app's service,
rc, scripts): the process running a job holds the package's job slot (locks.job_slot) until the job's record is final,
so a record that says "running" is live while another process holds the slot, and left behind by a process that ended
when nobody does. When the service shuts down it ends its running jobs (stop_all), which are recorded as
"interrupted"; so is a job whose process died without that.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import copy_context
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Mapping

from pydantic import BaseModel

from .errors import ApiError, conflict, not_found
from .events import EventReader
from . import childenv, locks, providers, sandbox, versions, vetted_models
from .config import ISOLATION_ENV
from .llm import resolve_argv
from . import history
from .package import Package, atomic_write, dump_json
from .schemas.common import now
from .schemas.jobs import Job, JobEvent, JobOwner, JobStatus, JobType

log = logging.getLogger("reprocrowd.jobs")
_procs: dict[str, subprocess.Popen | None] = {}  # present even between steps
_active_procs: dict[str, set[subprocess.Popen]] = {}  # all concurrent children per live job
_cancelled: set[str] = set()
_interrupted: set[str] = set()  # ended by stop_all
_closing: set[str] = set()  # records of jobs the service died under, being closed as interrupted by load()
_finishing: set[str] = set()
_slots: dict[str, locks.Held] = {}  # job slot (its lock file, so every spelling of the folder is one) → held by this process while its job runs there
_claimed: dict[str, str] = {}  # job key → the slot it claimed: released by that, even if the folder was renamed or removed meanwhile
_guard = threading.Lock()
KILL_GRACE_S = 5


def _key(pkg: Package, jid: str) -> str:
    return f"{os.path.realpath(pkg.root)}::{jid}"


def _local_job(pkg: Package) -> str | None:
    """Under _guard. A sibling's name can start with this package's name followed by ::."""
    prefix = _key(pkg, "")
    return next((k.rsplit("::", 1)[1] for k in _procs if k.startswith(prefix) and "::" not in k[len(prefix):]), None)


def new_id(pkg: Package) -> str:
    """A job id this package hasn't used: two jobs in the same second must not share a record and logs. Creating the
    job's folder reserves the id, so two starts at the same moment can't get the same one either. (If the start fails
    before the job is recorded, the empty folder stays; jobs are listed by their records.)"""
    while True:
        jid = f"job-{time.strftime('%Y%m%d-%H%M%S').lower()}-{secrets.token_hex(2)}"
        if _record_path(pkg, jid).exists():
            continue
        try:
            pkg.path(f"jobs/{jid}").mkdir(parents=True)
            return jid
        except FileExistsError:
            continue


def _slot(pkg: Package) -> str:
    return str(locks.job_slot(pkg.root))


def _claim(pkg: Package, key: str) -> None:
    """Under the package lock and _guard, once this process runs no job in the package: take its job slot, or refuse
    (another process runs one). The package lock: no job starts while a change to the package (edit()) is under way."""
    held = locks.hold(locks.job_slot(pkg.root))
    if held is None:
        raise conflict("job_running", "another job is running in this package, in another process")
    _slots[slot := _slot(pkg)] = held
    _claimed[key] = slot


def _unclaim(key: str) -> None:
    """Under _guard, after the job's last record is saved (and its process has ended)."""
    slot = _claimed.pop(key, None)
    held = _slots.pop(slot, None) if slot is not None else None
    if held is not None:
        held.release()


def _owner() -> JobOwner:
    return JobOwner(pid=os.getpid(), host=socket.gethostname())


def _elsewhere(pkg: Package) -> bool:
    """Whether another process runs a job in the package now. Where that can't be told (no lock files), it doesn't."""
    with _guard:
        if _slot(pkg) in _slots:
            return False
    return bool(locks.probe(locks.job_slot(pkg.root)))


def _close_orphans(pkg: Package, own: str) -> None:
    """Holding the package's job slot, close the records that processes which ended left "running": load() does, now that
    it knows they aren't running anywhere."""
    for p in sorted(pkg.path("jobs").glob("job-*.json")):
        if p.stem != own:
            try:
                load(pkg, p.stem)
            except Exception:
                log.exception("job %s: could not close its record", p.stem)


def _record_path(pkg: Package, jid: str) -> Path:
    return pkg.path(f"jobs/{jid}.json")


def save(pkg: Package, job: Job) -> None:
    atomic_write(_record_path(pkg, job.id), dump_json(job))


def _read(p: Path) -> Job:
    if p.is_symlink() or (p.exists() and not regular(p)):
        raise ValueError(f"{p.name} is not a regular file")  # a link or a device an agent planted is never read
    for attempt in range(50):
        try:
            return versions.read("job", json.loads(p.read_bytes()))
        except PermissionError:
            # Windows refuses to open a file while another thread or process replaces it (atomic_write, which waits
            # likewise for readers): wait for the writer rather than fail the read.
            if os.name != "nt" or attempt == 49:
                raise
            time.sleep(0.02)
    raise AssertionError("unreachable")


def _last_output(pkg: Package, job: Job) -> datetime:
    """When a job that left no end was last heard of: its log's last change, else its start. The same on every read."""
    try:
        at = datetime.fromtimestamp(pkg.path(job.stdout).stat().st_mtime, timezone.utc).replace(microsecond=0)
    except (OSError, ApiError):  # no log, or a recorded path outside the package
        return job.created_at
    return max(at, job.created_at)


def load(pkg: Package, jid: str) -> Job:
    p = _record_path(pkg, jid)
    if not jid.startswith("job-") or not p.exists():
        raise not_found("job", jid)
    job = _read(p)
    if job.status != "running":
        return job
    key = _key(pkg, jid)
    with _guard:
        if key in _procs or key in _closing:
            return job
        job = _read(p)  # it may have just ended: the watcher saves before it deregisters
        if job.status != "running":
            return job
        mine = _slot(pkg) in _slots  # this process runs another job there, so this one's process is gone
        _closing.add(key)  # claimed: the log may be long, so it is read outside the lock, and nobody else closes this record
    try:
        if not mine and locks.probe(locks.job_slot(pkg.root)):
            return job  # it runs in another process
        job = _read(p)  # its process may have saved the outcome before it let go of the slot
        if job.status != "running":
            return job
        job.status = "interrupted"  # its process stopped while it ran
        if versions.check(pkg.root).access != "writable":
            job.finished_at = _last_output(pkg, job)  # it has ended, so whoever follows it must see an end
            return job  # a package at another version is only shown: its record stays as the process left it
        job.finished_at = now()
        _vet(pkg, job)  # whatever log the CLI wrote before the service stopped
        save(pkg, job)  # one write: a record never says interrupted without its vetting
    finally:
        with _guard:
            _closing.discard(key)
    return job


def list_jobs(pkg: Package) -> list[Job]:
    d = pkg.path("jobs")
    if not d.exists():
        return []
    return sorted((load(pkg, p.stem) for p in d.glob("job-*.json")), key=lambda j: j.created_at)


#: The records of a job that a verdict rests on (in jobs/).
RECORDS = ("job-*.json", "job-*/attempt.json", "job-*/extraction*.json")


def regular(p: Path) -> bool:
    """Whether ``p`` is a plain, unlinked regular file (not a symlink, hardlink, device or pipe)."""
    try:
        st = p.lstat()
        return stat.S_ISREG(st.st_mode) and st.st_nlink == 1
    except OSError:
        return False


def _link(p: Path) -> bool:
    return p.is_symlink() or os.path.isjunction(p)


def records(pkg: Package, jid: str) -> list[Path]:
    """The records of the package's jobs other than ``jid``. No job writes another's, so while one runs they don't change:
    those that processes which ended left "running" are closed first (load() does), not later, when the job starts.
    Links are never followed: a record that is a link (an agent may plant one to /dev/zero) is returned but never read, and
    one in a job folder that is a link is returned as that folder."""
    folder = pkg.path("jobs")
    if _link(folder):
        return [folder]
    found = {p.parent if p.parent != folder and _link(p.parent) else p
             for pattern in RECORDS for p in folder.glob(pattern) if jid not in (p.stem, p.parent.name)}
    for p in found:
        if p.parent == folder and p.name.startswith("job-") and p.suffix == ".json" and regular(p):
            try:
                load(pkg, p.stem)
            except Exception:  # an unreadable record is still protected as it is
                pass
    return sorted(found)


def active(pkg: Package) -> Job | None:
    """The job running in the package, in this process or another."""
    with _guard:
        jid = _local_job(pkg)
    if jid:
        return load(pkg, jid)
    if not _elsewhere(pkg):
        return None
    d = pkg.path("jobs")  # another process holds the slot: its job is the record still running (None while it writes it)
    running = [j for p in d.glob("job-*.json") if (j := load(pkg, p.stem)).status == "running"] if d.is_dir() else []
    return max(running, key=lambda j: j.created_at, default=None)


def running() -> list[tuple[Path, str]]:
    """(package folder, job id) of every job running in this service now."""
    with _guard:
        keys = list(_procs)
    return [(Path(root), jid) for root, jid in (k.rsplit("::", 1) for k in keys)]


def ensure_idle(pkg: Package, *, allow_codegen: bool = False) -> None:
    if job := active(pkg):
        if allow_codegen and job.type == "codegen":
            return
        raise conflict("job_running", f"{job.id} ({job.type}) is running in this package; wait for it or cancel it", {"job": job.id})
    if _elsewhere(pkg):  # another process has taken the slot and not yet written the job's record
        raise conflict("job_running", "a job is starting in this package in another process; wait for it", {"job": None})


def job_env(extra: dict[str, str] | None = None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """``base`` (default: the service's environment; jobs pass their allowlist from childenv) minus the service's own
    virtualenv: jobs run the user's tools (python3, Rscript, …), not the interpreter ReproCrowd happens to be installed in."""
    env = dict(os.environ if base is None else base)
    own = Path(sys.prefix)
    if own != Path(sys.base_prefix):  # running inside a virtualenv
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).parent != own)
        if Path(env.get("VIRTUAL_ENV", "/nonexistent")) == own:
            env.pop("VIRTUAL_ENV")
    return env | ISOLATION_ENV | (extra or {})


def start(pkg: Package, *, jid: str, type: JobType, argv: list[str], stdin: str, timeout_s: int, events_format: str,
          profile: str | None, request: dict[str, Any], finish: Callable[[Job], BaseModel | None], merge_stderr: bool = False, env: dict[str, str] | None = None,
          env_pass: Iterable[str] = (), runs: int = 1, between_runs: Callable[[], bool | None] | None = None,
          exec_argv: list[str] | None = None, cleanup: Callable[[], None] | None = None, cwd: Path | None = None,
          on_started: Callable[[], None] | None = None) -> Job:
    """merge_stderr: write stderr into stdout too (pipeline runs: errors belong in the log, in order).
    env: extra environment variables. runs > 1 repeats the command sequentially (stopping if an earlier run fails),
    calling ``between_runs`` before each repeat; if it returns False, the remaining runs are skipped and the job fails. ``exec_argv`` overrides the OS command spawned while keeping
    ``job.argv`` as the logical command; ``cleanup`` always runs when the job ends or fails to start. ``cwd``: where the
    command starts (a staged Track B workspace); default the package folder. ``on_started`` runs after the job is admitted
    and saved, before the watcher thread starts (outside ``_guard``); if it raises, the child is stopped, the job is
    recorded as failed, the slot is released, and ``cleanup`` runs. Logs stay in the package's jobs/ either way."""
    # Analysis scripts get the scripts' allowlist; agents their CLI's, plus the profile's env_pass (#91).
    base = childenv.for_script() if type == "run" else childenv.for_cli(argv, env_pass)
    if type == "run" and request.get("code_context") in ("macos_sandbox_exec", "linux_bwrap", "staged"):
        # A host search path is neither a declared dependency nor a safe filesystem grant.
        base.pop("PYTHONPATH", None)
    workdir = cwd or pkg.root
    proc_env = job_env({**(env or {}), "PWD": str(workdir)}, base)  # PWD: some CLIs (OpenCode) resolve relative paths from it
    resolved_argv = resolve_argv(exec_argv or argv)
    folder = pkg.path(f"jobs/{jid}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stdin.txt").write_text(stdin, encoding="utf-8")
    job = Job(id=jid, type=type, status="running", profile=profile, argv=argv, request=request, created_at=datetime.now(timezone.utc),  # full precision: orders jobs
              stdout=f"jobs/{jid}/stdout.log", stderr=f"jobs/{jid}/stderr.log", events_format=events_format, owner=_owner())
    key = _key(pkg, jid)
    failure: Exception | None = None
    orphan: subprocess.Popen | None = None
    # cleanup (a staged copy can take seconds to remove on Windows) happens after the locks are released
    with locks.package_lock(pkg.root), _guard:
        if _local_job(pkg):
            failure = conflict("job_running", "another job is running in this package")
        else:
            try:
                _claim(pkg, key)
            except ApiError as e:
                failure = e
        if failure is None:
            try:
                out = open(pkg.path(job.stdout), "wb")
                try:
                    err = open(pkg.path(job.stderr), "wb")
                except BaseException:
                    out.close()
                    raise
            except Exception as e:
                _unclaim(key)
                failure = e
        if failure is None:
            try:
                proc = _spawn(resolved_argv, cwd=workdir, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT if merge_stderr else err,
                              env=proc_env)
            except OSError as e:
                out.close(), err.close()
                job.status, job.finished_at, job.error = "failed", now(), f"could not start: {e}"
                _vet(pkg, job)
                try:
                    save(pkg, job)
                finally:
                    _unclaim(key)
                failure = ApiError(502, "job_start_failed", f"could not start {argv[0]}: {e}", {"job": jid})
            else:
                _procs[key] = proc
                _active_procs[key] = {proc}
                try:
                    save(pkg, job)
                except Exception as e:  # no watcher will end it: stop it below, outside the guard (_kill takes it)
                    _procs.pop(key, None)
                    _active_procs.pop(key, None)
                    out.close(), err.close()
                    orphan, failure = proc, e
    if failure is not None:
        if orphan is not None:
            try:
                _kill(orphan)
            finally:
                with _guard:
                    _unclaim(key)  # once it has ended: until then the package isn't free for another process
        if cleanup is not None:
            cleanup()
        raise failure
    if on_started is not None:
        try:
            on_started()
        except BaseException as e:
            with _guard:
                _procs.pop(key, None)
                _active_procs.pop(key, None)
                _cancelled.discard(key)
                _interrupted.discard(key)
            out.close(), err.close()
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                _kill(proc)
            finally:
                job.status, job.finished_at, job.error = "failed", now(), f"could not start: {e}"
                try:
                    save(pkg, job)
                except Exception:
                    log.exception("job %s: could not record start failure", jid)
                with _guard:
                    _unclaim(key)
            if cleanup is not None:
                cleanup()
            raise
    _close_orphans(pkg, jid)
    threading.Thread(target=_job_context(pkg, job).run, args=(_watch, pkg, key, job, proc, stdin, timeout_s, finish, out, err),
                     kwargs={"resolved_argv": resolved_argv, "proc_env": proc_env, "merge_stderr": merge_stderr,
                             "runs": max(1, runs), "between_runs": between_runs, "cleanup": cleanup, "cwd": workdir}, daemon=True).start()
    return job


def _job_context(pkg: Package, job: Job):
    actor = "agent" if job.type in ("codegen", "original_code_assist") else None
    with history.actor_context(actor, job_id=job.id):
        history.note(pkg, job.type + "_started", "run" if job.type == "run" else "code")
        return copy_context()


def _watch(pkg: Package, key: str, job: Job, proc: subprocess.Popen, stdin: str, timeout_s: int, finish, out, err, *,
           resolved_argv: list[str] | None = None, proc_env: dict[str, str] | None = None,
           merge_stderr: bool = False, runs: int = 1, between_runs: Callable[[], bool | None] | None = None,
           cleanup: Callable[[], None] | None = None, cwd: Path | None = None) -> None:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    try:
        def wait_one(p: subprocess.Popen, limit: float) -> tuple[str, int]:
            feeder: threading.Thread | None = None
            pipe = p.stdin
            if stdin:
                data = stdin.encode()

                def feed() -> None:
                    try:
                        if pipe is not None:
                            pipe.write(data)
                            pipe.close()
                    except (BrokenPipeError, OSError, ValueError):
                        pass  # the process exited or was killed early; its exit code says why
                    finally:
                        if pipe is not None:
                            try:
                                pipe.close()
                            except (BrokenPipeError, OSError, ValueError):
                                pass

                feeder = threading.Thread(target=feed, daemon=True)
                feeder.start()
            elif pipe is not None:
                try:
                    pipe.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            try:
                if stop := _stop_status(key):
                    _kill(p)
                    return stop, p.wait()
                rem = limit - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(p.args, 0)
                c = p.wait(timeout=rem)
                s = _stop_status(key) or ("succeeded" if c == 0 else "failed")
            except subprocess.TimeoutExpired:
                _kill(p)
                c = p.wait()
                s = _stop_status(key) or "timeout"
            finally:
                _kill(p)
                if feeder is not None:
                    feeder.join(timeout=1.0)
            return s, c

        status, code = wait_one(proc, deadline)
        for idx in range(2, runs + 1):
            if status != "succeeded":
                break
            if between_runs is not None and between_runs() is False:  # run 1's outputs were refused: no run 2
                status = "failed"
                break
            if deadline - time.monotonic() <= 0:
                status, code = _stop_status(key) or "timeout", -1
                break
            out.write(f"\n=== Determinism check: run {idx} of {runs} ===\n".encode("utf-8"))
            out.flush()
            with _guard:
                if key in _interrupted:
                    status = "interrupted"
                    break
                if key in _cancelled:
                    status = "cancelled"
                    break
                try:
                    proc = _spawn(resolved_argv or resolve_argv(job.argv), cwd=cwd or pkg.root, stdin=subprocess.PIPE,
                                  stdout=out, stderr=subprocess.STDOUT if merge_stderr else err, env=proc_env)
                except OSError as e:
                    status, code = "failed", -1
                    job.error = f"could not start run {idx}: {e}"
                    break
                _procs[key] = proc
                _active_procs[key] = {proc}
            status, code = wait_one(proc, deadline)

        out.close(), err.close()
        job.status, job.exit_code = status, code
        if status == "failed" and code and not job.error and childenv.cli_name(job.argv) == "claude" and "--safe-mode" in job.argv:
            try:
                stderr_tail = pkg.path(job.stderr).read_text(encoding="utf-8", errors="replace")[-2000:]
            except OSError:
                stderr_tail = ""
            if "--safe-mode" in stderr_tail:
                job.error = "Claude Code >= 2.1.169 is required for --safe-mode; upgrade Claude Code"
        _finish(key, job, t0, finish)
        _vet(pkg, job)
    except Exception as e:  # never leave a record that says "running" for a job that ended
        log.exception("job %s: watcher failed", job.id)
        job.status = "failed" if job.status == "running" else job.status
        job.error = job.error or f"{type(e).__name__}: {e}"
    finally:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                log.exception("job %s: cleanup failed", job.id)
        _settle(pkg, key, job)


def _vet(pkg: Package, job: Job) -> None:
    """Agent jobs: read the session model from the log, when the CLI reports one, and check it and the model passed to the
    CLI (the request's) against the provisional benchmark. Every path that ends a job calls this."""
    if job.events_format in ("claude-stream-json", "agy-stream-json"):
        # Optional metadata must never prevent Track A's post-job checks or change the job outcome.
        try:
            path = pkg.path(job.stdout)  # a recorded path may be unsafe (an edited or foreign record)
            if path.is_file() and path.resolve() == path:
                with path.open(encoding="utf-8", errors="replace") as stream:
                    job.model_used = providers.model_used(stream, job.events_format)
        except (ApiError, OSError, RuntimeError) as e:
            log.warning("job %s: could not read the session model: %s", job.id, e)
    if job.profile:
        requested = job.request.get("model")
        effort = job.request.get("effort")
        job.vetting = vetted_models.check(requested if isinstance(requested, str) else None, job.model_used,
                                          effort if isinstance(effort, str) else None)


def _stop_status(key: str) -> JobStatus | None:
    if key in _interrupted:
        return "interrupted"
    if key in _cancelled:
        return "cancelled"
    return None


def _spawn(argv: list[str], **kwargs) -> subprocess.Popen:
    return sandbox.popen(argv, **kwargs)


def _kill(proc: subprocess.Popen, grace: float = KILL_GRACE_S) -> None:
    # A worker and a cancellation request can both try to reap the same process.
    with _guard:
        lock = vars(proc).setdefault("_reprocrowd_reap_lock", threading.Lock())
    with lock:
        if not getattr(proc, "_reprocrowd_reaped", False):
            sandbox.kill_process_tree(proc, grace_s=grace)
            proc._reprocrowd_reaped = True


def _kill_background(proc: subprocess.Popen, grace: float = KILL_GRACE_S) -> None:
    def kill() -> None:
        try:
            _kill(proc, grace)
        except Exception:
            log.exception("could not terminate process tree %s", proc.pid)

    threading.Thread(target=kill, daemon=True).start()


def _finish(key: str, job: Job, started: float, finish: Callable[[Job], BaseModel | None]) -> None:
    with _guard:
        job.status = _stop_status(key) or job.status
        _finishing.add(key)
    job.duration_ms = int((time.monotonic() - started) * 1000)
    try:
        job.result = finish(job)
    except Exception as e:
        log.exception("job %s: finishing failed", job.id)
        job.status = "failed"
        job.error = f"after the job: {type(e).__name__}: {e}"


def _settle(pkg: Package, key: str, job: Job) -> None:
    from . import report

    # A run (or any job) can leave the opt-in assessment in report.html out of date. Take it out once the job's work is done
    # but before its record says finished: whoever sees finished_at must find report.html already reconciled.
    report.reconcile(pkg)
    history.note(pkg, job.type + "_finished", "run" if job.type == "run" else "code", detail=job.status)
    job.finished_at = now()
    try:
        save(pkg, job)
    finally:
        with _guard:
            _unclaim(key)  # after the last record: whoever finds the slot free finds the outcome
            _procs.pop(key, None)
            _active_procs.pop(key, None)
            _cancelled.discard(key)
            _interrupted.discard(key)
            _finishing.discard(key)


class JobStopped(Exception):
    def __init__(self, status: JobStatus):
        super().__init__(status)
        self.status = status


class JobAborted(Exception):
    """Raised in a sibling worker when another concurrent repeat already failed."""


class JobContext:
    """Deadline, log and subprocess lifetime shared by all the steps of one job."""

    def __init__(self, key: str, deadline: float, stdout: BinaryIO, *, abort: threading.Event | None = None):
        self._key = key
        self._deadline = deadline
        self.stdout = stdout
        self._abort = abort
        self._own_procs: set[subprocess.Popen] = set()

    def sub(self, *, stdout: BinaryIO | None = None, abort: threading.Event | None = None) -> JobContext:
        """A child view sharing the job key and deadline, with its own stdout stream and/or abort event."""
        return JobContext(self._key, self._deadline, stdout if stdout is not None else self.stdout,
                          abort=abort if abort is not None else self._abort)

    def remaining(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def stop_status(self) -> JobStatus | None:
        return _stop_status(self._key) or ("timeout" if self.remaining() <= 0 else None)

    def aborted(self) -> bool:
        return self._abort is not None and self._abort.is_set()

    def cancel_processes(self) -> None:
        """Terminate all currently running processes started through this context."""
        with _guard:
            procs = list(self._own_procs)
        for proc in procs:
            _kill_background(proc)

    @contextmanager
    def process(self, argv: list[str], **kwargs) -> Iterator[subprocess.Popen]:
        with _guard:
            if status := self.stop_status():
                raise JobStopped(status)
            if self.aborted():
                raise JobAborted()
            proc = _spawn(argv, **kwargs)
            _active_procs.setdefault(self._key, set()).add(proc)
            self._own_procs.add(proc)
            _procs[self._key] = proc
        try:
            yield proc
        finally:
            try:
                _kill(proc)
            finally:
                with _guard:
                    self._own_procs.discard(proc)
                    active = _active_procs.get(self._key)
                    if active is not None:
                        active.discard(proc)
                    if self._key in _procs:
                        _procs[self._key] = next(iter(active), None) if active else None

    def run(self, argv: list[str], *, timeout: float, input: bytes | None = None,
            check: bool = False, **kwargs) -> subprocess.CompletedProcess:
        stdin = subprocess.PIPE if input is not None else subprocess.DEVNULL
        with self.process(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
            if os.name == "nt":  # wait for the program, not for pipes a process it left behind holds open
                try:
                    # stop: a cancel, shutdown or sibling abort; the job's deadline is in the timeout, as on POSIX (TimeoutExpired)
                    stdout, stderr = sandbox.communicate(proc, input, timeout=min(timeout, self.remaining()),
                                                         stop=lambda: _stop_status(self._key) is not None or self.aborted())
                except sandbox.Stopped:
                    if status := _stop_status(self._key):
                        raise JobStopped(status) from None
                    raise JobAborted() from None
            else:
                stdout, stderr = proc.communicate(input, timeout=min(timeout, self.remaining()))
        if status := self.stop_status():
            raise JobStopped(status)
        if self.aborted():
            raise JobAborted()
        result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result


def start_custom(
    pkg: Package, *, jid: str, type: JobType, argv: list[str], stdin: str, timeout_s: int, events_format: str,
    profile: str | None, request: dict[str, Any], worker: Callable[[JobContext], tuple[JobStatus, int | None]],
    finish: Callable[[Job], BaseModel | None], prepare: Callable[[], None] | None = None,
    cleanup: Callable[[], None] | None = None,
) -> Job:
    """Run a multi-step worker under the package job reservation. ``prepare`` (a sync, a snapshot, a commit: slow in a large
    package) runs on the worker's thread too, under the package lock and before the timeout starts. A job cancelled or
    stopped before or during it, or whose preparation fails, ends there without the worker or ``finish``."""
    folder = pkg.path(f"jobs/{jid}")
    job = Job(id=jid, type=type, status="running", profile=profile, argv=argv, request=request,
              created_at=datetime.now(timezone.utc), stdout=f"jobs/{jid}/stdout.log",
              stderr=f"jobs/{jid}/stderr.log", events_format=events_format, owner=_owner())
    key = _key(pkg, jid)
    failure: BaseException | None = None
    with locks.package_lock(pkg.root), _guard:
        if _local_job(pkg):
            failure = conflict("job_running", "another job is running in this package")
        else:
            try:
                _claim(pkg, key)
            except BaseException as e:
                failure = e
        if failure is None:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "stdin.txt").write_text(stdin, encoding="utf-8")
                pkg.path(job.stdout).touch()
                pkg.path(job.stderr).touch()
                save(pkg, job)
            except BaseException as e:
                _unclaim(key)
                failure = e
            else:
                _procs[key] = None
                _active_procs[key] = set()
    if failure is not None:
        if cleanup is not None:
            cleanup()
        raise failure
    _close_orphans(pkg, jid)

    def _run_cleanup() -> None:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                log.exception("job %s: cleanup failed", jid)

    def watch() -> None:
        if prepare is not None:
            error = None
            try:
                with pkg.locked():
                    with _guard:
                        stopped = _stop_status(key)
                    if not stopped:  # a job cancelled before it was prepared touches nothing
                        prepare()
            except Exception as e:
                log.exception("job %s: preparing failed", jid)
                error = e
            with _guard:  # claimed like _finish, so a cancel can't be accepted and then lost
                stopped = _stop_status(key)
                if stopped or error:
                    _finishing.add(key)
            if stopped or error:
                job.status = stopped or "failed"
                job.error = None if stopped else f"could not prepare: {error}"
                _run_cleanup()
                _settle(pkg, key, job)
                return
        started = time.monotonic()
        try:
            with pkg.path(job.stdout).open("ab", buffering=0) as out:
                job.status, job.exit_code = worker(JobContext(key, started + timeout_s, out))
        except JobStopped as e:
            job.status = e.status
        except Exception as e:
            log.exception("job %s: worker failed", jid)
            job.status, job.error = "failed", f"{e.__class__.__name__}: {e}"
        finally:
            try:
                _finish(key, job, started, finish)
            finally:
                _run_cleanup()
                _settle(pkg, key, job)

    initial = job.model_copy()
    threading.Thread(target=_job_context(pkg, job).run, args=(watch,), daemon=True).start()
    return initial


def stop_all(grace: float = KILL_GRACE_S, settle: float = 3) -> None:
    """Service shutdown: end every running job, so none outlives the service (jobs run in their own process
    group, so they wouldn't get the service's signal). SIGTERM to each process group, SIGKILL after `grace`
    seconds; then up to `settle` seconds for the watchers to record them as interrupted."""
    with _guard:
        procs = dict(_procs)
        _interrupted.update(procs.keys() - _finishing)
        to_kill: list[subprocess.Popen] = []
        seen: set[int] = set()
        for key, proc in procs.items():
            if key not in _interrupted:
                continue
            for p in (*_active_procs.get(key, ()), *([proc] if proc is not None else ())):
                if id(p) not in seen:
                    seen.add(id(p))
                    to_kill.append(p)
    if not procs:
        return
    log.info("stopping %d running job(s)", len(procs))
    for proc in to_kill:
        _kill_background(proc, grace)
    end = time.monotonic() + grace + settle
    while time.monotonic() < end:
        with _guard:
            if not any(k in _procs for k in procs):
                return
        time.sleep(0.05)


def cancel(pkg: Package, jid: str) -> Job:
    job = load(pkg, jid)
    key = _key(pkg, jid)
    with _guard:
        proc = _procs.get(key)
        if job.status == "running" and key not in _procs and key not in _closing:  # load() found it live in another process
            where = f" (process {job.owner.pid} on {job.owner.host})" if job.owner else ""
            raise conflict("job_elsewhere", f"{jid} is running in another process{where}; cancel it there",
                           {"job": jid, "owner": job.owner.model_dump() if job.owner else None})
        if job.status != "running" or key not in _procs or key in _finishing:
            raise conflict("job_finished", f"{jid} is not running (status {job.status})")
        _cancelled.add(key)
        to_kill = list(_active_procs.get(key, ()))
        if proc is not None and proc not in to_kill:
            to_kill.append(proc)
    for p in to_kill:
        _kill_background(p)
    return job


def ended(pkg: Package, jid: str) -> Job | None:
    """The job's last record once it has ended and let go of the package, so that the next job can start; else None."""
    job = load(pkg, jid)
    if job.status == "running" or not job.finished_at:
        return None
    now_running = active(pkg)  # its record is final a moment before the package is free
    if now_running is None and _elsewhere(pkg):  # the process that ran it, or one starting the next job, still has the slot
        return None
    return job if now_running is None or now_running.id != jid else None


def wait(pkg: Package, jid: str, timeout: float | None = 60) -> Job:
    """Block until the job has ended (see ``ended``), in this process or another; ``timeout`` None: however long it takes."""
    end = None if timeout is None else time.monotonic() + timeout
    while end is None or time.monotonic() < end:
        if (job := ended(pkg, jid)) is not None:
            return job
        time.sleep(0.05)
    raise TimeoutError(f"{jid} is still running after {timeout:g} s")


class Progress:
    """A job's events as they come in, whoever runs it: call ``poll`` until ``final`` is set (the job has then ``ended``)."""

    def __init__(self, pkg: Package, jid: str, after: int = 0):
        job = load(pkg, jid)
        self._pkg, self._jid, self._after = pkg, jid, after
        self._reader = EventReader(pkg.path(job.stdout), job.events_format)
        self.final: Job | None = None  # the job's last record, once it has ended and all its events were returned

    def poll(self) -> list[JobEvent]:
        """The events since the last call, numbered above ``after``."""
        job = ended(self._pkg, self._jid)  # before reading: what it wrote until it ended is then all there
        events = [e for e in self._reader.poll(final=job is not None) if e.seq > self._after]
        self.final = job
        return events
