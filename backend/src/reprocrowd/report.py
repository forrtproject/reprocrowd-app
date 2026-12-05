"""The reproduction report (report.html + comparison.json) and the package archive (ZIP).

The report is rendered from templates/_report.html.j2. The archive holds exactly what the manifest lists
(datapackage.json + every resource), so it is a valid Frictionless zipped data package. It is only built
from a package that passes validation, and its hash is recorded in the manifest for submission.
"""
from __future__ import annotations

import logging
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup, escape

from . import evidence, interpretation, jobs, licensing, lint, original_code, repairs, verdict
from .errors import conflict
from .figures import listing as figure_listing
from .package import MANIFEST, Package, atomic_write, sha256_file, slug
from .run import RESULTS, comparison, frozen_targets
from .schemas.common import now
from . import provenance
from .extractions import Passages
from .extractions import get as get_extraction
from .schemas.comparison import STATUS_LABEL, CompareSettings, Comparison
from .schemas.exports import AnalysisPlan, InputEntry, InputsList
from .schemas.interpretation import (
    CATEGORY_LABEL,
    FALSE_ASSURANCE_LABEL,
    IMPACT_LABEL,
    OVERALL_LABEL,
    REPRODUCIBILITY_LABEL,
    Interpretation,
)
from .schemas.manifest import ArchiveInfo, OtherMeta
from .schemas.original_code import PackageVerdict
from .scripts import current_template
from .validation import validate_package

REPORT = "report.html"
log = logging.getLogger(__name__)
COMPARISON = "comparison.json"
ARCHIVE_DIR = "archive"

_INTERP_LABELS = {
    "overall": OVERALL_LABEL,
    "reproducibility": REPRODUCIBILITY_LABEL,
    "category": CATEGORY_LABEL,
    "impact": IMPACT_LABEL,
    "false_assurance": FALSE_ASSURANCE_LABEL,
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


_INTERP_BLOCK = re.compile(r"<!--rc:interpretation(?: id=([\w.:-]+))?-->(.*?)<!--/rc:interpretation-->", re.S)


def shown_interpretation(html: str) -> str | None:
    """The id (its LLM call) of the assessment report.html shows; None if it shows none (or only a notice)."""
    return next((m[1] or "?" for m in _INTERP_BLOCK.finditer(html) if 'class="ai"' in m[2]), None)


def has_live_interpretation(html: str) -> bool:
    return shown_interpretation(html) is not None


def strip_interpretation(html: str, reason: str) -> str:
    """report.html without the assessment: the section becomes a notice (same id and number, so the contents still link to it)."""
    def notice(m: re.Match) -> str:
        if "<section" not in m[2]:
            return ""  # the byline
        num = re.search(r'<span class="num">(\d+)</span>', m[2])
        return ('<!--rc:interpretation--><section id="interpretive-assessment" class="ai stale">'
                '<p class="ai-kicker">Interpretive assessment · withdrawn</p>'
                f'<h2>{num[0] if num else ""}Interpretive assessment</h2><p class="ai-label">{escape(reason)} '
                'The LLM-assisted assessment is not shown.</p></section><!--/rc:interpretation-->')
    return _INTERP_BLOCK.sub(notice, html)


def withdraw_interpretation(pkg: Package, reason: str) -> None:
    """Take the assessment out of report.html on disk, by text: it works when the report can't be re-rendered (report_stale)."""
    with pkg.locked():
        p = pkg.path(REPORT)
        m = pkg.load()
        if m.get("report") and p.is_file() and has_live_interpretation(html := p.read_text(encoding="utf-8")):
            with pkg.edit() as m:
                _put_report(pkg, m, strip_interpretation(html, reason))


def _withdrawal(pkg: Package, shown: str) -> str | None:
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


def served_html(pkg: Package) -> str:
    """report.html as served: an assessment that was removed, or no longer matches the package, is left out (in this response;
    the file itself is rewritten by reconcile_interpretation, a new report or a new assessment)."""
    html = pkg.path(REPORT).read_text(encoding="utf-8")
    if (shown := shown_interpretation(html)) and (why := _withdrawal(pkg, shown)):
        return strip_interpretation(html, why)
    return html


def reconcile_interpretation(pkg: Package) -> None:
    """After a change that can make the assessment out of date (a finished job, a figure attestation): take it out of
    report.html on disk as well. Never raises: the served report and the archive check it again."""
    p = pkg.path(REPORT)
    try:
        if not p.is_file() or b"<!--rc:interpretation" not in p.read_bytes():
            return  # the usual case, without the lock
        with pkg.locked():
            if (shown := shown_interpretation(p.read_text(encoding="utf-8"))) and (why := _withdrawal(pkg, shown)):
                withdraw_interpretation(pkg, why)
    except Exception:
        log.exception("could not reconcile report.html with interpretation.json")


def _last_run(pkg: Package):
    return evidence.latest_run(pkg)


def write_report(pkg: Package, st: CompareSettings) -> dict[str, Any]:
    jobs.ensure_idle(pkg)
    with pkg.locked():  # also against a concurrent change of interpretation.json (generate, delete)
        if pkg.load().reprocrowd.track == "original_code":
            return _write_original_code(pkg, st)
        return _write_recreation(pkg, st)


def _write_recreation(pkg: Package, st: CompareSettings) -> dict[str, Any]:
    tpl = current_template(pkg)
    cmp = comparison(pkg, st)  # raises script_missing / results_missing
    execution = evidence.write(pkg)
    targets = frozen_targets(pkg)
    plan = AnalysisPlan.model_validate(pkg.read_json("analysis_plan.json"))
    raw_out = pkg.read_json(RESULTS)
    raw_out = raw_out if isinstance(raw_out, dict) else {}
    outputs = {r.get("id"): r.get("step") for r in raw_out.get("results", []) if isinstance(r, dict)}
    codegen = [j for j in jobs.list_jobs(pkg) if j.type == "codegen"]
    numeric = [r for r in cmp.rows if r.type != "figure"]
    interp, interp_stale = _interpretation_context(pkg, cmp, None)
    html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=cmp, outputs=outputs, tpl=tpl, codegen=codegen[-1] if codegen else None,
                   reproduced=sum(r.status in ("match", "within") for r in numeric), numeric=len(numeric), verdict=None, original=None,
                   interpretation=interp, interpretation_stale=interp_stale)
    with pkg.edit() as m:
        _put_report(pkg, m, html)
        pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
    return _result(cmp, numeric, interp=interp, interp_stale=interp_stale)


def _result(cmp: Comparison | None, numeric: list, *, interp: Interpretation | None = None, interp_stale: str | None = None) -> dict[str, Any]:
    summary = cmp.summary if cmp else {}
    return {"path": REPORT, "comparison": COMPARISON if cmp else None, "summary": summary, "matched": summary.get("match", 0),
            "within": summary.get("within", 0), "reproduced": f"{summary.get('match', 0)}/{len(numeric)}",
            "interpretation": interpretation.FILE if interp is not None else None, "interpretation_stale": bool(interp_stale)}


def _put_report(pkg: Package, m, html: str) -> None:
    atomic_write(pkg.path(REPORT), html.encode())
    pkg.put(m, pkg.describe("report", REPORT, type="file", format="html", mediatype="text/html", meta=OtherMeta(kind="report", added_at=now())))


def _write_original_code(pkg: Package, st: CompareSettings) -> dict[str, Any]:
    """The verdict first: it never depends on the comparison's settings, nor on files written here. A blocked package gets a
    report without results and without a comparison."""
    targets = frozen_targets(pkg)  # raises script_missing
    v = verdict.evaluate(pkg)
    cmp = None
    if pkg.path(RESULTS).is_file() or v.package_status != "blocked":
        cmp = comparison(pkg, st)  # raises results_missing
    try:
        spec = original_code.load_spec(pkg)
    except ValueError as e:
        raise conflict("package_invalid", f"{original_code.FILE} can't be read: {e}")
    execution = evidence.write(pkg, verdict.summary(v))
    plan = AnalysisPlan(steps=[])
    if spec:
        plan = provenance.original_code_plan(spec, original_code.staging_map(pkg, spec))
    rows = [provenance.TargetNode(t.id, t.description, c.status, verdict.STATUS_LABEL[c.status]) for t, c in zip(targets, v.claims)]
    original = {"spec": spec, "status_label": verdict.STATUS_LABEL, "package_label": verdict.PACKAGE_LABEL, "claims": {c.target_id: c for c in v.claims},
                "rows": {r.target: r for r in cmp.rows} if cmp else {}, 
                "ports": [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []}
    numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
    interp, interp_stale = _interpretation_context(pkg, cmp, v)
    html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=rows, outputs={}, tpl=None, codegen=None, reproduced=0, numeric=len(numeric),
                   verdict=v, original=original, interpretation=interp, interpretation_stale=interp_stale)
    with pkg.edit() as m:
        _put_report(pkg, m, html)
        pkg.write_json(m, verdict.RESOURCE, verdict.FILE, v, schema="verdict", meta=OtherMeta(kind="report", added_at=now()))
        if cmp:
            pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        else:  # of earlier results
            if m.get("comparison"):
                pkg.remove(m, "comparison")
            pkg.path(COMPARISON).unlink(missing_ok=True)
    return _result(cmp, numeric, interp=interp, interp_stale=interp_stale) | {"verdict": verdict.FILE, "package_status": v.package_status, "claim_counts": v.counts}


def refresh_html(pkg: Package) -> None:
    """Re-render only report.html from the already-recorded deterministic files (comparison.json, verdict.json,
    evidence/execution.json) plus the current interpretation.json. Never modifies deterministic JSON outputs."""
    with pkg.locked():
        html = render_html(pkg)
        with pkg.edit() as m:
            _put_report(pkg, m, html)


def render_html(pkg: Package, *, assessment: Interpretation | None = None) -> str:
    """report.html as refresh_html would write it; writes nothing. ``assessment``: render this one (being saved) instead of
    interpretation.json."""
    from .schemas.evidence import ExecutionEvidence

    with pkg.locked():
        cmp, v = recorded(pkg)
        targets = frozen_targets(pkg)
        execution = ExecutionEvidence.model_validate(pkg.read_json("evidence/execution.json"))
        st = cmp.settings if cmp else CompareSettings()
        interp, interp_stale = (assessment, None) if assessment is not None else _interpretation_context(pkg, cmp, v)
        if v is not None:
            try:
                spec = original_code.load_spec(pkg)
            except ValueError as e:
                raise conflict("package_invalid", f"{original_code.FILE} can't be read: {e}")
            plan = provenance.original_code_plan(spec, original_code.staging_map(pkg, spec)) if spec else AnalysisPlan(steps=[])
            rows = [provenance.TargetNode(t.id, t.description, c.status, verdict.STATUS_LABEL[c.status]) for t, c in zip(targets, v.claims)]
            original = {"spec": spec, "status_label": verdict.STATUS_LABEL, "package_label": verdict.PACKAGE_LABEL, "claims": {c.target_id: c for c in v.claims},
                        "rows": {r.target: r for r in cmp.rows} if cmp else {}, 
                        "ports": [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []}
            numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
            html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=rows, outputs={}, tpl=None, codegen=None, reproduced=0, numeric=len(numeric),
                           verdict=v, original=original, interpretation=interp, interpretation_stale=interp_stale)
        else:
            tpl = current_template(pkg)
            plan = AnalysisPlan.model_validate(pkg.read_json("analysis_plan.json"))
            raw_out = pkg.read_json(RESULTS)
            raw_out = raw_out if isinstance(raw_out, dict) else {}
            outputs = {r.get("id"): r.get("step") for r in raw_out.get("results", []) if isinstance(r, dict)}
            codegen = [j for j in jobs.list_jobs(pkg) if j.type == "codegen"]
            numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
            html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=cmp, outputs=outputs, tpl=tpl, codegen=codegen[-1] if codegen else None,
                           reproduced=sum(r.status in ("match", "within") for r in numeric), numeric=len(numeric), verdict=None, original=None,
                           interpretation=interp, interpretation_stale=interp_stale)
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


def _render(pkg: Package, targets: list, cmp: Comparison | None, st: CompareSettings, execution, *, plan: AnalysisPlan, rows, outputs: dict,
            **context: Any) -> str:
    m = pkg.load()
    work: dict[str, Any] = pkg.read_json("metadata/openalex.json") if m.get("metadata-openalex") else {}
    files = {r.path for r in m.resources}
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
            llm_runs.append({"kind": kind, "id": run.id, "model": run.call.model, "effort": run.call.effort, "profile": run.call.profile,
                             "entries": len(run.entries), "rejected": len(run.rejected), "disabled": run.disabled})
    docs = {}
    for r in m.by_kind("extraction"):
        try:
            docs[r.name] = get_extraction(pkg, r.name)[1]
        except Exception:  # unreadable extraction: passages show without text; validation reports it
            docs[r.name] = None
    passages = Passages(pkg, docs)
    target_refs = {t.id: [(ref.extraction, ref.id) for ref in t.refs] for t in targets}
    graph = provenance.build(m, passages, plan, rows, outputs, target_refs)
    traces = {t.id: provenance.trace(graph, t.id) for t in targets}
    used_by: dict[str, list[str]] = {}
    for tid, tr in traces.items():
        for p in tr["passage"]:
            used_by.setdefault(f"{p['extraction']}:{p['id']}", []).append(tid)
    passage_list = sorted(({**n.data, "used_by": used_by.get(f"{n.data['extraction']}:{n.data['id']}", [])}
                           for n in graph.nodes.values() if n.kind == "passage"), key=lambda d: (d["extraction"], d["id"]))
    # passages that plan steps or the assessment cite but no result uses: listed too, so every link resolves
    interp = context.get("interpretation")
    cited = [r for st in plan.steps for r in st.refs]
    if interp is not None:
        cited += [r for item in (*interp.claim_assessments, *interp.false_assurance_flags, *interp.paper_error_candidates, *interp.scope_and_limitations)
                  for r in item.paper_refs]
    have = {(d["extraction"], d["id"]) for d in passage_list}
    extra = {(r.extraction, r.id): r for r in cited if (r.extraction, r.id) not in have}
    if extra:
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
    spec = (context.get("original") or {}).get("spec")
    disclosure = repairs.disclosure(pkg, spec) if v is not None else {"patches": [], "ports": []}
    code_checks = lint.check_package(pkg)
    validation = validate_package(pkg, code_checks=code_checks)
    env = Environment(loader=PackageLoader("reprocrowd", "templates"), undefined=StrictUndefined, autoescape=True, trim_blocks=True, lstrip_blocks=True)
    env.filters.update(plain_reason=plain_reason, prose=prose, id_ranges=id_ranges, status_groups=status_groups, shortdate=shortdate, shorthash=shorthash, filesize=_filesize)
    return env.get_template("_report.html.j2").render(
        title=_report_title(m, work, docs, pkg), identifiers=m.reprocrowd.identifiers,
        authors=", ".join(a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])),
        generated_at=now().isoformat(), evidence=execution, cmp=cmp, settings=st, labels=STATUS_LABEL, targets={t.id: t for t in targets},
        plan=plan, source_text=lambda refs: " ".join(t for t in map(passages.text, refs) if t), svg=provenance.svg(graph), lineage=graph.lineage(),
        traces=traces, colors=provenance.COLORS, run=_last_run(pkg),
        inputs=m.by_kind("input"), extractions=m.by_kind("extraction"), fulltexts=m.by_kind("fulltext"), llm_runs=llm_runs,
        figures=figures, validation=validation, code_checks=code_checks, resources=sorted(m.resources, key=lambda r: r.path),
        interp_labels=_INTERP_LABELS, css=Markup((Path(__file__).parent / "templates" / "_report.css").read_text(encoding="utf-8")), passage_list=passage_list, inventory=_inventory(m), checked_claims=checked, figure_claims=figure_claims,
        blocked_groups=sorted(blocked_groups.items(), key=lambda kv: -len(kv[1])), disclosure=disclosure, **context)


def _inventory(m) -> list[dict[str, Any]]:
    """Every file of the package, summarised by kind (inputs by role, and whether they are used), with the most common folders."""
    groups: dict[tuple, dict[str, Any]] = {}
    for r in m.resources:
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


def write_archive(pkg: Package) -> ArchiveInfo:
    jobs.ensure_idle(pkg)
    # one lock from the checks to the archive's record: a resource registered meanwhile (another request) would be in the
    # ZIP but not in licenses.json. The lock is re-entrant, so the edits inside take it again.
    with pkg.locked():
        m = pkg.load()
        if not m.get("report"):
            raise conflict("report_missing", "create the report first (PUT …/report)")
        cmp, v = recorded(pkg)
        current = interpretation.require_current_if_present(pkg, cmp=cmp, v=v)
        shown = shown_interpretation(pkg.path(REPORT).read_text(encoding="utf-8"))
        if shown and (current is None or current.provenance.llm_call_id != shown):
            raise conflict("report_stale", "report.html shows an interpretive assessment that isn't the current interpretation.json; regenerate the report before archiving")
        report = validate_package(pkg)
        if not report.valid:
            raise conflict("package_invalid", "the package doesn't validate; fix it before archiving",
                           {"errors": [e.model_dump(exclude_none=True) for e in report.errors][:50]})
        with pkg.edit() as m:  # inputs.json: the input list in the package database's format
            entries = [InputEntry(path=r.path, role=r.reprocrowd.role, note=r.reprocrowd.note, used=r.reprocrowd.used,
                                  archive=m.get(r.reprocrowd.archive).path if r.reprocrowd.archive and m.get(r.reprocrowd.archive) else None)
                       for r in m.by_kind("input")]
            pkg.write_json(m, "inputs-list", "inputs.json", InputsList(inputs=entries), schema="inputs", meta=OtherMeta(kind="export", added_at=now()))
        with pkg.edit() as m:
            pkg.ensure_schema(m, "licenses")
        licenses = licensing.license_map(pkg)  # which licence applies to which file, including the schema copy just added
        with pkg.edit() as m:
            pkg.write_json(m, "licenses", licensing.FILE, licenses.model_dump(mode="json"), schema="licenses", meta=OtherMeta(kind="export", added_at=now()))
        stem = slug(m.reprocrowd.identifiers.get("doi") or m.name).replace(".", "-")
        rel = f"{ARCHIVE_DIR}/{stem}-reproduction.zip"
        out = pkg.path(rel)
        out.parent.mkdir(exist_ok=True)
        tmp = out.with_suffix(".zip.part")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(pkg.path(MANIFEST), MANIFEST)
            for r in sorted(m.resources, key=lambda r: r.path):
                z.write(pkg.path(r.path), r.path)
        tmp.replace(out)
        info = ArchiveInfo(path=rel, bytes=out.stat().st_size, sha256=sha256_file(out), created_at=now(),
                           manifest_sha256=sha256_file(pkg.path(MANIFEST)), files=len(m.resources) + 1)
        with pkg.edit() as m:
            m.reprocrowd.archive = info
    return info


def require_archive_matches(pkg: Package) -> Path:
    """The archive, refused if it holds another interpretive assessment than the package now has (archive_stale; e.g. made before
    the assessment was replaced or removed), or if that assessment is out of date (report_stale)."""
    path = archive_path(pkg)
    current = pkg.path(interpretation.FILE).read_bytes() if pkg.path(interpretation.FILE).is_file() else None
    with zipfile.ZipFile(path) as z:
        archived = z.read(interpretation.FILE) if interpretation.FILE in z.namelist() else None
    if archived != current:
        raise conflict("archive_stale", "the archive holds another interpretive assessment than the package; create it again (PUT …/archive)")
    interpretation.require_publishable(pkg)
    return path


def archive_path(pkg: Package) -> Path:
    info = pkg.load().reprocrowd.archive
    if info is None or not pkg.path(info.path).exists():
        raise conflict("archive_missing", "create the archive first (PUT …/archive)")
    return pkg.path(info.path)


def recorded(pkg: Package) -> tuple[Comparison | None, PackageVerdict | None]:
    """What the report publishes, refused (``report_stale``) if the package has moved on: the comparison, and for original code
    the verdict. A blocked original-code package has no results, so no comparison."""
    if pkg.load().reprocrowd.track != "original_code":
        return recorded_comparison(pkg), None
    v = recorded_verdict(pkg)
    if v.package_status == "blocked" and v.basis.results_sha256 is None:
        if pkg.path(COMPARISON).exists():
            raise conflict("report_stale", "there is a comparison but no results; regenerate the report and archive")
        return None, v
    return recorded_comparison(pkg), v


def recorded_verdict(pkg: Package) -> PackageVerdict:
    """The verdict published with the report, still the one the package gives, with the evidence published next to it."""
    if not pkg.path("evidence/execution.json").exists():
        raise conflict("report_stale", "there is no execution evidence; regenerate the report and archive")
    v = verdict.require_current(pkg)
    published, live = pkg.read_json("evidence/execution.json"), evidence.get(pkg)
    latest = (live.run or {}).get("id")
    if ((published.get("run") or {}).get("id") != latest or published.get("launch_basis") != live.launch_basis or
            published.get("verdict_summary") != verdict.summary(v)):
        raise conflict("report_stale", "the run, the code or the inputs changed since the report; regenerate the report and archive")
    return v


def recorded_comparison(pkg: Package) -> Comparison:
    """The comparison published with the report, never a default recomputation."""
    if not pkg.path(COMPARISON).exists():
        raise conflict("report_stale", "create or regenerate the report before archiving or depositing")
    saved = Comparison.model_validate(pkg.read_json(COMPARISON))
    if pkg.path("evidence/execution.json").exists():
        published = pkg.read_json("evidence/execution.json")
        latest = evidence.latest_run(pkg)
        if latest and (published.get("run") or {}).get("id") != latest.id:
            raise conflict("report_stale", "a newer run exists; regenerate the report and archive")
        # The archived evidence must still describe the scripts and inputs that are archived with it.
        live_evidence = evidence.get(pkg)
        if (published.get("stale") != live_evidence.stale or
                published.get("added_since_run", []) != live_evidence.added_since_run or
                published.get("stale_hashes", {}) != live_evidence.stale_hashes):  # a stale file edited again
            raise conflict("report_stale", "scripts or inputs changed since the report; regenerate the report and archive")
    if saved.basis is None:
        raise conflict("report_stale", "this report predates recorded comparisons; regenerate the report and archive")
    if (saved.basis.results_sha256 != evidence.digest(pkg, RESULTS) or
            saved.basis.results_schema_sha256 != evidence.digest(pkg, "results_schema.json")):
        raise conflict("report_stale", "results or targets changed; regenerate the report and archive")
    return saved

