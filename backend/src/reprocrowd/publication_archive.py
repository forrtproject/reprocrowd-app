"""Build and validate the shareable projection of a working package."""
from __future__ import annotations

import codecs
import hashlib
import json
import re
import zipfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote

from lxml import html as html_doc
from pydantic_core import to_json

from . import descriptive, licensing, package_provenance, paper_export, ro_crate, versions, writer, zip_inventory
from .errors import ApiError, conflict
from .files import TEXT_SUFFIXES
from .package import MANIFEST, Package, dump_json, sha256_file, slug
from .repairs import APPLIER, PATCH
from .schemas import schema_path, json_schema_text
from .schemas.common import now
from .schemas.descriptive import Descriptive
from .schemas.evidence import ExecutionEvidence
from .schemas.exports import ExcludedFile, ExcludedFiles, InputsList
from .schemas.manifest import ArchiveCopy, ArchiveInfo, Manifest, OtherMeta, Resource
from .schemas.original_code import RepairPatchRecord
from .schemas.paper import PaperEvidence

ARCHIVE_DIR = "archive"
EXCLUDED, WITHOUT_INPUTS = "excluded-files.json", "without-inputs"
APPLIER_SOURCE = Path(__file__).with_name("apply_patch.py")  # shipped as is: the script that verified the patch
_LOCAL = {
    "targets.json",
    "actions.json",
    "metadata/openalex.json",
    "interpretation.json",
    "evidence/run.log",
    "evidence/upstream-paper.json",
    "AGENT_PROMPT.md",
}
_PAPER_KINDS = {"fulltext", "extraction", "figure"}
_SOURCE_COMMENT = re.compile(
    r"^([ \t]*)# Source text:\r?\n\1#   \[(?:sec\d+\.p\d+|fig\d+|tab\d+)(?:\.s\d+)?\][^\r\n]*\r?\n"
    r"(?:\1#   [^\r\n]*\r?\n)*", re.MULTILINE,
)
_FACT_FIELDS = {
    "results_schema.json": {"expected", "printed", "paper"},
    "extraction-package.json": {"paper"},
    "comparison.json": {"expected", "expected_text"},
    "verdict.json": {"expected", "expected_text", "reported"},
}


def _local_path(rel: str) -> bool:
    return Path(rel).as_posix().partition("/")[0].casefold() in {
        ".reprocrowd", "snapshots", "extraction_snapshot.json", "same_results.json", "main_claims.json", "step_settings.json",
    }


def _basis(m: Manifest) -> str:
    meta = m.reprocrowd
    value = [m.name, m.title, meta.track, meta.identifier, meta.identifiers, sorted(m.resources, key=lambda r: r.name)]
    return hashlib.sha256(to_json(value)).hexdigest()


def _json_text(data, where: str, exempt: set[str], *, join_lines: bool):
    if isinstance(data, str):
        yield where, data
    elif isinstance(data, dict):
        for key, value in data.items():
            if key in exempt:
                continue
            yield from _json_text(value, f"{where}.{key}", exempt, join_lines=join_lines)
    elif isinstance(data, list):
        if join_lines and len(data) > 1 and all(isinstance(line, str) for line in data):
            yield where, "".join(data)
            # Some output arrays, such as tracebacks, omit the line endings.
            yield where, "\n".join(data)
            return
        for i, value in enumerate(data):
            yield from _json_text(value, f"{where}[{i}]", exempt, join_lines=join_lines)


def _decode_text(rel: str, raw: bytes) -> tuple[str, str]:
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16-le",) if raw.startswith(codecs.BOM_UTF16_LE) else ("utf-16-be",)
    else:
        encodings = ("utf-8", "cp1252")
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text, encoding
    raise conflict("paper_scan_failed", f"{rel} could not be decoded for the paper check. Save it as UTF-8 and recreate the ZIP.",
                   {"file": rel})


def _check_file(check: paper_export.VerbatimCheck, rel: str, text: str) -> None:
    suffix = Path(rel).suffix.lower()
    # the model's free-text summaries are what can repeat the paper here; the person can't paraphrase them in place
    kw = {"next_action": "Regenerate or remove the descriptive check (rc descriptive run / rc descriptive rm), then create the ZIP again."} if rel == descriptive.FILE else {}
    if suffix in {".json", ".ipynb"}:
        try:
            data = json.loads(text.lstrip("\ufeff"))
        except ValueError:
            pass
        else:
            for field, value in _json_text(data, rel, _FACT_FIELDS.get(rel, set()), join_lines=suffix == ".ipynb"):
                check.check(field, value, archive_member=rel, **kw)
            return
    check.check(rel, text, archive_member=rel, **kw)


def _check_ro_crate(check: paper_export.VerbatimCheck, crate: dict) -> None:
    paper_id_exempt = {"@id", "sha256", "encodingFormat", "license", "conformsTo"}
    for node in crate.get("@graph", []):
        if not isinstance(node, dict):
            continue
        ntype = node.get("@type")
        is_paper = ntype == "ScholarlyArticle" or (isinstance(ntype, list) and "ScholarlyArticle" in ntype)
        # a File's name repeats its (percent-encoded, exempt) @id as the plain archive path
        is_path_name = isinstance(node.get("@id"), str) and node.get("name") == unquote(node["@id"])
        exempt = paper_id_exempt | ({"name"} if is_paper or is_path_name else set())
        for field, value in _json_text(node, f"{ro_crate.FILE}[{node.get('@id', '?')}]", exempt, join_lines=False):
            check.check(field, value, archive_member=ro_crate.FILE)


def _build_licensed_crate(pkg: Package, manifest: Manifest, paper: PaperEvidence, check: paper_export.VerbatimCheck,
                          write_licenses: Callable[[bytes], object], **crate_options) -> dict:
    def build():
        licenses = licensing.license_map(pkg, manifest=manifest, paper=paper, quoted_files=check.quoted_files,
                                         extra_files=((ro_crate.FILE, "export"),))
        write_licenses(dump_json(licenses.model_dump(mode="json")))
        return ro_crate.build_for_archive(manifest, licenses=licenses, paper=paper, **crate_options)

    crate = build()
    _check_ro_crate(check, crate)
    if ro_crate.FILE in check.quoted_files:
        # Attribution changes the licenses.json bytes, whose hash is recorded in the crate.
        crate = build()
        _check_ro_crate(check, crate)
    return crate


def _load_execution_evidence(target: Manifest, files: dict[str, bytes], pkg: Package) -> ExecutionEvidence | None:
    rel = "evidence/execution.json"
    if rel in files:
        try:
            return ExecutionEvidence.model_validate_json(files[rel])
        except ValueError:
            return None
    if any(r.path == rel for r in target.resources) and pkg.path(rel).is_file():
        try:
            return ExecutionEvidence.model_validate_json(pkg.path(rel).read_bytes())
        except (OSError, ValueError):
            return None
    return None


def _write_verified(z: zipfile.ZipFile, path: Path, r: Resource) -> None:
    """Verify what goes into the ZIP even if an external editor changed a file after validation."""
    h = hashlib.sha256()
    with path.open("rb") as src, z.open(r.path, "w", force_zip64=r.bytes >= zipfile.ZIP64_LIMIT) as dst:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
            dst.write(chunk)
    if r.hash != f"sha256:{h.hexdigest()}":
        raise conflict("package_invalid", f"{r.path} changed while the ZIP was being built")


def build(pkg: Package, m: Manifest, targets, plan, render, *, patch: RepairPatchRecord | None = None) -> ArchiveInfo:
    """Project export bytes without rewriting the working report, code or scientific records. ``patch``: an original-code
    package's repairs (repairs/patch.json, and the script that applies it when there are any)."""
    from .extractions import Passages
    from .schemas.paper import PaperEvidence

    passages = Passages(pkg)
    fallback = None
    up_paper_path = pkg.path("evidence/upstream-paper.json")
    if up_paper_path.is_file():
        try:
            up_paper = PaperEvidence.model_validate_json(up_paper_path.read_bytes())
            fallback = {(p.extraction, p.id): p for p in up_paper.passages}
        except (OSError, ValueError):
            fallback = None
    rows, snippets = paper_export.passage_evidence(passages, targets, plan, fallback=fallback)
    upstream_meta = None
    up_meta_path = pkg.path("evidence/upstream-extraction.json")
    if up_meta_path.is_file():
        try:
            upstream_meta = json.loads(up_meta_path.read_bytes())
        except (OSError, ValueError):
            upstream_meta = None
    check = paper_export.VerbatimCheck(pkg, passages=passages)
    paper, pdf, pdf_meta, check.licensed_windows = paper_export.publication_pdf(pkg, rows, snippets, candidate_windows=check.windows)
    exported = m.model_copy(deep=True)
    exported.reprocrowd.written_by, exported.reprocrowd.front_end = writer.producer(), writer.front_end()  # of the ZIP's own file list
    exported.reprocrowd.archive = None
    exported.reprocrowd.submissions = []
    exported.reprocrowd.deposits = []
    exported.reprocrowd.pilots = []
    exported.reprocrowd.paper_sharing = None  # the submitter's declaration: disclosed in the record's description, not the ZIP
    exported.reprocrowd.interpretation_revision = 0
    exported.reprocrowd.descriptive_revision = 0
    exported.resources = []
    blobs: dict[str, bytes] = {}
    exported_at = now()
    export_meta = OtherMeta(kind="export", added_at=exported_at)
    private_hashes = {r.hash for r in m.resources if r.bytes and (
        r.reprocrowd.kind in _PAPER_KINDS or r.path in _LOCAL or _local_path(r.path))}

    def store(name, rel, data, *, meta=export_meta, format="json", media="application/json", schema=None, into=None):
        if _local_path(rel):
            raise conflict("package_invalid", f"Cannot archive local package state at {rel}")
        target, files = into or (exported, blobs)
        files[rel] = data
        return pkg.put(target, Resource(name=name, path=rel, type="json" if format == "json" else "file",
                                        mediatype=media, format=format, bytes=len(data), hash="sha256:" + hashlib.sha256(data).hexdigest(),
                                        jsonSchema=schema, reprocrowd=meta))

    for r in m.resources:
        rel, kind = r.path, r.reprocrowd.kind
        if _local_path(rel):  # even a hand-edited manifest cannot export local state
            continue
        if kind in _PAPER_KINDS or rel in _LOCAL | {"report.html", licensing.FILE, ro_crate.FILE}:
            continue
        if r.hash in private_hashes:
            raise conflict("verbatim_overlap", f"{rel} is an exact copy of a local-only file. Remove the copy before creating the ZIP.",
                           {"file": rel})
        exported.resources.append(r)
        if kind == "schema":
            continue
        if kind == "input":
            check.check(f"{rel} (input note)", r.reprocrowd.note, archive_member=MANIFEST)
        is_text = (r.type == "json" or r.mediatype.startswith("text/") or rel == "Snakefile"
                   or Path(rel).suffix.lower() in TEXT_SUFFIXES | {".xml", ".html", ".svg", ".jsonl", ".ipynb"})
        if not is_text:
            continue
        raw = pkg.path(rel).read_bytes()
        if r.hash != f"sha256:{hashlib.sha256(raw).hexdigest()}":
            raise conflict("package_invalid", f"{rel} changed while the ZIP was being built")
        updated = raw
        if rel == "evidence/execution.json":
            evidence = ExecutionEvidence.model_validate_json(raw).model_copy(update={"log_path": None})
            updated = dump_json(evidence)
        if rel == descriptive.FILE:  # advisory and machine-assessed; without the paper's words
            updated = dump_json(descriptive.for_export(Descriptive.model_validate_json(raw)))
        source, encoding = _decode_text(rel, updated)
        if kind in {"script", "code"} and Path(rel).suffix.lower() in {".r", ".py", ".smk", ""}:
            source = _SOURCE_COMMENT.sub(lambda match: "\n" * match[0].count("\n"), source)
            updated = source.encode(encoding)
        _check_file(check, rel, source)
        if updated != raw:
            store(r.name, rel, updated, meta=r.reprocrowd, format=r.format, media=r.mediatype, schema=r.jsonSchema)

    def add_schema(name: str, into=None) -> str:
        rel = schema_path(name)
        store(f"schema-{name}", rel, json_schema_text(name).encode(),
              meta=OtherMeta(kind="schema", added_at=exported_at), media="application/schema+json", into=into)
        return rel

    if patch is not None:
        patch_json = dump_json(patch)
        _check_file(check, PATCH, patch_json.decode())
        store("repair-patch", PATCH, patch_json, schema=add_schema("repair-patch"))
        if patch.status == "patched":
            store("repair-patch-applier", APPLIER, APPLIER_SOURCE.read_bytes(), meta=OtherMeta(kind="code", added_at=exported_at),
                  format="py", media="text/plain; charset=utf-8")
    store("paper-evidence", paper_export.FILE, dump_json(paper), schema=add_schema("paper-evidence"))
    if pdf is not None:
        store("annotated-paper", paper_export.PDF, pdf, meta=pdf_meta, format="pdf", media="application/pdf")
    stem = slug(m.reprocrowd.identifiers.get("doi") or m.name).replace(".", "-")

    parts: list[tuple[Path, Path]] = []

    def finish(target: Manifest, files: dict[str, bytes], rel: str, *, excluded: ExcludedFiles | None = None) -> tuple[Path, bytes]:
        """Add the report, licences and RO-Crate metadata of exactly these files, and write the ZIP (as a .part file, put in place with the others)."""
        into = (target, files)
        edits = package_provenance.export_redacted(pkg, target)
        data = dump_json(edits.model_dump(mode="json"))  # explicit null paths for private files
        edit_path = "evidence/edit-provenance.json"
        _check_file(check, edit_path, data.decode())
        for existing in [r for r in target.resources if r.path == edit_path and r.name != "edit-provenance"]:
            pkg.remove(target, existing.name, delete_file=False)
            files.pop(existing.path, None)
        store("edit-provenance", edit_path, data, meta=export_meta, schema=add_schema("edit-provenance", into=into), into=into)
        html = render(paper, target, edits)
        body = html_doc.fromstring(html).find("body")
        for content in body.xpath(".//text()[not(ancestor::header or ancestor::script or ancestor::style or ancestor::td[@class='n'] or ancestor::table[@class='cells'])]"):
            check.check("report.html", str(content), archive_member="report.html")
        report = m.get("report")
        store(report.name, report.path, html.encode(), format=report.format, media=report.mediatype, meta=report.reprocrowd, into=into)
        license_schema = add_schema("licenses", into=into)
        crate = _build_licensed_crate(
            pkg, target, paper, check,
            lambda data: store("licenses", licensing.FILE, data, schema=license_schema, into=into),
            package_kind="reproduction",
            execution=_load_execution_evidence(target, files, pkg),
            excluded=excluded,
            edit_provenance=edits,
            upstream=upstream_meta,
            published_at=m.reprocrowd.created_at,
        )
        crate_bytes = (json.dumps(crate, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        store("ro-crate-metadata", ro_crate.FILE, crate_bytes, meta=export_meta, format="json", media="application/ld+json", into=into)
        out = pkg.path(rel)
        out.parent.mkdir(exist_ok=True)
        tmp = out.with_suffix(".zip.part")
        parts.append((tmp, out))
        raw = dump_json(target)
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(MANIFEST, raw)
            for r in sorted(target.resources, key=lambda r: r.path):
                if r.path in files:
                    z.writestr(r.path, files[r.path])
                else:
                    _write_verified(z, pkg.path(r.path), r)
        if problems := zip_inventory.check(tmp):  # as a reader checks it offline (rc check-zip)
            raise ApiError(500, "archive_inventory_mismatch", f"{rel} doesn't describe its own files: " + "; ".join(problems[:5]),
                           {"problems": problems})
        excluded_paths = [f.path for f in excluded.files] if excluded is not None else ()
        if crate_problems := ro_crate.validate(crate, [MANIFEST, *(r.path for r in target.resources)], excluded_paths=excluded_paths):
            raise ApiError(500, "ro_crate_invalid", f"{rel} has invalid {ro_crate.FILE}: " + "; ".join(crate_problems[:5]),
                           {"problems": crate_problems})
        return tmp, raw

    # the copy without the inputs (if there are any) and the ZIP, both put in place only once both are written
    try:
        left_out = [r for r in exported.resources if r.reprocrowd.kind == "input"]
        copy = None
        copy_rel = f"{ARCHIVE_DIR}/{stem}-reproduction-{WITHOUT_INPUTS}.zip"
        if left_out:
            # The copy uploaded without the inputs: its own file list, inputs.json, report and licences, and the record of what it
            # leaves out. Made here, with the same checks, so that every upload is a ZIP the app built and verified.
            quoted_files = check.quoted_files
            check.quoted_files = quoted_files - {MANIFEST, "inputs.json"}
            target, files = exported.model_copy(deep=True), dict(blobs)
            names = {r.name for r in left_out}
            target.resources = [r for r in target.resources if r.name not in names and r.path != "inputs.json"]
            inputs_list = next((r for r in m.resources if r.path == "inputs.json"), None)
            if inputs_list is not None:
                store(inputs_list.name, inputs_list.path, dump_json(InputsList(inputs=[])), meta=inputs_list.reprocrowd,
                      schema=inputs_list.jsonSchema, into=(target, files))
            record = ExcludedFiles(note="Files of the package that this copy leaves out; their hashes identify them. Their contents and "
                                        "notes are not in this copy.", files=[
                ExcludedFile(name=r.name, path=r.path, kind=r.reprocrowd.kind, group="inputs", bytes=r.bytes, hash=r.hash,
                             origin=r.reprocrowd.origin.model_dump(exclude_none=True) if getattr(r.reprocrowd, "origin", None) else None)
                for r in sorted(left_out, key=lambda r: r.path)])
            excluded_json = dump_json(record)
            _check_file(check, EXCLUDED, excluded_json.decode())
            store("excluded-files", EXCLUDED, excluded_json, schema=add_schema("excluded-files", into=(target, files)), into=(target, files))
            path, raw = finish(target, files, copy_rel, excluded=record)
            check.quoted_files = quoted_files
            copy = ArchiveCopy(path=copy_rel, bytes=path.stat().st_size, sha256=sha256_file(path), manifest_sha256=hashlib.sha256(raw).hexdigest(),
                               files=len(target.resources) + 1)
        rel = f"{ARCHIVE_DIR}/{stem}-reproduction.zip"
        out, manifest = finish(exported, blobs, rel)
        info = ArchiveInfo(path=rel, bytes=out.stat().st_size, sha256=sha256_file(out), created_at=exported_at,
                           manifest_sha256=hashlib.sha256(manifest).hexdigest(), files=len(exported.resources) + 1,
                           source_manifest_sha256=_basis(m), paper_access=paper.access, pdf_status=paper.pdf_status,
                           annotated_passages=sum(row.pdf_page is not None for row in rows), without_inputs=copy)
        for tmp, final in parts:
            tmp.replace(final)
        if copy is None:
            pkg.path(copy_rel).unlink(missing_ok=True)  # a copy from before the inputs were removed
        with pkg.edit() as current:
            current.reprocrowd.archive = info
        return info
    finally:
        for tmp, _ in parts:
            tmp.unlink(missing_ok=True)


def manifest(pkg: Package, path: Path, *, without_inputs: bool = False) -> Manifest:
    """Validate the projected manifest and the working package it came from. ``without_inputs``: of the copy that leaves the
    inputs out (``path`` is that copy)."""
    from .extractions import refuse_replaced_extractions

    refuse_replaced_extractions(pkg)  # a ZIP made before extractions were protected (#172) can carry moved citations
    current = pkg.load()
    info = current.reprocrowd.archive
    if not info or not info.source_manifest_sha256 or not info.paper_access:
        raise conflict("archive_stale", "the ZIP predates the paper access policy; recreate it before sharing")
    if info.source_manifest_sha256 != _basis(current):
        raise conflict("archive_stale", "the package changed since the ZIP was made; recreate it before sharing")
    expected = info.manifest_sha256
    if without_inputs:
        if info.without_inputs is None:
            raise conflict("archive_stale", "the ZIP predates the copy that leaves out the inputs; recreate it before sharing")
        expected = info.without_inputs.manifest_sha256
    try:
        with zipfile.ZipFile(path) as z:
            sizes = {i.filename: i.file_size for i in z.infolist() if not i.is_dir()}
            if len(sizes) != len(z.infolist()) or sizes.get(MANIFEST, 0) > 20 * 2**20:
                raise ValueError("unexpected ZIP members or manifest size")
            raw = z.read(MANIFEST)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError("the ZIP's file list changed")
            exported = versions.parse_manifest(raw)
            if set(sizes) != {MANIFEST, *(r.path for r in exported.resources)}:
                raise ValueError("the ZIP holds files outside its file list or is missing entries")
            if any(_local_path(rel) for rel in sizes):
                raise ValueError("the ZIP contains local-only files")
            if any(sizes[r.path] != r.bytes for r in exported.resources):
                raise ValueError("a member has a different size than the ZIP's file list records")
            if not {licensing.FILE, paper_export.FILE} <= set(sizes):
                raise ValueError(f"the ZIP lacks {licensing.FILE} or {paper_export.FILE}")
            if exported.reprocrowd.track == "original_code":
                if PATCH not in sizes:  # its size is the one the verified file list records
                    raise ValueError(f"the ZIP lacks {PATCH}, the record of the changes made to the authors' code")
                patch = json.loads(z.read(PATCH))
                if not isinstance(patch, dict):
                    raise ValueError(f"{PATCH} isn't a patch record")
                if patch.get("status") == "patched" and APPLIER not in sizes:
                    raise ValueError(f"the ZIP lacks {APPLIER}, the script that applies its patch")
            if without_inputs and (EXCLUDED not in sizes or any(r.reprocrowd.kind == "input" for r in exported.resources)):
                raise ValueError(f"the copy without the inputs holds inputs or lacks {EXCLUDED}")
            paper_files = [r.path for r in exported.resources if r.reprocrowd.kind in _PAPER_KINDS]
            if paper_files != ([paper_export.PDF] if info.paper_access == "open" else []):
                raise ValueError("article files differ from the recorded paper access")
    except (KeyError, OSError, ValueError, zipfile.BadZipFile) as exc:
        raise conflict("archive_stale", f"{exc}; recreate the ZIP before sharing") from exc
    return exported


def require_comparison_matches(pkg: Package, path: Path, exported: Manifest) -> None:
    """The recorded comparison is published three times: the working comparison.json (what previews and submission
    metadata describe), its entry in the package's file list, and the copy in the ZIP. Refuse unless all three agree, or
    the package and the ZIP both legitimately have none (a blocked original-code package)."""
    rel = "comparison.json"
    listed = next((r for r in pkg.load().resources if r.path == rel), None)
    archived = next((r for r in exported.resources if r.path == rel), None)
    file = pkg.path(rel)
    if not file.exists():
        if listed or archived:
            raise conflict("report_stale", f"{rel} is missing; regenerate the report and recreate the ZIP")
        return
    digest = "sha256:" + sha256_file(file)
    if listed is None or listed.hash != digest:
        raise conflict("report_stale", f"{rel} changed since the report was made; regenerate the report and recreate the ZIP")
    if archived is None or archived.hash != digest:
        raise conflict("archive_stale", f"the ZIP's {rel} isn't the recorded comparison; recreate the ZIP")
    try:
        with zipfile.ZipFile(path) as z:
            member = "sha256:" + hashlib.sha256(z.read(rel)).hexdigest()
    except (KeyError, OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:  # encrypted, unsupported
        raise conflict("archive_stale", f"the ZIP's {rel} can't be read; recreate the ZIP") from exc
    if member != digest:
        raise conflict("archive_stale", f"the ZIP's {rel} isn't the recorded comparison; recreate the ZIP")


def verify_bytes(pkg: Package, path: Path, *, without_inputs: bool = False) -> None:
    """Check the actual bytes before handing out a ZIP or taking an upload snapshot."""
    info = pkg.load().reprocrowd.archive
    want = info.without_inputs if without_inputs else info
    try:
        changed = want is None or path.stat().st_size != want.bytes or sha256_file(path) != want.sha256
    except OSError:
        changed = True
    if changed:
        raise conflict("archive_stale", "the ZIP bytes have changed or are missing; recreate it before sharing")
