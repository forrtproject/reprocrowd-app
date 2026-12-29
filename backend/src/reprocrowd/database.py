"""Submission to the package database (ReproCrowd Database; local simulation in
../reprocrowd-db). Optional: with no ``[database] url`` configured, nothing here is used.

The service holds no database credentials. Submitting uploads the archive with bibliographic metadata looked
up in OpenAlex by DOI at that moment (never from local fields); the database answers with a ``finish_url``
where the user signs in and confirms. ``status`` polls whether that happened.

Preconditions: a DOI, a run of the master script that succeeded, a current report (its recorded comparison and
evidence still match the results, targets, scripts and inputs: ``report.recorded``), an archive that
is up to date with the working package it was built from, and, for a paper from a local file, the submitter's
declaration (``paper_sharing``).

A caller may pass the user's own database token (obtained by the client from the database's sign-in); it is
forwarded with the upload, which the database then publishes at once, and never stored.
"""
from __future__ import annotations

import base64
import json
import secrets
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import httpx

from . import __version__, evidence, jobs, licensing, openalex, paper_export, paper_sharing, publication_archive, verdict, versions
from .config import settings
from .errors import ApiError, conflict, not_found
from .package import Package
from .report import archive_path, recorded
from .schemas.common import Identifier, now
from .schemas.manifest import Submission
from .schemas.paper import PaperEvidence


def base() -> str:
    url = settings().database_url.strip().rstrip("/")
    if not url:
        raise conflict("database_not_configured", "no package database is configured ([database] url)")
    return url


def _request(method: str, url: str, **kw) -> httpx.Response:
    try:
        return httpx.request(method, url, timeout=kw.pop("timeout", 15), **kw)
    except httpx.HTTPError as e:
        raise ApiError(502, "database_unreachable", f"could not reach the package database at {base()}: {e}")


def status() -> dict[str, Any]:
    url = settings().database_url.strip().rstrip("/")
    if not url:
        return {"url": "", "configured": False, "reachable": False}
    try:
        r = httpx.get(f"{url}/api/packages", params={"doi": "0"}, timeout=4)
        return {"url": url, "configured": True, "reachable": r.status_code == 200, "error": None if r.status_code == 200 else f"HTTP {r.status_code}"}
    except httpx.HTTPError as e:
        return {"url": url, "configured": True, "reachable": False, "error": str(e)}


def find(doi: str) -> list[dict[str, Any]]:
    r = _request("GET", f"{base()}/api/packages", params={"doi": doi})
    if r.status_code != 200:
        raise ApiError(502, "database_error", f"the package database returned HTTP {r.status_code}", {"body": r.text[:500]})
    return r.json().get("packages", [])


def verify_archive_contents(pkg: Package) -> None:
    publication_archive.verify_bytes(pkg, archive_path(pkg))


def _doi(m, allow_source: bool = False) -> str | None:
    """The package's DOI. ``allow_source``: a paper without one may instead be identified by the source its submitter
    confirmed (``paper_sharing``; Zenodo only), and then this is None."""
    doi = m.reprocrowd.identifiers.get("doi") or (m.reprocrowd.identifier.value if m.reprocrowd.identifier and m.reprocrowd.identifier.scheme == "doi" else None)
    if not doi and not (allow_source and m.reprocrowd.paper_sharing and m.reprocrowd.paper_sharing.source):
        raise conflict("no_doi", "only packages for a paper with a DOI can be submitted here" + (
            "; a paper without a DOI can be deposited on Zenodo once its source is declared (PUT …/paper-sharing)" if not allow_source else
            "; add the DOI, or, if the paper has none, declare its source (PUT …/paper-sharing)"))
    return doi


class Prepared:
    """What every submission needs, checked: a DOI, a last run that succeeded, a current report, an up-to-date archive and the work's
    OpenAlex record (bibliographic metadata comes only from there, looked up now)."""

    @staticmethod
    def lookup(pkg: Package, allow_source: bool = False) -> tuple[str | None, dict[str, Any]]:
        """(doi, OpenAlex record): fetched before the package lock is taken, so that a slow OpenAlex doesn't hold up the package.
        A paper identified by its declared source instead (``allow_source``): (None, the source's bibliographic fields)."""
        m = pkg.load()
        doi = _doi(m, allow_source)
        if doi is None:
            from .paper_sharing import source_work

            return None, source_work(m.reprocrowd.paper_sharing.source)
        try:
            work = openalex.fetch_work(Identifier(scheme="doi", value=doi))
        except ApiError as e:
            raise conflict("openalex_record_missing", f"can't submit without the OpenAlex record for doi:{doi}: {e.message}")
        if not work.get("title"):
            raise conflict("openalex_record_missing", f"the OpenAlex record for doi:{doi} has no title")
        return doi, work

    def __init__(self, pkg: Package, looked_up: tuple[str | None, dict[str, Any]] | None = None, *, local_only: bool = False,
                 allow_source: bool = False):
        """``local_only``: only the checks that need no network (run before the OpenAlex lookup, so that they come first).
        ``allow_source``: see ``_doi``; ``doi`` is then None and ``work`` holds the declared source's fields."""
        jobs.ensure_idle(pkg)
        m = pkg.load()
        doi = _doi(m, allow_source)
        if looked_up is not None and looked_up[0] != doi:
            raise conflict("doi_changed", "the package's DOI changed while it was being submitted; try again")
        runs = [j for j in jobs.list_jobs(pkg) if j.type == "run"]
        if not runs or runs[-1].status != "succeeded":
            what = "authors' code (a blocked package stays local)" if m.reprocrowd.track == "original_code" else "master script"
            raise conflict("run_not_succeeded", f"the last run of the {what} must have succeeded (POST …/jobs {{type: run}})")
        evidence.require_fresh_run(pkg)  # before the report checks: a regenerated report doesn't establish what ran
        self.cmp, self.verdict = recorded(pkg)  # original code: a verdict, and no comparison if the package is blocked
        from . import descriptive as descriptive_mod, interpretation as interpretation_mod

        interpretation_mod.require_publishable(pkg, cmp=self.cmp, v=self.verdict, recorded_checked=True)  # opt-in assessments in the working package must still be current
        descriptive_mod.require_current(pkg)
        path = archive_path(pkg)
        self.archive = publication_archive.manifest(pkg, path)
        publication_archive.require_comparison_matches(pkg, path, self.archive)  # the counts described are the ZIP's
        if local_only:
            return
        if doi is None:  # identified by its declared source: read under the lock, so the metadata is the declaration's
            from .paper_sharing import source_work

            work = source_work(m.reprocrowd.paper_sharing.source)
        else:
            work = (looked_up or Prepared.lookup(pkg, allow_source))[1]
        self.paper_license = None
        if m.reprocrowd.archive.paper_access == "open":
            with zipfile.ZipFile(path) as z:
                paper = PaperEvidence.model_validate_json(z.read(paper_export.FILE))
            if not paper.pdf or paper_export.licensed_pdf_locations(work).get(paper.pdf.source_url) != paper.pdf.source_license:
                raise conflict("paper_access_changed", "OpenAlex no longer confirms the archived PDF's licence; refresh package metadata and recreate the ZIP")
            self.paper_license = paper.pdf.source_license
        from .scripts import current_template

        from . import attempts

        self.m, self.doi, self.work = m, doi, work
        self.code_origin = _code_origin(path)
        self.template = current_template(pkg)
        self.attempts = attempts.summarize(pkg) if m.reprocrowd.track != "original_code" else None  # the report checked it is current
        self.authors = [a["author"].get("display_name", "") for a in work.get("authorships") or [] if a.get("author")]
        self.year = work.get("publication_year") if isinstance(work.get("publication_year"), int) else None
        self.venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name")


def _code_origin(path: Path) -> str:
    """What the archived execution evidence in the ZIP records about the code that ran (pilot_copy.CODE_ORIGINS), read against
    the ZIP's manifest track as the pilot Action reads it; not recorded when it says nothing usable or can't be read."""
    from .pilot_copy import _track, code_origin_of

    try:
        with zipfile.ZipFile(path) as z:
            track = _track(json.loads(z.read("datapackage.json")))
            return code_origin_of(json.loads(z.read("evidence/execution.json")), track) or "not_recorded"
    except (KeyError, OSError, ValueError, zipfile.BadZipFile):
        return "not_recorded"


def submit(pkg: Package, note: str = "", token: str | None = None) -> Submission:
    from . import shared_extraction  # avoid import cycles

    url = base()
    if licensing.redistribution_restricted(pkg):
        raise conflict("redistribution_restricted", "the package database takes the whole archive, and the source's licence doesn't allow "
                       "redistributing the inputs in it; deposit on Zenodo or submit a pilot without them instead")
    paper_sharing.require(pkg, "database")
    shared_extraction.require_current(pkg)
    Prepared(pkg, local_only=True)  # local refusals first, then OpenAlex (before the lock)
    looked_up = Prepared.lookup(pkg)
    snapshot = tempfile.TemporaryDirectory(prefix="reprocrowd-submit-")
    try:
        with pkg.locked():  # the metadata and the file sent are those of the archive checked here
            paper_sharing.require(pkg, "database")
            p = Prepared(pkg, looked_up)
            verify_archive_contents(pkg)
            if note:
                paper_export.VerbatimCheck(pkg).check("submission note", note, next_action="Paraphrase the note and resubmit.")
            path = Path(shutil.copy2(archive_path(pkg), Path(snapshot.name) / archive_path(pkg).name))
    except BaseException:
        snapshot.cleanup()
        raise
    m, doi, work, tpl = p.m, p.doi, p.work, p.template
    metadata = {
        "doi": doi,
        "openalex_id": work.get("id"),
        "title": work["title"],
        "authors": ", ".join(p.authors),
        "year": p.year,
        "venue": p.venue,
        # how the run was made, as the archived evidence records it (pilot_copy.disclaimer reads the same): never implied by a template
        "summary": {"statuses": p.cmp.summary if p.cmp else {}, "code_origin": p.code_origin}
                   | ({"track": m.reprocrowd.track} if m.reprocrowd.track else {}) | ({"verdict": verdict.summary(p.verdict)} if p.verdict else {}),
        "template": tpl.label if tpl else None,
        "command": tpl.command if tpl else None,
        "note": note or None,
        "client": f"ReproCrowd CLI {__version__}",
    }
    header = base64.b64encode(json.dumps({k: v for k, v in metadata.items() if v is not None}).encode()).decode()
    headers = {"Content-Type": "application/zip", "X-Package-Metadata": header}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with snapshot, path.open("rb") as f:
        r = _request("POST", f"{url}/api/uploads", content=f, headers=headers, timeout=600)
    body = _json(r)
    if r.status_code == 401 and token:
        raise ApiError(403, "database_token_invalid", body.get("error") or "the package database didn't accept the token")
    if r.status_code == 403:
        raise ApiError(403, "database_forbidden", body.get("error") or "the package database refused this account")
    if r.status_code == 409:
        raise conflict("duplicate_submission", body.get("error") or "an identical package was submitted before", {"existing": body.get("existing")})
    if r.status_code == 422:
        raise ApiError(422, "submission_rejected", body.get("error") or "the database refused the package", {"problems": body.get("problems", [])})
    if r.status_code != 201:
        raise ApiError(502, "database_error", f"the package database returned HTTP {r.status_code}", {"body": r.text[:500]})
    sub = Submission(id=f"sub-{secrets.token_hex(4)}", database=url, upload_id=body["id"], finish_url=body["finish_url"],
                     status_url=body["status_url"], expires=body["expires"], status="submitted" if body.get("status") == "submitted" else "pending",
                     submitted_at=now(), archive_sha256=m.reprocrowd.archive.sha256, note=note,
                     package_url=(body.get("package") or {}).get("url"))
    with pkg.edit() as m:
        m.reprocrowd.submissions.append(sub)
    return sub


def _json(r: httpx.Response) -> dict[str, Any]:
    try:
        v = r.json()
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def refresh(pkg: Package, sub_id: str) -> Submission:
    """Ask the database whether the upload was confirmed (pending → submitted / deleted / gone)."""
    sub = next((s for s in pkg.load().reprocrowd.submissions if s.id == sub_id), None)
    if sub is None:
        raise not_found("submission", sub_id)
    if sub.status in ("pending",) and versions.check(pkg.root).access == "writable":
        if not sub.status_url.startswith(f"{sub.database}/api/uploads/"):
            raise ApiError(502, "database_error", f"unexpected status URL {sub.status_url}")
        r = _request("GET", sub.status_url, timeout=5)
        if r.status_code == 404:
            new, package = "gone", None
        elif r.status_code == 200:
            body = _json(r)
            new, package = body.get("status", "pending"), body.get("package")
        else:
            raise ApiError(502, "database_error", f"the package database returned HTTP {r.status_code}")
        with pkg.edit() as m:
            s = next(s for s in m.reprocrowd.submissions if s.id == sub_id)
            if s.status != "pending":
                return s
            s.status, s.checked_at = new, now()
            if package:
                s.package_url = package.get("url")
            sub = s
    return sub
