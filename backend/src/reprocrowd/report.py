"""The local reproduction report and its shareable archive edition."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup, escape

from . import attempts, attestations, badges, coverage as coverage_mod, descriptive, evidence, interpretation, jobs, licensing, lint, main_claims, original_code, package_provenance, paper_export, publication_archive, repairs, same_results, step_settings, verdict, versions
from .errors import ApiError, conflict
from .figures import listing as figure_listing
from .findings import by_finding
from . import history
from .interpretation_checks import ChecksBusy, locked_checks
from .schemas.package_provenance import ExportedEditProvenance
from .package import Package, atomic_write, dump_json
from .providers import model_label
from . import vetted_models
from .run import RESULTS, comparison, frozen_targets
from .schemas import schema_path
from .schemas.common import ModelBenchmark, now
from . import code_dag, data_sources, provenance
from .extractions import Passages, refuse_replaced_extractions
from .extractions import get as get_extraction
from .schemas.attempts import BLINDING_LABELS, REVISION_BASIS_LABELS
from .schemas.comparison import (STATUS_LABEL, CompareRow, CompareSettings, Comparison, absolute_text, matched_count, partial_rule,
                                 relative_text, rounding_rule, units_text)
from .compare import declared_intervals, table_cell_counts, cell_differences, unchecked_text
from .schemas.curation import Ref
from .schemas.descriptive import (
    CODE_ONLY_KIND_LABEL,
    DIMENSION_LABEL,
    DIMENSION_ORDER,
    DIMENSION_SHORT_LABEL,
    DIMENSIONS,
    ROW_STATUS_LABEL,
    Descriptive,
)
from .schemas.document import ref_kind
from .schemas.exports import AnalysisPlan, InputEntry, InputsList
from .schemas.interpretation import (
    CATEGORY_LABEL,
    FALSE_ASSURANCE_LABEL,
    IMPACT_LABEL,
    OVERALL_LABEL,
    REPRODUCIBILITY_LABEL,
    Interpretation,
)
from .schemas.manifest import ArchiveInfo, Manifest, OtherMeta
from .schemas.badges import Badge, OtherTrack
from .schemas.paper import PaperEvidence
from .schemas.original_code import PackageVerdict, operand_artifacts
from .scripts import current_template
from .validation import ValidationReport, validate_package

REPORT = "report.html"
_UNSET: Any = object()
log = logging.getLogger(__name__)
COMPARISON = "comparison.json"
OTHER_TRACK = "other_track.json"  # the other track's badges as this report shows them (papers.snapshot)
ARCHIVE_DIR = publication_archive.ARCHIVE_DIR

_INTERP_LABELS = {
    "overall": OVERALL_LABEL,
    "reproducibility": REPRODUCIBILITY_LABEL,
    "category": CATEGORY_LABEL,
    "impact": IMPACT_LABEL,
    "false_assurance": FALSE_ASSURANCE_LABEL,
}

_DESC_LABELS = {
    "dimension": DIMENSION_LABEL,
    "dimension_short": DIMENSION_SHORT_LABEL,
    "dimension_def": {k: v[2] for k, v in DIMENSIONS.items()},
    "row_status": ROW_STATUS_LABEL,
    "code_only_kind": CODE_ONLY_KIND_LABEL,
}


_ALL_STATUS_LABEL = {**STATUS_LABEL, **verdict.STATUS_LABEL}


# ---------- presentation helpers (Jinja filters) ----------


def prose(text: str | None) -> Markup:
    """Escaped text as HTML: blank lines separate paragraphs, lines starting with "- " form a list, and a short line
    ending in ":" right before a list labels it. Nothing else is interpreted."""
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def flush_para() -> None:
        if para:
            out.append(f"<p>{escape(' '.join(para))}</p>")
            para.clear()

    def flush_list() -> None:
        if items:
            out.append("<ul>" + "".join(f"<li>{escape(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for line in (text or "").splitlines():
        t = line.strip()
        if t.startswith(("- ", "* ", "• ")):
            flush_para()
            items.append(t[2:].strip())
        elif not t:
            flush_para()
            flush_list()
        elif t.endswith(":") and len(t) <= 80 and not para:
            flush_list()
            out.append(f'<p class="listhead">{escape(t[:-1])}</p>')
        else:
            flush_list()
            para.append(t)
    flush_para()
    flush_list()
    return Markup("\n".join(out))


def id_ranges(ids) -> list[str]:
    """["T001", "T002", "T003", "T007"] -> ["T001–T003", "T007"]; IDs without a trailing number are kept as they are."""
    parsed, other = [], []
    for i in dict.fromkeys(ids):
        m = re.fullmatch(r"(.*?)(\d+)", i)
        (parsed.append((m.group(1), int(m.group(2)), len(m.group(2)), i)) if m else other.append(i))
    parsed.sort()
    out: list[str] = []
    k = 0
    while k < len(parsed):
        j = k
        while j + 1 < len(parsed) and parsed[j + 1][0] == parsed[k][0] and parsed[j + 1][1] == parsed[j][1] + 1:
            j += 1
        out.append(parsed[k][3] if j == k else f"{parsed[k][3]}–{parsed[j][3]}")
        k = j + 1
    return out + other


def status_groups(statuses: dict[str, str]) -> list[tuple[str, str, int]]:
    """{"T001": "unverifiable_blocked (comparison: missing)", ...} -> [(status, label, count)], in order of first appearance."""
    counts: dict[str, int] = {}
    for s in statuses.values():
        key = s.split(" (")[0]
        counts[key] = counts.get(key, 0) + 1
    return [(k, _ALL_STATUS_LABEL.get(k, k.replace("_", " ")), n) for k, n in counts.items()]


def shortdate(v) -> str:
    """A timestamp as "4 Dec 2026, 12:25 UTC"."""
    if v is None or v == "":
        return ""
    d = v
    if not isinstance(d, datetime):
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return str(v)
    off = d.utcoffset()
    suffix = "" if off is None else " UTC" if not off else " " + d.strftime("%z")
    return f"{d.day} {d.strftime('%b %Y, %H:%M')}{suffix}"


def plain_reason(text: str | None) -> str:
    """A verdict reason without its leading code ("no_mapping: No extraction mapping …" -> "No extraction mapping …")."""
    return re.sub(r"^[a-z][a-z0-9_]*:\s+", "", text or "")


def shorthash(h: str | None, n: int = 12) -> str:
    return (h or "").removeprefix("sha256:")[:n]


def _filesize(b: int) -> str:
    return f"{b / 1024:.1f} KB" if b < 1024 * 1024 else f"{b / 1024 / 1024:.1f} MB"


def _interpretation_context(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> tuple[Interpretation | None, str | None]:
    """Current opt-in interpretation if present and up to date, else (None, stale_reason)."""
    if not pkg.path(interpretation.FILE).is_file():
        return None, None
    try:
        saved = interpretation.load(pkg)
    except ValueError:
        return None, f"{interpretation.FILE} is not readable"
    stale, reason = interpretation.staleness(pkg, saved, cmp=cmp, v=v)
    return (None, reason) if stale else (saved, None)


def _descriptive_context(pkg: Package) -> tuple[Descriptive | None, str | None]:
    """Current opt-in Track A descriptive check if present and up to date, else (None, stale_reason)."""
    if pkg.load().reprocrowd.track != "original_code" or not pkg.path(descriptive.FILE).is_file():
        return None, None
    try:
        saved = descriptive.load(pkg)
    except ValueError:
        return None, f"{descriptive.FILE} is not readable"
    stale, reason = descriptive.staleness(pkg, saved)
    return (None, reason) if stale else (saved, None)


_BLOCKS: dict[str, dict[str, Any]] = {
    "interpretation": {
        "re": re.compile(r"<!--rc:interpretation(?: id=([\w.:-]+))?-->(.*?)<!--/rc:interpretation-->", re.S),
        "marker": b"<!--rc:interpretation",
        "section_id": "interpretive-assessment",
        "kicker": "Interpretive assessment · withdrawn",
        "heading": "Interpretive assessment",
        "suffix": "The LLM-assisted assessment is not shown.",
    },
    "descriptive": {
        "re": re.compile(r"<!--rc:descriptive(?: id=([\w.:-]+))?-->(.*?)<!--/rc:descriptive-->", re.S),
        "marker": b"<!--rc:descriptive",
        "section_id": "descriptive-reproducibility",
        "kicker": "Descriptive reproducibility · withdrawn",
        "heading": "Descriptive reproducibility",
        "suffix": "The LLM-assisted descriptive reproducibility check is not shown.",
    },
}


def shown_block(html: str, kind: str) -> str | None:
    """The id (its LLM call) of the opt-in ``kind`` block report.html shows; None if it shows none (or only a notice)."""
    return next((m[1] or "?" for m in _BLOCKS[kind]["re"].finditer(html) if 'class="ai"' in m[2]), None)


def shown_interpretation(html: str) -> str | None:
    return shown_block(html, "interpretation")


def shown_descriptive(html: str) -> str | None:
    return shown_block(html, "descriptive")


def has_live_interpretation(html: str) -> bool:
    return shown_interpretation(html) is not None


def strip_block(html: str, kind: str, reason: str) -> str:
    """report.html without the opt-in ``kind`` block: the section becomes a notice (same id and number)."""
    spec = _BLOCKS[kind]

    def notice(m: re.Match) -> str:
        if "<section" not in m[2]:
            return ""  # the byline
        num = re.search(r'<span class="num">(\d+)</span>', m[2])
        return (
            f'<!--rc:{kind}--><section id="{spec["section_id"]}" class="ai stale">'
            f'<p class="ai-kicker">{spec["kicker"]}</p>'
            f'<h2>{num[0] if num else ""}{spec["heading"]}</h2><p class="ai-label">{escape(reason)} '
            f'{spec["suffix"]}</p></section><!--/rc:{kind}-->'
        )

    return spec["re"].sub(notice, html)


def strip_interpretation(html: str, reason: str) -> str:
    return strip_block(html, "interpretation", reason)


def withdraw_block(pkg: Package, kind: str, reason: str) -> None:
    """Take an opt-in block out of report.html on disk, by text: works even when the report can't be re-rendered."""
    with pkg.locked():
        p = pkg.path(REPORT)
        m = pkg.load()
        if m.get("report") and p.is_file() and shown_block(html := p.read_text(encoding="utf-8"), kind) is not None:
            with pkg.edit() as m:
                _put_report(pkg, m, strip_block(html, kind, reason))


def withdraw_interpretation(pkg: Package, reason: str) -> None:
    withdraw_block(pkg, "interpretation", reason)


def _withdrawal_interpretation(pkg: Package, shown: str) -> str | None:
    """Why the assessment ``shown`` in report.html must not be shown; None while it is the current one."""
    try:
        saved = interpretation.load(pkg)
    except ValueError:
        return f"{interpretation.FILE} can't be read."
    if saved is None:
        return "The interpretive assessment was removed."
    if saved.provenance.llm_call_id != shown:
        return "report.html shows another assessment than interpretation.json; regenerate the report."
    stale, reason = interpretation.status(pkg, saved)
    return f"{reason[0].upper()}{reason[1:]}." if stale and reason else None


def _withdrawal_descriptive(pkg: Package, shown: str) -> str | None:
    """Why the descriptive check ``shown`` in report.html must not be shown; None while it is the current one."""
    try:
        saved = descriptive.load(pkg)
    except ValueError:
        return f"{descriptive.FILE} can't be read."
    if saved is None:
        return "The descriptive reproducibility check was removed."
    if saved.provenance.llm_call_id != shown:
        return "report.html shows another descriptive check than descriptive.json; regenerate the report."
    stale, reason = descriptive.staleness(pkg, saved)
    return f"{reason[0].upper()}{reason[1:]}." if stale and reason else None


def _withdrawal(pkg: Package, kind: str, shown: str) -> str | None:
    return _withdrawal_interpretation(pkg, shown) if kind == "interpretation" else _withdrawal_descriptive(pkg, shown)


_PROMPT_LINK = re.compile(r"<!--rc:prompt-->(.*?)<!--/rc:prompt-->", re.S)


def _without_prompt_link(html: str, reason: str) -> str:
    """report.html whose "View prompt used" link says the prompt is unavailable (as _report_interpretation.html.j2 renders it)."""
    notice = (f'<!--rc:prompt--><span class="warn">Prompt used: not available.</span> <span>{escape(reason[:1].upper() + reason[1:])}. '
              "Regenerate the assessment to save its prompt again.</span><!--/rc:prompt-->")
    return _PROMPT_LINK.sub(lambda m: notice if "<a " in m[1] else m[0], html)


def served_html(pkg: Package) -> str:
    """report.html as served: any opt-in section (interpretive or descriptive) that was removed or no longer matches the
    package is left out in this response, and the shown assessment's prompt link only stays while its saved prompt does."""
    html = pkg.path(REPORT).read_text(encoding="utf-8")
    for kind in ("interpretation", "descriptive"):
        if (shown := shown_block(html, kind)) and (why := _withdrawal(pkg, kind, shown)):
            html = strip_block(html, kind, why)
    if shown_block(html, "interpretation") and (saved := interpretation.load(pkg)) is not None:
        _, why = interpretation.saved_prompt(pkg, saved)
        if why:
            html = _without_prompt_link(html, why)
    return html


def reconcile(pkg: Package) -> None:
    """After a change that can make an opt-in section out of date (a finished job, a figure attestation): take stale
    sections out of report.html on disk as well. Never raises: the served report and archive check again."""
    p = pkg.path(REPORT)
    try:
        if not p.is_file():
            return
        raw = p.read_bytes()
        if not any(spec["marker"] in raw for spec in _BLOCKS.values()):
            return
        with pkg.locked():
            for kind in ("interpretation", "descriptive"):
                html = p.read_text(encoding="utf-8")
                try:
                    if (shown := shown_block(html, kind)) and (why := _withdrawal(pkg, kind, shown)):
                        withdraw_block(pkg, kind, why)
                except ChecksBusy:
                    continue  # leave it in place until the evidence can be checked
    except Exception:
        log.exception("could not reconcile report.html with opt-in assessments")


_ATTEMPTS_MARK = re.compile(r"<!--rc:attempts (\S+)-->")
_CHANGE_LABELS = {"gained": "now matches", "lost": "stopped matching", "added": "added to the targets", "removed": "removed from the targets",
                  "unchanged": "unchanged"}
_RUN_LABELS = {"succeeded": "succeeded", "run_failed": "failed", "outputs_invalid": "invalid outputs", "no_run": "not run"}


def shown_attempts(html: str) -> str | None:
    """The attempts.json digest a report shows (None: it shows none)."""
    m = _ATTEMPTS_MARK.search(html)
    return None if m is None or m.group(1) == "none" else m.group(1)


def _last_run(pkg: Package):
    return evidence.latest_run(pkg)


@contextmanager
def lock_for_update(pkg: Package) -> Iterator[None]:
    """A report with a saved interpretation also needs its linked evidence to decide what to show.
    Acquire those locks before writing anything. Ordinary reports still lock only their own package.
    """
    with pkg.locked():
        if not pkg.path(interpretation.FILE).is_file():
            yield
            return
    with locked_checks(pkg, saving=True):
        yield


def write_report(pkg: Package, st: CompareSettings) -> dict[str, Any]:
    from . import papers  # papers imports this module

    jobs.ensure_idle(pkg)
    other = papers.snapshot(pkg)  # before this package's lock: it takes the other package's
    with lock_for_update(pkg):
        paper_export.require_frozen_workflow_text(pkg, include_report_fields=True)
        if pkg.load().reprocrowd.track == "original_code":
            result = _write_original_code(pkg, st, other)
        else:
            result = _write_recreation(pkg, st, other)
    papers.update_other(pkg)  # its report shows this package's badges
    return result


def _codegen(pkg: Package, execution) -> Any:
    """The code-generation job the evidence names (the last that succeeded before the run), never simply the latest."""
    if getattr(execution, "code_origin", None) != "coding_agent_job":  # older evidence: what it can't show stays unknown
        return None
    cid = (execution.codegen or {}).get("id")
    return next((j for j in jobs.list_jobs(pkg) if j.type == "codegen" and j.id == cid), None) if cid else None


def _revision_refusals(pkg: Package, run_id: str) -> list[str]:
    """Earlier proposals in this pass plus proposals made against the reported run itself."""
    history = jobs.list_jobs(pkg)
    earlier = next((j.request.get("revision_jobs", []) for j in history if j.id == run_id), [])
    return [j.result.revision_refusal for j in history
            if (j.id in earlier or j.request.get("revision_of") == run_id)
            and j.result and j.result.type == "codegen" and j.result.revision_refusal]


def _put_other_track(pkg: Package, m, other: OtherTrack | None) -> None:
    if other is not None:
        pkg.write_json(m, "other-track", OTHER_TRACK, other, schema="other-track", meta=OtherMeta(kind="report", added_at=now()))
        return
    if m.get("other-track"):  # the reproduction folder no longer lists another track
        pkg.remove(m, "other-track")
    pkg.path(OTHER_TRACK).unlink(missing_ok=True)


def stored_other_track(pkg: Package) -> OtherTrack | None:
    """The other track as the last report recorded it; never reads the other package (this one is locked)."""
    if not pkg.path(OTHER_TRACK).is_file():
        return None
    try:
        return OtherTrack.model_validate(pkg.read_json(OTHER_TRACK))
    except ValueError:
        log.warning("%s of %s unreadable", OTHER_TRACK, pkg.id, exc_info=True)
        return None


def _write_recreation(pkg: Package, st: CompareSettings, other: OtherTrack | None) -> dict[str, Any]:
    tpl = current_template(pkg)
    cmp = comparison(pkg, st, "report")  # raises script_missing / results_missing; freezes the first attempt before comparing
    attempts.refilter(pkg)
    execution = evidence.write(pkg)
    targets = frozen_targets(pkg)
    plan = versions.read("analysis-plan", pkg.read_json("analysis_plan.json"))
    raw_out = pkg.read_json(RESULTS)
    raw_out = raw_out if isinstance(raw_out, dict) else {}
    outputs = {r.get("id"): r.get("step") for r in raw_out.get("results", []) if isinstance(r, dict)}
    codegen = _codegen(pkg, execution)
    edges, dag_file = code_dag.read(pkg, plan)  # which step uses which: the workflow code's, never the plan's
    numeric = [r for r in cmp.rows if r.type != "figure"]
    interp, interp_stale = _interpretation_context(pkg, cmp, None)
    with history.actor_context(job_id=(execution.run or {}).get("id")), pkg.edit() as m:
        pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        _put_other_track(pkg, m, other)
    html = _render(pkg, targets, cmp, st, execution, plan=plan, step_edges=edges, dag_file=dag_file, rows=cmp, outputs=outputs, tpl=tpl,
                   codegen=codegen, numeric=len(numeric), verdict=None, original=None,
                   interpretation=interp, interpretation_stale=interp_stale, descriptive=None, descriptive_stale=None, other=other)
    with history.actor_context(job_id=(execution.run or {}).get("id")), pkg.edit() as m:
        _put_report(pkg, m, html)
    out = _result(cmp, numeric, interp=interp, interp_stale=interp_stale)
    out["attempts"] = attempts.summarize(pkg)
    return out


def _result(cmp: Comparison | None, numeric: list, *, interp: Interpretation | None = None, interp_stale: str | None = None,
            desc: Descriptive | None = None, desc_stale: str | None = None) -> dict[str, Any]:
    summary = cmp.summary if cmp else {}
    return {"path": REPORT, "comparison": COMPARISON if cmp else None, "summary": summary, "table_cells": cmp.table_cells if cmp else None,
            "matched": matched_count(summary), "rounding_match": summary.get("rounding_match", 0),
            "partial": summary.get("partial", 0), "reproduced": f"{matched_count(summary)}/{len(numeric)}",
            "interpretation": interpretation.FILE if interp is not None else None, "interpretation_stale": bool(interp_stale),
            "descriptive": descriptive.FILE if desc is not None else None, "descriptive_stale": bool(desc_stale)}


def _put_report(pkg: Package, m, html: str) -> None:
    atomic_write(pkg.path(REPORT), html.encode())
    pkg.put(m, pkg.describe("report", REPORT, type="file", format="html", mediatype="text/html", meta=OtherMeta(kind="report", added_at=now())))


def _finished_attempt(pkg: Package) -> bool:
    """Whether the latest run is a finished attempt of the authors' code: some script ran, and it wasn't cancelled or interrupted
    (those, and a run the runner refused before any script, get no report)."""
    from .schemas.jobs import RunResult

    run = evidence.latest_run(pkg)
    return bool(run and run.status not in ("running", "cancelled", "interrupted") and isinstance(run.result, RunResult) and run.result.entrypoints)


def _evidence_issue(val: ValidationReport) -> bool:
    """Whether ``val`` mentions execution evidence files that ``evidence.write()`` just updated."""
    for issue in (*val.errors, *val.warnings):
        if issue.resource in ("execution-evidence", "evidence-log"):
            return True
        if any(tok in issue.message for tok in ("evidence/execution.json", "evidence/run.log", "execution-evidence.schema.json")):
            return True
    return False


def _write_original_code(pkg: Package, st: CompareSettings, other: OtherTrack | None) -> dict[str, Any]:
    """The verdict first: it never depends on the comparison's settings, nor on files written here.

    The comparison needs the results of a run. A blocked package that was never run gets a report without results (a leftover
    results.json is removed, as a run would) and without a comparison; so does a finished run that extracted nothing, whose
    verdict says what is missing. Before any run, a package that isn't blocked has nothing to report (results_missing)."""
    targets = frozen_targets(pkg)  # raises script_missing
    code_checks = lint.check_package(pkg)
    val = validate_package(pkg, code_checks=code_checks)
    ev = evidence.collect(pkg)
    v = verdict.evaluate(pkg, ev=ev, validation=val)
    if v.basis.attempt_job_id is None and v.package_status == "blocked" and pkg.path(RESULTS).is_file():
        with pkg.edit() as m:  # not from any run: it would publish a comparison of results nobody computed
            if (r := next((x for x in m.resources if x.path == RESULTS), None)):
                pkg.remove(m, r.name)
            pkg.path(RESULTS).unlink(missing_ok=True)
        val = validate_package(pkg, code_checks=code_checks)
        ev = evidence.collect(pkg)
        v = verdict.evaluate(pkg, ev=ev, validation=val)
    cmp = None
    if pkg.path(RESULTS).is_file():
        cmp = comparison(pkg, st)
    elif (not _finished_attempt(pkg)) if evidence.latest_run(pkg) else v.package_status != "blocked":
        # a blocked package that was never run gets its report; once there is a run, only a finished attempt does (a cancelled
        # run blocks every target, but it reports nothing)
        raise conflict("results_missing", f"{RESULTS} doesn't exist; run the authors’ code first")
    try:
        spec = original_code.load_spec(pkg)
    except ValueError as e:
        raise conflict("package_invalid", f"{original_code.FILE} can't be read: {e}")
    execution = evidence.write(pkg, verdict.summary(v), ev=ev)
    if _evidence_issue(val):
        val = validate_package(pkg, code_checks=code_checks)
    plan, edges = AnalysisPlan(steps=[]), {}
    if spec:
        plan, edges = provenance.original_code_plan(spec, original_code.staging_map(pkg, spec))
    rows, original = _original_context(pkg, targets, spec, v)
    numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
    interp, interp_stale = _interpretation_context(pkg, cmp, v)
    desc, desc_stale = _descriptive_context(pkg)
    with history.actor_context(job_id=(execution.run or {}).get("id")), pkg.edit() as m:
        _put_other_track(pkg, m, other)
        pkg.write_json(m, verdict.RESOURCE, verdict.FILE, v, schema="verdict", meta=OtherMeta(kind="report", added_at=now()))
        if cmp:
            pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        else:  # of earlier results
            if m.get("comparison"):
                pkg.remove(m, "comparison")
            pkg.path(COMPARISON).unlink(missing_ok=True)
    html = _render(pkg, targets, cmp, st, execution, plan=plan, step_edges=edges, rows=rows, outputs={}, tpl=None, codegen=None, numeric=len(numeric),
                   verdict=v, original=original, interpretation=interp, interpretation_stale=interp_stale, descriptive=desc,
                   descriptive_stale=desc_stale, other=other, validation=val, code_checks=code_checks)
    with history.actor_context(job_id=(execution.run or {}).get("id")), pkg.edit() as m:
        _put_report(pkg, m, html)
    ok = v.counts["verified"] + v.counts["verified_within_rounding"]
    return _result(cmp, numeric, interp=interp, interp_stale=interp_stale, desc=desc, desc_stale=desc_stale) | {
        "reproduced": f"{ok}/{ok + v.counts['failed_verification']}",
        "verdict": verdict.FILE, "package_status": v.package_status, "claim_counts": v.counts,
        "judged_by": v.judged_by, "headline": verdict.headline(v)}


def refresh_html(pkg: Package) -> None:
    """Re-render only report.html from the already-recorded deterministic files (comparison.json, verdict.json,
    evidence/execution.json) plus the current interpretation.json and descriptive.json. Never modifies deterministic JSON outputs."""
    with lock_for_update(pkg):
        html = render_html(pkg)
        with pkg.edit() as m:
            _put_report(pkg, m, html)


def render_html(pkg: Package, *, assessment: Interpretation | None = None, descriptive_check: Descriptive | None = _UNSET,
                edits: ExportedEditProvenance | None = None,
                paper: PaperEvidence | None = None, exported: Manifest | None = None, other: OtherTrack | None = None,
                _verified: tuple[Comparison | None, PackageVerdict | None] | None = None,
                _validation: ValidationReport | None = None, _code_checks: lint.CodeCheckReport | None = None) -> str:
    """report.html as refresh_html would write it; writes nothing. ``assessment`` / ``descriptive_check`` / ``other``: override the
    corresponding on-disk file while it is being saved."""
    from .schemas.evidence import ExecutionEvidence

    with pkg.locked():
        cmp, v = _verified if _verified is not None else recorded(pkg)
        targets = frozen_targets(pkg)
        execution = ExecutionEvidence.model_validate(pkg.read_json("evidence/execution.json"))
        st = cmp.settings if cmp else CompareSettings()
        interp, interp_stale = (None, None) if paper else ((assessment, None) if assessment is not None else _interpretation_context(pkg, cmp, v))
        if paper:
            execution = execution.model_copy(update={"log_path": None})
        if v is not None:
            desc, desc_stale = (descriptive_check, None) if descriptive_check is not _UNSET else _descriptive_context(pkg)
            if paper:  # the shareable ZIP's report: the current check only, without the paper's words, as the ZIP's descriptive.json
                desc, desc_stale = (descriptive.for_export(desc) if desc is not None else None), None
            try:
                spec = original_code.load_spec(pkg)
            except ValueError as e:
                raise conflict("package_invalid", f"{original_code.FILE} can't be read: {e}")
            plan, edges = provenance.original_code_plan(spec, original_code.staging_map(pkg, spec)) if spec else (AnalysisPlan(steps=[]), {})
            rows, original = _original_context(pkg, targets, spec, v)
            numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
            html = _render(pkg, targets, cmp, st, execution, plan=plan, step_edges=edges, rows=rows, outputs={}, tpl=None, codegen=None, numeric=len(numeric),
                           verdict=v, original=original, interpretation=interp, interpretation_stale=interp_stale, descriptive=desc,
                           descriptive_stale=desc_stale, other=other if other is not None else stored_other_track(pkg), paper=paper, exported=exported, edits=edits,
                           validation=_validation, code_checks=_code_checks)
        else:
            tpl = current_template(pkg)
            plan = versions.read("analysis-plan", pkg.read_json("analysis_plan.json"))
            raw_out = pkg.read_json(RESULTS)
            raw_out = raw_out if isinstance(raw_out, dict) else {}
            outputs = {r.get("id"): r.get("step") for r in raw_out.get("results", []) if isinstance(r, dict)}
            codegen = _codegen(pkg, execution)
            edges, dag_file = code_dag.read(pkg, plan)
            numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
            html = _render(pkg, targets, cmp, st, execution, plan=plan, step_edges=edges, dag_file=dag_file, rows=cmp, outputs=outputs, tpl=tpl,
                           codegen=codegen, numeric=len(numeric), verdict=None, original=None,
                           interpretation=interp, interpretation_stale=interp_stale, descriptive=None, descriptive_stale=None,
                           other=other if other is not None else stored_other_track(pkg), paper=paper, exported=exported, edits=edits,
                           validation=_validation, code_checks=_code_checks)
        return html


def _pdf_title(pkg: Package, m) -> str | None:
    """Best-effort PDF /Title metadata from the primary article fulltext when no explicit package title is set."""
    from pypdf import PdfReader

    pdfs = [r for r in m.by_kind("fulltext") if r.path.lower().endswith(".pdf")]
    pdfs.sort(key=lambda r: (0 if getattr(r.reprocrowd, "role", None) in (None, "main", "article") else 1, r.path))
    for r in pdfs:
        p = pkg.path(r.path)
        if not p.is_file():
            continue
        try:
            raw = (PdfReader(str(p)).metadata or {}).get("/Title")
        except Exception:
            continue
        if isinstance(raw, str):
            cleaned = " ".join(raw.split()).strip()
            if cleaned and not cleaned.lower().endswith((".pdf", ".doc", ".docx", ".indd", ".tex")):
                return cleaned
    return None


def _report_title(m, work: dict[str, Any], docs: dict[str, Any], pkg: Package | None = None) -> str:
    if m.title and m.title.strip():
        return m.title.strip()
    if isinstance(work.get("title"), str) and work["title"].strip():
        return work["title"].strip()
    for doc in docs.values():
        if doc is not None and isinstance(getattr(doc, "title", None), str) and doc.title.strip():
            return doc.title.strip()
    if pkg is not None:
        pdf_t = _pdf_title(pkg, m)
        if pdf_t:
            return pdf_t
    doi = m.reprocrowd.identifiers.get("doi")
    if doi:
        return f"DOI {doi}"
    if m.name and m.name.strip() and m.name.strip().lower() != "package":
        return m.name.strip()
    return "(untitled)"


def furthest_off(items: list, rows: dict[str, CompareRow] | None = None) -> list:
    """Results by how many units of the last digit they are off, the furthest first; those without a distance last, in the paper's
    order. ``items`` are comparison rows, or claims with their ``rows``."""
    def key(item: Any) -> tuple[bool, int]:
        row = (rows or {}).get(item.target_id) if rows is not None else item
        units = row.units_off if row else None
        return units is None, -(units or 0)
    return sorted(items, key=key)


def _original_context(pkg: Package, targets: list, spec, v: PackageVerdict) -> tuple[list, dict[str, Any]]:
    """Provenance and strict Computational comparisons for the report."""
    nodes = [provenance.TargetNode(t.id, t.description, c.status, verdict.STATUS_LABEL[c.status]) for t, c in zip(targets, v.claims)]
    rows = verdict.strict_rows(pkg, targets, spec)
    strict = {k: r for k, r in rows.items() if r.type == "table"}
    # Keep explanations in the outcome and the numeric count in the narrow Code column.
    for claim in v.claims:
        row = strict.get(claim.target_id)
        if row and row.cells:
            for detail in (cell_differences(row.cells), unchecked_text(row.cells)):
                if detail and detail in claim.reason:
                    row.reproduced_text = row.reproduced_text.replace(f"; {detail}", "")
    return nodes, {"spec": spec, "status_label": verdict.STATUS_LABEL, "package_label": verdict.PACKAGE_LABEL, "provenance_label": verdict.PROVENANCE_LABEL,
                   "directions": original_code.directions(spec),
                   "table_sources": {m.target_id: operand_artifacts(m) for m in spec.mappings} if spec else {},
                   "review": attestations.current_review(attestations.load(pkg), v) if v.judged_by == "Judged by a person" else None,
                   "strict_rows": rows, "strict_tables": strict, "strict_cells": table_cell_counts(list(strict.values())) if strict else None,
                   "ports": [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []}


def _main_claims(pkg: Package, targets: list, cmp: Comparison | None, v: PackageVerdict | None) -> dict[str, Any] | None:
    """The paper's main claims, each with how its direct estimates compared: by the verdict for original code, otherwise by the
    comparison. Nothing is concluded about a claim as a whole."""
    view, same = main_claims.for_report(pkg, targets)
    if view is None:
        return None
    rows = {r.target: r for r in cmp.rows} if cmp is not None else {}
    judged = {c.target_id: c for c in v.claims} if v is not None else {}

    def shown(e: main_claims.ClaimEstimate) -> dict[str, Any]:
        out: dict[str, Any] = {"e": e, "status": None, "label": "not compared", "reproduced": ""}
        if e.target not in same:
            return out
        if v is not None:
            if c := judged.get(e.target):
                out |= {"status": c.status, "label": verdict.STATUS_LABEL[c.status] + (" (whole table)" if e.row is not None else ""), "reproduced": c.observed_raw or ""}
        elif r := rows.get(e.target):
            if e.row is None or e.col is None:
                out |= {"status": r.status, "label": STATUS_LABEL[r.status], "reproduced": r.reproduced_text if r.type != "table" else ""}
            elif r.cells and e.row < len(r.cells) and e.col < len(r.cells[e.row]):
                cell = r.cells[e.row][e.col]
                out |= {"status": cell.status, "label": STATUS_LABEL.get(cell.status, cell.status.replace("_", " ")), "reproduced": cell.reproduced}
        return out

    return {"claims": [{"claim": c, "hashes": [paper_export.digest(q.text) for q in c.quotes], "direct": [shown(e) for e in c.direct], "context": [shown(e) for e in c.context]} for c in view.claims],
            "search": view.search, "stale": view.stale, "by_person": all(c.by_person for c in view.claims), "mark": _claims_mark(view)}


def _claims_mark(view: main_claims.MainClaims | None) -> str:
    """What the section on main claims shows, kept in the report as a comment; empty when there is no such section."""
    return hashlib.sha256(json.dumps([[c.model_dump(mode="json") for c in view.claims], view.stale], sort_keys=True).encode()).hexdigest() if view else ""


def _step_settings(pkg: Package, plan: AnalysisPlan) -> step_settings.StepSettings | None:
    """What the paper leaves open in each step of the plan. Advice, so a file that can't be read doesn't stop the report."""
    if not plan.steps or pkg.load().reprocrowd.track == "original_code":
        return None
    try:
        return step_settings.load(pkg)
    except ApiError as e:
        log.warning("%s: the report leaves out the step settings: %s", pkg.id, e.message)
        return None


def _render(pkg: Package, targets: list, cmp: Comparison | None, st: CompareSettings, execution, *, plan: AnalysisPlan, rows, outputs: dict,
            step_edges: dict[str, list[str]] | None = None, dag_file: str | None = None, paper: PaperEvidence | None = None,
            exported: Manifest | None = None,
            validation: ValidationReport | None = None, code_checks: lint.CodeCheckReport | None = None, **context: Any) -> str:
    m = pkg.load()
    if cmp is not None and cmp.table_cells is None:  # recorded before the comparison counted table cells
        cmp = cmp.model_copy(update={"table_cells": table_cell_counts(cmp.rows)})
    context.setdefault("other", None)
    if context.get("edits") is None:
        context["edits"] = (package_provenance.export_redacted(pkg, exported) if exported is not None else
                            package_provenance.for_report(pkg, changed_settings=st != CompareSettings()))
    work: dict[str, Any] = pkg.read_json("metadata/openalex.json") if m.get("metadata-openalex") else {}
    inventory = exported if exported is not None else m
    # without the report, which can't state its own size and hash; the ZIP's list doesn't have it yet either
    listed = [r for r in inventory.resources if r.path != REPORT]
    files = {r.path for r in inventory.resources}
    # the copy uploaded without the inputs (publication_archive): its report says so instead of listing them
    inputs_left_out = sum(r.path not in files for r in m.by_kind("input")) if exported is not None else 0
    # original crops (targets/figures/, see figures.py) and the reproduction's files, linked by relative path
    originals = {f["target"]: f for f in figure_listing(pkg)}
    figures = {t.id: {"original": f"targets/figures/{t.id}.png" if f"targets/figures/{t.id}.png" in files else None, "reproduced": None,
                      "method": originals.get(t.id, {}).get("method"), "page": originals.get(t.id, {}).get("page")}
               for t in targets if t.type == "figure"}
    for row in cmp.rows if cmp else []:
        if row.target in figures and row.status == "figure":
            figures[row.target]["reproduced"] = row.reproduced_text
    llm_runs = []
    from .curation import Curation

    for kind in ("targets", "actions"):
        for run in Curation(pkg, kind).load().llm_runs:
            llm_runs.append({"kind": kind, "id": run.id, "model": run.call.model, "model_used": run.call.model_used, "vetting": run.call.vetting, "effort": run.call.effort, "profile": run.call.profile,
                             "entries": len(run.entries), "rejected": len(run.rejected), "disabled": run.disabled})
    docs = {}
    for r in m.by_kind("extraction"):
        try:
            docs[r.name] = get_extraction(pkg, r.name)[1]
        except Exception:  # unreadable extraction: passages show without text; validation reports it
            docs[r.name] = None
    passages = Passages(pkg, docs)
    target_refs = {t.id: [(ref.extraction, ref.id) for ref in t.refs] for t in targets}
    # Which step uses which: the recreation's workflow code (dag_file, read by code_dag), the original code's depends_on.
    dag_source = "original_code" if context.get("verdict") is not None else "code" if dag_file else "none"
    # The graph reads the workflow file on disk: say so when that isn't the run's (refresh_html refuses once the file changes
    # after the report, so the report recorded in execution.json is the one that discloses it)
    changed = {*(execution.stale or ()), *(execution.added_since_run or ())}
    workflow_changed = [f for f in (code_dag.TARGETS, code_dag.SNAKEFILE) if f in changed] if dag_source != "original_code" else []
    # Steps the workflow file has no target or rule for: the graph can't show what they use, so the report names them
    dag_unmatched = code_dag.unmatched(plan, step_edges or {}) if dag_source == "code" else []
    graph = provenance.build(m, passages, plan, rows, outputs, target_refs, include_text=paper is None, step_edges=step_edges)
    traces = {t.id: provenance.trace(graph, t.id) for t in targets}
    used_by: dict[str, list[str]] = {}
    for tid, tr in traces.items():
        for p in tr["passage"]:
            used_by.setdefault(f"{p['extraction']}:{p['id']}", []).append(tid)
    passage_list = sorted(({**n.data, "used_by": used_by.get(f"{n.data['extraction']}:{n.data['id']}", [])}
                           for n in graph.nodes.values() if n.kind == "passage"), key=lambda d: (d["extraction"], d["id"]))
    # passages that plan steps or opt-in assessments cite but no result uses: listed too, so every link resolves
    interp = context.get("interpretation")
    desc = context.get("descriptive")
    cited = [r for st in plan.steps for r in st.refs]
    if interp is not None:
        cited += [r for item in (*interp.claim_assessments, *interp.false_assurance_flags, *interp.paper_error_candidates, *interp.scope_and_limitations)
                  for r in item.paper_refs]
    if desc is not None:
        for item in [*desc.reported_analyses, *desc.shared_differences, *(d for a in desc.reported_analyses for d in [*a.dimensions, *a.shared_dimensions])]:
            for q in item.paper_evidence:
                if q.extraction and q.passage and ref_kind(q.passage) is not None:
                    cited.append(Ref(extraction=q.extraction, id=q.passage))
    claims = _main_claims(pkg, targets, cmp, context.get("verdict"))
    if claims is not None:
        cited += [Ref(extraction=p.extraction, id=p.id) for x in claims["claims"] for p in (*x["claim"].quotes, *x["claim"].not_extracted)]
    have = {(d["extraction"], d["id"]) for d in passage_list}
    extra = {(r.extraction, r.id): r for r in cited if (r.extraction, r.id) not in have}
    if paper:
        passage_list = [{**row.model_dump(), "used_by": used_by.get(f"{row.extraction}:{row.id}", [])} for row in paper.passages]
    elif extra:
        passage_list = sorted(passage_list + [{"extraction": e, "id": i, "text": passages.text(r), "used_by": []} for (e, i), r in extra.items()],
                              key=lambda d: (d["extraction"], d["id"]))
    v = context.get("verdict")
    checked, figure_claims, blocked_groups = [], [], {}
    for c in v.claims if v is not None else []:
        if c.type == "figure":
            figure_claims.append(c)
        elif c.status == "unverifiable_blocked":
            blocked_groups.setdefault(c.reason, []).append(c)
        else:
            checked.append(c)
    from .curation import load_frozen

    frozen = load_frozen(pkg)
    cov = coverage_mod.build(frozen, cmp, v) if frozen is not None else None
    context["checks"] = _checks(context, cmp)
    context["other_sections"] = [(c["anchor"], badges.KIND_LABEL[c["badge"].kind], "") for c in context["checks"] if c["other"] and c["anchor"]]
    spec = (context.get("original") or {}).get("spec")
    tpl = context.get("tpl")
    disclosure = repairs.disclosure(pkg, spec) if v is not None else {"patches": [], "ports": []}
    code_checks = code_checks if code_checks is not None else lint.check_package(pkg)
    validation = validation if validation is not None else validate_package(pkg, code_checks=code_checks)
    attempts_file = attempts.load(pkg) if v is None else None
    attempts_summary = attempts.summarize(pkg, attempts_file, {t.id: t.description for t in targets}) if attempts_file else None
    first_jobs = [j for j in attempts_file.attempts[0].agent_jobs if j.status != "not_started"] if attempts_summary else []
    attempts_blinding = next((j.blinding for j in first_jobs if j.blinding.status == attempts_file.attempts[0].blinding_status),
                             first_jobs[-1].blinding if first_jobs else None)
    assistants = [j for j in jobs.list_jobs(pkg) if j.type == "original_code_assist"] if v is not None and not paper else []
    refusals = _revision_refusals(pkg, execution.run["id"]) if attempts_summary and execution.run else []
    snapshots = [x["vetting"] for x in llm_runs]
    snapshots.extend(j.vetting for j in [context.get("codegen"), *assistants] if j)
    snapshots.extend(a.provenance.vetting for a in (interp, desc) if a)
    has_benchmark = any(isinstance(s, ModelBenchmark) and s.benchmark for s in snapshots)
    from . import extraction_stage

    repeated, inconsistent = same_results.for_report(pkg, targets)
    return template_env().get_template("_report.html.j2").render(
        title=_report_title(m, work, docs, pkg), identifiers=m.reprocrowd.identifiers,
        authors=", ".join(a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])),
        generated_at=now().isoformat(), evidence=execution, cmp=cmp, settings=st, labels=STATUS_LABEL, units_text=units_text, furthest_off=furthest_off, rounding_rule=rounding_rule(st), partial_rule=partial_rule(st), n_match=matched_count(cmp.summary) if cmp else 0, targets={t.id: t for t in targets}, bundles=frozen.bundles if frozen is not None else [],
        plan=plan, open_settings=_step_settings(pkg, plan), svg=provenance.svg(graph), lineage=graph.lineage(), dag_source=dag_source,
        dag_file=dag_file, dag_unmatched=dag_unmatched, workflow_changed=workflow_changed,
        data_start=data_sources.statement(pkg, execution, spec, tpl.master if tpl else None, {t.id for t in targets}),
        traces=traces, colors=provenance.COLORS, run=_last_run(pkg),
        assistants=assistants, has_benchmark=has_benchmark,
        inputs=m.by_kind("input"), extractions=m.by_kind("extraction"), fulltexts=m.by_kind("fulltext"), llm_runs=llm_runs,
        figures=figures, validation=validation, code_checks=code_checks, resources=sorted(listed, key=lambda r: r.path),
        interpretation_prompt_problem=interpretation.saved_prompt(pkg, interp)[1] if interp is not None else None,
        interp_labels=_INTERP_LABELS, desc_labels=_DESC_LABELS, desc_dims=DIMENSION_ORDER,
        css=Markup((Path(__file__).parent / "templates" / "_report.css").read_text(encoding="utf-8")), passage_list=passage_list,
        passage_anchors={f"{d['extraction']}:{d['id']}" for d in passage_list}, paper_export=paper, inventory=_inventory(listed), checked_claims=checked, figure_claims=figure_claims,
        blocked_groups=sorted(blocked_groups.items(), key=lambda kv: -len(kv[1])), disclosure=disclosure, inputs_left_out=inputs_left_out,
        corrected=any(attempts.is_correction(j) for j in first_jobs),
        revision_refusals=refusals, attempts=attempts_summary, attempts_file=attempts_file, attempts_blinding=attempts_blinding, attempts_sha=evidence.digest(pkg, attempts.FILE),
        blinding_labels=BLINDING_LABELS, basis_labels=REVISION_BASIS_LABELS, change_labels=_CHANGE_LABELS, run_labels=_RUN_LABELS, coverage=cov, why_not=coverage_mod.WHY_NOT,
        extraction_snapshot=extraction_stage.snapshot_ref(pkg),
        repeated=repeated, inconsistent=inconsistent, reporting_mark=_reporting_mark(repeated, inconsistent),
        main_claims=claims, **context)


@lru_cache(maxsize=1)
def template_env() -> Environment:
    """The report templates' environment: strict, autoescaped, with the report's filters and globals. Shared, so that each
    template is compiled once (and again if its file changes)."""
    env = Environment(loader=PackageLoader("reprocrowd", "templates"), undefined=StrictUndefined, autoescape=True, trim_blocks=True, lstrip_blocks=True)
    env.globals.update(badge_svg=badges.svg, badge_level=badges.LEVEL_LABEL, badge_kind=badges.KIND_LABEL, package_label=verdict.PACKAGE_LABEL)
    env.filters.update(by_finding=by_finding, absolute_text=absolute_text, relative_text=relative_text, model_label=model_label, vetting_label=vetted_models.label, plain_reason=plain_reason, prose=prose, id_ranges=id_ranges, status_groups=status_groups, shortdate=shortdate, shorthash=shorthash, filesize=_filesize)
    return env


def _checks(context: dict[str, Any], cmp: Comparison | None) -> list[dict[str, Any]]:
    """The three checks in report order, each with its badge, the section that reports it (None: no section) and whether it
    comes from the other track's package."""
    v, other = context.get("verdict"), context.get("other")
    theirs = {b.kind: b for b in other.badges} if other is not None else {}

    def check(b: Badge, anchor: str | None, *, from_other: bool = False, marked: bool = False) -> dict[str, Any]:
        return {"badge": b, "anchor": anchor, "other": from_other, "marked": marked}

    def from_other(kind: str, anchor: str, missing: str) -> dict[str, Any]:
        if kind not in theirs:
            return check(badges.not_assessed(kind, missing), None)  # type: ignore[arg-type]
        b = theirs[kind]
        return check(b, anchor if b.level != "not_assessed" else None, from_other=True)

    if v is not None:
        desc, desc_stale = context.get("descriptive"), context.get("descriptive_stale")
        own_desc = (check(badges.descriptive(desc), "descriptive-reproducibility", marked=True) if desc is not None else
                    check(badges.not_assessed("descriptive", "The saved check is out of date; regenerate it."), "descriptive-reproducibility")
                    if desc_stale else check(badges.not_assessed("descriptive", "Not run."), None))
        return [check(badges.computational(v), "computational"), own_desc,
                from_other("recreation", "recreation", "This reproduction's folder has no Recreation package.")]
    return [from_other("computational", "computational", "This reproduction's folder has no Computational package."),
            from_other("descriptive", "descriptive", "It checks the authors' code, so it needs a Computational package."),
            check(badges.recreation(cmp), "recreation")]


def _inventory(resources) -> list[dict[str, Any]]:
    """The package's files, summarised by kind (inputs by role, and whether they are used), with the most common folders."""
    groups: dict[tuple, dict[str, Any]] = {}
    for r in resources:
        meta = r.reprocrowd
        if meta.kind == "input":
            key = ("input", getattr(meta, "role", None) or "other", bool(getattr(meta, "used", True)))
            label = f"Inputs · {key[1]}" + ("" if key[2] else " (not used)")
        else:
            key = (meta.kind or "other",)
            label = (meta.kind or "other").replace("_", " ").capitalize()
        g = groups.setdefault(key, {"label": label, "count": 0, "bytes": 0, "folders": {}})
        g["count"] += 1
        g["bytes"] += r.bytes
        folder = r.path.rsplit("/", 1)[0] + "/" if "/" in r.path else "(top level)"
        g["folders"][folder] = g["folders"].get(folder, 0) + 1
    out = []
    for key in sorted(groups, key=lambda k: (k[0] != "input", k)):
        g = groups[key]
        g["folders"] = sorted(g["folders"].items(), key=lambda kv: (-kv[1], kv[0]))
        g["size"] = _filesize(g.pop("bytes"))
        out.append(g)
    return out


def _write_export(pkg: Package, m: Manifest, name: str, rel: str, data: Any, *, schema: str) -> None:
    """Write an export record the archive is built with. One that comes out byte for byte the same keeps its entry in the
    file list, ``added_at`` included: the archive's basis covers every entry, so an unchanged package keeps the basis of
    its last ZIP even when the next build fails (#246)."""
    raw, old, path = dump_json(data), m.get(name), pkg.path(rel)
    if (old is not None and old.path == rel and old.jsonSchema == schema_path(schema) and old.reprocrowd.kind == "export"
            and old.hash == "sha256:" + hashlib.sha256(raw).hexdigest() and path.is_file() and path.read_bytes() == raw):
        pkg.ensure_schema(m, schema)
        return
    pkg.write_json(m, name, rel, data, schema=schema, meta=OtherMeta(kind="export", added_at=now()))


def _reporting_mark(repeated: int, inconsistent: list) -> str:
    """What the section on inconsistent reporting shows, kept in the report as a comment; empty when there is no such section."""
    return f"{repeated}: " + "; ".join(" = ".join(f"{s.ref.key} {s.comparator or ''}{s.printed}" for s in g) for g in inconsistent) if inconsistent else ""


def shown_snapshot(html: str) -> tuple[str, str] | None:
    """The number and hash of the extraction snapshot a report was written from."""
    shown = re.search(r"<!--rc:extraction (\S+) (\S+)-->", html)
    return (shown[1], shown[2]) if shown else None


def write_archive(pkg: Package) -> ArchiveInfo:
    from . import shared_extraction  # avoid import cycles

    jobs.ensure_idle(pkg)
    shared_extraction.require_current(pkg)
    # one lock from the checks to the archive's record: a resource registered meanwhile (another request) would be in the
    # ZIP but not in licenses.json. The lock is re-entrant, so the edits inside take it again.
    with pkg.locked():
        m = pkg.load()
        if not m.get("report"):
            raise conflict("report_missing", "create the report first (PUT …/report)")
        # Before anything is written, and outside the refusal below that withdraws the earlier ZIP: this refusal says nothing
        # about that ZIP, which keeps its record (its own checks run when it is downloaded or sent).
        evidence.require_fresh_run(pkg)
        code_checks: lint.CodeCheckReport | None = None
        val: ValidationReport | None = None
        if m.reprocrowd.track == "original_code":
            code_checks = lint.check_package(pkg)
            val = validate_package(pkg, code_checks=code_checks)
        cmp, v = recorded(pkg, validation=val)
        if cmp is None and v is not None and v.package_status != "blocked":
            # an inconclusive verdict is a finding when results were compared; a run that extracted none has nothing to share
            raise conflict("results_missing", "the run extracted no results for the targets, so its report stays local; fix the scripts or "
                                              "the mappings and run again")
        current_interp = interpretation.require_current_if_present(pkg, cmp=cmp, v=v)
        current_desc = descriptive.require_current(pkg)
        html_on_disk = pkg.path(REPORT).read_text(encoding="utf-8")
        for kind, current, label, filename in (
            ("interpretation", current_interp, "interpretive assessment", interpretation.FILE),
            ("descriptive", current_desc, "descriptive reproducibility check", descriptive.FILE),
        ):
            shown = shown_block(html_on_disk, kind)
            if shown and (current is None or current.provenance.llm_call_id != shown):
                raise conflict("report_stale", f"report.html shows a {label} that isn't the current {filename}; regenerate the report before archiving")
        targets = frozen_targets(pkg)
        from . import extraction_stage

        ref = extraction_stage.snapshot_ref(pkg)
        if shown_snapshot(html_on_disk) != ((str(ref.snapshot_number), ref.snapshot_sha256) if ref else None):
            raise conflict("report_stale", "The applied extraction snapshot changed. Regenerate the report before archiving.")
        shown_mark = re.search(r"<!--rc:reporting (.*?)-->", html_on_disk)
        if (shown_mark[1] if shown_mark else "") != str(escape(_reporting_mark(*same_results.for_report(pkg, targets)))):
            raise conflict("report_stale", "the linked results whose printed values contradict each other have changed since the report was "
                                           "written; regenerate the report before archiving")
        shown_claims = re.search(r"<!--rc:main-claims (\w*)-->", html_on_disk)
        if (shown_claims[1] if shown_claims else "") != _claims_mark(main_claims.for_report(pkg, targets)[0]):
            raise conflict("report_stale", "the paper's main claims or the estimates behind them have changed since the report was written; "
                                           "regenerate the report before archiving")
        if val is None:
            code_checks = lint.check_package(pkg)
            val = validate_package(pkg, code_checks=code_checks)
        if not val.valid:
            raise conflict("package_invalid", "the package doesn't validate; fix it before archiving",
                           {"errors": [e.model_dump(exclude_none=True) for e in val.errors][:50]})
        refuse_replaced_extractions(pkg)
        patch = repairs.patch_record(pkg) if v is not None else None  # before anything is written: refused if it can't be replayed
        with pkg.edit() as m:  # inputs.json: the input list in the package database's format
            entries = [InputEntry(path=r.path, role=r.reprocrowd.role, note=r.reprocrowd.note, used=r.reprocrowd.used,
                                  archive=m.get(r.reprocrowd.archive).path if r.reprocrowd.archive and m.get(r.reprocrowd.archive) else None)
                       for r in m.by_kind("input")]
            _write_export(pkg, m, "inputs-list", "inputs.json", InputsList(inputs=entries), schema="inputs")
        with pkg.edit() as m:
            pkg.ensure_schema(m, "licenses")
        licenses = licensing.license_map(pkg)  # which licence applies to which file, including the schema copy just added
        with pkg.edit() as m:
            _write_export(pkg, m, "licenses", licensing.FILE, licenses.model_dump(mode="json"), schema="licenses")
        if any(w.stage == "semantic" and any(tok in w.message for tok in ("inputs.json", licensing.FILE, "inputs.schema.json", "licenses.schema.json"))
               for w in val.warnings):
            val = validate_package(pkg, code_checks=code_checks)
        if v is not None:
            spec = original_code.load_spec(pkg)
            plan = provenance.original_code_plan(spec, original_code.staging_map(pkg, spec))[0] if spec else AnalysisPlan(steps=[])
        else:
            plan = versions.read("analysis-plan", pkg.read_json("analysis_plan.json"))
        try:
            return publication_archive.build(
                pkg, m, targets, plan,
                lambda paper, exported, edits: render_html(
                    pkg, paper=paper, exported=exported, edits=edits, descriptive_check=current_desc,
                    _verified=(cmp, v), _validation=val, _code_checks=code_checks,
                ),
                patch=patch,
            )
        except ApiError as error:
            # A refusal (a verbatim passage, a copy of a local-only file, a file that can't be checked) would refuse the
            # earlier ZIP too, for instance after an update made a check stricter: withdraw its record so it can't be shared.
            # A failure of the build itself (500) leaves the earlier ZIPs as they were.
            if error.status == 409:
                with pkg.edit() as current:
                    current.reprocrowd.archive = None
            raise


def require_archive_matches(pkg: Package, *, _shared_checked: bool = False) -> Path:
    """The current shareable archive, checked before opening for download."""
    if not _shared_checked:
        from . import shared_extraction  # avoid import cycles

        shared_extraction.require_current(pkg)
    with pkg.locked():
        path = archive_path(pkg)
        evidence.require_fresh_run(pkg)  # the ZIP's code and inputs must still be what the run launched from
        cmp, v = recorded(pkg)
        interpretation.require_publishable(pkg, cmp=cmp, v=v, recorded_checked=True)
        descriptive.require_current(pkg)
        publication_archive.require_comparison_matches(pkg, path, publication_archive.manifest(pkg, path))
        publication_archive.verify_bytes(pkg, path)
        return path


def archive_path(pkg: Package) -> Path:
    info = pkg.load().reprocrowd.archive
    if info is None or not pkg.path(info.path).exists():
        raise conflict("archive_missing", "create the archive first (PUT …/archive)")
    return pkg.path(info.path)


def recorded(pkg: Package, *, validation: ValidationReport | None = None) -> tuple[Comparison | None, PackageVerdict | None]:
    """What the report publishes, refused (``report_stale``) if the package has moved on: the comparison, and for original code
    the verdict. An original-code package without results (blocked, or a run that extracted nothing) has no comparison."""
    with pkg.locked():
        if pkg.load().reprocrowd.track != "original_code":
            return recorded_comparison(pkg), None
        live = evidence.collect(pkg)
        v = recorded_verdict(pkg, live=live, validation=validation)
        if v.basis.results_sha256 is None:  # blocked, or a run that extracted nothing
            if pkg.path(COMPARISON).exists():
                raise conflict("report_stale", "there is a comparison but no results; regenerate the report and archive")
            return None, v
        return recorded_comparison(pkg, live_evidence=live), v


def recorded_verdict(pkg: Package, *, live: Any = None, validation: ValidationReport | None = None) -> PackageVerdict:
    """Check that the published verdict and evidence are current."""
    if not pkg.path("evidence/execution.json").exists():
        raise conflict("report_stale", "there is no execution evidence; regenerate the report and archive")
    with pkg.locked():
        live_ev = live.model_copy(deep=True) if live is not None else evidence.collect(pkg)
        v = verdict.require_current(pkg, live_ev, validation=validation)
        live_ev.log_path = None  # working logs are deliberately excluded from the published evidence
        live_ev.verdict_summary = verdict.summary(v)
        published = pkg.read_json("evidence/execution.json")
    if published != live_ev.model_dump(mode="json", exclude_none=True):
        raise conflict("report_stale", "the run, the code or the inputs changed since the report; regenerate the report and archive")
    return v


def recorded_comparison(pkg: Package, *, live_evidence: Any = None) -> Comparison:
    """The comparison published with the report, never a default recomputation."""
    if not pkg.path(COMPARISON).exists():
        raise conflict("report_stale", "create or regenerate the report before archiving or depositing")
    try:
        saved = versions.read("comparison", pkg.read_json(COMPARISON))
    except ValueError as error:
        raise conflict("report_stale", "the recorded comparison is invalid; regenerate the report and archive") from error
    if pkg.path("evidence/execution.json").exists():
        published = pkg.read_json("evidence/execution.json")
        latest = evidence.latest_run(pkg)
        if latest and (published.get("run") or {}).get("id") != latest.id:
            raise conflict("report_stale", "a newer run exists; regenerate the report and archive")
        # The archived evidence must still describe the scripts and inputs that are archived with it.
        if live_evidence is None:
            live_evidence = evidence.collect(pkg)
        if (published.get("stale") != live_evidence.stale or
                published.get("added_since_run", []) != live_evidence.added_since_run or
                published.get("stale_hashes", {}) != live_evidence.stale_hashes):  # a stale file edited again
            raise conflict("report_stale", "scripts or inputs changed since the report; regenerate the report and archive")
    if saved.basis is None:
        raise conflict("report_stale", "this report predates recorded comparisons; regenerate the report and archive")
    if pkg.load().reprocrowd.track != "original_code" and pkg.path(REPORT).is_file() and shown_attempts(pkg.path(REPORT).read_text(encoding="utf-8")) != evidence.digest(pkg, attempts.FILE):
        raise conflict("report_stale", "the record of attempts changed since the report; regenerate the report and archive")
    if (saved.basis.results_sha256 != evidence.digest(pkg, RESULTS) or
            saved.basis.results_schema_sha256 != evidence.digest(pkg, "results_schema.json")):
        raise conflict("report_stale", "results or targets changed; regenerate the report and archive")
    if pkg.load().reprocrowd.track == "original_code":  # after the hash check: the frozen targets are the recorded ones
        try:
            spec = original_code.load_spec(pkg)
        except ValueError as error:
            raise conflict("package_invalid", f"{original_code.FILE} can't be read: {error}") from error
        unsupported = original_code.unsupported_predicates(spec, frozen_targets(pkg))
        if any(r.target in unsupported and r.status != "missing" for r in saved.rows):
            # recorded before such predicates were refused: it compares the answer one named
            raise conflict("report_stale", "the recorded comparison counts a result of a predicate that can give an answer its output "
                           "doesn't establish; regenerate the report and archive")
    if min(int(p.rsplit("/", 1)[1]) for p in (saved.policy, saved.basis.policy) if p) < 8 and pkg.load().reprocrowd.track != "original_code" and _recreation_intervals(pkg):
        # earlier policies let a recreation script's own interval upgrade a deviation to a match
        raise conflict("report_stale", "the recorded comparison accepted an interval the recreation script declared; regenerate the report and archive")
    return saved


def _recreation_intervals(pkg: Package) -> list[str]:
    try:
        return declared_intervals(pkg.read_json(RESULTS))
    except (OSError, ValueError):
        return []

