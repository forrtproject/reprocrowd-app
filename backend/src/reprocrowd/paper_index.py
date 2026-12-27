"""Synthesize a per-paper publication index across archives, local packages, and Zenodo."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any, Iterable, get_args

from . import extraction_archive, identifiers, papers, ro_crate, zenodo, zip_inventory
from .errors import ApiError, invalid
from .package import MANIFEST, Package, Registry, sha256_file
from .schemas.common import now
from .schemas.comparison import matched_count
from .schemas.exports import Paper
from .schemas.extraction_package import ExtractionPackageMeta, UpstreamExtraction
from .schemas.paper_index import IndexedPackage, LineageEdge, PackageKind, PaperIndex, PaperIndexSummary

_ALL_KINDS: tuple[PackageKind, ...] = get_args(PackageKind)
_SOURCE_RANK = {"zip": 3, "local": 2, "database": 2, "zenodo": 1}


def _norm_doi(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return identifiers.doi(raw)
    except ApiError:
        return None


def _read_zip_json(z: zipfile.ZipFile, name: str) -> dict[str, Any] | None:
    if name not in z.namelist():
        return None
    try:
        data = json.loads(extraction_archive._read_bounded(z, name))
        return data if isinstance(data, dict) else None
    except (ApiError, ValueError, OSError):
        return None


def _norm_ref(raw: str | None) -> str | None:
    import re

    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if re.fullmatch(r"sha256:[0-9a-f]{64}", s):
        return s
    return _norm_doi(s)


def _inspect_zip(path: Path) -> tuple[IndexedPackage, str | None]:
    from pydantic import ValidationError

    if path.is_symlink() or not path.is_file():
        raise invalid("invalid_archive", f"archive path must be a regular file (not a symlink): {path}")
    try:
        with zipfile.ZipFile(path) as z:
            extraction_archive._check_safe_zip_members(z)
    except ApiError:
        raise
    except Exception as exc:
        raise invalid("invalid_archive", f"could not read archive {path.name}: {exc}") from exc
    if problems := zip_inventory.check(path):
        raise invalid("invalid_archive", f"invalid archive inventory in {path.name}: " + "; ".join(problems[:5]),
                      {"problems": problems})
    zip_sha = "sha256:" + sha256_file(path)
    with zipfile.ZipFile(path) as z:
        manifest = _read_zip_json(z, MANIFEST)
        if not isinstance(manifest, dict):
            raise invalid("invalid_archive", f"{path.name} is not a ReproCrowd package archive")
        if "reprocrowd" not in manifest and isinstance(manifest.get("metareader"), dict):
            manifest = {**manifest, "reprocrowd": manifest["metareader"]}
        if not isinstance(manifest.get("reprocrowd"), dict):
            raise invalid("invalid_archive", f"{path.name} is not a ReproCrowd package archive")
        rc = manifest["reprocrowd"]
        pkg_doi = _norm_doi((rc.get("identifiers") or {}).get("doi")) or (
            _norm_doi((rc.get("identifier") or {}).get("value"))
            if isinstance(rc.get("identifier"), dict) and rc["identifier"].get("scheme") == "doi"
            else None
        )
        ext_raw = _read_zip_json(z, extraction_archive.META_FILE)
        rs = _read_zip_json(z, "results_schema.json") or {}
        edit_prov = _read_zip_json(z, "evidence/edit-provenance.json") or {}
        prov_mode = edit_prov.get("mode") if edit_prov.get("mode") in ("pure_ai", "edited_ai", "custom") else None

        try:
            if ext_raw is not None:
                meta = ExtractionPackageMeta.model_validate(ext_raw)
                paper_doi = _norm_doi(meta.paper.doi) or _norm_doi(meta.paper.identifiers.get("doi")) or pkg_doi
                return (
                    IndexedPackage(
                        id=f"zip:{zip_sha[7:19]}",
                        package_kind="extraction",
                        source="zip",
                        title=manifest.get("title") or meta.paper.title,
                        doi=None,
                        archive_sha256=zip_sha,
                        target_set_sha256=meta.target_set_sha256,
                        target_count=meta.target_count,
                        provenance_mode=prov_mode or meta.provenance_mode,
                        published_at=meta.created_at.isoformat(),
                    ),
                    paper_doi,
                )

            track = rc.get("track")
            if track not in ("original_code", "recreation", None):
                raise invalid("invalid_archive", f"{path.name} has unrecognized ReproCrowd track: {track!r}")
            kind: PackageKind = "original_code" if track == "original_code" else "recreation"
            target_set_sha = rs.get("target_set_sha256") if isinstance(rs.get("target_set_sha256"), str) else None
            target_count = len(rs["results"]) if isinstance(rs.get("results"), list) else None
            verdict = _read_zip_json(z, "verdict.json") or {}
            verdict_status = verdict.get("status") if isinstance(verdict.get("status"), str) else None
            cmp_data = _read_zip_json(z, "comparison.json") or {}
            summary = cmp_data.get("summary") if isinstance(cmp_data.get("summary"), dict) else {}
            matched = matched_count(summary) if summary else None
            rows = cmp_data.get("rows")
            total = sum(1 for row in rows if isinstance(row, dict) and row.get("type") != "figure") if isinstance(rows, list) else None

            derived_from: list[str] = []
            up_raw = _read_zip_json(z, extraction_archive.UPSTREAM_FILE)
            if up_raw is not None:
                up = UpstreamExtraction.model_validate(up_raw)
                if up.source_doi:
                    derived_from.append(up.source_doi)
                if up.archive_sha256:
                    derived_from.append(up.archive_sha256)
            for rel_pkg in rc.get("related") or []:
                if isinstance(rel_pkg, dict) and isinstance(rel_pkg.get("doi"), str):
                    if norm := _norm_doi(rel_pkg["doi"]):
                        derived_from.append(norm)

            return (
                IndexedPackage(
                    id=f"zip:{zip_sha[7:19]}",
                    package_kind=kind,
                    source="zip",
                    title=manifest.get("title") or manifest.get("name"),
                    doi=None,
                    archive_sha256=zip_sha,
                    target_set_sha256=target_set_sha if target_set_sha and target_set_sha.startswith("sha256:") else None,
                    target_count=target_count,
                    verdict_status=verdict_status,
                    matched=matched,
                    total=total,
                    provenance_mode=prov_mode,
                    derived_from=list(dict.fromkeys(derived_from)),
                ),
                pkg_doi,
            )
        except ValidationError as exc:
            raise invalid("invalid_archive", f"invalid metadata in {path.name}: {exc}") from exc


def zip_paper_dois(zip_paths: Iterable[Path]) -> set[str]:
    """Return the normalized paper DOIs found across the given archive ZIPs."""
    dois: set[str] = set()
    for raw in zip_paths:
        _, paper_doi = _inspect_zip(Path(raw))
        if paper_doi:
            dois.add(paper_doi)
    return dois


def from_zips(zip_paths: Iterable[Path], *, doi: str | None = None) -> list[IndexedPackage]:
    """Inspect extraction or reproduction ZIPs offline and optionally filter by exact paper DOI."""
    want_doi = _norm_doi(doi) if doi else None
    out: list[IndexedPackage] = []
    for raw in zip_paths:
        entry, paper_doi = _inspect_zip(Path(raw))
        if want_doi and paper_doi != want_doi:
            continue
        out.append(entry)
    return out


def from_local(doi: str, *, registry: Registry | None = None) -> list[IndexedPackage]:
    """Read-only scan of registered local packages matching ``doi``."""
    want = identifiers.doi(doi)
    reg = registry or Registry()
    out: list[IndexedPackage] = []
    for pkg in reg.list():
        try:
            m = pkg.load()
        except Exception:
            continue
        pkg_doi = _norm_doi(m.reprocrowd.identifiers.get("doi")) or (
            _norm_doi(m.reprocrowd.identifier.value)
            if m.reprocrowd.identifier and m.reprocrowd.identifier.scheme == "doi"
            else None
        )
        if pkg_doi != want:
            continue
        track = m.reprocrowd.track
        kind: PackageKind = track or ("extraction" if papers.linked_root(pkg, track) else "recreation")
        dep_doi = next((_norm_doi(d.doi) for d in reversed(m.reprocrowd.deposits) if d.status == "published" and d.doi), None)
        dep_url = next((d.url for d in reversed(m.reprocrowd.deposits) if d.status == "published"), None)
        archive_sha = None
        if m.reprocrowd.archive and m.reprocrowd.archive.sha256:
            raw_sha = m.reprocrowd.archive.sha256
            archive_sha = raw_sha if raw_sha.startswith("sha256:") else f"sha256:{raw_sha}"
        derived_from: list[str] = []
        up_path = pkg.path(extraction_archive.UPSTREAM_FILE)
        if up_path.is_file():
            try:
                up = UpstreamExtraction.model_validate_json(up_path.read_bytes())
                if up.source_doi:
                    derived_from.append(up.source_doi)
                derived_from.append(up.archive_sha256)
            except (OSError, ValueError):
                pass
        for rel_pkg in m.reprocrowd.related:
            if rel_pkg.doi and (norm := _norm_doi(rel_pkg.doi)):
                derived_from.append(norm)
        out.append(IndexedPackage(
            id=f"local:{pkg.id}",
            package_kind=kind,
            source="local",
            title=m.title or m.name,
            doi=dep_doi,
            url=dep_url,
            archive_sha256=archive_sha,
            derived_from=list(dict.fromkeys(derived_from)),
        ))
    return out


def _classify_zenodo(record: dict[str, Any]) -> PackageKind:
    upload_type = str(record.get("upload_type") or "").casefold()
    keywords = {k.casefold() for k in record.get("keywords") or [] if isinstance(k, str)}
    if upload_type == "dataset" or "reproduction extraction" in keywords:
        return "extraction"
    if "original code" in keywords or any(k.startswith("computational") for k in keywords):
        return "original_code"
    if "descriptive" in keywords:
        return "descriptive"
    return "recreation"


def from_zenodo(doi: str, *, sandbox: bool | None = None) -> list[IndexedPackage]:
    """Query Zenodo public records related to ``doi`` and classify tracks and lineage links."""
    out: list[IndexedPackage] = []
    for rec in zenodo.find_detailed(doi, sandbox=sandbox):
        derived: list[str] = []
        for ri in rec.get("related_identifiers") or []:
            rel = str(ri.get("relation") or "").casefold()
            ident = ri.get("identifier")
            if rel == "isderivedfrom" and isinstance(ident, str):
                if ref := _norm_ref(ident):
                    derived.append(ref)
        rec_doi = _norm_doi(rec.get("doi"))
        out.append(IndexedPackage(
            id=f"zenodo:{rec.get('id')}",
            package_kind=_classify_zenodo(rec),
            source="zenodo",
            title=rec.get("title"),
            doi=rec_doi,
            url=rec.get("url"),
            creators=[c for c in rec.get("creators") or [] if isinstance(c, str)],
            published_at=rec.get("published"),
            derived_from=list(dict.fromkeys(derived)),
        ))
    return out


def _merge(existing: IndexedPackage, incoming: IndexedPackage) -> IndexedPackage:
    best, other = (incoming, existing) if _SOURCE_RANK[incoming.source] > _SOURCE_RANK[existing.source] else (existing, incoming)
    return best.model_copy(update={
        "doi": best.doi or other.doi,
        "url": best.url or other.url,
        "title": best.title or other.title,
        "creators": best.creators or other.creators,
        "published_at": best.published_at or other.published_at,
        "archive_sha256": best.archive_sha256 or other.archive_sha256,
        "target_set_sha256": best.target_set_sha256 or other.target_set_sha256,
        "target_count": best.target_count if best.target_count is not None else other.target_count,
        "verdict_status": best.verdict_status or other.verdict_status,
        "matched": best.matched if best.matched is not None else other.matched,
        "total": best.total if best.total is not None else other.total,
        "provenance_mode": best.provenance_mode or other.provenance_mode,
        "derived_from": list(dict.fromkeys([*best.derived_from, *other.derived_from])),
    })


def build(
    doi: str | None = None,
    *,
    zip_paths: Iterable[Path] = (),
    include_local: bool = False,
    include_zenodo: bool = False,
    sandbox: bool | None = None,
    registry: Registry | None = None,
) -> PaperIndex:
    """Build a deduplicated per-paper publication index across the requested sources."""
    norm_doi = identifiers.doi(doi) if doi else None
    raw_entries: list[IndexedPackage] = []
    zip_dois: set[str] = set()
    if zip_paths:
        for raw in zip_paths:
            entry, zip_doi = _inspect_zip(Path(raw))
            if norm_doi and zip_doi != norm_doi:
                continue
            if zip_doi:
                zip_dois.add(zip_doi)
            raw_entries.append(entry)
        if not norm_doi and len(zip_dois) > 1:
            raise invalid(
                "invalid_identifier",
                f"ZIP archives reference multiple paper DOIs ({', '.join(sorted(zip_dois))}); pass a DOI explicitly",
            )
    inferred_zip_doi = next(iter(zip_dois)) if not norm_doi and len(zip_dois) == 1 else None
    if include_local and norm_doi:
        raw_entries.extend(from_local(norm_doi, registry=registry))
    if include_zenodo and norm_doi:
        raw_entries.extend(from_zenodo(norm_doi, sandbox=sandbox))

    # Deduplicate by normalized DOI or archive_sha256, keeping richer metadata.
    deduped: list[IndexedPackage] = []
    by_doi: dict[str, int] = {}
    by_sha: dict[str, int] = {}
    for entry in raw_entries:
        idx = None
        if entry.doi and entry.doi in by_doi:
            idx = by_doi[entry.doi]
        elif entry.archive_sha256 and entry.archive_sha256 in by_sha:
            idx = by_sha[entry.archive_sha256]
        if idx is None:
            idx = len(deduped)
            deduped.append(entry)
        else:
            deduped[idx] = _merge(deduped[idx], entry)
        merged = deduped[idx]
        if merged.doi:
            by_doi[merged.doi] = idx
        if merged.archive_sha256:
            by_sha[merged.archive_sha256] = idx

    deduped.sort(key=lambda p: (p.package_kind, p.id))

    # Reconstruct deterministic lineage edges against indexed packages.
    target_lookup: dict[str, str] = {}
    for p in deduped:
        if p.doi:
            target_lookup[p.doi] = p.id
        if p.archive_sha256:
            target_lookup[p.archive_sha256] = p.id
    edges: list[LineageEdge] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for p in deduped:
        for ref in p.derived_from:
            norm_ref = _norm_doi(ref) or ref
            upstream_id = target_lookup.get(norm_ref)
            if upstream_id and upstream_id != p.id:
                key = (p.id, upstream_id, "isDerivedFrom")
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(LineageEdge(from_id=p.id, to_id=upstream_id, relation="isDerivedFrom", target_identifier=norm_ref))
    edges.sort(key=lambda e: (e.from_id, e.to_id, e.relation))

    by_kind: dict[PackageKind, int] = {k: 0 for k in _ALL_KINDS}
    verdict_counts: dict[str, int] = {}
    target_sets: set[str] = set()
    for p in deduped:
        by_kind[p.package_kind] += 1
        if p.target_set_sha256:
            target_sets.add(p.target_set_sha256)
        if p.verdict_status:
            verdict_counts[p.verdict_status] = verdict_counts.get(p.verdict_status, 0) + 1

    paper_doi = norm_doi or inferred_zip_doi or next((p.doi for p in deduped if p.doi), None)
    paper = Paper(doi=paper_doi, identifiers={"doi": paper_doi} if paper_doi else {})
    summary = PaperIndexSummary(
        total_packages=len(deduped),
        by_kind=by_kind,
        unique_target_sets=len(target_sets),
        verdict_counts=dict(sorted(verdict_counts.items())),
    )
    return PaperIndex(paper=paper, generated_at=now(), packages=deduped, lineage=edges, summary=summary)


def to_ro_crate(index: PaperIndex) -> dict[str, Any]:
    """Export a ``PaperIndex`` as a paper-level RO-Crate 1.1 Collection JSON-LD dict."""
    return ro_crate.for_paper_index(index)
