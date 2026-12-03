"""The reproduction report (report.html + comparison.json) and the package archive (ZIP).

The report is rendered from templates/_report.html.j2. The archive holds exactly what the manifest lists
(datapackage.json + every resource), so it is a valid Frictionless zipped data package. It is only built
from a package that passes validation, and its hash is recorded in the manifest for submission.
"""
from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined

from . import evidence, jobs, licensing, lint, original_code, repairs, verdict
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
from .schemas.manifest import ArchiveInfo, OtherMeta
from .schemas.original_code import PackageVerdict
from .scripts import current_template
from .validation import validate_package

REPORT = "report.html"
COMPARISON = "comparison.json"
ARCHIVE_DIR = "archive"

def _last_run(pkg: Package):
    return evidence.latest_run(pkg)


def write_report(pkg: Package, st: CompareSettings) -> dict[str, Any]:
    jobs.ensure_idle(pkg)
    if pkg.load().reprocrowd.track == "original_code":
        with pkg.locked():
            return _write_original_code(pkg, st)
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
    html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=cmp, outputs=outputs, tpl=tpl, codegen=codegen[-1] if codegen else None,
                   reproduced=sum(r.status in ("match", "within") for r in numeric), numeric=len(numeric), verdict=None, original=None)
    with pkg.edit() as m:
        _put_report(pkg, m, html)
        pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
    return _result(cmp, numeric)


def _result(cmp: Comparison | None, numeric: list) -> dict[str, Any]:
    summary = cmp.summary if cmp else {}
    return {"path": REPORT, "comparison": COMPARISON if cmp else None, "summary": summary, "matched": summary.get("match", 0),
            "within": summary.get("within", 0), "reproduced": f"{summary.get('match', 0)}/{len(numeric)}"}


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
    notes = pkg.path(repairs.NOTES)
    original = {"spec": spec, "status_label": verdict.STATUS_LABEL, "package_label": verdict.PACKAGE_LABEL, "claims": {c.target_id: c for c in v.claims},
                "rows": {r.target: r for r in cmp.rows} if cmp else {}, "notes": notes.read_text(encoding="utf-8") if notes.is_file() else None,
                "ports": [e for e in spec.entrypoints if e.ported_from and e.port_approved_by] if spec else []}
    numeric = [r for r in cmp.rows if r.type != "figure"] if cmp else []
    html = _render(pkg, targets, cmp, st, execution, plan=plan, rows=rows, outputs={}, tpl=None, codegen=None, reproduced=0, numeric=len(numeric),
                   verdict=v, original=original)
    with pkg.edit() as m:
        _put_report(pkg, m, html)
        pkg.write_json(m, verdict.RESOURCE, verdict.FILE, v, schema="verdict", meta=OtherMeta(kind="report", added_at=now()))
        if cmp:
            pkg.write_json(m, "comparison", COMPARISON, cmp, schema="comparison", meta=OtherMeta(kind="report", added_at=now()))
        else:  # of earlier results
            if m.get("comparison"):
                pkg.remove(m, "comparison")
            pkg.path(COMPARISON).unlink(missing_ok=True)
    return _result(cmp, numeric) | {"verdict": verdict.FILE, "package_status": v.package_status, "claim_counts": v.counts}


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
    code_checks = lint.check_package(pkg)
    validation = validate_package(pkg, code_checks=code_checks)
    env = Environment(loader=PackageLoader("reprocrowd", "templates"), undefined=StrictUndefined, autoescape=True, trim_blocks=True, lstrip_blocks=True)
    return env.get_template("_report.html.j2").render(
        title=m.title or "(untitled)", identifiers=m.reprocrowd.identifiers,
        authors=", ".join(a.get("author", {}).get("display_name", "") for a in work.get("authorships", [])),
        generated_at=now().isoformat(), evidence=execution, cmp=cmp, settings=st, labels=STATUS_LABEL, targets={t.id: t for t in targets},
        plan=plan, source_text=lambda refs: " ".join(t for t in map(passages.text, refs) if t), svg=provenance.svg(graph), lineage=graph.lineage(),
        traces=traces, colors=provenance.COLORS, run=_last_run(pkg),
        inputs=m.by_kind("input"), extractions=m.by_kind("extraction"), fulltexts=m.by_kind("fulltext"), llm_runs=llm_runs,
        figures=figures, validation=validation, code_checks=code_checks, resources=sorted(m.resources, key=lambda r: r.path), **context)


def write_archive(pkg: Package) -> ArchiveInfo:
    jobs.ensure_idle(pkg)
    # one lock from the checks to the archive's record: a resource registered meanwhile (another request) would be in the
    # ZIP but not in licenses.json. The lock is re-entrant, so the edits inside take it again.
    with pkg.locked():
        m = pkg.load()
        if not m.get("report"):
            raise conflict("report_missing", "create the report first (PUT …/report)")
        recorded(pkg)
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

