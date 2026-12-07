"""Claim runs: one reproduction of a claim from the desktop app, as a stored record (jobs/claim-runs/<id>.json, schema
"claim-run"; under jobs/, so it is kept out of git, the file listing and the archive like the jobs themselves).

The app drives the steps: it creates the record (stage "script"), writes the script files, starts a code-generation job
scoped to the claim, then a run job scoped to it, passing the record's id to both. Starting a job moves the record to
that stage; the job's finish hook (in the job's watcher thread, so with no window open) ends it: "failed", "stopped"
(cancelled) or "interrupted" (service shutdown) when a job doesn't succeed, "succeeded" (stage "done") when the run
succeeded with the claim's rows in results.json. The app ends a record itself (PATCH) when a step it runs fails.

A record left "running" with nothing to advance it (the app or the service went away between steps) is reconciled to
"interrupted" when read: its own stage's job (if any) has ended (other jobs of the package, in other working copies,
don't count), and it hasn't changed for INTERRUPTED_GRACE_S (the app starts the next step within seconds; the grace
keeps a poll between steps from misfiring).
A record whose job is being started (attached, but the git commit before it still running) is never reconciled, nor is
one a batch owns (``owned``, set by scheduler.py: a live runner advances it, and reconciles it after a restart).

Writes hold the package lock (``pkg.locked()``): a job's finish hook and an API PATCH can arrive together.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from . import jobs
from .errors import ApiError, conflict, not_found
from .package import Package, atomic_write, dump_json
from .schemas.claims import ClaimRun
from .schemas.common import now
from .schemas.jobs import Job

log = logging.getLogger("reprocrowd.claimruns")
INTERRUPTED_GRACE_S = 30
FOLDER = "jobs/claim-runs"
_ID = re.compile(r"^cr-\d{8}-\d{6}-[0-9a-f]{4}$")
_starting: set[str] = set()  # "<package root>::<record id>" of records whose job is being started (in memory: a dead service clears it)
_starting_guard = threading.Lock()
owned: Callable[[Package, str], bool] = lambda pkg, rid: False  # a batch's runner owns the record (scheduler.py sets it)


def _key(pkg: Package, rid: str) -> str:
    return f"{pkg.root}::{rid}"


def new_id() -> str:
    return f"cr-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def _path(pkg: Package, rid: str) -> Path:
    return pkg.path(f"{FOLDER}/{rid}.json")


def _read(pkg: Package, rid: str) -> ClaimRun:
    p = _path(pkg, rid) if _ID.match(rid) else None
    if p is None or not p.exists():
        raise not_found("claim run", rid)
    return ClaimRun.model_validate_json(p.read_bytes())


def _save(pkg: Package, rec: ClaimRun) -> None:
    atomic_write(_path(pkg, rec.id), dump_json(rec))


@contextmanager
def _edit(pkg: Package, rid: str) -> Iterator[ClaimRun]:
    """The record, saved (with a new updated_at) after the block; nothing is written if the block raises."""
    with pkg.locked():
        rec = _read(pkg, rid)
        yield rec
        rec.updated_at = now()
        _save(pkg, rec)


def create(pkg: Package, claim: str, settings: dict[str, Any]) -> ClaimRun:
    t = now()
    rec = ClaimRun(id=new_id(), claim=claim, status="running", stage="script", settings=settings, codegen_job=None, run_job=None,
                   commit=None, error=None, created_at=datetime.now(timezone.utc),  # full precision: orders the records
                   updated_at=t, finished_at=None, reported_at=None)
    with pkg.locked():
        while _path(pkg, rec.id).exists():
            rec.id = new_id()
        _path(pkg, rec.id).parent.mkdir(parents=True, exist_ok=True)
        _save(pkg, rec)
    return rec


def _stuck(pkg: Package, rec: ClaimRun) -> bool:
    """Running, but nothing will advance it: see the module docstring."""
    if rec.status != "running" or (now() - rec.updated_at).total_seconds() <= INTERRUPTED_GRACE_S:
        return False
    with _starting_guard:
        if _key(pkg, rec.id) in _starting:
            return False  # its job is being started (git commit, sync…): not registered as active yet, but it will be
    if owned(pkg, rec.id):
        return False  # a batch's runner advances it
    jid = {"codegen": rec.codegen_job, "run": rec.run_job}.get(rec.stage)
    if jid is None:
        return True
    try:
        return jobs.load(pkg, jid).status != "running"
    except ApiError:
        return True  # its job's record is gone


def load(pkg: Package, rid: str) -> ClaimRun:
    rec = _read(pkg, rid)
    if _stuck(pkg, rec):
        with pkg.locked():
            rec = _read(pkg, rid)  # a finish hook or a PATCH may have just written it
            if _stuck(pkg, rec):
                rec.status, rec.finished_at = "interrupted", now()
                rec.error = rec.error or "no step is running: the app or the service stopped before the claim run finished"
                rec.updated_at = rec.finished_at
                _save(pkg, rec)
    return rec


def list_runs(pkg: Package, claim: str | None = None) -> list[ClaimRun]:
    """Newest first."""
    d = pkg.path(FOLDER)
    if not d.exists():
        return []
    recs = [load(pkg, p.stem) for p in d.glob("cr-*.json") if _ID.match(p.stem)]
    return sorted((r for r in recs if claim is None or r.claim == claim), key=lambda r: (r.created_at, r.id), reverse=True)


def patch(pkg: Package, rid: str, *, status: Literal["failed", "stopped"] | None = None, error: str | None = None,
          reported: bool = False) -> ClaimRun:
    """The app ends a record (a step it runs itself failed, or the user stopped it), or notes that the user was told."""
    load(pkg, rid)  # reconcile first
    with _edit(pkg, rid) as rec:
        if (status is not None or error is not None) and rec.status != "running":
            raise conflict("claim_run_finished", f"claim run {rid} has ended ({rec.status})", {"claim_run": rid})
        if status is not None:
            rec.status, rec.finished_at = status, now()
        if error is not None:
            rec.error = error
        if reported:
            rec.reported_at = now()
    return rec


# ---------- links to the jobs ----------


def check(pkg: Package, rid: str, claim: str | None) -> ClaimRun:
    """A record a job of `claim` can be attached to: running, for that claim."""
    rec = load(pkg, rid)
    if rec.claim != claim:
        raise conflict("claim_run_mismatch", f"claim run {rid} is for claim {rec.claim}, not {claim or 'the whole package'}",
                       {"claim_run": rid, "claim": rec.claim})
    if rec.status != "running":
        raise conflict("claim_run_finished", f"claim run {rid} has ended ({rec.status})", {"claim_run": rid})
    return rec


def attach(pkg: Package, rid: str, claim: str | None, stage: Literal["codegen", "run"], jid: str) -> None:
    """Before the job starts (so its finish hook always finds it attached): the record moves to the job's stage."""
    with pkg.locked():
        check(pkg, rid, claim)  # under the same lock as the write; it may reconcile the record, so it is read again below
        with _edit(pkg, rid) as rec:
            if stage == "codegen":
                rec.codegen_job = jid
            else:
                rec.run_job = jid
            rec.stage = stage


@contextmanager
def starting(pkg: Package, rid: str | None, claim: str | None, stage: Literal["codegen", "run"], jid: str) -> Iterator[None]:
    """Around starting job `jid` (a no-op without a record): attaches the record first, and fails it if the job could not
    be started (its finish hook would never run)."""
    if rid is None:
        yield
        return
    key = _key(pkg, rid)
    with _starting_guard:
        _starting.add(key)  # until jobs.start registers the job, the reconcile must not take the record for abandoned
    try:
        attach(pkg, rid, claim, stage, jid)
        try:
            yield
        except Exception as e:
            _safely(rid, lambda: _fail(pkg, rid, f"could not start the job: {getattr(e, 'message', None) or e}"))
            raise
    finally:
        with _starting_guard:
            _starting.discard(key)


def _fail(pkg: Package, rid: str, error: str) -> None:
    with _edit(pkg, rid) as rec:
        if rec.status == "running":
            rec.status, rec.error, rec.finished_at = "failed", error, now()


def _end(rec: ClaimRun, job: Job, error: str | None = None) -> None:
    """The record's job did not succeed (or left the claim's results out: `error`)."""
    if rec.status != "running":
        return  # ended meanwhile (PATCH): keep that
    rec.status = "stopped" if job.status == "cancelled" else "interrupted" if job.status == "interrupted" else "failed"
    why = {"timeout": "timed out", "cancelled": "cancelled", "interrupted": "the service stopped while it ran"}
    rec.error = job.error or error or why.get(job.status, f"exit {job.exit_code}")
    rec.finished_at = now()


def codegen_finished(pkg: Package, rid: str, job: Job, commit_before: str | None, commit_after: str | None) -> None:
    with _edit(pkg, rid) as rec:
        rec.commit = commit_after or commit_before
        if job.status != "succeeded":
            _end(rec, job)


def run_finished(pkg: Package, rid: str, job: Job, rows_present: bool, missing: list[str], commit: str | None = None,
                 reason: str | None = None) -> None:
    """commit: the run's commit, the record's when it has none (no code generation ran: the user's own code).
    reason: why a failed job failed (the end of its log), when the job itself doesn't say."""
    with _edit(pkg, rid) as rec:
        if rec.commit is None and commit:
            rec.commit = commit
        if job.status == "succeeded" and rows_present:
            if rec.status == "running":
                rec.status, rec.stage, rec.finished_at = "succeeded", "done", now()
        else:
            _end(rec, job, f"the run left out results for {', '.join(missing)}" if job.status == "succeeded" and missing
                 else f"exit {job.exit_code}: {reason}" if job.status == "failed" and reason else None)


def hooked(rid: str | None, finish: Callable[[Job], Any], after: Callable[[Job, Any], None]) -> Callable[[Job], Any]:
    """`finish` followed by `after(job, result)` (result None if finish raised), which updates the record. A failure of
    `after` is logged and never changes the job's outcome."""
    if rid is None:
        return finish

    def wrapped(job: Job):
        result = None
        try:
            result = finish(job)
            return result
        finally:
            _safely(rid, lambda: after(job, result))

    return wrapped


def applied(pkg: Package, rid: str, commit: str | None) -> None:
    """The claim ran in a worktree and was applied to the package: the record's commit is the package's commit of it."""
    with _edit(pkg, rid) as rec:
        rec.commit = commit or rec.commit


def reject(pkg: Package, rid: str, error: str) -> ClaimRun:
    """The claim's work is not applied to the package (it changed files outside its claim): the record ends failed,
    whatever its job's end made of it."""
    with _edit(pkg, rid) as rec:
        if rec.stage == "done":
            rec.stage = "run"
        rec.status, rec.error, rec.finished_at = "failed", error, rec.finished_at or now()
    return rec


def interrupt(pkg: Package, rid: str, error: str) -> ClaimRun:
    """A record still running ends interrupted: its claim starts over (service start: it belongs to a service that went
    away; the usage limit: the batch scheduler interrupts its batch's running claims)."""
    with _edit(pkg, rid) as rec:
        if rec.status == "running":
            rec.status, rec.error, rec.finished_at = "interrupted", error, now()
    return rec


def _safely(rid: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception:  # bookkeeping must not break the job
        log.exception("updating claim run %s failed", rid)
