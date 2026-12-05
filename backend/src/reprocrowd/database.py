"""Submission to the package database (ReproCrowd Database; local simulation in
../reprocrowd-db). Optional: with no ``[database] url`` configured, nothing here is used.

The service holds no database credentials. Submitting uploads the archive with bibliographic metadata looked
up in OpenAlex by DOI at that moment (never from local fields); the database answers with a ``finish_url``
where the user signs in and confirms. ``status`` polls whether that happened.

Preconditions: a DOI, a run of the master script that succeeded, a current report (its recorded comparison and
evidence still match the results, targets, scripts and inputs: ``report.recorded``), and an archive that
is up to date (its datapackage.json lists the same resources as the package now).

A caller may pass the user's own database token (obtained by the client from the database's sign-in); it is
forwarded with the upload, which the database then publishes at once, and never stored.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import httpx

from . import __version__, jobs, licensing, openalex, verdict
from .config import settings
from .errors import ApiError, conflict, not_found
from .package import MANIFEST, Package
from .report import archive_path, recorded
from .schemas.common import Identifier, now
from .schemas.manifest import Submission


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


def _check_archive(pkg: Package) -> None:
    """The archive must contain the package as it is now (same resources, same hashes), and nothing else: a package
    folder from someone else can bring its own archive (#91)."""
    path = archive_path(pkg)
    with zipfile.ZipFile(path) as z:
        archived = json.loads(z.read(MANIFEST))
        sizes = {i.filename: i.file_size for i in z.infolist() if not i.is_dir()}
    if set(sizes) != {MANIFEST, *(r.get("path") for r in archived.get("resources", []))}:
        raise conflict("archive_stale", "the archive holds files that aren't in its file list, or lacks some; create it again (PUT …/archive)")
    # The sizes the archive declares bind (zipfile stops reading a member there), so with them equal to the package's,
    # hashing the archive before an upload reads no more than the package itself: no zip bomb under a listed name.
    if any(sizes.get(r.path) != r.bytes for r in pkg.load().resources):
        raise conflict("archive_stale", "a file in the archive has another size than the package's; create the archive again (PUT …/archive)")
    current = pkg.load()
    now_res = sorted((r.path, r.hash) for r in current.resources)
    then_res = sorted((r["path"], r["hash"]) for r in archived.get("resources", []))
    if now_res != then_res:
        raise conflict("archive_stale", "the package changed since the archive was made; create it again (PUT …/archive)")
    if licensing.FILE not in {p for p, _ in then_res}:
        raise conflict("archive_stale", "the archive was made before licences were recorded (no licenses.json); create it again (PUT …/archive)")


def verify_archive_contents(pkg: Package) -> None:
    """Before an upload: every file in the archive has the hash the package records for it. A whole read of the
    archive, which the upload does anyway, bounded by the sizes _check_archive compared on the way (Prepared)."""
    hashes = {r.path: r.hash for r in pkg.load().resources}
    with zipfile.ZipFile(archive_path(pkg)) as z:
        for info in z.infolist():
            if info.is_dir() or info.filename == MANIFEST:
                continue
            h = hashlib.sha256()
            with z.open(info) as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if hashes.get(info.filename) != f"sha256:{h.hexdigest()}":
                raise conflict("archive_stale", f"{info.filename} in the archive differs from the package's file; create the archive again (PUT …/archive)")


def _doi(m) -> str:
    doi = m.reprocrowd.identifiers.get("doi") or (m.reprocrowd.identifier.value if m.reprocrowd.identifier and m.reprocrowd.identifier.scheme == "doi" else None)
    if not doi:
        raise conflict("no_doi", "only packages for a paper with a DOI can be submitted")
    return doi


class Prepared:
    """What every submission needs, checked: a DOI, a last run that succeeded, a current report, an up-to-date archive and the work's
    OpenAlex record (bibliographic metadata comes only from there, looked up now)."""

    @staticmethod
    def lookup(pkg: Package) -> tuple[str, dict[str, Any]]:
        """(doi, OpenAlex record): fetched before the package lock is taken, so that a slow OpenAlex doesn't hold up the package."""
        doi = _doi(pkg.load())
        try:
            work = openalex.fetch_work(Identifier(scheme="doi", value=doi))
        except ApiError as e:
            raise conflict("openalex_record_missing", f"can't submit without the OpenAlex record for doi:{doi}: {e.message}")
        if not work.get("title"):
            raise conflict("openalex_record_missing", f"the OpenAlex record for doi:{doi} has no title")
        return doi, work

    def __init__(self, pkg: Package, looked_up: tuple[str, dict[str, Any]] | None = None, *, local_only: bool = False):
        """``local_only``: only the checks that need no network (run before the OpenAlex lookup, so that they come first)."""
        jobs.ensure_idle(pkg)
        m = pkg.load()
        doi = _doi(m)
        if looked_up is not None and looked_up[0] != doi:
            raise conflict("doi_changed", "the package's DOI changed while it was being submitted; try again")
        runs = [j for j in jobs.list_jobs(pkg) if j.type == "run"]
        if not runs or runs[-1].status != "succeeded":
            what = "authors' code (a blocked package stays local)" if m.reprocrowd.track == "original_code" else "master script"
            raise conflict("run_not_succeeded", f"the last run of the {what} must have succeeded (POST …/jobs {{type: run}})")
        self.cmp, self.verdict = recorded(pkg)  # original code: a verdict, and no comparison if the package is blocked
        from .interpretation import require_publishable

        require_publishable(pkg)  # an archived assessment must still be the current one
        _check_archive(pkg)
        if local_only:
            return
        work = (looked_up or Prepared.lookup(pkg))[1]
        from .scripts import current_template

        self.m, self.doi, self.work = m, doi, work
        self.template = current_template(pkg)
        self.authors = [a["author"].get("display_name", "") for a in work.get("authorships") or [] if a.get("author")]
        self.year = work.get("publication_year") if isinstance(work.get("publication_year"), int) else None
        self.venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name")


def submit(pkg: Package, note: str = "", token: str | None = None) -> Submission:
    url = base()
    if licensing.redistribution_restricted(pkg):
        raise conflict("redistribution_restricted", "the package database takes the whole archive, and the source's licence doesn't allow "
                       "redistributing the inputs in it; deposit on Zenodo or submit a pilot without them instead")
    Prepared(pkg, local_only=True)  # local refusals first, then OpenAlex (before the lock)
    looked_up = Prepared.lookup(pkg)
    snapshot = tempfile.TemporaryDirectory(prefix="reprocrowd-submit-")
    try:
        with pkg.locked():  # the metadata and the file sent are those of the archive checked here
            p = Prepared(pkg, looked_up)
            verify_archive_contents(pkg)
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
        "summary": {"statuses": p.cmp.summary if p.cmp else {}} | ({"track": "original_code", "verdict": verdict.summary(p.verdict)} if p.verdict else {}),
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
    if sub.status in ("pending",):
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
            s.status, s.checked_at = new, now()
            if package:
                s.package_url = package.get("url")
            sub = s
    return sub
