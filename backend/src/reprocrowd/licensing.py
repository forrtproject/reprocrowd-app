"""Which licence applies to which file of a package (licenses.json, written with the archive).

Policy ``reprocrowd-licensing/1``:
  metadata  (datapackage.json, OpenAlex record, targets/actions, plan, schemas, exports)  CC0-1.0
  outputs   (report, comparison, execution evidence, run log, results, reproduced figures, interpretive assessment) CC-BY-4.0
  code      (master script and other new analysis code)                       [licensing] code (default MIT; or CC-BY-4.0)
  third-party (the article's full texts, extractions and original figures; input data and code): not relicensed.
Quoted passages of the article inside our files (targets, plan, report, opt-in assessments) remain under the article's terms. Our
licences cover only our own contribution: outputs computed from third-party data are also subject to that data's terms.
The app's own source code stays MIT-licensed; this policy is about what a reproduction produces.
"""
from __future__ import annotations

from collections.abc import Set
from typing import Any

from . import paper_export
from .config import settings
from .package import MANIFEST, Package
from .pilot_copy import THIRD_PARTY_KINDS  # one definition, also used by the pilots repository's Action
from .schemas.exports import LicenseEntry, LicenseMap
from .schemas.manifest import Manifest, Resource
from .schemas.original_code import SourceLicenseInfo
from .schemas.paper import PaperEvidence

POLICY = "reprocrowd-licensing/1"
METADATA, OUTPUTS = "CC0-1.0", "CC-BY-4.0"
THIRD_PARTY = THIRD_PARTY_KINDS
FILE = "licenses.json"
OWN_LISTS = {
    "inputs.json",
    "excluded-files.json",
    "ro-crate-metadata.json",
    "extraction-package.json",
    "evidence/upstream-extraction.json",
    "evidence/upstream-paper.json",
    FILE,
}
QUOTES = "may quote the article; quoted passages remain under the article's terms"


def code_license() -> str:
    return settings().license_code


def rules() -> dict[str, str]:
    return {
        "metadata": f"{METADATA}: datapackage.json, bibliographic metadata, targets, actions, plan, schemas and other descriptive files",
        "outputs": f"{OUTPUTS}: report, comparison, execution evidence, run log, results, reproduced figures, and opt-in assessments",
        "code": f"{code_license()}: the master script and other analysis code written for this reproduction",
        "third_party": "not relicensed: the article's full texts, extractions and original figures keep the article's licence; "
                       "input data and code keep the licence under which they were published at their source",
        "quotes": "passages of the article quoted in our files (targets, plan, report, opt-in assessments) remain under the article's terms",
        "derived": "our licences cover our own contribution only; outputs computed from third-party data are also subject to that data's terms",
    }


def paper_license(pkg: Package) -> str | None:
    if not pkg.load().get("metadata-openalex"):
        return None
    from .zenodo import paper_license as from_work

    try:
        return from_work(pkg.read_json("metadata/openalex.json"))
    except (OSError, ValueError):
        return None


def _ports(pkg: Package) -> frozenset[str]:
    from . import original_code

    if pkg.load().reprocrowd.track != "original_code":
        return frozenset()
    try:
        return frozenset(original_code.ported_paths(original_code.load_spec(pkg)))
    except ValueError:
        return frozenset()


def source_license(pkg: Package) -> SourceLicenseInfo | None:
    """What original_code.json records about the licence of the authors' code and data."""
    from . import original_code

    if pkg.load().reprocrowd.track != "original_code":
        return None
    try:
        spec = original_code.load_spec(pkg)
    except (ValueError, OSError):  # unreadable: nothing is known to be allowed
        return SourceLicenseInfo(redistribution_allowed="restricted")
    return spec.source_bundle.license_info if spec else None


def redistribution_restricted(pkg: Package) -> bool:
    info = source_license(pkg)
    return info is not None and info.redistribution_allowed in ("no", "restricted")


def _entry(r: Resource, paper: str | None, doi: str | None, declared: str | None = None, ports: frozenset[str] = frozenset()) -> LicenseEntry:
    kind = r.reprocrowd.kind
    if kind == "input":
        o = r.reprocrowd.origin
        src = getattr(o, "id", None) or getattr(o, "url", None)  # never a local path or file name: this file is public
        return LicenseEntry(path=r.path, kind=kind, rights="third-party", license=None, source_license=declared, source=src,
                            note="third-party or supplied by the user; the licence at the source applies, if known (not checked by ReproCrowd)")
    if kind in THIRD_PARTY:
        return LicenseEntry(path=r.path, kind=kind, rights="third-party", license=None, source_license=paper,
                            source=f"doi:{doi}" if doi else None, note="the article's material (or derived from its text)")
    if kind in ("script", "code"):
        note = "a translation of a script of the authors; their rights in the original are unaffected" if r.path in ports else ""
        return LicenseEntry(path=r.path, kind=kind, rights="ours", license=code_license(), note=note)
    if kind in ("output", "report"):
        if r.path == "report.html":
            note = QUOTES + "; original figures shown in it keep the article's licence"
        elif r.path == "interpretation.json":
            note = QUOTES
        elif r.path == "descriptive.json":
            note = QUOTES + "; cites, and where the source licence allows quotes, the authors' scripts, which remain under their original terms"
        else:
            note = ""
        return LicenseEntry(path=r.path, kind=kind, rights="ours", license=OUTPUTS, note=note)
    note = QUOTES if kind in ("curation", "export") and r.path not in OWN_LISTS else ""
    return LicenseEntry(path=r.path, kind=kind, rights="ours", license=METADATA, note=note)


def license_map(
    pkg: Package,
    *,
    manifest: Manifest | None = None,
    paper: PaperEvidence | None = None,
    quoted_files: Set[str] = frozenset(),
    extra_files: tuple[tuple[str, str], ...] = (),
) -> LicenseMap:
    """The mapping for datapackage.json and every resource of the package."""
    m = manifest if manifest is not None else pkg.load()
    doi = m.reprocrowd.identifiers.get("doi")
    pdf = paper.pdf if paper else None
    article_license = (pdf.source_license if pdf else None) if manifest is not None else paper_license(pkg)
    files = [LicenseEntry(path=MANIFEST, kind="manifest", rights="ours", license=METADATA)]
    info, ports = source_license(pkg), _ports(pkg)
    for r in m.resources:
        if r.path == FILE:
            continue
        entry = _entry(r, article_license, doi, (info.declared_license or None) if info else None, ports)
        if pdf and r.path == pdf.path:
            entry.source = pdf.source_url
            entry.note = "ReproCrowd added highlights and reference labels. The source licence applies to this copy."
        if pdf and paper.has_quotes and r.path == paper_export.FILE:
            entry.source = pdf.source_url
            entry.source_license = pdf.source_license
            entry.note = "CC0 applies to ReproCrowd's metadata. Quotes retain the PDF's source licence."
        if manifest is not None and r.path == "report.html":
            entry.note = "Cited source passages are identified by SHA-256 fingerprints."
        files.append(entry)
    seen = {f.path for f in files}
    for rel, kind in extra_files:
        if rel not in seen and rel != FILE:
            files.append(LicenseEntry(path=rel, kind=kind, rights="ours", license=METADATA))
            seen.add(rel)
    files.append(LicenseEntry(path=FILE, kind="export", rights="ours", license=METADATA))
    if pdf and quoted_files:
        note = (f"Includes excerpts from {pdf.source_title} by {', '.join(pdf.source_authors)} "
                f"({pdf.source_url}), under {pdf.source_license}. The file's own licence applies only to original material.")
        for entry in files:
            if entry.path in quoted_files:
                if entry.rights == "ours":
                    entry.source = pdf.source_url
                    entry.source_license = pdf.source_license
                entry.note = f"{entry.note.rstrip('.')}. {note}" if entry.note else note
    files.sort(key=lambda f: f.path)
    return LicenseMap(policy=POLICY, rules=rules(), paper_license=article_license, files=files)


def summary() -> dict[str, Any]:
    return {"policy": POLICY, "metadata": METADATA, "outputs": OUTPUTS, "code": code_license(),
            "third_party": "original licences retained; see licenses.json"}
