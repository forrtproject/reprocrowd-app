"""Where a package stands, for the list of saved reproductions: its last run, the recorded comparison and verdict, the
report and the latest Zenodo deposit. Only what is on disk is reported; a fact that isn't recorded stays None, and a
file that can't be read counts as not recorded rather than failing the listing."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, Field

from . import jobs
from .package import Package
from .schemas.comparison import MATCHING
from .schemas.jobs import JobStatus
from .schemas.original_code import PackageStatus, PackageVerdict
from .verdict import headline

log = logging.getLogger(__name__)


class LastRun(BaseModel):
    status: JobStatus
    at: datetime = Field(description="when the run ended, or when it started if it is still running or recorded no end")


class ComparedCounts(BaseModel):
    matched: int = Field(ge=0, description="targets that match at the reported precision, exactly or as a rounding match (partial results not counted)")
    total: int = Field(ge=0, description="targets compared")


class LatestDeposit(BaseModel):
    status: Literal["draft", "published"]
    sandbox: bool


class PackageActivity(BaseModel):
    created_at: datetime
    last_run: LastRun | None = Field(default=None, description="the latest readable run job; None if there is none (see runs_unreadable)")
    runs_unreadable: bool = Field(default=False, description="some job records couldn't be read, so a later run may be missing from last_run")
    compared: ComparedCounts | None = Field(default=None, description="from the recorded comparison.json; None without one")
    verdict: PackageStatus | None = Field(default=None, description="original-code packages: package_status of the recorded verdict.json, as of the last report")
    verdict_headline: str | None = None
    report_at: datetime | None = Field(default=None, description="when the report's results were recorded (comparison.json or verdict.json, "
                                       "written with it; report.html alone is rewritten when opt-in sections change); None without a report")
    deposit: LatestDeposit | None = Field(default=None, description="the most significant live Zenodo deposit: published on zenodo.org, else a zenodo.org draft, "
                                          "else the latest on the sandbox (published or draft)")


def _recorded(m, path: str):
    return next((r for r in m.resources if r.path == path), None)


def activity(pkg: Package) -> PackageActivity:
    m = pkg.load()
    out = PackageActivity(created_at=m.reprocrowd.created_at)
    runs = []
    for f in sorted(pkg.path("jobs").glob("job-*.json")) if pkg.path("jobs").is_dir() else []:
        try:
            job = jobs.load(pkg, f.stem)
        except Exception:  # one unreadable record doesn't hide the others, but the last run may be unknown
            log.warning("could not read %s", f, exc_info=True)
            out.runs_unreadable = True
            continue
        if job.type == "run":
            runs.append(job)
    if runs:
        run = max(runs, key=lambda j: j.created_at)
        out.last_run = LastRun(status=run.status, at=run.finished_at or run.created_at)
    if comparison := _recorded(m, "comparison.json"):
        try:
            data = pkg.read_json("comparison.json")
            # Figures aren't compared numerically, whatever their status; the report leaves them out of its count as well.
            if not isinstance(data["rows"], list):
                raise TypeError("rows is not a list")
            rows = [r for r in data["rows"] if r.get("type") != "figure"]
            out.compared = ComparedCounts(matched=sum(r.get("status") in MATCHING for r in rows), total=len(rows))
        except Exception:  # without readable rows, the counts are unknown
            log.warning("could not read comparison.json of %s", pkg.root, exc_info=True)
    if verdict_rec := _recorded(m, "verdict.json"):
        try:
            recorded = pkg.read_json("verdict.json")
            status = recorded.get("package_status")
            out.verdict = status if status in get_args(PackageStatus) else None
            if recorded.get("policy") == "reprocrowd-verdict/4":
                out.verdict_headline = headline(PackageVerdict.model_validate(recorded))
        except Exception:
            log.warning("could not read verdict.json of %s", pkg.root, exc_info=True)
    if (report := _recorded(m, "report.html")) and pkg.path("report.html").is_file():
        times = [getattr(x.reprocrowd, "added_at", None) for x in (report, comparison, verdict_rec) if x]
        out.report_at = min((t for t in times if t), default=None)
    live = [d for d in m.reprocrowd.deposits if d.status in ("draft", "published")]
    # A record on zenodo.org outranks anything on the sandbox (a test instance), and a published one a draft.
    rank = {(False, "published"): 3, (False, "draft"): 2, (True, "published"): 1, (True, "draft"): 1}
    if live:
        best = max(reversed(live), key=lambda d: rank[(d.sandbox, d.status)])  # ties: the latest
        out.deposit = LatestDeposit(status=best.status, sandbox=best.sandbox)  # type: ignore[arg-type]
    return out
