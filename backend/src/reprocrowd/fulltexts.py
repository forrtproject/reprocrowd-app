"""Full-text files: added from a local path or downloaded from an OpenAlex candidate, accepted only after
the format's integrity check."""
from __future__ import annotations

import contextvars
import secrets
import shutil
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, BinaryIO

from . import formats, metadata, openalex
from .config import settings
from . import jobs
from .errors import ApiError, conflict, invalid, not_found
from .package import Package, sha256_file, slug
from .schemas.common import now
from .converters import CONVERTERS
from .schemas.manifest import CheckResult, ConvertedOrigin, DocumentRole, FulltextMeta, LocalOrigin, Resource, UploadOrigin, UrlOrigin
from .uploads import check_upload_size, copy_limited, upload_name


def _stem(filename: str) -> str:
    name = Path(filename).name
    for ext in (".tei.xml", ".jats.xml", ".docling.json", ".nxml", ".xml", ".json", ".pdf"):
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return Path(name).stem


_REUSE_CHECK: contextvars.ContextVar[dict[str, tuple[Any, Any]] | None] = contextvars.ContextVar("_REUSE_CHECK", default=None)


@contextmanager
def reuse_checks(cache: dict[str, tuple[Any, Any]]):
    """Share format-check results by file sha256 across sibling packages within one paper operation."""
    token = _REUSE_CHECK.set(cache)
    try:
        yield cache
    finally:
        _REUSE_CHECK.reset(token)


def _accept(pkg: Package, tmp: Path, filename: str, origin, name: str | None, role: DocumentRole | None = None) -> Resource:
    """Check the file in ``tmp`` (inside the package) and register it, or delete it and raise. ``role`` is the
    document's role (article, supplement, ...), None when not stated; a conversion not given one takes its source's role,
    read under the package lock so a role set while the converter ran isn't lost."""
    try:
        digest = f"sha256:{sha256_file(tmp)}"
        cache = _REUSE_CHECK.get()
        cached = cache.get(digest) if cache is not None else None
        if cached is not None:
            fmt, report = cached
        else:
            fmt, report = formats.check(tmp, filename)
            if not report.passed:
                raise invalid("integrity_check_failed", f"{filename} failed the integrity check",
                              {"format": fmt.name if fmt else None, "problems": report.problems})
            if cache is not None:
                cache[digest] = (fmt, report)
        with pkg.edit() as m:
            jobs.ensure_idle(pkg)
            if role is None and isinstance(origin, ConvertedOrigin) and (src := m.get(origin.source)) is not None \
                    and src.reprocrowd.kind == "fulltext":
                role = src.reprocrowd.document_role
            dup = next((r for r in m.by_kind("fulltext") if r.hash == digest), None)
            if dup:
                raise conflict("duplicate_fulltext", f"identical to {dup.name}", {"resource": dup.name})
            stem = slug(_stem(filename), 40)
            rel = pkg.free_path(f"fulltext/{stem}{fmt.extension}")
            rname = Package.free_name(m, name or f"ft-{stem}-{fmt.name}")
            shutil.move(tmp, pkg.path(rel))
            meta = FulltextMeta(added_at=now(), flavor=fmt.name, origin=origin, document_role=role,
                                check=CheckResult(passed=True, checked_at=now(), notes=report.notes))
            return pkg.put(m, pkg.describe(rname, rel, type=fmt.resource_type, format=fmt.frictionless_format,
                                           mediatype=fmt.mediatype, meta=meta))
    finally:
        tmp.unlink(missing_ok=True)


def _incoming(pkg: Package) -> Path:
    with pkg.locked():
        jobs.ensure_idle(pkg)
        d = pkg.path("fulltext")
        d.mkdir(exist_ok=True)
    return d / f".incoming-{secrets.token_hex(6)}"


def add_local(pkg: Package, path: str, name: str | None = None, role: DocumentRole | None = None) -> Resource:
    src = Path(path).expanduser().resolve()
    if not settings().path_allowed(src):
        raise ApiError(403, "path_not_allowed", f"{src} is outside the configured allowed_roots")
    if not src.is_file():
        raise ApiError(400, "not_a_file", f"{src} is not a readable file")
    check_upload_size(src.stat().st_size)
    tmp = _incoming(pkg)
    try:
        shutil.copyfile(src, tmp)
        check_upload_size(tmp.stat().st_size)  # the source may have grown while being copied
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return _accept(pkg, tmp, src.name, LocalOrigin(path=src.name), name, role)


def add_upload(pkg: Package, filename: str, data: BinaryIO, name: str | None = None, role: DocumentRole | None = None) -> Resource:
    """An uploaded file (multipart), checked like a local one."""
    clean = upload_name(filename)
    tmp = _incoming(pkg)
    try:
        copy_limited(data, tmp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return _accept(pkg, tmp, clean, UploadOrigin(filename=clean), name, role)


def convert(pkg: Package, source: str, converter: str, name: str | None = None, role: DocumentRole | None = None) -> Resource:
    """Convert a PDF full text with a configured converter; the result is checked like any other full text. A conversion
    is the same document, so it keeps the source's role unless ``role`` says otherwise."""
    conv = CONVERTERS.get(converter)
    if conv is None:
        raise ApiError(400, "unknown_converter", f"no converter {converter!r}; available: {', '.join(CONVERTERS)}")
    if not conv.configured():
        raise conflict("converter_not_configured", f"{converter} is not configured in the service ([converters.{converter}])")
    src = get(pkg, source)
    if src.reprocrowd.flavor != "pdf":
        raise invalid("not_convertible", f"{source} is {src.reprocrowd.flavor}; converters take PDFs")
    tmp = _incoming(pkg)
    try:
        conv.run(pkg.path(src.path), tmp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tag = "" if converter in conv.output else f".{converter}"  # x.grobid.tei.xml, but x.docling.json
    filename = f"{_stem(src.path)}{tag}{conv.output}"
    return _accept(pkg, tmp, filename, ConvertedOrigin(source=src.name, converter=converter, detail=conv.detail()), name, role)


def list_candidates(pkg: Package) -> dict:
    work = _work(pkg)
    cands, notes = openalex.candidates(work)
    return {"candidates": [asdict(c) for c in cands], "notes": notes}


def add_candidate(pkg: Package, candidate: str, name: str | None = None, role: DocumentRole | None = None) -> Resource:
    cands, _ = openalex.candidates(_work(pkg))
    c = next((x for x in cands if x.id == candidate), None)
    if c is None:
        raise not_found("candidate", candidate)
    tmp = _incoming(pkg)
    try:
        openalex.download(c, tmp, settings().max_download_mb * 2**20)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return _accept(pkg, tmp, c.filename, UrlOrigin(url=c.url, candidate=c.id, label=c.label), name, role)


def _work(pkg: Package) -> dict:
    try:
        return metadata.load(pkg)
    except ApiError:
        raise conflict("metadata_missing", "retrieve the OpenAlex metadata first") from None


def set_role(pkg: Package, name: str, role: DocumentRole | None) -> Resource:
    """Say what a full text is (article, supplement, ...), or clear it with None. Its conversions are the same document,
    so those that had its role follow; a conversion given a role of its own keeps it."""
    with pkg.edit() as m:
        jobs.ensure_idle(pkg)
        r = m.get(name)
        if r is None or r.reprocrowd.kind != "fulltext":
            raise not_found("full text", name)
        before = r.reprocrowd.document_role
        for x in m.by_kind("fulltext"):
            if x.reprocrowd.origin.type == "conversion" and x.reprocrowd.origin.source == name and x.reprocrowd.document_role == before:
                x.reprocrowd.document_role = role
        r.reprocrowd.document_role = role
        return r


def get(pkg: Package, name: str) -> Resource:
    r = pkg.load().get(name)
    if r is None or r.reprocrowd.kind != "fulltext":
        raise not_found("full text", name)
    return r


def delete(pkg: Package, name: str) -> None:
    with pkg.edit() as m:
        jobs.ensure_idle(pkg)
        get(pkg, name)
        users = [r.name for r in m.by_kind("extraction") if name in r.reprocrowd.fulltexts]
        if users:
            raise conflict("in_use", f"{name} is the source of {', '.join(users)}; delete those first", {"used_by": users})
        pkg.remove(m, name)
