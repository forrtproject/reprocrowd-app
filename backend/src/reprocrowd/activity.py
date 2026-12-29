"""Package list activity from recorded work and in-service extraction progress.
Unreadable files leave the corresponding facts unknown without breaking the list."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Literal, get_args

from pydantic import BaseModel, Field

from . import history, jobs, versions
from .errors import ApiError
from .package import Package
from .schemas.automation import Status as AutomationStatus
from .schemas.comparison import MATCHING
from .schemas.jobs import JobStatus
from .schemas.original_code import PackageStatus, PackageVerdict
from .schemas.package_provenance import ProvenanceMode
from .verdict import headline

log = logging.getLogger(__name__)
_EVENTS_TAIL_BYTES = 64 * 1024
_AUTOMATION_STATUSES = set(get_args(AutomationStatus))
_PROVENANCE_MODES = set(get_args(ProvenanceMode))


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _read_regular_json(pkg: Package, rel: str) -> dict | None:
    path = pkg.path(rel)
    if versions.regular_stat(pkg.root.resolve(), path) is None:
        return None
    try:
        data = json.loads(path.read_bytes())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _latest_history_event_at(pkg: Package) -> datetime | None:
    path = pkg.path(f"{history.FOLDER}/events.jsonl")
    st = versions.regular_stat(pkg.root.resolve(), path)
    if st is None or st.st_size <= 0:
        return None
    try:
        with path.open("rb") as f:
            start = max(0, st.st_size - _EVENTS_TAIL_BYTES)
            starts_at_boundary = True
            if start:
                f.seek(start - 1)
                starts_at_boundary = f.read(1) == b"\n"
            chunk = f.read()
    except OSError:
        return None
    lines = chunk.splitlines()
    if start and not starts_at_boundary and lines:
        lines = lines[1:]  # skip partial first line when seeking mid-record
    latest: datetime | None = None
    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except Exception:
            continue
        if isinstance(event, dict) and (ts := _parse_dt(event.get("at"))) is not None:
            if latest is None or ts > latest:
                latest = ts
    return latest


class JobActivity(BaseModel):
    status: JobStatus
    at: datetime = Field(description="when the job ended, or when it started if it is still running or recorded no end")
    outdated: bool = Field(default=False, description="it ran with an extraction or AI settings that changed since, so how it ended no longer counts")


class ComparedCounts(BaseModel):
    matched: int = Field(ge=0, description="targets that match at the reported precision, exactly or as a rounding match (partial results not counted)")
    total: int = Field(ge=0, description="targets compared")


class LatestDeposit(BaseModel):
    status: Literal["draft", "published"]
    sandbox: bool


class PackageActivity(BaseModel):
    created_at: datetime
    last_activity_at: datetime = Field(description="latest recorded activity across creation, resources, jobs, automation, deposits, and local history; reading never changes it")
    last_run: JobActivity | None = Field(default=None, description="the latest readable run job; None if there is none (see runs_unreadable)")
    last_job: JobActivity | None = Field(default=None, description="latest job of any type, including setup, code generation and dependency installs")
    extraction_status: AutomationStatus | None = Field(default=None, description="standalone extraction progress or stop status in this service")
    has_target_history: bool = Field(default=False, description="targets have been entered or extraction runs saved, even if later removed")
    runs_unreadable: bool = Field(default=False, description="some job records couldn't be read, so a later run may be missing from last_run")
    compared: ComparedCounts | None = Field(default=None, description="from the recorded comparison.json; None without one")
    verdict: PackageStatus | None = Field(default=None, description="original-code packages: package_status of the recorded verdict.json, as of the last report")
    verdict_headline: str | None = None
    report_at: datetime | None = Field(default=None, description="when the report's results were recorded (comparison.json or verdict.json, "
                                       "written with it; report.html alone is rewritten when opt-in sections change); None without a report")
    deposit: LatestDeposit | None = Field(default=None, description="the most significant live Zenodo deposit: published on zenodo.org, else a zenodo.org draft, "
                                          "else the latest on the sandbox (published or draft)")
    automation_status: AutomationStatus | None = Field(default=None, description="automation status, treating an abandoned pass as interrupted; None when absent or unreadable")
    automation_outdated: bool = Field(default=False, description="the automated workflow ended with an extraction or AI settings that changed since, so how it ended no longer counts")
    outdated: bool = Field(default=False, description="checks: the extraction or AI settings that its results were made with changed since")
    provenance_mode: ProvenanceMode | None = Field(default=None, description="mode recorded in .reprocrowd/history/provenance.json, read-only; None when absent or unreadable")


def _recorded(m, path: str):
    return next((r for r in m.resources if r.path == path), None)


def activity(pkg: Package) -> PackageActivity:
    """Call it without holding the package's lock: whether a check is out of date depends on the extraction package too."""
    from . import papers

    m = pkg.load()
    try:
        outdated = papers.outdated_work(pkg)
    except (ApiError, OSError, ValueError):
        log.warning("could not read whether %s is out of date", pkg.root, exc_info=True)
        outdated = None

    def superseded(status: str | None, at: datetime | None) -> bool:
        return outdated is not None and status != "running" and papers.superseded(pkg, outdated, _utc(at))

    latest = _utc(m.reprocrowd.created_at) or datetime.min.replace(tzinfo=timezone.utc)

    def bump(dt: datetime | None) -> None:
        nonlocal latest
        u = _utc(dt)
        if u is not None and u > latest:
            latest = u

    for r in m.resources:
        bump(getattr(r.reprocrowd, "added_at", None))
    out = PackageActivity(created_at=m.reprocrowd.created_at, last_activity_at=latest, outdated=outdated is not None)
    latest_job = None
    latest_run = None
    for f in sorted(pkg.path("jobs").glob("job-*.json")) if pkg.path("jobs").is_dir() else []:
        try:
            job = jobs.load(pkg, f.stem)
        except Exception:  # one unreadable record doesn't hide the others, but the last run may be unknown
            log.warning("could not read %s", f, exc_info=True)
            out.runs_unreadable = True
            continue
        bump(job.finished_at or job.created_at)
        if latest_job is None or job.created_at > latest_job.created_at:
            latest_job = job
        if job.type == "run" and (latest_run is None or job.created_at > latest_run.created_at):
            latest_run = job
    if latest_job:
        out.last_job = JobActivity(status=latest_job.status, at=latest_job.finished_at or latest_job.created_at,
                                   outdated=superseded(latest_job.status, latest_job.created_at))
    if latest_run:
        out.last_run = JobActivity(status=latest_run.status, at=latest_run.finished_at or latest_run.created_at,
                                   outdated=superseded(latest_run.status, latest_run.created_at))
    # Paper extraction runs outside jobs and may leave no automation record.
    from . import extraction_stage
    if progress := extraction_stage.progress(pkg):
        out.extraction_status = progress[0]
    if targets := _read_regular_json(pkg, "targets.json"):
        # As in extraction_stage.is_fresh, an emptied collection still has history.
        out.has_target_history = any(targets.get(key) for key in ("manual", "llm_runs", "last_item", "last_run"))
    if (auto := _read_regular_json(pkg, "jobs/automation.json")) is not None:
        st = auto.get("status")
        if st == "running":
            from . import automation
            state = automation.status(pkg)
            st = state.status if state else None
        if isinstance(st, str) and st in _AUTOMATION_STATUSES:
            out.automation_status = st  # type: ignore[assignment]
            out.automation_outdated = superseded(st, _parse_dt(auto.get("updated_at")))
        bump(_parse_dt(auto.get("updated_at")))
        bump(_parse_dt(auto.get("started_at")))
    if (prov := _read_regular_json(pkg, f"{history.FOLDER}/provenance.json")) is not None:
        mode = prov.get("mode")
        if isinstance(mode, str) and mode in _PROVENANCE_MODES:
            out.provenance_mode = mode  # type: ignore[assignment]
    bump(_latest_history_event_at(pkg))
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
    for d in m.reprocrowd.deposits:
        bump(d.created_at)
        bump(d.published_at)
    # A record on zenodo.org outranks anything on the sandbox (a test instance), and a published one a draft.
    rank = {(False, "published"): 3, (False, "draft"): 2, (True, "published"): 1, (True, "draft"): 1}
    if live:
        best = max(reversed(live), key=lambda d: rank[(d.sandbox, d.status)])  # ties: the latest
        out.deposit = LatestDeposit(status=best.status, sandbox=best.sandbox)  # type: ignore[arg-type]
    out.last_activity_at = latest
    return out
