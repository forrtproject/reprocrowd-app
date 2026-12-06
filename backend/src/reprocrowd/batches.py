"""Claim batches: claims to run one after another or N at a time, as a stored record (jobs/claim-batches/<id>.json, schema
"claim-batch"; under jobs/, so it is kept out of git, the file listing and the archive like the jobs themselves).

A package has at most one active batch (running, paused or stopping). While there is one, the package's files are locked
against edits: ``ensure_no_batch`` (called for every write by a dependency of the API router) raises 409 ``batch_running``.
A paused batch counts as active: a usage-limit pause resumes on its own and must find the setup unchanged. Stopping it
(or its ending) lifts the lock.

Writes hold the package lock (``pkg.locked()``): the scheduler's threads and API calls can arrive together. The scheduler
(scheduler.py) runs the claims; the API calls here change the record, and the routes then wake the scheduler.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import claimruns, claims, gitrepo, report
from .errors import ApiError, conflict, not_found
from .package import Package, atomic_write, dump_json
from .schemas.batches import BatchMode, ClaimBatch
from .schemas.common import now

log = logging.getLogger("reprocrowd.batches")
FOLDER = "jobs/claim-batches"
_ID = re.compile(r"^bt-\d{8}-\d{6}-[0-9a-f]{4}$")
UNFINISHED = ("running", "paused", "stopping")
LOCK_MESSAGE = "A batch is in progress — stop it to edit."


def new_id() -> str:
    return f"bt-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def _path(pkg: Package, bid: str) -> Path:
    return pkg.path(f"{FOLDER}/{bid}.json")


def load(pkg: Package, bid: str) -> ClaimBatch:
    p = _path(pkg, bid) if _ID.match(bid) else None
    if p is None or not p.exists():
        raise not_found("batch", bid)
    return ClaimBatch.model_validate_json(p.read_bytes())


def save(pkg: Package, rec: ClaimBatch) -> None:
    """Writes the record (with a new updated_at); the caller holds ``pkg.locked()``."""
    rec.updated_at = now()
    atomic_write(_path(pkg, rec.id), dump_json(rec))


def list_batches(pkg: Package) -> list[ClaimBatch]:
    """Newest first."""
    d = pkg.path(FOLDER)
    if not d.exists():
        return []
    recs = [load(pkg, p.stem) for p in d.glob("bt-*.json") if _ID.match(p.stem)]
    return sorted(recs, key=lambda r: (r.created_at, r.id), reverse=True)


def active(pkg: Package) -> ClaimBatch | None:
    """The package's batch that hasn't finished (running, paused or stopping), if any."""
    return next((b for b in list_batches(pkg) if b.status in UNFINISHED), None)


def ensure_no_batch(pkg: Package) -> None:
    b = active(pkg)
    if b is not None:
        raise conflict("batch_running", LOCK_MESSAGE, {"batch": b.id})


def git_ready(pkg: Package) -> bool:
    """Parallel batches need git and a repository in the package (never created here: this is also asked by a GET)."""
    return gitrepo.available() and gitrepo.has_repo(pkg)


def create(pkg: Package, claim_ids: list[str], mode: BatchMode, concurrency: int, settings: dict[str, Any]) -> ClaimBatch:
    if mode == "serial":
        concurrency = 1  # one after another
    with pkg.locked():
        b = active(pkg)
        if b is not None:
            raise conflict("batch_running", f"batch {b.id} has not finished: stop it first", {"batch": b.id})
        if mode == "parallel" and not git_ready(pkg):
            raise conflict("git_unavailable", "Parallel runs need git and a repository in the package folder")
        scope = claims.claim_scope(pkg)
        runnable = {c.id for c in scope.claims} if scope else set()
        for c in dict.fromkeys(claim_ids):
            if c not in runnable:
                raise conflict("claim_not_runnable", f"claim {c} can't be run: it must be ticked, testable and have enabled evidence", {"claim": c})
        t = now()
        rec = ClaimBatch(id=new_id(), mode=mode, concurrency=concurrency, settings=settings,
                         claims=[{"claim": c, "state": "waiting", "run": None, "runs": [], "outcome": None} for c in dict.fromkeys(claim_ids)],
                         status="running", pause_reason=None, resume_at=None, prepare_claim=None, report_error=None,
                         created_at=datetime.now(timezone.utc), updated_at=t, finished_at=None)  # full precision: orders the records
        while _path(pkg, rec.id).exists():
            rec.id = new_id()
        _path(pkg, rec.id).parent.mkdir(parents=True, exist_ok=True)
        save(pkg, rec)
    return rec


def _unfinished(pkg: Package, bid: str) -> ClaimBatch:
    rec = load(pkg, bid)
    if rec.status not in UNFINISHED:
        raise conflict("batch_finished", f"batch {bid} has ended ({rec.status})", {"batch": bid})
    return rec


def pause(pkg: Package, bid: str) -> ClaimBatch:
    with pkg.locked():
        rec = _unfinished(pkg, bid)
        if rec.status == "running":
            rec.status, rec.pause_reason, rec.resume_at = "paused", "user", None
            save(pkg, rec)
    return rec


def resume(pkg: Package, bid: str) -> ClaimBatch:
    with pkg.locked():
        rec = _unfinished(pkg, bid)
        if rec.status == "paused":
            rec.status, rec.pause_reason, rec.resume_at = "running", None, None
            save(pkg, rec)
    return rec


def stop(pkg: Package, bid: str) -> ClaimBatch:
    """Nothing running: stopped at once (see end). Otherwise stopping, until the scheduler has stopped the running claims."""
    with pkg.locked():
        rec = _unfinished(pkg, bid)
        if any(c.state == "running" for c in rec.claims):
            rec.status = "stopping"
            save(pkg, rec)
        else:
            end(pkg, rec, "stopped")
    return rec


def end(pkg: Package, rec: ClaimBatch, status: Literal["done", "stopped"]) -> None:
    """The batch ends (no claim is running; the caller holds ``pkg.locked()`` and has just read `rec`). As Phase 1's queue
    did at its end: when any claim's run job started, the report is rebuilt (a failed run removed its claim's rows, and the
    report must not keep them; a package with no results file has nothing to report) and the claim runs that succeeded are
    marked reported."""
    runs = [claimruns.load(pkg, r) for c in rec.claims for r in c.runs]
    if any(r.run_job for r in runs):
        built = False
        try:
            report.write_report(pkg, claims.settings(pkg))
            built = True
        except ApiError as e:
            if e.code != "results_missing":
                rec.report_error = f"{e.message} ({e.code})"
        except Exception as e:  # the batch must end whatever the report does
            log.exception("batch %s: building the report failed", rec.id)
            rec.report_error = f"{type(e).__name__}: {e}"
        if built:
            for c in rec.claims:
                if c.run and c.outcome == "succeeded":
                    claimruns.patch(pkg, c.run, reported=True)
    rec.status, rec.finished_at = status, now()
    save(pkg, rec)


def remove_claim(pkg: Package, bid: str, claim: str) -> ClaimBatch:
    with pkg.locked():
        rec = _unfinished(pkg, bid)
        item = next((c for c in rec.claims if c.claim == claim), None)
        if item is None:
            raise not_found("claim in the batch", claim)
        if item.state != "waiting":
            raise conflict("claim_not_waiting", f"claim {claim} is {item.state}: only a waiting claim can be removed", {"claim": claim})
        item.state = "removed"
        save(pkg, rec)
    return rec
