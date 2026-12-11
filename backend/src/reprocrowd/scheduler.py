"""The batch scheduler: runs a batch's claims (batches.py) in the backend, so a batch advances with no window open.

A claim runs as Phase 1's window queue ran it: a claim-run record, the script files (an edited master script is refused,
which fails the claim), the coding agent (a codegen job scoped to the claim, unless the batch skips the agent), then the
claim's run (a run job scoped to it). A step that fails ends the claim (its record ended "failed") and the next claim
starts. When no claim is waiting or running the batch ends (batches.end: the report, then done / stopped).

Threads. One runner thread per active batch, and only that thread advances its batch (makes records, writes the script
files, starts jobs), so a claim can never be started twice. ``kick(pkg, batch)`` wakes it, starting it if needed: the
routes kick after create, resume, stop and removing a claim; every claim job kicks once it has ended completely (``on_end``:
its claim run is up to date and the package is free for the next job), so the normal path never waits on a timer.
Otherwise the runner wakes every TICK_S seconds (a job started before the batch, a resume_at to fire). It exits once its batch has ended. ``shutdown()`` (service stop, before the jobs are stopped)
halts every runner, so the jobs ending "interrupted" never start the next claim; ``startup()`` (service start) reconciles
the batches the last service left and brings them back paused (reason "restart"), so no agent starts unasked.

Records. The batch record is read and written under the package lock (an RLock); the slow steps (git commits, the
script files, starting a job) run outside it, and the record is read again afterwards: an API call (pause, stop, remove)
may change it at any time.

Working copies. A serial batch (or concurrency 1) runs every claim in the package itself, one job at a time. A parallel
batch runs `concurrency` claims at once, each in its own git worktree (worktrees.py, named after its claim run): its
script step writes the script files in the package and commits the package (so the worktree, made from HEAD, starts from
the package as it is), then makes the worktree; its codegen and run jobs run there. When its record has ended the claim
is applied to the package (apply.py: its own files, rows and commit) or, stopped or interrupted, its worktree discarded.
The agent's changes are checked against the claim's allowed set as soon as its codegen ends, so a claim that broke the
rule fails before its run.

Prepare first. The prepare claim is decided once, when the batch starts its first claim: if the preparation file then
has TODO markers, that claim is prepare_claim. It runs in the package itself, and while it is waiting (interrupted, back
in line) or running nothing else starts. If it doesn't succeed the batch pauses ("prepare_failed"). On Resume after that,
the next claim to start takes over as the prepare claim if the preparation file still has TODO markers (it runs alone,
in the package, and a failure pauses the batch again); otherwise the batch fans out.

Pause, stop and the usage limit. A paused batch starts no claim; its running claims go on to their end (a user Pause).
Stop: the runner cancels the running claims' jobs (their records end "stopped") and the batch ends stopped once none
runs; waiting claims are never started. The usage limit: a batch claim's coding agent that fails is checked against its
profile's usage-limit patterns (limits.detect, from the job's finish hook, before its record is updated). On a match the
batch pauses ("usage_limit", resume_at the reset time when the agent gave one, but RESUME_FLOOR_S from now at the earliest) and every running claim's record, the
limited one's included, ends "interrupted" ("Paused: will restart", never failed); the runner then cancels the jobs those
records still have, and each claim goes back to waiting in its place in the line (claims start in their batch order, so
they are at its front); a worktree claim's worktree is discarded, a package claim's files are restored when it starts
again. The runner resumes the batch at resume_at; without one it stays paused until Resume.
"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta
from typing import Literal

from . import apply, batches, claimruns, codegen, gitrepo, jobs, limits, run, scripts, worktrees
from .claims import claim_files
from .errors import ApiError
from .package import Package, Registry
from .schemas.batches import BatchClaim, ClaimBatch
from .schemas.claims import ClaimRun
from .schemas.common import now

log = logging.getLogger("reprocrowd.scheduler")
TICK_S = 5.0
SOON_S = 0.1  # a claim's job has ended but is still being deregistered: look again shortly
RESTART = "Paused: will restart"  # the error of a claim run interrupted by the usage limit (its claim starts over)
RESUME_FLOOR_S = 60  # a usage-limit pause lasts at least this long, even when the agent's reset time is past or now

_guard = threading.Lock()  # guards _runners and _open
_runners: dict[str, "_Runner"] = {}  # "<package root>::<batch id>" → its runner
_open = True  # False between shutdown() and startup(): kicks are ignored


class _Runner:
    def __init__(self, pkg: Package, bid: str):
        self.pkg, self.bid = pkg, bid
        self.wake = threading.Event()
        self.halted = False  # set by shutdown(): the thread stops at its next step


def _rkey(pkg: Package, bid: str) -> str:
    return f"{pkg.root}::{bid}"


def kick(pkg: Package, bid: str) -> None:
    """Wake the batch's runner (start one if it has none). Cheap; safe from any thread."""
    with _guard:
        if not _open:
            return
        key = _rkey(pkg, bid)
        r = _runners.get(key)
        if r is None:
            r = _runners[key] = _Runner(Package(pkg.id, pkg.root), bid)
            threading.Thread(target=_loop, args=(r,), daemon=True, name=f"batch {bid}").start()
        r.wake.set()


def shutdown() -> None:
    """Service stop: halt every runner (before the jobs are stopped) and start no more until startup()."""
    global _open
    with _guard:
        _open = False
        for r in _runners.values():
            r.halted = True
            r.wake.set()
        _runners.clear()


def startup(packages: list[Package] | None = None) -> None:
    """Service start: for every package with an active batch (all registered packages by default), claim runs still
    running end "interrupted" and their claims go back to waiting; a worktree claim that ended but wasn't applied yet is
    applied; leftover worktrees are removed, and the batch is paused (reason "restart"); a batch that was stopping ends
    stopped."""
    global _open
    with _guard:
        _open = True
    for pkg in Registry().list() if packages is None else packages:
        try:
            _reconcile(pkg)
        except Exception:  # one broken package must not keep the service from starting
            log.exception("reconciling the batches of %s failed", pkg.root)
            _force_paused(pkg)


def _force_paused(pkg: Package) -> None:
    """A reconcile that failed part-way: the batch must not stay "running" (or "stopping") with no runner. It is paused
    ("restart"), its running claims back in line, so Resume (or Stop) takes it on."""
    try:
        with pkg.locked():
            rec = batches.active(pkg)
            if rec is None:
                return
            for item in rec.claims:
                if item.state == "running":
                    _settle(item, "interrupted")
            if rec.status != "paused":
                rec.status, rec.pause_reason = "paused", "restart"
            rec.resume_at = None  # as in _reconcile: nothing resumes on its own after a restart
            batches.save(pkg, rec)
    except Exception:
        log.exception("pausing the batch of %s after a failed reconcile failed", pkg.root)


def _reconcile(pkg: Package) -> None:
    if not pkg.root.is_dir() or batches.active(pkg) is None:
        return
    with pkg.locked():
        rec = batches.active(pkg)
        if rec is None:
            return
        for item in rec.claims:
            if item.state != "running":
                continue
            try:
                cr = _record(pkg, item.run)
                if cr is not None and cr.status == "running":
                    cr = claimruns.interrupt(pkg, cr.id, "the service stopped while the claim ran")
                if cr is not None and (wt := worktrees.get(pkg, cr.id)) is not None:
                    # a worktree claim that ended (its run finished as the service stopped) is applied now, as the runner
                    # would have, so its record is never graded on code that isn't in the package; interrupted: discarded
                    _apply(pkg, rec, cr, wt)
                    cr = _record(pkg, cr.id)
                _settle(item, cr.status if cr is not None else "interrupted")
            except Exception:  # this claim starts over; the others are still reconciled
                log.exception("reconciling claim %s of batch %s failed", item.claim, rec.id)
                _settle(item, "interrupted")
        if gitrepo.available() and gitrepo.has_repo(pkg):
            worktrees.prune(pkg)
        if rec.status == "stopping":
            batches.end(pkg, rec, "stopped")
        else:
            if rec.status != "paused":  # one already paused keeps its reason (user, prepare_failed, usage_limit)
                rec.status, rec.pause_reason = "paused", "restart"
            rec.resume_at = None  # but not a resume time: after a restart nothing resumes until the user says so
            batches.save(pkg, rec)


# ---------- the runner ----------


def _loop(r: _Runner) -> None:
    delay = 0.0
    while True:
        r.wake.wait(delay)
        r.wake.clear()
        if r.halted:
            return
        try:
            delay = _advance(r)
        except ApiError as e:
            if e.code == "not_found":  # the batch record (or the package) is gone
                delay = None
            else:
                log.exception("batch %s: advancing failed", r.bid)
                delay = TICK_S
        except Exception:
            log.exception("batch %s: advancing failed", r.bid)
            delay = TICK_S
        if delay is None:  # the batch has ended (a later kick of it starts a runner that exits at once)
            with _guard:
                if _runners.get(_rkey(r.pkg, r.bid)) is r:
                    del _runners[_rkey(r.pkg, r.bid)]
            return


Step = Literal["changed", "idle", "soon"]


def _advance(r: _Runner) -> float | None:
    """Advance the batch as far as it goes now; the delay until the next look, or None once the batch has ended."""
    pkg, bid = r.pkg, r.bid
    while not r.halted:
        rec = batches.load(pkg, bid)
        if rec.status not in batches.UNFINISHED:
            return None
        if rec.status == "paused" and rec.resume_at is not None and now() >= rec.resume_at:
            with pkg.locked():
                rec = batches.load(pkg, bid)
                if rec.status == "paused" and rec.resume_at is not None and now() >= rec.resume_at:
                    rec.status, rec.pause_reason, rec.resume_at = "running", None, None
                    batches.save(pkg, rec)
            continue
        steps = [_step(pkg, rec, item) for item in rec.claims if item.state == "running"]
        if "changed" in steps:
            continue
        if rec.status == "running" and _start_next(pkg, rec):
            continue
        if any(c.state == "running" for c in rec.claims):
            return SOON_S if "soon" in steps else _tick(rec)
        # nothing running
        if rec.status == "stopping" or (rec.status == "running" and not any(c.state == "waiting" for c in rec.claims)):
            with pkg.locked():
                rec = batches.load(pkg, bid)
                idle = not any(c.state == "running" for c in rec.claims)
                if idle and (rec.status == "stopping" or (rec.status == "running" and not any(c.state == "waiting" for c in rec.claims))):
                    batches.end(pkg, rec, "stopped" if rec.status == "stopping" else "done")
            continue
        return _tick(rec)
    return None


def _tick(rec: ClaimBatch) -> float:
    """Until the next look: TICK_S, or sooner when the batch resumes before that."""
    if rec.status == "paused" and rec.resume_at is not None:
        return max(0.0, min(TICK_S, (rec.resume_at - now()).total_seconds()))
    return TICK_S


def _owns(pkg: Package, rid: str) -> bool:
    """A live runner of this service owns the claim run `rid`: an unfinished batch of the package has it as a running
    claim's run. Such a record is advanced (and, if the service goes away, reconciled) by the scheduler, so claimruns
    never takes it for abandoned, however long a step waits (a package a job holds, a slow script step)."""
    with _guard:
        bids = [r.bid for k, r in _runners.items() if k.startswith(f"{pkg.root}::") and not r.halted]
    for bid in bids:
        try:
            rec = batches.load(pkg, bid)
        except ApiError:
            continue
        if rec.status in batches.UNFINISHED and any(c.state == "running" and c.run == rid for c in rec.claims):
            return True
    return False


claimruns.owned = _owns


def _record(pkg: Package, rid: str | None) -> ClaimRun | None:
    if rid is None:
        return None
    try:
        return claimruns.load(pkg, rid)
    except ApiError:
        return None


def _live(pkg: Package, jid: str | None) -> jobs.Job | None:
    """The job if it is still registered as running in this service (its finish hook may already have run)."""
    return next((j for j in jobs.active_any(pkg) if j.id == jid), None) if jid else None


def _settle(item: BatchClaim, outcome: str) -> None:
    """A claim's run has ended: done with its outcome, or back in line when it was interrupted (it starts over)."""
    item.outcome = outcome
    item.state = "waiting" if outcome == "interrupted" else "done"


def _step(pkg: Package, rec: ClaimBatch, item: BatchClaim) -> Step:
    """One move for a running claim: settle it when its record has ended, stop it (batch stopping), or start its next step."""
    cr = _record(pkg, item.run)
    stage_job = None if cr is None else {"codegen": cr.codegen_job, "run": cr.run_job}.get(cr.stage)
    live = _live(pkg, stage_job)
    if live is not None:
        if rec.status == "stopping" or cr.status == "interrupted":  # stopped, or its record ended by the usage limit
            try:
                jobs.cancel(pkg, live.id)  # its finish hook ends the record "stopped" (or keeps "interrupted") and kicks
            except ApiError:
                pass  # it ended meanwhile
        # still running: its finish hook kicks; already finished but not yet deregistered: look again shortly
        return "soon" if jobs.load(pkg, live.id).status != "running" else "idle"
    if cr is None or cr.status != "running":
        if cr is not None and (wt := worktrees.get(pkg, cr.id)) is not None:
            _apply(pkg, rec, cr, wt)  # applied to the package, or (stopped, interrupted) discarded
            cr = _record(pkg, cr.id)
        outcome = cr.status if cr is not None else "failed"
        with pkg.locked():
            fresh = batches.load(pkg, rec.id)
            it = next(c for c in fresh.claims if c.claim == item.claim)
            if it.state != "running" or it.run != item.run:
                return "changed"
            _settle(it, outcome)
            if fresh.prepare_claim == it.claim and outcome not in ("succeeded", "interrupted") and fresh.status == "running":
                fresh.status, fresh.pause_reason, fresh.resume_at = "paused", "prepare_failed", None  # the others would fail alike
            batches.save(pkg, fresh)
        return "changed"
    if rec.status == "stopping":
        _end_run(pkg, cr.id, "stopped", "Stopped by the user.")
        return "changed"
    work = worktrees.get(pkg, cr.id) if _in_worktree(rec, cr.claim) else None
    if jobs.active(pkg, work) is not None:
        return "idle"  # another job holds its working copy (the package: one started before the batch): wait for it
    _next_job(pkg, rec, cr)
    return "changed"


def _in_worktree(rec: ClaimBatch, claim: str) -> bool:
    """The claim runs in its own worktree: a parallel batch with more than one at a time, and not the prepare claim."""
    return rec.mode == "parallel" and rec.concurrency > 1 and rec.prepare_claim != claim


def _next_job(pkg: Package, rec: ClaimBatch, cr: ClaimRun) -> None:
    """Start the claim's next step: script files and the coding agent (or its run, when the agent is skipped) from stage
    "script"; its run after a coding agent that succeeded. A step that can't start fails the claim. A worktree claim's
    worktree is made in its script step; its agent's changes are checked before its run."""
    s = rec.settings
    then = lambda _job: kick(pkg, rec.id)
    wt = None
    try:
        if cr.stage == "script":
            template = s.get("template") or (scripts.current_template(pkg).id if scripts.current_template(pkg) else None)
            if template is None:
                raise ApiError(409, "script_missing", "the batch names no script template")
            if _in_worktree(rec, cr.claim):
                with pkg.locked():  # no claim is applied meanwhile: the worktree starts from the package as written here
                    scripts.write(pkg, template, "refuse")
                    gitrepo.commit(pkg, f"Before claim run {cr.id} ({cr.claim})")
                    wt = worktrees.create(pkg, cr.id)
            else:
                scripts.write(pkg, template, "refuse")
            if batches.load(pkg, rec.id).status == "stopping":
                _end_run(pkg, cr.id, "stopped", "Stopped by the user.")
                return
            if not s.get("skip_agent"):
                codegen.start(pkg, profile=s.get("profile") or None, allow_exec=bool(s.get("allow_exec")),
                              instructions=s.get("instructions") or "", claim=cr.claim, claim_run=cr.id, work=wt, on_end=then,
                              on_fail=lambda job: _usage_limit(pkg, rec.id, cr.id, job))
                return
        elif cr.stage != "codegen":  # stage run with its job ended and the record still running: never left so by run.py
            raise RuntimeError("the claim's run ended without updating its claim run")
        elif _in_worktree(rec, cr.claim):
            wt = worktrees.get(pkg, cr.id)
            if wt is None:
                raise RuntimeError(f"the claim's worktree is gone ({worktrees.FOLDER}/{cr.id})")
            if bad := apply.outside(pkg, wt, cr, False):  # fails it now, rather than after a run that can't be applied
                _end_run(pkg, cr.id, "failed", apply.OUTSIDE.format(paths=", ".join(bad)))
                return
        run.start(pkg, claim=cr.claim, claim_run=cr.id, work=wt, on_end=then)
    except Exception as e:
        if not isinstance(e, ApiError):
            log.exception("batch %s: claim %s failed", rec.id, cr.claim)
        _end_run(pkg, cr.id, "failed", _error_text(e))


def _usage_limit(pkg: Package, bid: str, rid: str, job: jobs.Job) -> None:
    """A batch claim's coding agent failed (its finish hook, before its record `rid` is updated): when it stopped at the
    plan's usage limit, the batch pauses and its running claims are interrupted (see the module docstring)."""
    _, profile = codegen.agent_profile(batches.load(pkg, bid).settings.get("profile") or None)
    hit = limits.detect(pkg, job, profile)
    if hit is None:
        return  # an ordinary failure: the claim fails
    with pkg.locked():
        rec = batches.load(pkg, bid)
        if rec.status == "stopping":  # the user stopped the batch: the claim ends stopped like the others, not failed
            _end_run(pkg, rid, "stopped", "Stopped by the user.")
            return
        # a reset time already past (a wrong clock, a stale message) would resume at once into the same limit, every
        # running claim failing again and adding a run: the pause lasts RESUME_FLOOR_S at least
        reset = max(hit.reset_at, now() + timedelta(seconds=RESUME_FLOOR_S)) if hit.reset_at is not None else None
        log.info("batch %s: the coding agent reached the usage limit (%s); resumes at %s", bid, hit.message, reset)
        if rec.status == "running":
            rec.status, rec.pause_reason, rec.resume_at = "paused", "usage_limit", reset
        elif rec.pause_reason == "usage_limit" and reset is not None:  # another claim hit it too: the later reset
            rec.resume_at = max(rec.resume_at or reset, reset)
        # (paused by the user: stays so, and resumes on Resume)
        for item in rec.claims:
            if item.state == "running" and item.run:
                claimruns.interrupt(pkg, item.run, RESTART)
        claimruns.interrupt(pkg, rid, RESTART)
        batches.save(pkg, rec)
    kick(pkg, bid)  # the runner cancels the jobs the interrupted claims still have


def _error_text(e: Exception) -> str:
    """As the window showed it: the message, with the problem code (e.g. script_modified) when there is one."""
    if isinstance(e, ApiError):
        return e.message if e.code in e.message else f"{e.message} ({e.code})"
    return str(e) or type(e).__name__


def _end_run(pkg: Package, rid: str, status: Literal["failed", "stopped"], error: str) -> None:
    """End a running record (a record the backend has ended already keeps its own outcome)."""
    try:
        claimruns.patch(pkg, rid, status=status, error=error)
    except ApiError as e:
        if e.code != "claim_run_finished":
            raise


def _apply(pkg: Package, rec: ClaimBatch, cr: ClaimRun, wt: Package) -> None:
    """A worktree claim's record has ended: apply it to the package (apply.py), or discard its worktree. Applying that
    fails ends the record failed; the worktree goes either way."""
    try:
        apply.apply_claim(pkg, wt, cr, rec.prepare_claim == cr.claim)
    except Exception as e:
        log.exception("batch %s: applying claim %s failed", rec.id, cr.claim)
        try:
            claimruns.reject(pkg, cr.id, f"applying the claim to the package failed: {_error_text(e)}")
        finally:
            worktrees.remove(pkg, cr.id)


def _prepare_gate(pkg: Package, rec: ClaimBatch, waiting: list[BatchClaim], running: list[BatchClaim]) -> tuple[BatchClaim | None, bool]:
    """(the claim to start next, whether it becomes the prepare claim); None when nothing may start now. See the module
    docstring: decided at the batch's first claim, handed over only after a prepare claim that didn't succeed."""
    prep = next((c for c in rec.claims if c.claim == rec.prepare_claim), None)
    if prep is not None and prep.state in ("waiting", "running"):  # it runs alone, before anything else
        return (prep, False) if prep.state == "waiting" and not running else (None, False)
    first = not any(c.runs for c in rec.claims)
    retry = prep is not None and prep.outcome != "succeeded"  # Resume after prepare_failed (or it was taken out)
    if (first or retry) and scripts.prepare_pending(pkg):
        return (waiting[0], True) if not running else (None, False)
    return waiting[0], False


def _start_next(pkg: Package, rec: ClaimBatch) -> bool:
    """Start the next waiting claim, if the batch allows one now; False when nothing was started."""
    running = [c for c in rec.claims if c.state == "running"]
    waiting = [c for c in rec.claims if c.state == "waiting"]
    if not waiting or len(running) >= rec.concurrency:
        return False
    item, prepare = _prepare_gate(pkg, rec, waiting, running)
    if item is None:
        return False
    if jobs.active(pkg) is not None:
        return False  # a job holds the package (one started before the batch): a package claim runs there, a worktree claim's script step commits it
    _restore(pkg, rec, item)
    with pkg.locked():
        fresh = batches.load(pkg, rec.id)
        it = next(c for c in fresh.claims if c.claim == item.claim)
        alone = it.claim == fresh.prepare_claim or prepare
        if fresh.status != "running" or it.state != "waiting" or (alone and any(c.state == "running" for c in fresh.claims)):
            return False
        cr = claimruns.create(pkg, it.claim, dict(fresh.settings))
        it.state, it.run, it.outcome = "running", cr.id, None
        it.runs.append(cr.id)
        if prepare:
            fresh.prepare_claim = it.claim
        batches.save(pkg, fresh)
    return True


def _restore(pkg: Package, rec: ClaimBatch, item: BatchClaim) -> None:
    """A claim interrupted in the package itself starts over from its files as they were before its coding agent ran:
    its claim file (and the preparation file when it was the prepare claim) from its codegen's commit_before. Without
    git (or without a commit) the partial files are kept, and the restarted agent revises them."""
    prev = _record(pkg, item.run)
    if prev is None or prev.status != "interrupted" or not prev.codegen_job or not gitrepo.available() or not gitrepo.has_repo(pkg):
        return
    try:
        job = jobs.load(pkg, prev.codegen_job)
        before = getattr(job.result, "commit_before", None)
        if not before or job.workdir is not None:  # a worktree claim: its worktree, and its partial work, are gone
            return
        paths = claim_files(pkg, item.claim)
        if rec.prepare_claim == item.claim and (f := scripts.prepare_file(pkg)):
            paths.append(f)
        gitrepo.restore(pkg, before, paths)
    except Exception:  # the restart goes on with the files as they are
        log.exception("batch %s: restoring claim %s's files failed", rec.id, item.claim)
