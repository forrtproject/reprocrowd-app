"""Running the master script (a job) and comparing its results with the targets.

The command is the template's own (template.toml), run with bash in the package folder; callers can't
supply one. outputs/results.json is removed first, so a failed run never leaves stale results behind (the
previous file stays in git history). After the run, new outputs are registered, results.json is checked,
and everything is committed.

A claim-scoped run (claims mode) runs prepare and one claim only: the runner reads REPROCROWD_CLAIM and merges that
claim's rows into the existing results.json, keeping every other row. Instead of removing results.json first, the claim's
rows are removed from it before the run (so a run that never finishes leaves none of them behind), and again afterwards
if the job failed or left a row of the claim's evidence out.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from . import claimruns, claims, files, gitrepo, jobs
from .compare import check_output, compare
from .config import settings
from .errors import conflict
from .package import Package, atomic_write
from .schemas.comparison import Comparison, CompareSettings
from .schemas.curation import Target
from .schemas.exports import ResultsSchema
from .schemas.jobs import Job, RunResult
from .scripts import Template, current_template, refresh_runner

RESULTS = "outputs/results.json"


def frozen_targets(pkg: Package) -> list[Target]:
    """The targets the code was written against (results_schema.json from the script step)."""
    if not pkg.path("results_schema.json").exists():
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    return ResultsSchema.model_validate(pkg.read_json("results_schema.json")).results


def start(pkg: Package, claim: str | None = None, claim_run: str | None = None, work: Package | None = None,
          on_end: Callable[[Job], None] | None = None) -> Job:
    """claim: run only this claim (claims mode; it must be among the claims the runner runs) and merge its rows.
    claim_run: the claim run (claimruns) this job is a step of; it moves to stage run, and the job's end updates it.
    work: a working copy (worktree) of pkg to run in; files, git and results.json are the copy's, the job and claim run stay on pkg.
    on_end: called once the job has ended completely, its claim run updated and the working copy free (the batch scheduler's wake-up)."""
    if claim_run is not None:
        claimruns.check(pkg, claim_run, claim)
    wp = work or pkg
    tpl = current_template(wp)
    if tpl is None:
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    jobs.ensure_idle(pkg, work)
    ran = refresh_runner(wp)  # claims mode: the claims ticked now whose file is implemented; None otherwise
    if claim is not None:
        ran = _scoped(ran, claim)
    targets = frozen_targets(wp)
    claim_targets = _claim_targets(wp, claim) if claim is not None else []
    jid = jobs.new_id()
    with claimruns.starting(pkg, claim_run, claim, "run", jid):
        return _start(pkg, jid, tpl, ran, targets, claim, claim_targets, claim_run, work, on_end)


def _start(pkg: Package, jid: str, tpl: Template, ran: list[str] | None, targets: list[Target], claim: str | None,
           claim_targets: list[str], claim_run: str | None, work: Package | None = None,
           on_end: Callable[[Job], None] | None = None) -> Job:
    wp = work or pkg  # where files and git are; pkg keeps the job and claim run records
    if claim is None:
        wp.path(RESULTS).unlink(missing_ok=True)
    else:
        _strip_rows(wp, claim_targets)  # the claim's old rows never outlive a run that doesn't finish
    use_git = gitrepo.available()
    before = None
    if use_git:
        files.sync(wp)
        before = gitrepo.commit(wp, f"Before run ({jid})") or gitrepo.head(wp)

    def finish(job: Job) -> RunResult:
        if claim is not None:
            _drop_incomplete_claim(wp, job, claim_targets)
        files.sync(wp)
        errors: list[str] = []
        warnings: list[str] = []
        exists = wp.path(RESULTS).exists()
        if exists:
            try:
                errors, warnings, _ = check_output(wp.read_json(RESULTS), targets)
            except ValueError as e:
                errors = [f"not valid JSON: {e}"]
        if exists and ran is not None:
            try:
                claims.record_run(wp, jid, ran)  # claims mode: which claims this run covered, with their results
            except Exception:  # bookkeeping must not break the run
                logging.getLogger(__name__).exception("recording the claims of run %s failed", jid)
        after = gitrepo.commit(wp, f"Run ({jid}, {job.status}, exit {job.exit_code})") if use_git else None
        return RunResult(command=tpl.command, log=job.stdout, results_file=exists, output_errors=errors, output_warnings=warnings, commit_after=after)

    def record(job: Job, result: RunResult | None) -> None:
        loaded = _rows(wp)
        missing = [t for t in claim_targets if loaded is None or t not in {r["id"] for r in loaded[1]}]
        commit = (result.commit_after if result else None) or before
        claimruns.run_finished(pkg, claim_run, job, rows_present=not missing, missing=missing, commit=commit,
                               reason=_last_line(pkg, job) if job.status == "failed" else None)

    # REPROCROWD_CLAIM is always set, empty for a full run, so one set in the service's own environment never scopes it
    env = {"PYTHONUNBUFFERED": "1", "REPROCROWD_CLAIM": claim or ""}  # PYTHONUNBUFFERED: live, ordered log lines from Python pipelines
    return jobs.start(pkg, jid=jid, type="run", argv=["bash", "-c", tpl.command], stdin="", timeout_s=settings().run_timeout_s,
                      events_format="text", profile=None, work=work, request={"template": tpl.id, "command": tpl.command} | ({"claims": ran} if ran is not None else {}), finish=claimruns.hooked(claim_run, finish, record), on_exit=on_end, merge_stderr=True,
                      env=env)


def _last_line(pkg: Package, job: Job) -> str | None:
    """The last line of the job's log (the runner of one claim ends a failed run with what failed), cut short."""
    try:
        with open(pkg.path(job.stdout), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            lines = [ln.strip() for ln in f.read().decode(errors="replace").splitlines() if ln.strip()]
    except OSError:
        return None
    return lines[-1][:500] if lines else None


def _scoped(ran: list[str] | None, claim: str) -> list[str]:
    """The claims a run of `claim` covers: [claim], when the runner runs it."""
    if ran is None or claim not in ran:
        raise conflict("claim_not_runnable", f"claim {claim} is not run by the master script: tick it and implement its file"
                       if ran is not None else "the master script has no claims mode", {"claim": claim})
    return [claim]


def _claim_targets(pkg: Package, claim: str) -> list[str]:
    """The claim's evidence targets that the runner computes (enabled ones), as in the runner's RUN table."""
    scope = claims.claim_scope(pkg)
    c = next((c for c in scope.claims if c.id == claim), None) if scope else None
    return [t for t in claims.evidence(c) if t in scope.targets] if c is not None and scope is not None else []


def _rows(pkg: Package) -> tuple[dict, list[dict]] | None:
    """results.json and its well-formed rows (objects with a string id); None when it is missing or not a results file."""
    if not pkg.path(RESULTS).exists():
        return None
    try:
        data = pkg.read_json(RESULTS)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None  # not a results file: check_output reports it
    return data, [r for r in data["results"] if isinstance(r, dict) and isinstance(r.get("id"), str)]


def _strip_rows(pkg: Package, target_ids: list[str], loaded: tuple[dict, list[dict]] | None = None) -> None:
    """Remove the rows of these targets from results.json (malformed rows go too, as the runner drops them)."""
    loaded = loaded or _rows(pkg)
    if loaded is None:
        return
    data, rows = loaded
    drop = set(target_ids)
    data["results"] = [r for r in rows if r["id"] not in drop]
    atomic_write(pkg.path(RESULTS), json.dumps(data, indent=1).encode())


def _drop_incomplete_claim(pkg: Package, job: Job, claim_targets: list[str]) -> None:
    """After a claim-scoped run: unless the job succeeded and results.json has a row for each of the claim's targets,
    remove the claim's rows, so it never holds a part of the claim."""
    loaded = _rows(pkg)
    if loaded is None:
        return
    if job.status == "succeeded" and set(claim_targets) <= {r["id"] for r in loaded[1]}:
        return
    _strip_rows(pkg, claim_targets, loaded)


def comparison(pkg: Package, st: CompareSettings) -> Comparison:
    targets = frozen_targets(pkg)
    if not pkg.path(RESULTS).exists():
        raise conflict("results_missing", f"{RESULTS} doesn't exist; run the master script first")
    try:
        raw: Any = pkg.read_json(RESULTS)
    except ValueError as e:
        raw = {"error": str(e)}
    return compare(targets, raw, st)
