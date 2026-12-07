"""Applying a claim that ran in a worktree (a parallel batch, see scheduler.py) to the package.

Under the package lock (``pkg.locked()``, one per package folder), so two finishing claims never interleave:

1. The coding agent's changes (its codegen job's ``changed_files``, in the worktree) must be within the claim's allowed
   set: its claim file, the preparation file on the prepare run, anything under outputs/ (an agent that runs its code
   changes them; they reach the package only through step 3), the bookkeeping the jobs redo (``ALWAYS``) and what an R
   session leaves at the root (``R_SESSION``: Rplots.pdf, .RData, .Rhistory; never copied). Anything
   else fails the claim ("changed files outside its claim: …") and nothing of it is applied: a claim is never graded on
   code that doesn't reach the package.
2. The claim file (and the preparation file on the prepare run) is copied into the package; one the worktree doesn't
   have leaves the package only when the worktree's commits deleted it (never because a checkout was cut short).
3. The claim's rows are merged into the package's outputs/results.json by Phase 1's rules: the claim's targets only, all
   of them or none (the worktree's run already dropped an incomplete claim's rows). Every file under outputs/ that the
   claim's run added or changed in the worktree (its run job's commit against the one before it) is copied over the
   package's copy: outputs/ is tracked, so the worktree starts with the claim's old figure, which a re-run must replace.
   Other new files under the worktree's outputs/ that the package doesn't have (one the agent wrote) are copied too. A failed claim gets none of this, except that its old rows
   leave the package's results.json when its run ran (as a failed run in the package itself leaves none of them).
4. The bookkeeping is redone in the package, not copied: files.sync, mark_revised when its codegen succeeded, the
   claims.json ``ran`` record of its run.
5. Only those paths are committed ("Claim C3 (claim run <id>)"), never ``git add -A``; the record's commit becomes it.
6. The worktree is removed.

If a step from 2 on raises, every path the apply touched is put back as HEAD has it (new files it added are removed),
so no half-applied claim is left for the next commit to sweep in; then the error is raised.

A claim that was stopped or interrupted is not applied; its worktree is removed.
"""
from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass, field

from . import claimruns, claims, files, gitrepo, jobs, run, scripts, worktrees
from .package import Package, atomic_write
from .schemas.claims import ClaimRun

log = logging.getLogger("reprocrowd.apply")
ALWAYS = ("datapackage.json", "claims.json", "results_schema.json")  # bookkeeping the jobs rewrite in the worktree
OUTSIDE = "changed files outside its claim: {paths}"
# What R leaves at the root of the folder it runs in (an agent that runs its code and plots): not the claim's work, never
# copied to the package. Serial mode commits them with the claim, so failing a worktree claim over them would make the
# two modes disagree. Ignored here rather than added to gitrepo.GITIGNORE, which reaches only packages made from now on.
R_SESSION = ("Rplots.pdf", ".RData", ".Rhistory")
OUTPUTS = "outputs/"
BOOKKEEPING = ["datapackage.json", "claims.json", OUTPUTS]  # committed with the claim's files


@dataclass
class ApplyResult:
    applied: bool  # the claim's files reached the package (and were committed)
    commit: str | None = None  # the package's commit of the claim
    outside: list[str] = field(default_factory=list)  # the changes outside its claim that failed it


def _claim_paths(pkg: Package, wt: Package, claim: str, prepare: bool) -> list[str]:
    paths = list(dict.fromkeys(claims.claim_files(pkg, claim) + claims.claim_files(wt, claim)))
    if prepare and (f := scripts.prepare_file(pkg)):
        paths.append(f)
    return paths


def outside(pkg: Package, wt: Package, rec: ClaimRun, prepare: bool) -> list[str]:
    """The files the claim's coding agent changed in the worktree outside its allowed set (none without a codegen job)."""
    if not rec.codegen_job:
        return []
    changed = getattr(jobs.load(pkg, rec.codegen_job).result, "changed_files", None) or []
    ok = set(_claim_paths(pkg, wt, rec.claim, prepare)) | set(ALWAYS) | set(R_SESSION)
    return sorted(p for p in changed if p not in ok and not p.startswith(OUTPUTS))


def apply_claim(pkg: Package, wt: Package, rec: ClaimRun, prepare: bool) -> ApplyResult:
    """Apply the claim run `rec`, which ran in the worktree `wt` (named after the record), to the package; the worktree is
    removed whatever happens."""
    with pkg.locked():
        try:
            return _apply(pkg, wt, claimruns.load(pkg, rec.id), prepare)
        finally:
            worktrees.remove(pkg, rec.id)


def _apply(pkg: Package, wt: Package, rec: ClaimRun, prepare: bool) -> ApplyResult:
    if rec.status not in ("succeeded", "failed"):
        return ApplyResult(applied=False)  # stopped or interrupted: discarded
    bad = outside(pkg, wt, rec, prepare)
    if bad:
        claimruns.reject(pkg, rec.id, OUTSIDE.format(paths=", ".join(bad)))
        return ApplyResult(applied=False, outside=bad)
    paths = _claim_paths(pkg, wt, rec.claim, prepare)
    before = _files(pkg, paths)
    try:
        return _write(pkg, wt, rec, paths)
    except BaseException:
        _rollback(pkg, paths, before)
        raise


def _files(pkg: Package, paths: list[str]) -> set[str]:
    """The files among `paths` and under outputs/ and the bookkeeping that exist now."""
    out = {rel for rel in paths + BOOKKEEPING[:2] if pkg.path(rel).is_file()}
    d = pkg.path("outputs")
    return out | ({p.relative_to(pkg.root).as_posix() for p in d.rglob("*") if p.is_file()} if d.is_dir() else set())


def _rollback(pkg: Package, paths: list[str], before: set[str]) -> None:
    """Put the paths an apply touches back as HEAD has them (index too) and remove the files it added."""
    touched = paths + BOOKKEEPING
    try:
        gitrepo.reset_paths(pkg, touched)
        for rel in _files(pkg, paths) - before:
            pkg.path(rel).unlink(missing_ok=True)
    except Exception:  # the original error matters more
        log.exception("rolling back a failed apply in %s failed", pkg.root)


def _write(pkg: Package, wt: Package, rec: ClaimRun, paths: list[str]) -> ApplyResult:
    deleted = _deleted(pkg, wt, paths)
    for rel in paths:  # the worktree's version, as the agent left it
        src, dst = wt.path(rel), pkg.path(rel)
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        elif rel in deleted and dst.exists():  # a file merely missing from the worktree (a checkout cut short) stays
            dst.unlink()
    if rec.run_job:
        _merge_rows(pkg, wt, rec.claim, rec.status == "succeeded")
    if rec.status == "succeeded":
        _copy_run_outputs(pkg, wt, rec)
        _copy_new_outputs(pkg, wt)
    files.sync(pkg)
    codegen_ok = rec.codegen_job and jobs.load(pkg, rec.codegen_job).status == "succeeded"
    tpl = scripts.current_template(pkg)
    if codegen_ok and tpl is not None:
        scripts.mark_revised(pkg, scripts.outdated_claims(pkg, tpl, rec.claim))
    if rec.run_job and pkg.path(run.RESULTS).exists():
        try:
            claims.record_run(pkg, rec.run_job, [rec.claim])
        except Exception:  # bookkeeping must not keep the claim's files out of the package
            log.exception("recording claim %s of claim run %s failed", rec.claim, rec.id)
    commit = gitrepo.commit_paths(pkg, f"Claim {rec.claim} (claim run {rec.id})",
                                  paths + BOOKKEEPING) or gitrepo.head(pkg)
    claimruns.applied(pkg, rec.id, commit)
    return ApplyResult(applied=True, commit=commit)


def _deleted(pkg: Package, wt: Package, paths: list[str]) -> set[str]:
    """Those of `paths` that the worktree's own commits deleted: present where the worktree started (its HEAD's merge
    base with the package's) and gone from its HEAD."""
    ours, theirs = gitrepo.full_head(pkg), gitrepo.full_head(wt)
    base = gitrepo.merge_base(wt, theirs, ours) if ours and theirs else None
    if base is None or not paths:
        return set()
    return {rel for status, rel in gitrepo.changes(wt, base, theirs, paths) if status == "D"}


def _merge_rows(pkg: Package, wt: Package, claim: str, succeeded: bool) -> None:
    """The package's results.json gets the claim's rows from the worktree's (all of the claim's targets or none of them);
    every other row stays as the package has it."""
    targets = run._claim_targets(pkg, claim)
    theirs = run._rows(wt)
    rows = {r["id"]: r for r in theirs[1]} if theirs is not None and succeeded else {}
    new = [rows[t] for t in targets if t in rows] if targets and all(t in rows for t in targets) else []
    ours = run._rows(pkg)
    if ours is None:
        if not new:
            return
        data = dict(theirs[0])  # the worktree's file, with only this claim's rows
        data["results"] = new
    else:
        data, kept = ours
        drop = set(targets)
        data["results"] = [r for r in kept if r["id"] not in drop] + new
    atomic_write(pkg.path(run.RESULTS), json.dumps(data, indent=1).encode())


def _copy_run_outputs(pkg: Package, wt: Package, rec: ClaimRun) -> None:
    """The files under outputs/ that the claim's run job added or changed in the worktree, over the package's copies
    (results.json excepted: its rows are merged). The run's commit_after follows the commit made just before it ran
    ("Before run"), so the two are that commit and its parent."""
    result = jobs.load(pkg, rec.run_job).result if rec.run_job else None
    after = getattr(result, "commit_after", None)
    if not after:
        return  # the run changed nothing (or ran without git)
    for status, rel in gitrepo.changes(wt, f"{after}^", after, [OUTPUTS]):
        src = wt.path(rel)
        if status not in ("A", "M") or rel == run.RESULTS or not src.is_file() or src.is_symlink():
            continue
        dst = pkg.path(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def _copy_new_outputs(pkg: Package, wt: Package) -> None:
    """Files under the worktree's outputs/ that the package doesn't have (a figure the claim produced, …)."""
    src = wt.path("outputs")
    if not src.is_dir():
        return
    for p in src.rglob("*"):
        rel = p.relative_to(wt.root).as_posix()
        if not p.is_file() or p.is_symlink() or any(part.startswith(".") for part in rel.split("/")):
            continue
        dst = pkg.path(rel)
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dst)
