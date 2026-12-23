"""Export, inspect, and import standalone Extraction packages."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from pathlib import Path
from typing import Any

from . import (
    curation,
    extractions,
    history,
    identifiers,
    jobs,
    licensing,
    package_provenance,
    paper_export,
    publication_archive,
    ro_crate,
    writer,
    zip_inventory,
)
from .config import settings
from .errors import ApiError, conflict, invalid
from .package import MANIFEST, Package, dump_json, sha256_file, slug
from .schemas import json_schema_text, schema_path
from .schemas.common import Identifier, now
from .schemas.curation import Target, TargetsFile
from .schemas.exports import AnalysisPlan, ResultsSchema
from .schemas.extraction_package import ExtractionArchiveInfo, ExtractionPackageMeta, UpstreamExtraction
from .schemas.manifest import Manifest, OtherMeta, Resource, unsafe_parts
from .schemas.paper import PaperEvidence, PaperPassage

META_FILE = "extraction-package.json"
UPSTREAM_FILE = "evidence/upstream-extraction.json"
UPSTREAM_PAPER_FILE = "evidence/upstream-paper.json"
MAX_ZIP_UNCOMPRESSED = 100 * 1024 * 1024
MAX_JSON_MEMBER = 20 * 1024 * 1024
_ARCHIVE_SUFFIX = "-extraction.zip"
_TARGET_NUM = re.compile(r"^T(\d+)$")
_BUNDLE_NUM = re.compile(r"^B(\d+)$")


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _stem(m: Manifest) -> str:
    return slug(m.reprocrowd.identifiers.get("doi") or m.name).replace(".", "-")


def archive_path(pkg: Package) -> Path:
    path = pkg.path(f"{publication_archive.ARCHIVE_DIR}/{_stem(pkg.load())}{_ARCHIVE_SUFFIX}")
    if not path.is_file():
        raise conflict("extraction_archive_missing", "create the extraction archive first (PUT …/extraction-archive)")
    return path


def resolve_import_path(raw: str | os.PathLike[str]) -> Path:
    """The extraction ZIP a caller named, resolved: never a symlink (checked before resolving it), and inside the
    configured ``allowed_roots`` of the configuration in force."""
    try:
        given = Path(raw).expanduser()
    except (RuntimeError, TypeError, ValueError) as exc:
        raise invalid("extraction_archive_invalid", f"invalid extraction archive path: {exc}") from exc
    if given.is_symlink():
        raise invalid("extraction_archive_invalid", "extraction archive must be a regular file (not a symlink)")
    path = given.resolve()
    if not settings().path_allowed(path):
        raise ApiError(403, "path_not_allowed", f"{path} is outside the configured allowed_roots")
    return path


def _load_fallback_passages(pkg: Package) -> dict[tuple[str, str], PaperPassage]:
    path = pkg.path(UPSTREAM_PAPER_FILE)
    if not path.is_file():
        return {}
    try:
        evidence = PaperEvidence.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return {(p.extraction, p.id): p for p in evidence.passages}


def export(pkg: Package, *, include_plan: bool = True) -> ExtractionArchiveInfo:
    """Build a standalone Extraction ZIP containing frozen targets, optional plan, passage fingerprints,
    RO-Crate 1.1 metadata, and licenses — requiring no analysis run or HTML report."""
    from .extractions import Passages

    with pkg.locked():
        jobs.ensure_idle(pkg)
        extractions.refuse_replaced_extractions(pkg)
        m = pkg.load()
        frozen = curation.load_frozen(pkg)
        if frozen is None or not frozen.results:
            raise conflict("targets_not_frozen", "freeze at least one target into results_schema.json before exporting an extraction package")

        plan_file = pkg.path("analysis_plan.json")
        has_plan = bool(include_plan and plan_file.is_file())
        plan = AnalysisPlan.model_validate(pkg.read_json("analysis_plan.json")) if has_plan else AnalysisPlan(steps=[])

        passages = Passages(pkg)
        fallback = _load_fallback_passages(pkg)
        rows, snippets = paper_export.passage_evidence(passages, frozen.results, plan, fallback=fallback)
        check = paper_export.VerbatimCheck(pkg, passages=passages)
        paper, pdf, pdf_meta, check.licensed_windows = paper_export.publication_pdf(pkg, rows, snippets, candidate_windows=check.windows)

        exported = m.model_copy(deep=True)
        exported.reprocrowd.written_by, exported.reprocrowd.front_end = writer.producer(), writer.front_end()
        exported.reprocrowd.archive = None
        exported.reprocrowd.submissions = []
        exported.reprocrowd.deposits = []
        exported.reprocrowd.pilots = []
        exported.reprocrowd.paper_sharing = None
        exported.reprocrowd.interpretation_revision = 0
        exported.reprocrowd.descriptive_revision = 0
        exported.resources = []

        blobs: dict[str, bytes] = {}
        exported_at = now()
        export_meta = OtherMeta(kind="export", added_at=exported_at)

        def store(name: str, rel: str, data: bytes, *, meta=export_meta, fmt: str = "json", media: str = "application/json", schema: str | None = None):
            blobs[rel] = data
            return pkg.put(
                exported,
                Resource(
                    name=name,
                    path=rel,
                    type="json" if fmt == "json" else "file",
                    mediatype=media,
                    format=fmt,
                    bytes=len(data),
                    hash=_sha256_bytes(data),
                    jsonSchema=schema,
                    reprocrowd=meta,
                ),
            )

        def add_schema(name: str) -> str:
            rel = schema_path(name)
            store(f"schema-{name}", rel, json_schema_text(name).encode("utf-8"),
                  meta=OtherMeta(kind="schema", added_at=exported_at), media="application/schema+json")
            return rel

        target_set_hash = frozen.target_set_sha256 or curation.target_set_sha256(frozen.results)
        normalized_schema = frozen.model_copy(update={"target_set_sha256": target_set_hash})
        rs_bytes = dump_json(normalized_schema)
        publication_archive._check_file(check, "results_schema.json", rs_bytes.decode("utf-8"))
        store("results-schema", "results_schema.json", rs_bytes, schema=add_schema("results-schema"))

        if has_plan:
            ap_bytes = dump_json(plan)
            publication_archive._check_file(check, "analysis_plan.json", ap_bytes.decode("utf-8"))
            store("analysis-plan", "analysis_plan.json", ap_bytes, schema=add_schema("analysis-plan"))

        store("paper-evidence", paper_export.FILE, dump_json(paper), schema=add_schema("paper-evidence"))
        if pdf is not None:
            store("annotated-paper", paper_export.PDF, pdf, meta=pdf_meta, fmt="pdf", media="application/pdf")

        edits = package_provenance.export_redacted(pkg, exported)
        edit_bytes = dump_json(edits.model_dump(mode="json"))
        publication_archive._check_file(check, "evidence/edit-provenance.json", edit_bytes.decode("utf-8"))
        store("edit-provenance", "evidence/edit-provenance.json", edit_bytes, schema=add_schema("edit-provenance"))

        meta = ExtractionPackageMeta(
            created_at=m.reprocrowd.created_at,
            paper=frozen.paper,
            target_count=len(frozen.results),
            target_set_sha256=target_set_hash,
            has_analysis_plan=has_plan,
            plan_step_count=len(plan.steps) if has_plan else 0,
            paper_access=paper.access,
            pdf_status=paper.pdf_status,
            annotated_passages=sum(row.pdf_page is not None for row in rows),
            provenance_mode=edits.mode,
            producer=writer.producer(),
        )
        meta_bytes = dump_json(meta)
        publication_archive._check_file(check, META_FILE, meta_bytes.decode("utf-8"))
        store("extraction-package", META_FILE, meta_bytes, schema=add_schema("extraction-package"))

        license_schema = add_schema("licenses")
        licenses = licensing.license_map(pkg, manifest=exported, paper=paper, quoted_files=check.quoted_files,
                                         extra_files=((ro_crate.FILE, "export"),))
        store("licenses", licensing.FILE, dump_json(licenses.model_dump(mode="json")), schema=license_schema)

        crate = ro_crate.build_for_archive(
            exported,
            licenses=licenses,
            paper=paper,
            package_kind="extraction",
            edit_provenance=edits,
            published_at=m.reprocrowd.created_at,
            root_license="CC0-1.0",
        )
        publication_archive._check_ro_crate(check, crate)
        crate_bytes = (json.dumps(crate, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        store("ro-crate-metadata", ro_crate.FILE, crate_bytes, meta=export_meta, fmt="json", media="application/ld+json")

        rel = f"{publication_archive.ARCHIVE_DIR}/{_stem(m)}{_ARCHIVE_SUFFIX}"
        out = pkg.path(rel)
        out.parent.mkdir(exist_ok=True)
        tmp = out.with_suffix(".zip.part")
        manifest_bytes = dump_json(exported)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(MANIFEST, manifest_bytes)
                for r in sorted(exported.resources, key=lambda res: res.path):
                    z.writestr(r.path, blobs[r.path])
            if problems := zip_inventory.check(tmp):
                raise ApiError(500, "archive_inventory_mismatch", f"{rel} doesn't describe its own files: " + "; ".join(problems[:5]),
                               {"problems": problems})
            if crate_problems := ro_crate.validate(crate, [MANIFEST, *(r.path for r in exported.resources)]):
                raise ApiError(500, "ro_crate_invalid", f"{rel} has invalid {ro_crate.FILE}: " + "; ".join(crate_problems[:5]),
                               {"problems": crate_problems})
            size = tmp.stat().st_size
            zip_sha = "sha256:" + sha256_file(tmp)
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)

        return ExtractionArchiveInfo(
            path=rel,
            bytes=size,
            sha256=zip_sha,
            manifest_sha256=_sha256_bytes(manifest_bytes),
            created_at=exported_at,
            files=len(exported.resources) + 1,
            target_count=meta.target_count,
            target_set_sha256=meta.target_set_sha256,
            has_analysis_plan=meta.has_analysis_plan,
            plan_step_count=meta.plan_step_count,
            paper_access=meta.paper_access,
            pdf_status=meta.pdf_status,
            annotated_passages=meta.annotated_passages,
        )


_CHUNK = 1 << 20


def _check_safe_zip_members(z: zipfile.ZipFile) -> None:
    """Member paths, symlinks and unpacked size, before anything reads a whole member. The sizes the headers declare are
    checked first; then every member is streamed in bounded chunks and its actual bytes are counted, so a header that
    understates a member's size can't get past ``MAX_ZIP_UNCOMPRESSED`` either."""
    declared = 0
    for info in z.infolist():
        if info.filename.startswith("/") or "\\" in info.filename or unsafe_parts(info.filename.split("/")):
            raise invalid("extraction_archive_invalid", f"unsafe archive member path: {info.filename!r}")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise invalid("extraction_archive_invalid", f"archive contains symlink member: {info.filename!r}")
        declared += info.file_size
        if declared > MAX_ZIP_UNCOMPRESSED:
            raise invalid("extraction_archive_invalid", "extraction archive exceeds maximum unpacked size")
    actual = 0
    for info in z.infolist():
        if info.is_dir():
            continue
        member = 0
        with z.open(info) as f:
            while chunk := f.read(_CHUNK):
                member += len(chunk)
                actual += len(chunk)
                if member > info.file_size or actual > MAX_ZIP_UNCOMPRESSED:
                    raise invalid("extraction_archive_invalid", f"{info.filename} unpacks to more than its header declares "
                                                                "or exceeds the maximum unpacked size")


def _read_bounded(z: zipfile.ZipFile, name: str, limit: int = MAX_JSON_MEMBER) -> bytes:
    with z.open(name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise invalid("extraction_archive_invalid", f"{name} exceeds maximum JSON member size")
    return data


def _read_and_validate_zip(zip_path: Path) -> tuple[dict[str, Any], ResultsSchema, AnalysisPlan | None, PaperEvidence, bytes, bytes, bytes | None]:
    if zip_path.is_symlink() or not zip_path.is_file():
        raise invalid("extraction_archive_invalid", "extraction archive must be a regular file (not a symlink)")
    # Bound the archive before the inventory check, which reads and hashes every member.
    try:
        with zipfile.ZipFile(zip_path) as z:
            _check_safe_zip_members(z)
    except ApiError:
        raise
    except Exception as exc:
        raise invalid("extraction_archive_invalid", f"could not read extraction archive: {exc}") from exc
    if problems := zip_inventory.check(zip_path):
        raise invalid("extraction_archive_invalid", "invalid extraction archive inventory: " + "; ".join(problems[:5]),
                      {"problems": problems})
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = set(z.namelist())
            for req in (META_FILE, "results_schema.json", paper_export.FILE, ro_crate.FILE):
                if req not in names:
                    raise invalid("extraction_archive_invalid", f"extraction archive lacks required file {req}")
            manifest_bytes = _read_bounded(z, MANIFEST)
            meta_bytes = _read_bounded(z, META_FILE)
            rs_bytes = _read_bounded(z, "results_schema.json")
            paper_bytes = _read_bounded(z, paper_export.FILE)
            crate_bytes = _read_bounded(z, ro_crate.FILE)
            plan_bytes = _read_bounded(z, "analysis_plan.json") if "analysis_plan.json" in names else None
            crate = json.loads(crate_bytes)
            if crate_problems := ro_crate.validate(crate, sorted(names)):
                raise invalid("extraction_archive_invalid", f"invalid {ro_crate.FILE}: " + "; ".join(crate_problems[:5]),
                              {"problems": crate_problems})
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise invalid("extraction_archive_invalid", f"could not read extraction archive: {exc}") from exc

    try:
        meta = ExtractionPackageMeta.model_validate_json(meta_bytes)
        rs = ResultsSchema.model_validate_json(rs_bytes)
        paper_ev = PaperEvidence.model_validate_json(paper_bytes)
        plan = AnalysisPlan.model_validate_json(plan_bytes) if plan_bytes is not None else None
    except ValueError as exc:
        raise invalid("extraction_archive_invalid", f"extraction archive schema validation failed: {exc}") from exc

    computed_hash = curation.target_set_sha256(rs.results)
    if meta.target_set_sha256 != computed_hash or (rs.target_set_sha256 and rs.target_set_sha256 != computed_hash):
        raise invalid("extraction_archive_invalid", "target_set_sha256 does not match results_schema.json targets")
    if meta.target_count != len(rs.results):
        raise invalid("extraction_archive_invalid", "target_count does not match results_schema.json targets")
    if meta.has_analysis_plan != (plan is not None):
        raise invalid("extraction_archive_invalid", "has_analysis_plan disagrees with archive contents")
    contradictions = [
        field for field, agrees in (
            ("paper", meta.paper == rs.paper),
            ("plan_step_count", meta.plan_step_count == (len(plan.steps) if plan is not None else 0)),
            ("paper_access", meta.paper_access == paper_ev.access),
            ("pdf_status", meta.pdf_status == paper_ev.pdf_status),
            ("annotated_passages", meta.annotated_passages == sum(p.pdf_page is not None for p in paper_ev.passages)),
        ) if not agrees
    ]
    if contradictions:
        raise invalid("extraction_archive_invalid", f"{META_FILE} disagrees with the archive's files: {', '.join(contradictions)}",
                      {"fields": contradictions})

    summary = {
        "meta": meta.model_dump(mode="json"),
        "paper": rs.paper.model_dump(mode="json"),
        "target_count": len(rs.results),
        "plan_step_count": len(plan.steps) if plan is not None else 0,
        "archive_sha256": "sha256:" + sha256_file(zip_path),
        "manifest_sha256": _sha256_bytes(manifest_bytes),
        "results_schema_sha256": _sha256_bytes(rs_bytes),
        "analysis_plan_sha256": _sha256_bytes(plan_bytes) if plan_bytes is not None else None,
        "target_set_sha256": computed_hash,
        "ro_crate_valid": True,
    }
    return summary, rs, plan, paper_ev, manifest_bytes, rs_bytes, plan_bytes


def inspect(zip_path: Path) -> dict[str, Any]:
    """Validate and summarize a standalone Extraction ZIP without importing it."""
    summary, *_ = _read_and_validate_zip(zip_path)
    return summary


def _max_id(items: list[str], pattern: re.Pattern[str]) -> int:
    best = 0
    for item_id in items:
        if match := pattern.match(item_id):
            best = max(best, int(match.group(1)))
    return best


def import_into(
    pkg: Package,
    zip_path: Path,
    *,
    source_doi: str | None = None,
    source_url: str | None = None,
    overwrite: bool = False,
    note: str = "",
) -> UpstreamExtraction:
    """Import a validated Extraction ZIP into a downstream package and record upstream lineage."""
    from . import original_code

    if source_doi is not None:
        source_doi = identifiers.doi(source_doi)
    summary, rs, plan, paper_ev, _, _, _ = _read_and_validate_zip(zip_path)
    jobs.ensure_idle(pkg)

    with pkg.locked():
        m = pkg.load()
        pkg_doi_raw = m.reprocrowd.identifiers.get("doi") or (
            m.reprocrowd.identifier.value if m.reprocrowd.identifier and m.reprocrowd.identifier.scheme == "doi" else None
        )
        pkg_doi = identifiers.doi(pkg_doi_raw) if pkg_doi_raw else None
        ext_doi_raw = rs.paper.doi or rs.paper.identifiers.get("doi") or (
            rs.paper.identifier.value if rs.paper.identifier and rs.paper.identifier.scheme == "doi" else None
        )
        ext_doi = identifiers.doi(ext_doi_raw) if ext_doi_raw else None
        if pkg_doi and ext_doi and pkg_doi != ext_doi:
            raise conflict("paper_doi_mismatch", f"package DOI ({pkg_doi}) does not match extraction DOI ({ext_doi})")

        has_existing = False
        cur_targets = curation.Curation(pkg, "targets")
        if pkg.path("targets.json").is_file():
            existing_file = cur_targets.load()
            has_existing = bool(existing_file.manual or existing_file.llm_runs)
        if not has_existing and pkg.path("results_schema.json").is_file():
            existing_rs = curation.load_frozen(pkg)
            has_existing = bool(existing_rs and existing_rs.results)
        if has_existing and not overwrite:
            raise conflict("targets_exist", "package already has targets; pass overwrite=true to replace them with the imported extraction")

        # Strip OA quotes and keep only verified fingerprints for offline downstream archiving.
        stripped_passages = [
            PaperPassage(extraction=p.extraction, id=p.id, kind=p.kind, sha256=p.sha256, targets=p.targets)
            for p in paper_ev.passages
        ]
        upstream_paper = PaperEvidence(access="closed", pdf_status="no_licensed_pdf", passages=stripped_passages)

        imported_at = now()
        export_meta = OtherMeta(kind="export", added_at=imported_at)
        curation_meta = OtherMeta(kind="curation", added_at=imported_at)

        targets_file = TargetsFile(
            manual=list(rs.results),
            llm_runs=[],
            last_item=_max_id([t.id for t in rs.results], _TARGET_NUM),
            last_run=0,
            bundles=list(rs.bundles),
            last_bundle=_max_id([b.id for b in rs.bundles], _BUNDLE_NUM),
        )
        frozen_out = rs.model_copy(update={"target_set_sha256": summary["target_set_sha256"]})
        lineage = UpstreamExtraction(
            imported_at=imported_at,
            source_doi=source_doi,
            source_url=source_url,
            archive_sha256=summary["archive_sha256"],
            manifest_sha256=summary["manifest_sha256"],
            results_schema_sha256=summary["results_schema_sha256"],
            analysis_plan_sha256=summary["analysis_plan_sha256"],
            target_set_sha256=summary["target_set_sha256"],
            paper_doi=ext_doi or pkg_doi,
            imported_targets=len(rs.results),
            imported_plan_steps=len(plan.steps) if plan is not None else 0,
            note=note,
        )

        with pkg.edit() as current:
            if not pkg_doi and ext_doi:
                current.reprocrowd.identifiers["doi"] = ext_doi
                if current.reprocrowd.identifier is None:
                    current.reprocrowd.identifier = Identifier(scheme="doi", value=ext_doi)
            pkg.write_json(current, "targets", "targets.json", targets_file, schema="targets", meta=curation_meta)
            pkg.write_json(current, "results-schema", "results_schema.json", frozen_out, schema="results-schema", meta=export_meta)
            if plan is not None:
                pkg.write_json(current, "analysis-plan", "analysis_plan.json", plan, schema="analysis-plan", meta=export_meta)
            elif current.get("analysis-plan") is not None:  # a targets-only extraction leaves no earlier plan behind
                pkg.remove(current, "analysis-plan")
            pkg.write_json(current, "upstream-paper", UPSTREAM_PAPER_FILE, upstream_paper, schema="paper-evidence", meta=export_meta)
            pkg.write_json(current, "upstream-extraction", UPSTREAM_FILE, lineage, schema="upstream-extraction", meta=export_meta)

        if m.reprocrowd.track == "original_code":
            original_code.on_freeze(pkg, frozen_out)

        ev = history.record_event(
            pkg,
            action="extraction_imported",
            component="extraction",
            detail=json.dumps({"source_doi": source_doi, "archive_sha256": summary["archive_sha256"], "targets": len(rs.results)}),
        )
        package_provenance.record_person_change(pkg, "extraction", "changed_by_person", event_id=ev.id)

    return lineage
