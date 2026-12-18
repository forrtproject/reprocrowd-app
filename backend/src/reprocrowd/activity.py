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
from .schemas.jobs import JobStatus
from .schemas.original_code import PackageStatus

log = logging.getLogger(__name__)


class LastRun(BaseModel):
    status: JobStatus
    at: datetime = Field(description="when the run ended, or when it started if it is still running or recorded no end")


class ComparedCounts(BaseModel):
    matched: int = Field(ge=0, description="targets that match at the reported precision (exploratory tolerance not counted)")
    total: int = Field(ge=0, description="targets compared")


class LatestDeposit(BaseModel):
    status: Literal["draft", "published"]
    sandbox: bool


class PackageActivity(BaseModel):
    created_at: datetime
    last_run: LastRun | None = Field(default=None, description="the latest run job; None if the package was never run through ReproCrowd")
    compared: ComparedCounts | None = Field(default=None, description="from the recorded comparison.json; None without one")
    verdict: PackageStatus | None = Field(default=None, description="original-code packages: package_status of the recorded verdict.json, as of the last report")
    report_at: datetime | None = Field(default=None, description="when report.html was last written; None without a report")
    deposit: LatestDeposit | None = Field(default=None, description="the most significant live Zenodo deposit: published on zenodo.org, else a zenodo.org draft, "
                                          "else the latest on the sandbox (published or draft)")


def _recorded(m, path: str):
    return next((r for r in m.resources if r.path == path), None)


def activity(pkg: Package) -> PackageActivity:
    m = pkg.load()
    out = PackageActivity(created_at=m.reprocrowd.created_at)
    try:
        run = next((j for j in reversed(jobs.list_jobs(pkg)) if j.type == "run"), None)
        if run:
            out.last_run = LastRun(status=run.status, at=run.finished_at or run.created_at)
    except Exception:  # an unreadable job record: the run is unknown, not the listing broken
        log.warning("could not read the jobs of %s", pkg.root, exc_info=True)
    if _recorded(m, "comparison.json"):
        try:
            s = pkg.read_json("comparison.json")["summary"]  # without one, the counts are unknown
            # Figures aren't compared numerically; the report leaves them out of its count as well.
            out.compared = ComparedCounts(matched=int(s.get("match", 0)), total=sum(int(v) for k, v in s.items() if k != "figure"))
        except Exception:
            log.warning("could not read comparison.json of %s", pkg.root, exc_info=True)
    if _recorded(m, "verdict.json"):
        try:
            status = pkg.read_json("verdict.json").get("package_status")
            out.verdict = status if status in get_args(PackageStatus) else None
        except Exception:
            log.warning("could not read verdict.json of %s", pkg.root, exc_info=True)
    if (report := _recorded(m, "report.html")) and pkg.path("report.html").is_file():
        out.report_at = report.reprocrowd.added_at  # written again with every regeneration
    live = [d for d in m.reprocrowd.deposits if d.status in ("draft", "published")]
    # A record on zenodo.org outranks anything on the sandbox (a test instance), and a published one a draft.
    rank = {(False, "published"): 3, (False, "draft"): 2, (True, "published"): 1, (True, "draft"): 1}
    if live:
        best = max(reversed(live), key=lambda d: rank[(d.sandbox, d.status)])  # ties: the latest
        out.deposit = LatestDeposit(status=best.status, sandbox=best.sandbox)  # type: ignore[arg-type]
    return out
