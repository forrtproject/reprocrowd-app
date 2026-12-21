"""Publishing a reproduction made from the submitter's own copy of the paper (#131, #76).

A full text added from the user's disk (or converted from one) may be any file: nothing ties it to a published paper.
Such a reproduction stays local until the submitter declares that they have permission to share its results
(``PaperSharing``). The declaration covers the results only: the paper file itself is never uploaded (a licensed copy is
fetched from its open-access location, see ``paper_export``), and the inputs follow their own licences.

The paper is identified by its DOI, which is checked against the file (title, authors, and the DOI the file names), or,
when it has no DOI, by a source the submitter confirms (citation and version). A missing DOI can be looked for in
OpenAlex with the title (and year) only, when the user asks. No DOI is ever made up.

Destinations keep their own identifier rules: GitHub pilots and the package database identify a paper by its DOI, so a
paper identified by source alone goes only to Zenodo.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Literal

from . import formats, identifiers, openalex
from .errors import ApiError, conflict, invalid
from .package import Package, sha256_file
from .schemas.common import now
from .schemas.manifest import DoiCheck, PaperSharing, PaperSource, Resource

#: Origins of full texts that come from the user's disk rather than from the published paper.
LOCAL_ORIGINS = ("local", "upload")
OPENING_WORDS = 1500
Destination = Literal["zenodo", "pilot", "database"]
_DESTINATION = {"zenodo": "Zenodo", "pilot": "GitHub pilots", "database": "the package database"}


def local_fulltexts(pkg: Package) -> list[str]:
    """The full texts that came from the user's disk (added from a file or uploaded, or converted from such a file).
    A converted full text whose source is gone counts as local too: its origin can't be told."""
    fts = {r.name: r for r in pkg.load().by_kind("fulltext")}

    def local(r: Resource, seen: frozenset[str] = frozenset()) -> bool:
        o = r.reprocrowd.origin
        if o.type in LOCAL_ORIGINS:
            return True
        if o.type == "conversion":
            src = fts.get(o.source)
            return src is None or src.name in seen or local(src, seen | {r.name})
        return False

    return [name for name, r in fts.items() if local(r)]


def _hashes(pkg: Package, names: list[str]) -> dict[str, str]:
    m = pkg.load()
    return {n: m.get(n).hash for n in names}


def package_doi(pkg: Package) -> str | None:
    m = pkg.load()
    return m.reprocrowd.identifiers.get("doi") or (m.reprocrowd.identifier.value if m.reprocrowd.identifier and m.reprocrowd.identifier.scheme == "doi" else None)


# ---------- the DOI check (#76) ----------


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())


def _opening(pkg: Package, r: Resource) -> str:
    """The title, front-matter author names and opening words of a full text, as its format parses it ("" when it can't be read)."""
    fmt = formats.BY_NAME.get(r.reprocrowd.flavor or "")
    if fmt is None or fmt.parse is None:
        return ""
    path = pkg.path(r.path)
    try:
        doc = fmt.parse(path)
    except Exception:  # noqa: BLE001 — an unreadable file is reported as such, not as a mismatch
        return ""
    authors: list[str] = []
    if fmt.header is not None:
        try:
            authors = fmt.header(path).authors
        except Exception:  # noqa: BLE001 — unreadable front matter shouldn't hide the body text
            authors = []
    parts, n = [doc.title or "", *authors], 0
    for section in doc.sections:
        for p in [section.title, *(" ".join(s.text for s in para.sentences) for para in section.paragraphs)]:
            parts.append(p)
            n += len(p.split())
            if n >= OPENING_WORDS:
                return " ".join(parts)
    return " ".join(parts)


def _dois_in(pkg: Package, r: Resource, opening: str) -> set[str]:
    found: set[str] = set()
    fts = {x.name: x for x in pkg.load().by_kind("fulltext")}
    seen: set[str] = set()
    cur: Resource | None = r
    while cur is not None and cur.name not in seen:  # a conversion: the file it was converted from (its PDF metadata)
        seen.add(cur.name)
        fmt = formats.BY_NAME.get(cur.reprocrowd.flavor or "")
        path = pkg.path(cur.path)
        if fmt is not None and fmt.header is not None:
            try:
                found |= {d.lower() for d in fmt.header(path).dois}
            except Exception:  # noqa: BLE001 — unreadable front matter shouldn't fail the check
                pass
        o = cur.reprocrowd.origin
        if o.type in (*LOCAL_ORIGINS, "url"):  # the file itself: PDF metadata, opening pages (XML headers are read above)
            if fmt is None or fmt.header is None:
                doi, _ = identifiers.detect_doi(path)
                if doi:
                    found.add(doi.lower())
            break
        cur = fts.get(o.source) if o.type == "conversion" else None
    found |= {doi.lower() for doi in identifiers.explicit_dois(opening)}  # all of them: a data or preprint DOI may come first
    return found


def _work(pkg: Package) -> dict[str, Any] | None:
    from .metadata import RESOURCE, PATH

    return pkg.read_json(PATH) if pkg.load().get(RESOURCE) else None


def _checked(pkg: Package, names: list[str]) -> list[str]:
    """The full texts the DOI check reads (#234, #237), as a supplement or codebook may name another DOI (a dataset's): local
    full texts marked as the article; else unmarked local full texts; else, when every local full text has another role,
    retrieved full texts marked as the article; else unmarked retrieved full texts; else all local full texts."""
    if not names:
        return []
    all_fts = pkg.load().by_kind("fulltext")
    role = {r.name: r.reprocrowd.document_role for r in all_fts}
    if local := [n for n in names if role[n] == "article"] or [n for n in names if role[n] is None]:
        return local
    local_set = set(names)
    retrieved = [r.name for r in all_fts if r.name not in local_set]
    return [n for n in retrieved if role[n] == "article"] or [n for n in retrieved if role[n] is None] or names


def check(pkg: Package) -> DoiCheck | None:
    """Compare the paper's full text with the OpenAlex record of the package's DOI (None: no DOI, no record yet, or no local
    full texts). Which full texts are read: :func:`_checked`; the declaration still covers every local full text."""
    doi, work = package_doi(pkg), _work(pkg)
    names = _checked(pkg, local_fulltexts(pkg))
    if not doi or not work or not names:
        return None
    m = pkg.load()
    texts = {n: _opening(pkg, m.get(n)) for n in names}
    words = set(w for t in texts.values() for w in _words(t))
    dois = set().union(*(_dois_in(pkg, m.get(n), texts[n]) for n in names))
    title = [w for w in _words(work.get("title") or "") if len(w) > 2]
    title_found = bool(title) and sum(w in words for w in title) / len(title) >= 0.9
    families = [w[-1] for a in (work.get("authorships") or [])[:10] if (w := _words(((a.get("author") or {}).get("display_name")) or ""))]
    authors_found = sum(f in words for f in families)
    other = sorted(d for d in dois if d != doi)
    in_file = "same" if doi in dois else "other" if other else "none"
    if not words and not dois:
        status = "unavailable"
    elif in_file == "same":
        status = "match"
    elif in_file == "other" or (not title_found and not authors_found):  # another DOI: perhaps another version (a preprint)
        status = "mismatch"
    elif title_found and authors_found:
        status = "match"
    else:
        status = "uncertain"
    return DoiCheck(status=status, doi=doi, doi_in_file=in_file, other_doi=other[0] if in_file == "other" else None, title_found=title_found,
                    authors_found=authors_found, authors_checked=len(families), fulltexts=names)


# ---------- the declaration ----------


def _changed_on_disk(pkg: Package, names: list[str]) -> str | None:
    """The first local full text whose file no longer matches the hash the package recorded for it."""
    m = pkg.load()
    for n in names:
        r = m.get(n)
        try:
            on_disk = "sha256:" + sha256_file(pkg.path(r.path))
        except (OSError, ApiError):
            on_disk = None
        if on_disk != r.hash:
            return (f"the file of {n} changed on disk since it was added: put the original file back, or delete {n} (and what was "
                    "made from it) and add the paper again")
    return None


def _out_of_date(pkg: Package, d: PaperSharing) -> str | None:
    names = local_fulltexts(pkg)
    if d.fulltexts != _hashes(pkg, names):
        return "the paper's text changed since the declaration"
    if changed := _changed_on_disk(pkg, names):
        return changed
    doi = package_doi(pkg)
    if d.doi != doi:
        return (f"the package's DOI is now {doi}" if doi else "the package has no DOI any more") + f", not {d.doi or 'none'} as declared"
    return None


def status(pkg: Package) -> dict[str, Any]:
    """Whether the package needs a declaration to be published, the DOI check, and the declaration if it is current."""
    names = local_fulltexts(pkg)
    d = pkg.load().reprocrowd.paper_sharing
    stale = _out_of_date(pkg, d) if d and names else None
    return {"required": bool(names), "fulltexts": names, "doi": package_doi(pkg), "metadata": _work(pkg) is not None,
            "check": check(pkg).model_dump() if names and package_doi(pkg) and _work(pkg) else None,
            "declaration": d.model_dump(mode="json") if d else None, "current": bool(d) and bool(names) and not stale, "stale_reason": stale}


def declare(pkg: Package, *, results_permission: bool, mismatch_confirmed: bool = False, source: PaperSource | None = None,
            version: str | None = None) -> PaperSharing:
    """Record the submitter's declaration. With a DOI, the file is checked against it first and ``version`` says which version
    of the paper the file is; without one, the source (with its version) must be given. A mismatch needs ``mismatch_confirmed``."""
    if results_permission is not True:
        raise invalid("results_permission_missing", "declare that you have permission to share the reproduction's results")
    with pkg.locked():
        names = local_fulltexts(pkg)
        if not names:
            raise conflict("paper_not_local", "the paper's text was retrieved for its DOI, not added from a file; no declaration is needed")
        if changed := _changed_on_disk(pkg, names):  # the check reads the files; the declaration records the package's hashes
            raise conflict("paper_sharing_stale", changed)
        doi = package_doi(pkg)
        c = None
        if doi:
            if source is not None:
                raise invalid("paper_source_with_doi", f"the package has the DOI {doi}; a source is only for a paper without a DOI")
            if _work(pkg) is None:
                raise conflict("openalex_record_missing", f"fetch the OpenAlex record for doi:{doi} first (POST …/metadata): the file is "
                                                          "checked against its title and authors")
            c = check(pkg)
            if c.status == "mismatch" and not mismatch_confirmed:
                raise conflict("paper_doi_mismatch", _mismatch_text(c) + " Correct the DOI, or confirm that the file is this paper "
                               "(mismatch_confirmed)", {"check": c.model_dump()})
            if not (version or "").strip():
                raise invalid("paper_version_missing", "say which version of the paper your file is (e.g. version of record, accepted "
                                                       "manuscript, preprint): the record shows it")
        elif version is not None:
            raise invalid("paper_version_without_doi", "the package has no DOI: give the file's version as part of the source")
        elif source is None:
            raise invalid("paper_source_missing", "the package has no DOI: add it (a lookup by title can find it), or name the paper's "
                                                  "source and version (source) if it has none")
        d = PaperSharing(results_permission=True, fulltexts=_hashes(pkg, names), doi=doi, check=c,
                         mismatch_confirmed=bool(c and c.status == "mismatch" and mismatch_confirmed), source=source,
                         version=version.strip() if doi and version else None, declared_at=now())
        with pkg.edit() as m:
            m.reprocrowd.paper_sharing = d
        return d


def withdraw(pkg: Package) -> None:
    with pkg.edit() as m:
        m.reprocrowd.paper_sharing = None


def _mismatch_text(c: DoiCheck) -> str:
    if c.doi_in_file == "other":
        return f"The file names the DOI {c.other_doi}, not {c.doi}."
    return f"Neither the title nor any of the {c.authors_checked} authors of doi:{c.doi} appear in the file's opening text."


def require(pkg: Package, destination: Destination) -> PaperSharing | None:
    """Refuse to publish a reproduction from a local file without a current declaration, and a paper identified by its
    source alone where the destination needs a DOI. Returns the declaration (None: the text was retrieved for the DOI)."""
    names = local_fulltexts(pkg)
    if not names:
        return None
    d = pkg.load().reprocrowd.paper_sharing
    if d is None:
        raise conflict("paper_sharing_undeclared", f"the paper's text comes from a file on your computer ({', '.join(names)}); to publish "
                       "on " + _DESTINATION[destination] + ", declare that you may share the reproduction's results (PUT …/paper-sharing). "
                       "The paper file itself is never uploaded", {"fulltexts": names})
    if stale := _out_of_date(pkg, d):
        raise conflict("paper_sharing_stale", f"the declaration for the paper file is out of date ({stale}); declare again", {"fulltexts": names})
    if d.doi is None and destination != "zenodo":
        raise conflict("no_doi", f"{_DESTINATION[destination][0].upper()}{_DESTINATION[destination][1:]} {'identify' if destination == 'pilot' else 'identifies'} a paper by its DOI, and this one is identified by its source only; "
                                 "deposit it on Zenodo, or add the DOI if the paper has one")
    return d


# ---------- looking for a missing DOI ----------


def search(title: str, year: int | None = None, author: str | None = None) -> list[dict[str, Any]]:
    """Works in OpenAlex that may be the paper. Only the title (and the year, if given) is sent; the author's family
    name, if given, only ranks the results here."""
    title = " ".join(title.split())
    if len(title) < 8:
        raise invalid("title_too_short", "give the paper's title (at least a few words) to look for its DOI")
    params = {"search": title, "per-page": "10", "select": "id,doi,title,publication_year,authorships,primary_location"}
    if year:
        params["filter"] = f"publication_year:{year}"
    try:
        # no contact address or API key: the title of a paper that may be unpublished goes with nothing identifying the user
        code, body = openalex._get(f"{openalex.API}/works", params, 20)
    except Exception as e:  # noqa: BLE001
        raise ApiError(502, "openalex_failed", f"could not reach OpenAlex: {e}")
    if code != 200:
        raise ApiError(502, "openalex_failed", f"OpenAlex returned HTTP {code}")
    import json

    try:
        results = json.loads(body).get("results") or []
    except (ValueError, AttributeError):
        raise ApiError(502, "openalex_failed", "OpenAlex returned an unreadable answer")

    want = set(_words(title))
    family = (_words(author or "") or [None])[-1]
    out = []
    for w in results:
        if not w.get("doi"):
            continue
        authors = [(a.get("author") or {}).get("display_name") or "" for a in w.get("authorships") or []]
        got = set(_words(w.get("title") or ""))
        score = len(want & got) / max(len(want | got), 1) + (0.2 if family and any(family in _words(a) for a in authors) else 0)
        out.append({"doi": w["doi"].lower().removeprefix("https://doi.org/"), "title": w.get("title"), "year": w.get("publication_year"),
                    "authors": authors[:6], "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
                    "score": round(score, 3)})
    return sorted(out, key=lambda x: -x["score"])[:5]


def disclosure(d: PaperSharing) -> str:
    """What a public record says about a paper file the submitter supplied, in plain text."""
    if d.source:
        s = d.source
        ident = (f"The paper has no DOI; the submitter identified it as \u201c{s.title}\u201d"
                 f"{' by ' + ', '.join(s.authors[:6]) if s.authors else ''}{f' ({s.year})' if s.year else ''}"
                 f"{f', {s.venue}' if s.venue else ''}{f', {s.url}' if s.url else ''}; version: {s.version}.")
    elif d.check and d.check.status == "match":
        ident = "An automatic check found the DOI, or its title and an author, in the file."
    elif d.check and d.check.status == "mismatch":
        ident = "An automatic check did not match the file with the DOI's record; the submitter confirmed that the file is this paper."
    else:
        ident = "An automatic check could not confirm that the file is the DOI's paper; the submitter linked it to this DOI."
    copy = f" Version of the submitter's copy: {d.version}." if d.version else ""
    return ("The paper's text came from the submitter's own copy, which is not part of this record. "
            f"The submitter declared permission to share these results. {ident}{copy}")


def source_work(src: PaperSource) -> dict[str, Any]:
    """The bibliographic fields a submission reads from an OpenAlex record, from a source the submitter confirmed."""
    return {"title": src.title, "authorships": [{"author": {"display_name": a}} for a in src.authors], "publication_year": src.year,
            "primary_location": {"source": {"display_name": src.venue}} if src.venue else None}
