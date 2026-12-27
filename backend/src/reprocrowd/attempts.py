"""Track B attempts (attempts.json, policy reprocrowd-attempts/1): the blinded first attempt and informed revisions.

- The **first attempt** is every coding-agent job and run before the comparison with the paper is revealed. Revealing it
  (``GET …/comparison``, the report, or opening a revision) freezes the attempt: its runs, code, inputs, plan, targets and
  per-target outcome. A failed or incomplete attempt is frozen as it stands.
- After that, each run whose launch snapshot (code, used inputs, plan, targets) differs from the attempt before is an
  **informed revision**. A run of an unchanged snapshot is a **repeat run** of the same attempt, so a determinism check never
  counts as a second attempt. A person can record a revision's rationale, with the basis of each change.
- The record is advisory provenance: it never changes ``comparison.json``, verdicts or scoring.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import shutil
from pathlib import Path
from typing import Literal

from . import jobs
from .errors import ApiError, conflict, invalid
from .package import Package
from .schemas.attempts import (BLINDING_LABELS, BLINDING_ORDER, AgentJob, Attempt, AttemptBrief, AttemptOutcome, AttemptRun,
                               AttemptsFile, AttemptsSummary, Blinding, RevisionChange, TargetChange)
from .schemas.common import now
from .schemas.jobs import RunResult
from .schemas.comparison import MATCHING
from .schemas.manifest import OtherMeta

FILE = "attempts.json"
CORRECTION = "jobs/blind/correction.txt"  # its digest in blinding.provided identifies the pre-reveal correction
COPIES = "jobs/attempts"  # local copies of each attempt's code, for the next attempt's diff
DIFF_LIMIT = 200_000
RESULTS = "outputs/results.json"


def applies(pkg: Package) -> bool:
    return pkg.load().reprocrowd.track != "original_code"


def load(pkg: Package) -> AttemptsFile | None:
    if not pkg.load().get("attempts") or not pkg.path(FILE).is_file():
        return None
    return AttemptsFile.model_validate(pkg.read_json(FILE))


def _save(pkg: Package, f: AttemptsFile) -> None:
    for a in f.attempts:
        a.blinding_status = _blinding_status(a, f)
    with pkg.edit() as m:
        pkg.write_json(m, "attempts", FILE, f, schema="attempts", meta=OtherMeta(kind="export", added_at=now()))


def _shown_before(pkg: Package) -> bool:
    """A comparison was written before this record began (a package reported with an older version)."""
    return any(pkg.path(p).exists() for p in ("comparison.json", "report.html"))


def _new_file(pkg: Package, ignore: str | None = None) -> AttemptsFile:
    """``recorded_from_start``: no code generation or run (other than ``ignore``, the job being recorded) and no comparison
    written before this record began. After such a comparison the first attempt is already over: it starts frozen, unrecorded."""
    prior = [j for j in jobs.list_jobs(pkg) if j.type in ("codegen", "run") and j.id != ignore]
    shown = _shown_before(pkg)
    f = AttemptsFile(recorded_from_start=not prior and not shown)
    if shown:
        first = _attempt(f, "first")
        first.frozen, first.frozen_at = True, now()
    return f


def _agent_jobs(a: Attempt) -> list[AgentJob]:
    """The agent jobs that started (one that failed to start never touched the code)."""
    return [j for j in a.agent_jobs if j.status != "not_started"]


def is_correction(job: AgentJob) -> bool:
    return any(f.path == CORRECTION for f in job.blinding.provided)


def _blinding_status(a: Attempt, f: AttemptsFile) -> str:
    if a.kind == "revision":
        return "not_blinded"
    started = _agent_jobs(a)
    if not f.recorded_from_start or not started:
        return "not_recorded"
    return min((j.blinding.status for j in started), key=BLINDING_ORDER.index)


def _attempt(f: AttemptsFile, kind: Literal["first", "revision"]) -> Attempt:
    a = Attempt(number=len(f.attempts) + 1, kind=kind, opened_at=now(), blinding_status="not_recorded" if kind == "first" else "not_blinded")
    if f.attempts and kind == "revision":
        prev = f.attempts[-1]
        if not prev.frozen:
            prev.frozen, prev.frozen_at = True, now()
    f.attempts.append(a)
    return a


def stage(pkg: Package) -> Literal["first", "revision"]:
    f = load(pkg)
    if f is None:
        return "revision" if _shown_before(pkg) else "first"
    return "revision" if f.attempts and f.attempts[0].frozen else "first"


def _joining(f: AttemptsFile) -> Attempt:
    """The attempt new agent work joins."""
    if not f.attempts:
        return _attempt(f, "first")
    if not f.attempts[0].frozen:
        return f.attempts[0]
    last = f.attempts[-1]
    if last.kind == "revision" and not last.runs:
        return last
    return _attempt(f, "revision")


def scripts(snapshot: dict[str, str]) -> dict[str, str]:
    return {p: h for p, h in snapshot.items() if p not in ("results_schema.json", "analysis_plan.json") and not p.startswith("inputs/")}


#: Files whose changes the shareable diff shows: analysis code only, never notes, data or the local agent prompt.
_CODE_SUFFIXES = {".py", ".r", ".rmd", ".qmd", ".smk", ".jl", ".do", ".ado", ".sh", ".m", ".sas", ".sql", ".stan"}
_CODE_NAMES = {"Snakefile", "Makefile"}


def _diffable(rel: str) -> bool:
    p = Path(rel)
    return not rel.startswith(("jobs/", "outputs/")) and (p.suffix.lower() in _CODE_SUFFIXES or p.name in _CODE_NAMES)


def snapshot_sha256(snapshot: dict[str, str]) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


# ---------- recording ----------


def record_agent_start(pkg: Package, job: str, *, allow_exec: bool, blinding: Blinding) -> None:
    with pkg.locked():
        f = load(pkg) or _new_file(pkg)
        a = _joining(f)
        if a.kind == "revision" and blinding.status != "not_blinded":
            blinding = Blinding(status="not_blinded", file_mask=blinding.file_mask, planner_saw_results=blinding.planner_saw_results,
                                summary="An informed revision: the comparison had been revealed.")
        a.agent_jobs.append(AgentJob(job=job, started_at=now(), allow_exec=allow_exec, blinding=blinding))
        _save(pkg, f)


def record_revision(pkg: Package, agent: AgentJob, rationale: str, changes: list[RevisionChange]) -> None:
    """Record the finished editor and its validated rationale together. Rejected proposals stay local jobs."""
    with pkg.locked():
        f = load(pkg) or _new_file(pkg)
        a = _joining(f)
        a.agent_jobs.append(agent)
        a.rationale, a.changes, a.rationale_recorded_at = rationale, changes, now()
        _save(pkg, f)


def record_agent_end(pkg: Package, job: str, status: str) -> None:
    from . import evidence

    with pkg.locked():
        f = load(pkg)
        if f is None:
            return
        for a in f.attempts:
            for j in a.agent_jobs:
                if j.job == job:
                    j.status, j.scripts_after = status, scripts(evidence.snapshot(pkg))
                    _save(pkg, f)
                    return


def run_status(job_status: str, result: RunResult) -> str:
    if job_status != "succeeded":
        return "run_failed"
    if result.output_errors or not result.results_file or (result.determinism and result.determinism.invalid_runs):
        return "outputs_invalid"
    return "succeeded"


def record_run(pkg: Package, job, result) -> None:
    """Called when a Track B run ends (before its commit): a run of the open first attempt, a repeat run, or a new revision."""
    snap = result.snapshot or {}
    sha = snapshot_sha256(snap)
    status = run_status(job.status, result)
    run = AttemptRun(job=job.id, status=status, runs=result.runs, snapshot_sha256=sha, results_sha256=result.results_sha256)
    with pkg.locked():
        f = load(pkg) or _new_file(pkg, ignore=job.id)
        if not f.attempts or not f.attempts[0].frozen:
            a = f.attempts[0] if f.attempts else _attempt(f, "first")
            _keep_copy(pkg, a.number, snap)  # the first attempt's code as this run used it
        else:
            last = f.attempts[-1]
            if last.kind == "first":  # frozen: only its frozen code repeats it, not a draft it ran before the freeze
                same = bool(last.outcome and last.outcome.snapshot) and snapshot_sha256(last.outcome.snapshot) == sha
            else:
                same = any(r.snapshot_sha256 == sha for r in last.runs)
            a = last if same or (last.kind == "revision" and not last.runs) else _attempt(f, "revision")
        run.repeat = any(r.snapshot_sha256 == sha for r in a.runs)
        a.runs.append(run)
        # A revision's outcome is its run's; a repeat run replaces it when the earlier one gave no results (a missing package
        # installed since, say).
        if a.kind == "revision" and (not run.repeat or a.outcome is None or a.outcome.run_status != "succeeded"):
            a.outcome = _outcome(pkg, f, a, "run", run, snap)
        _save(pkg, f)


def _latest_run(a: Attempt) -> AttemptRun | None:
    return a.runs[-1] if a.runs else None


def _run_snapshot(pkg: Package, run: AttemptRun | None) -> dict[str, str]:
    if run is None:
        return {}
    try:
        res = jobs.load(pkg, run.job).result
    except ApiError:
        return {}
    return dict(getattr(res, "snapshot", None) or {})


def _outcome(pkg: Package, f: AttemptsFile, a: Attempt, reason: str, run: AttemptRun | None, snap: dict[str, str] | None = None) -> AttemptOutcome:
    from . import evidence
    from .compare import compare
    from .run import frozen_targets, load_plan
    from .schemas.comparison import CompareSettings

    snap = snap if snap is not None else _run_snapshot(pkg, run)
    try:
        targets = frozen_targets(pkg)
    except ApiError:
        targets = []
    statuses: dict[str, str] = {}
    results = evidence.digest(pkg, RESULTS)
    if run is not None and run.status == "succeeded" and results is not None and results == run.results_sha256:
        try:
            cmp = compare(targets, pkg.read_json(RESULTS), CompareSettings(), root=pkg.root, plan=load_plan(pkg))
            statuses = {r.target: r.status for r in cmp.rows}
        except ValueError:
            statuses = {}
    numeric = [t.id for t in targets if t.type != "figure"]
    diff, truncated = _diff(pkg, f, a, snap)
    return AttemptOutcome(
        recorded_at=now(), reason=reason, run_status=run.status if run else "no_run", run_job=run.job if run else None,
        snapshot=snap, targets=[t.id for t in targets], results_schema_sha256=evidence.digest(pkg, "results_schema.json"),
        results_sha256=results if statuses else None, statuses=statuses,
        matched=sum(statuses.get(t) in MATCHING for t in numeric), total=len(numeric), script_diff=diff, script_diff_truncated=truncated)


def _code_text(pkg: Package, rel: str) -> list[str]:
    from .publication_archive import _SOURCE_COMMENT

    p = pkg.path(rel)
    try:
        return _SOURCE_COMMENT.sub("", p.read_text(encoding="utf-8")).splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return []


def _keep_copy(pkg: Package, number: int, snap: dict[str, str]) -> None:
    """A local copy (jobs/, never archived) of an attempt's analysis code, generated source comments left out."""
    here = pkg.path(f"{COPIES}/{number}")
    shutil.rmtree(here, ignore_errors=True)
    for rel in scripts(snap):
        if not _diffable(rel):
            continue
        dest = here / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("".join(_code_text(pkg, rel)), encoding="utf-8")


def _diff(pkg: Package, f: AttemptsFile, a: Attempt, snap: dict[str, str]) -> tuple[str | None, bool]:
    """Diff this attempt's analysis code against the previous attempt's copy. The first attempt's copy is the one its latest run
    kept (the code on disk only when it froze without a run)."""
    code = [rel for rel in scripts(snap) if _diffable(rel)]
    here = pkg.path(f"{COPIES}/{a.number}")
    if a.number != 1 or not here.is_dir():
        _keep_copy(pkg, a.number, snap)
    if a.number == 1:
        return None, False
    prev = pkg.path(f"{COPIES}/{a.number - 1}")
    if not prev.is_dir():
        return None, False
    paths = sorted({p.relative_to(prev).as_posix() for p in prev.rglob("*") if p.is_file()} | set(code))
    chunks = []
    for rel in paths:
        old = (prev / rel).read_text(encoding="utf-8").splitlines(keepends=True) if (prev / rel).is_file() else []
        new = (here / rel).read_text(encoding="utf-8").splitlines(keepends=True) if (here / rel).is_file() else []
        chunks += difflib.unified_diff(old, new, f"attempt {a.number - 1}/{rel}", f"attempt {a.number}/{rel}")
    text = _without_quotes(pkg, "".join(chunks))
    return (text[:DIFF_LIMIT], True) if len(text) > DIFF_LIMIT else (text or None, False)


def _without_quotes(pkg: Package, text: str) -> str:
    """The diff goes into the shareable archive, whose verbatim check would refuse a run of the article's words (an old comment
    quoting it, say) that no later edit can remove: such lines are left out here."""
    from .paper_export import VerbatimCheck

    if not text:
        return text
    try:
        check = VerbatimCheck(pkg)
    except ApiError:  # unchecked text never goes into the shareable record
        return "[The code changes are left out: the article could not be read to check them for quoted text.]\n"
    kept = []
    for line in text.splitlines(keepends=True):
        try:
            check.check("diff", line)
            kept.append(line)
        except ApiError:
            kept.append(f"{line[:1]} [a line quoting the article is left out]\n")
    out = "".join(kept)
    try:
        check.check("diff", out)
    except ApiError:
        return "[The code changes quote the article across lines and are left out.]\n"
    return out


def reveal(pkg: Package, reason: Literal["comparison_revealed", "report", "revision_opened"]) -> None:
    """Before the comparison is computed for a person or the report: freeze the open first attempt. While it holds the app's
    blinded agent work, the results must be those of its latest run (409 ``run_required``): an agent allowed to run code can
    write outputs/results.json without a run."""
    if not applies(pkg):
        return
    with pkg.locked():
        f = load(pkg) or _new_file(pkg)  # even code written outside the app: no later agent may count as a blinded first attempt
        if f.attempts and f.attempts[0].frozen:
            return
        jobs.ensure_idle(pkg)  # a run still going would land after the freeze, as a revision
        first = f.attempts[0] if f.attempts else _attempt(f, "first")
        run = _latest_run(first)
        if f.recorded_from_start and _agent_jobs(first):
            from . import evidence

            if run is None or run.results_sha256 != evidence.digest(pkg, RESULTS):
                raise conflict("run_required", "Run the master script (step 6) before comparing: the first attempt is compared on "
                               "the results of its latest run.", {"place": "run"})
        _freeze(pkg, f, first, reason, run)
        _save(pkg, f)


def _freeze(pkg: Package, f: AttemptsFile, first: Attempt, reason: str, run: AttemptRun | None) -> None:
    first.outcome = _outcome(pkg, f, first, reason, run)
    first.frozen, first.frozen_at = True, now()
    done = [j for j in _agent_jobs(first) if j.status is not None]
    if done:  # the code that was run is one the agent left behind (an earlier agent job's code counts too)
        ran = scripts(first.outcome.snapshot) if first.outcome.snapshot else None
        first.edited_outside_agent = None if ran is None else all(ran != j.scripts_after for j in done)


def check_changes(pkg: Package, changes: list[RevisionChange]) -> None:
    from .run import frozen_targets

    try:
        known = {t.id for t in frozen_targets(pkg)}
    except ApiError:
        known = set()
    unknown = sorted({t for c in changes for t in c.targets if t not in known})
    if unknown:
        raise invalid("invalid_reference", f"unknown targets: {', '.join(unknown)}", {"targets": unknown})
    from .curation import Context

    bad = Context(pkg).ref_errors([r for c in changes for r in c.refs])
    if bad:
        raise invalid("invalid_reference", "; ".join(bad), {"refs": bad})


def open_revision(pkg: Package, rationale: str | None, changes: list[RevisionChange]) -> Attempt:
    """Open the next informed revision (freezing an open first attempt as it stands), with its rationale."""
    if not applies(pkg):
        raise conflict("track_mismatch", "attempts are recorded for recreation packages")
    check_changes(pkg, changes)
    with pkg.locked():
        jobs.ensure_idle(pkg)
        f = load(pkg) or _new_file(pkg)
        if not f.attempts or not f.attempts[0].frozen:
            first = f.attempts[0] if f.attempts else _attempt(f, "first")
            _freeze(pkg, f, first, "revision_opened", _latest_run(first))
        last = f.attempts[-1]
        a = last if last.kind == "revision" and not last.runs else _attempt(f, "revision")
        a.rationale, a.changes, a.rationale_recorded_at = rationale, changes, now()
        _save(pkg, f)
        return a


def set_rationale(pkg: Package, number: int, rationale: str | None, changes: list[RevisionChange]) -> Attempt:
    if not applies(pkg):
        raise conflict("track_mismatch", "attempts are recorded for recreation packages")
    check_changes(pkg, changes)
    with pkg.locked():
        f = load(pkg)
        a = next((a for a in (f.attempts if f else []) if a.number == number), None)
        if a is None:
            raise ApiError(404, "not_found", f"no attempt {number}")
        if a.kind != "revision":
            raise conflict("first_attempt", "the first attempt has no rationale: it is what the paper's description gave")
        a.rationale, a.changes, a.rationale_recorded_at = rationale, changes, now()
        _save(pkg, f)
        return a


# ---------- summary ----------


def _brief(a: Attempt) -> AttemptBrief:
    o = a.outcome
    return AttemptBrief(number=a.number, kind=a.kind, blinding_status=a.blinding_status, run_status=o.run_status if o else None,
                        matched=o.matched if o and o.statuses else None,
                        partial=sum(s == "partial" for s in o.statuses.values()) if o and o.statuses else None,
                        within=(o.within or None) if o and o.statuses else None,
                        total=o.total if o else None, frozen=a.frozen, rationale=a.rationale, changes=a.changes,
                        repeat_runs=sum(r.repeat for r in a.runs), edited_outside_agent=a.edited_outside_agent)


def _first_label(b: AttemptBrief) -> str:
    return BLINDING_LABELS[b.blinding_status] + ("; code edited outside the agent" if b.edited_outside_agent else "")


_RUN_WORDS = {"outputs_invalid": "the outputs were invalid", "no_run": "not run",
              "succeeded": "the results are not those of its run"}


def _result_words(b: AttemptBrief) -> str:
    if b.kind == "first" and b.frozen and b.run_status is None:
        return "not recorded (comparisons were shown before this record began)"
    if b.run_status == "run_failed":
        return "run failed"
    if b.matched is None:
        return f"no results ({_RUN_WORDS.get(b.run_status or 'no_run', 'not run')})"
    rule = " under the earlier comparison rule" if b.within else ""  # the counts of a recorded attempt are never judged again
    return f"{b.matched} of {b.total} matched{rule}"


def summarize(pkg: Package, f: AttemptsFile | None = None, descriptions: dict[str, str] | None = None) -> AttemptsSummary | None:
    f = f if f is not None else load(pkg)
    if f is None or not f.attempts:
        return None
    briefs = [_brief(a) for a in f.attempts]
    first = f.attempts[0]
    finished = [a for a in f.attempts if a.outcome is not None]
    latest = finished[-1] if finished else None
    revisions = sum(a.kind == "revision" for a in finished)
    # Failed runs count as attempts, but cannot establish a gain or loss.
    scored = [a for a in finished if a.outcome.run_status == "succeeded" and (a.outcome.statuses or not a.outcome.targets)]
    fb = briefs[0]
    if not first.frozen:
        headline = f"First attempt ({_first_label(fb)}): in progress; the comparison has not been revealed."
    else:
        headline = f"First attempt ({_first_label(fb)}): {_result_words(fb)}."
    changes: list[TargetChange] = []
    added: list[str] = []
    removed: list[str] = []
    if latest is not None and latest.number > 1:
        lb = briefs[latest.number - 1]
        noun = "revision" if revisions == 1 else "revisions"
        if first.outcome is None:  # frozen before this record began: no counts to compare against
            headline += f" After {revisions} informed {noun}: {_result_words(lb)}."
        else:
            first_ids, latest_ids = first.outcome.targets, latest.outcome.targets
            added = [t for t in latest_ids if t not in first_ids]
            removed = [t for t in first_ids if t not in latest_ids]
            scope = f" (scope changed: {_scope_words(added, removed)})" if added or removed else ""
            headline += f" After {revisions} informed {noun}: {_result_words(lb)}{scope}."
            descriptions = descriptions or {}
            comparable = scored and scored[0] is first and scored[-1] is latest
            for t in dict.fromkeys([*first_ids, *latest_ids]) if comparable else ():
                a_st, b_st = first.outcome.statuses.get(t), latest.outcome.statuses.get(t)
                if t in added:
                    kind = "added"
                elif t in removed:
                    kind = "removed"
                elif (a_st in MATCHING) != (b_st in MATCHING):
                    kind = "gained" if b_st in MATCHING else "lost"
                else:
                    kind = "unchanged"
                changed_in = None
                if kind != "unchanged":  # the earliest attempt since which the change held without a break
                    def holds(status: str | None) -> bool:  # which kind of match or miss it was makes no difference, nor any status to a change of scope
                        return kind in ("added", "removed") or (status in MATCHING) == (b_st in MATCHING)

                    for a in reversed(scored[1:]):
                        if not holds(a.outcome.statuses.get(t)) or (t in a.outcome.targets) != (t in latest_ids):
                            break
                        changed_in = a.number
                lost_in = [b.number for a, b in zip(scored, scored[1:])
                           if a.outcome.statuses.get(t) in MATCHING and b.outcome.statuses.get(t) not in MATCHING and t in b.outcome.targets]
                changes.append(TargetChange(target=t, description=descriptions.get(t, ""), first=a_st if t in first_ids else None,
                                            latest=b_st if t in latest_ids else None, change=kind, changed_in=changed_in, lost_in=lost_in))
    elif first.frozen:
        headline += " No informed revisions."
    return AttemptsSummary(
        headline=headline, first=fb, latest=briefs[latest.number - 1] if latest else None, revisions=revisions, attempts=briefs,
        scope_changed=bool(added or removed), added=added, removed=removed, changes=changes,
        rationale_missing=[a.number for a in f.attempts if a.kind == "revision" and not a.rationale],
        stage="revision" if first.frozen else "first")


def _scope_words(added: list[str], removed: list[str]) -> str:
    parts = []
    if added:
        parts.append(f"{len(added)} target{'s' if len(added) != 1 else ''} added")
    if removed:
        parts.append(f"{len(removed)} removed")
    return ", ".join(parts)


def refilter(pkg: Package) -> None:
    """Before a report: check the recorded diffs again against the article as the package now holds it (a full text added
    since, say), so the shareable record never quotes it."""
    with pkg.locked():
        f = load(pkg)
        if f is None:
            return
        changed = False
        for a in f.attempts:
            if a.outcome and a.outcome.script_diff and (new := _without_quotes(pkg, a.outcome.script_diff)) != a.outcome.script_diff:
                a.outcome.script_diff, changed = new, True
        if changed:
            _save(pkg, f)
