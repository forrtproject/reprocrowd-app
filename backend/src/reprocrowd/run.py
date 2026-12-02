"""Running the master script (a job) and comparing its results with the targets.

The command is the template's own (template.toml), run with bash in the package folder; callers can't
supply one. outputs/results.json is removed first, so a failed run never leaves stale results behind (the
previous file stays in git history). After the run, new outputs are registered, results.json is checked,
and everything is committed.

A claim-scoped run (claims mode) runs prepare and one claim only: the runner reads REPROCROWD_CLAIM and merges that
claim's rows into the existing results.json, keeping every other row. results.json is not removed first; instead, if
the job fails or leaves a row of the claim's evidence out, the claim's rows are removed from it afterwards.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from . import claims, files, gitrepo, jobs
from .compare import check_output, compare
from .config import settings
from .errors import conflict
from .package import Package, atomic_write
from .schemas.comparison import Comparison, CompareSettings
from .schemas.curation import Target
from .schemas.exports import ResultsSchema
from .schemas.jobs import Job, RunResult
from .scripts import current_template, refresh_runner

RESULTS = "outputs/results.json"


def frozen_targets(pkg: Package) -> list[Target]:
    """The targets the code was written against (results_schema.json from the script step)."""
    if not pkg.path("results_schema.json").exists():
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    return ResultsSchema.model_validate(pkg.read_json("results_schema.json")).results


def start(pkg: Package, claim: str | None = None) -> Job:
    """claim: run only this claim (claims mode; it must be among the claims the runner runs) and merge its rows."""
    tpl = current_template(pkg)
    if tpl is None:
        raise conflict("script_missing", "create the master script first (PUT …/script)")
    jobs.ensure_idle(pkg)
    ran = refresh_runner(pkg)  # claims mode: the claims ticked now whose file is implemented; None otherwise
    if claim is not None:
        ran = _scoped(ran, claim)
    targets = frozen_targets(pkg)
    claim_targets = _claim_targets(pkg, claim) if claim is not None else []
    jid = jobs.new_id()
    if claim is None:
        pkg.path(RESULTS).unlink(missing_ok=True)
    use_git = gitrepo.available()
    if use_git:
        files.sync(pkg)
        gitrepo.commit(pkg, f"Before run ({jid})")

    def finish(job: Job) -> RunResult:
        if claim is not None:
            _drop_incomplete_claim(pkg, job, claim_targets)
        files.sync(pkg)
        errors: list[str] = []
        warnings: list[str] = []
        exists = pkg.path(RESULTS).exists()
        if exists:
            try:
                errors, warnings, _ = check_output(pkg.read_json(RESULTS), targets)
            except ValueError as e:
                errors = [f"not valid JSON: {e}"]
        if exists and ran is not None:
            try:
                claims.record_run(pkg, jid, ran)  # claims mode: which claims this run covered, with their results
            except Exception:  # bookkeeping must not break the run
                logging.getLogger(__name__).exception("recording the claims of run %s failed", jid)
        after = gitrepo.commit(pkg, f"Run ({jid}, {job.status}, exit {job.exit_code})") if use_git else None
        return RunResult(command=tpl.command, log=job.stdout, results_file=exists, output_errors=errors, output_warnings=warnings, commit_after=after)

    # REPROCROWD_CLAIM is always set, empty for a full run, so one set in the service's own environment never scopes it
    env = {"PYTHONUNBUFFERED": "1", "REPROCROWD_CLAIM": claim or ""}  # PYTHONUNBUFFERED: live, ordered log lines from Python pipelines
    return jobs.start(pkg, jid=jid, type="run", argv=["bash", "-c", tpl.command], stdin="", timeout_s=settings().run_timeout_s,
                      events_format="text", profile=None, request={"template": tpl.id, "command": tpl.command} | ({"claims": ran} if ran is not None else {}), finish=finish, merge_stderr=True,
                      env=env)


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


def _drop_incomplete_claim(pkg: Package, job: Job, claim_targets: list[str]) -> None:
    """After a claim-scoped run: unless the job succeeded and results.json has a row for each of the claim's targets,
    remove the claim's rows, so it never holds a part of the claim or its rows from before."""
    path = pkg.path(RESULTS)
    if not path.exists():
        return
    try:
        data = pkg.read_json(RESULTS)
        rows = data["results"]
        ids = {r["id"] for r in rows}
    except (ValueError, KeyError, TypeError):
        return  # not a results file: check_output reports it
    if job.status == "succeeded" and set(claim_targets) <= ids:
        return
    data["results"] = [r for r in rows if r["id"] not in set(claim_targets)]
    atomic_write(path, json.dumps(data, indent=1).encode())


def comparison(pkg: Package, st: CompareSettings) -> Comparison:
    targets = frozen_targets(pkg)
    if not pkg.path(RESULTS).exists():
        raise conflict("results_missing", f"{RESULTS} doesn't exist; run the master script first")
    try:
        raw: Any = pkg.read_json(RESULTS)
    except ValueError as e:
        raw = {"error": str(e)}
    return compare(targets, raw, st)
