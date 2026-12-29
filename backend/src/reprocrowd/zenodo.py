"""Deposits on Zenodo (zenodo.org, or its sandbox for testing), through Zenodo's deposit API.

A deposit is made as a **draft**: the record with its metadata and the package ZIP, and a reserved DOI. The user
can look at it on Zenodo, and publish it there or through ``…/deposits/{id}:publish``. Publishing registers the
DOI, and a published record can't be deleted any more; that is why it is a separate, explicit step.

Preconditions are those of the package database (``database.Prepared``): a DOI, a last run that succeeded, an
up-to-date archive, and the work's OpenAlex record, from which the bibliographic metadata comes. A reproduction whose
paper text came from the user's disk also needs the submitter's declaration that its results may be shared
(``paper_sharing``); a paper without a DOI is then identified by the source the submitter confirmed, and its record
relates to that source's URL, if any, instead of a DOI.

The shareable archive already applies the paper access policy. Only the inputs group can be excluded
from the upload. It is included by default unless the original-code source prohibits or restricts redistribution.
A copy lists what was left out (with hashes) in ``excluded-files.json``, and its datapackage.json lists only the
files it contains.

The service never stores the user's Zenodo token: clients send it with each request (``zenodo_token``), and
``[zenodo] token`` in the config is only the fallback for local CLI use.
"""
from __future__ import annotations

import re
import secrets
import shutil
import tempfile
import zipfile
from datetime import date
from html import escape
from pathlib import Path
from typing import Any, Iterable

import httpx

from . import __version__, evidence, identifiers, licensing, paper_export, paper_sharing, publication_archive, repairs, verdict as verdict_rules
from .config import settings
from .database import Prepared, verify_archive_contents
from .errors import ApiError, conflict, invalid, not_found
from .package import MANIFEST, Package, sha256_file
from .report import archive_path
from .schemas.common import now
from .schemas.comparison import matched_count, partial_rule, rounding_rule
from .schemas.exports import ExcludedFiles
from .schemas.manifest import PaperSharing, Resource, Submitter, ZenodoCreator, ZenodoDeposit
from .schemas.original_code import RepairPatchRecord

GROUPS = {"inputs": "the input files (data and code of the original study)"}
KEYWORDS = ["ReproCrowd", "computational reproducibility", "reproduction"]


def server(sandbox: bool | None) -> tuple[str, bool]:
    cfg = settings()
    sb = cfg.zenodo_sandbox if sandbox is None else sandbox
    return (cfg.zenodo_sandbox_url if sb else cfg.zenodo_url).rstrip("/"), sb


def _token(token: str | None) -> str:
    t = token or settings().zenodo_token
    if not t:
        raise ApiError(400, "zenodo_token_missing", "a Zenodo access token is needed (zenodo_token, or [zenodo] token in the config)")
    return t


def _body(r: httpx.Response) -> dict[str, Any]:
    try:
        v = r.json()
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _request(method: str, url: str, token: str | None = None, ok: Iterable[int] = (200, 201, 202, 204), **kw) -> httpx.Response:
    headers = kw.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = httpx.request(method, url, headers=headers, timeout=kw.pop("timeout", 30), **kw)
    except httpx.HTTPError as e:
        raise ApiError(502, "zenodo_unreachable", f"could not reach Zenodo at {url.split('/api/')[0]}: {e}")
    if r.status_code in ok:
        return r
    body = _body(r)
    msg = body.get("message") or body.get("error") or f"HTTP {r.status_code}"
    if r.status_code in (401, 403):
        raise ApiError(403, "zenodo_token_invalid", f"Zenodo didn't accept the access token ({msg}); it needs the scopes "
                                                    "deposit:write and deposit:actions, and belongs to one server (zenodo.org or the sandbox)")
    if r.status_code == 400:
        raise invalid("zenodo_rejected", f"Zenodo refused the deposit: {msg}", {"errors": body.get("errors") or []})
    raise ApiError(502, "zenodo_error", f"Zenodo returned HTTP {r.status_code}: {msg}", {"body": r.text[:500]})


# ---------- service-level ----------


def status(sandbox: bool | None = None, probe: bool = True) -> dict[str, Any]:
    url, sb = server(sandbox)
    out: dict[str, Any] = {"url": url, "sandbox": sb, "token_configured": bool(settings().zenodo_token),
                           "community": settings().zenodo_community or None, "reachable": False if probe else None, "error": None}
    if not probe:
        return out
    try:
        r = httpx.get(f"{url}/api/records", params={"size": 1}, timeout=5)
        out["reachable"] = r.status_code == 200
        out["error"] = None if r.status_code == 200 else f"HTTP {r.status_code}"
    except httpx.HTTPError as e:
        out["error"] = str(e)
    return out


def verify_token(token: str | None, sandbox: bool | None = None) -> dict[str, Any]:
    """Is the token accepted for deposits on this server?"""
    url, sb = server(sandbox)
    _request("GET", f"{url}/api/deposit/depositions", _token(token), params={"size": 1}, timeout=10)
    return {"ok": True, "url": url, "sandbox": sb}


def find_detailed(doi: str, sandbox: bool | None = None, *, max_pages: int = 40) -> list[dict[str, Any]]:
    """Published ReproCrowd records for a paper DOI including upload type, keywords, and related identifiers."""
    url, _ = server(sandbox)
    doi = identifiers.doi(doi)
    q = f'metadata.related_identifiers.identifier:"{doi}" AND keywords:"ReproCrowd"'
    out: list[dict[str, Any]] = []
    # Zenodo caps unauthenticated /api/records requests at size=25; paginate until all hits are collected.
    for page in range(1, max_pages + 1):
        r = _request("GET", f"{url}/api/records", params={"q": q, "size": 25, "page": page, "sort": "mostrecent"}, timeout=15)
        hits_block = _body(r).get("hits") or {}
        hits = hits_block.get("hits") or []
        for h in hits:
            md = h.get("metadata") or {}
            out.append({
                "id": h.get("id"),
                "doi": h.get("doi") or md.get("doi"),
                "title": md.get("title"),
                "creators": [c.get("name") for c in md.get("creators") or [] if isinstance(c, dict) and c.get("name")],
                "published": md.get("publication_date"),
                "url": (h.get("links") or {}).get("self_html") or (h.get("links") or {}).get("html") or f"{url}/records/{h.get('id')}",
                "upload_type": md.get("upload_type"),
                "keywords": [k for k in md.get("keywords") or [] if isinstance(k, str)],
                "related_identifiers": [ri for ri in md.get("related_identifiers") or [] if isinstance(ri, dict)],
            })
        total = hits_block.get("total")
        if len(hits) < 25 or (isinstance(total, int) and len(out) >= total):
            break
    return out


def find(doi: str, sandbox: bool | None = None) -> list[dict[str, Any]]:
    """Published ReproCrowd records that relate to the paper with this DOI (public search, no token)."""
    keys = ("id", "doi", "title", "creators", "published", "url")
    return [{k: item[k] for k in keys} for item in find_detailed(doi, sandbox=sandbox)]


# ---------- what goes into the upload ----------


def _group(r: Resource) -> str | None:
    kind = r.reprocrowd.kind
    if kind == "input":
        return "inputs"
    return None


def paper_license(work: dict[str, Any]) -> str | None:
    for loc in (work.get("best_oa_location"), work.get("primary_location")):
        if loc and loc.get("license"):
            return str(loc["license"]).lower()
    return None


# Files that should rarely be public (#91): flagged in the deposit dialog, never left out silently.
_SECRET_NAME = re.compile(r"""(^\.env(\..*)?$|\.env$|^\.netrc$|^\.npmrc$|^\.pypirc$|^\.pgpass$|^\.git-credentials$|^\.Renviron$
    |^id_(rsa|dsa|ecdsa|ed25519)$|\.(pem|key|p12|pfx|jks|keystore|kdbx|ppk|gpg|asc)$
    |credential|secret|password|passwd|(access|auth|api|bearer)[_-]?token|apikey|api_key)""", re.I | re.X)
_SECRET_TEXT = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_\w{40,}"
                          rb"|\bsk-ant-[\w-]{20,}|\bsk-(proj-)?[A-Za-z0-9_-]{32,}|\bxox[abpr]-[\w-]{10,}|\bAIza[\w-]{35}\b")
_SCAN_BYTES = 2 * 1024**2  # per file: the start of it
_SCAN_TOTAL = 256 * 1024**2  # per preview: small files first; the rest is reported as not checked
_KEY_SECRET = "contains what looks like a private key or access token"
# Archive member hash → whether its start looks like a secret. The archive only holds files whose content matched
# their recorded hash when it was made (validation), so the hash names exactly the bytes that are uploaded.
_scanned: dict[str, bool] = {}


def _name_flags(path: str) -> list[str]:
    parts = path.split("/")
    return (["hidden file"] if any(p.startswith(".") for p in parts) else []) + \
        (["the name suggests keys or credentials"] if _SECRET_NAME.search(parts[-1]) else [])


def _read_start(pkg: Package, path: str, z: zipfile.ZipFile | None) -> bytes | None:
    """The first bytes of what is uploaded: the archive's member when there is an archive, else the file on disk.
    None when it can't be read."""
    try:
        if z is not None:
            with z.open(path) as f:
                return f.read(_SCAN_BYTES)
        with pkg.path(path).open("rb") as f:
            return f.read(_SCAN_BYTES)
    except (OSError, KeyError, zipfile.BadZipFile, ApiError):
        return None


def _looks_secret(pkg: Package, path: str, digest: str | None, z: zipfile.ZipFile | None = None) -> bool | None:
    """Whether the start of the file looks like a key or token; None when it couldn't be read (not checked)."""
    if digest and digest in _scanned:
        return _scanned[digest]
    data = _read_start(pkg, path, z)
    if data is None:
        return None
    found = bool(_SECRET_TEXT.search(data))
    if digest and z is not None:
        _scanned[digest] = found
    return found


def file_flags(pkg: Package, r: Resource) -> list[str]:
    """Why a file of the package may not belong in a public record: its name, or what looks like a key or token in it."""
    return _name_flags(r.path) + ([_KEY_SECRET] if _looks_secret(pkg, r.path, None) else [])


def _open_archive(pkg: Package) -> zipfile.ZipFile | None:
    try:
        return zipfile.ZipFile(archive_path(pkg))
    except (ApiError, OSError, zipfile.BadZipFile):
        return None


def contents(pkg: Package, p: Prepared) -> dict[str, Any]:
    """The groups that can be left out, their files, which are left out by default, and every file of the upload
    (group null: always uploaded) with the reasons it may not belong in a public record. The contents are read from the
    archive, which is what is uploaded, for their first 2 MB; ``checked`` is false for a file that wasn't read (past
    the per-preview limit, or unreadable)."""
    m = p.archive
    groups: dict[str, dict[str, Any]] = {g: {"description": d, "resources": [], "bytes": 0} for g, d in GROUPS.items()}
    found: dict[str, bool | None] = {}
    z = _open_archive(pkg)
    try:
        budget = _SCAN_TOTAL
        for r in sorted(m.resources, key=lambda r: r.bytes or 0):
            if r.hash in _scanned or budget > 0:
                budget -= 0 if r.hash in _scanned else min(r.bytes or 0, _SCAN_BYTES)
                found[r.path] = _looks_secret(pkg, r.path, r.hash, z)
        found[MANIFEST] = _looks_secret(pkg, MANIFEST, None, z)  # small, and it holds the notes people type
    finally:
        if z is not None:
            z.close()
    entry = lambda path, size, g: {"path": path, "bytes": size, "group": g, "checked": found.get(path) is not None,  # noqa: E731
                                   "flags": _name_flags(path) + ([_KEY_SECRET] if found.get(path) else [])}
    with zipfile.ZipFile(archive_path(pkg)) as z:
        files = [entry(MANIFEST, z.getinfo(MANIFEST).file_size, None)]
    for r in sorted(m.resources, key=lambda r: r.path):
        g = _group(r)
        if g:
            groups[g]["resources"].append(r.name)
            groups[g]["bytes"] += r.bytes or 0
        files.append(entry(r.path, r.bytes, g))
    default = ["inputs"] if licensing.redistribution_restricted(pkg) else []
    copy, naming = _copy_files(pkg) if groups["inputs"]["resources"] else (None, [])
    unusable = None
    if groups["inputs"]["resources"]:
        try:
            _require_patch_without_inputs(pkg)
        except ApiError as e:  # shown before the inputs are left out; the upload refuses the same way
            if e.code != "repair_patch_unusable":
                raise
            unusable = e.message
    return {"groups": groups, "paper_license": p.paper_license, "default_exclude": [g for g in default if groups[g]["resources"]], "files": files,
            "files_without_inputs": copy, "retained_without_inputs": _retained(naming) if copy is not None else None,
            "unusable_without_inputs": unusable}


def _retained(naming: list[str]) -> str:
    """What an upload without the inputs still says about them."""
    also = f" These files of the upload also name them (paths or hashes): {', '.join(naming)}." if naming else ""
    return ("Left out: the input files and their notes. Kept: excluded-files.json lists each one's path, size, hash and where it "
            f"came from.{also}")


_NAMES_READ = 20 * 2**20  # bytes of each member searched for the names of the files left out


def _copy_files(pkg: Package) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Every file of the copy uploaded without the inputs, flagged as ``contents`` flags the archive's (None if it can't be used),
    and the members other than excluded-files.json that still name a file left out, by path, file name or hash."""
    info = pkg.load().reprocrowd.archive
    if info is None or info.without_inputs is None:
        return None, []
    path = pkg.path(info.without_inputs.path)
    try:
        copy = publication_archive.manifest(pkg, path, without_inputs=True)
        with zipfile.ZipFile(path) as z:
            left = ExcludedFiles.model_validate_json(z.read(publication_archive.EXCLUDED)).files
            names = re.compile("|".join(
                [re.escape(f.hash.removeprefix("sha256:")) for f in left] +
                [rf"(?<![\w.\-/]){re.escape(p)}(?![\w.\-])" for f in left for p in {f.path, f.path.rsplit("/", 1)[-1]}]))
            budget, names_budget, out, naming = _SCAN_TOTAL, _SCAN_TOTAL, [], []
            for path_, size, digest in [(MANIFEST, z.getinfo(MANIFEST).file_size, None), *sorted((r.path, r.bytes, r.hash) for r in copy.resources)]:
                found = None
                if digest is None or digest in _scanned or budget > 0:
                    budget -= 0 if digest in _scanned else min(size or 0, _SCAN_BYTES)
                    found = _looks_secret(pkg, path_, digest, z)
                out.append({"path": path_, "bytes": size, "group": None, "checked": found is not None,
                            "flags": _name_flags(path_) + ([_KEY_SECRET] if found else [])})
                if path_ != publication_archive.EXCLUDED and left and names_budget > 0:
                    names_budget -= min(size or 0, _NAMES_READ)
                    with z.open(path_) as f:
                        if names.search(f.read(_NAMES_READ).decode("utf-8", "replace")):
                            naming.append(path_)
    except (ApiError, OSError, ValueError, zipfile.BadZipFile):
        return None, []
    return out, naming


def exclusions(pkg: Package, c: dict[str, Any], exclude: list[str] | None) -> list[str]:
    """The groups to leave out: the default, or the caller's choice, which must leave out inputs that may not be redistributed."""
    if exclude is None:
        chosen = c["default_exclude"]
    elif "inputs" not in exclude and licensing.redistribution_restricted(pkg):
        raise conflict("redistribution_restricted", "the licence recorded for the authors' code and data doesn't allow redistributing them; "
                       "leave out the inputs (exclude: inputs)")
    else:
        chosen = [g for g in exclude if c["groups"][g]["resources"]]
    if "inputs" in chosen:
        without = pkg.load().reprocrowd.archive.without_inputs
        if without is None:
            raise conflict("archive_stale", "the ZIP predates the copy that leaves out the inputs; recreate it before sharing")
        publication_archive.verify_bytes(pkg, pkg.path(without.path), without_inputs=True)  # previews refuse what uploads would
        _require_patch_without_inputs(pkg)
    return chosen


def _require_patch_without_inputs(pkg: Package) -> None:
    """An upload without inputs/ must still let a reader recreate the repaired code: the patch must say where the originals are."""
    if pkg.load().reprocrowd.track != "original_code":
        return
    try:
        with zipfile.ZipFile(archive_path(pkg)) as z:
            record = RepairPatchRecord.model_validate_json(z.read(repairs.PATCH))
    except (KeyError, OSError, ValueError, zipfile.BadZipFile) as exc:
        raise conflict("archive_stale", f"the ZIP's {repairs.PATCH} is missing or can't be read; recreate the ZIP") from exc
    if record.status == "patched" and not repairs.has_locator(record):
        raise conflict("repair_patch_unusable", "the inputs are left out, but the patch of the repaired code doesn't say where the authors' "
                       "original files can be obtained, so no reader could apply it. Record the source deposit in original_code.json "
                       "(source_bundle: source_url, repository or record_id; the run stays current), regenerate the report and "
                       "recreate the ZIP; or include the inputs, if their licence allows it.")


def _publication_zip(pkg: Package, p: Prepared, archive: Path, exclude: set[str], out_dir: Path) -> tuple[Path, list[Resource]]:
    """The archive, or, when the inputs are left out, a snapshot of its checked copy without them (made with the archive: its own
    file list, inputs.json, report, licences and excluded-files.json), and the resources left out."""
    left_out = [r for r in p.archive.resources if _group(r) in exclude]
    if not left_out:
        return archive, []
    info = pkg.load().reprocrowd.archive
    if info.without_inputs is None:
        raise conflict("archive_stale", "the ZIP predates the copy that leaves out the inputs; recreate it before sharing")
    try:
        out = Path(shutil.copyfile(pkg.path(info.without_inputs.path), out_dir / archive.name))
    except OSError as exc:
        raise conflict("archive_stale", "the copy without the inputs is missing or unreadable; recreate the ZIP before sharing") from exc
    publication_archive.verify_bytes(pkg, out, without_inputs=True)  # the snapshot itself, as it will be uploaded
    copy = publication_archive.manifest(pkg, out, without_inputs=True)
    if {r.path for r in copy.resources} & {r.path for r in left_out}:
        raise conflict("archive_stale", "the copy without the inputs holds an input; recreate the ZIP before sharing")
    return out, left_out


# ---------- metadata ----------


def _creators(given: list[ZenodoCreator] | None) -> list[ZenodoCreator]:
    creators = given or [ZenodoCreator.model_validate(c) for c in settings().zenodo_creators]
    if not creators:
        raise invalid("zenodo_creators_missing", "name at least one creator (you, as you want to appear on the record)")
    return creators


def submitter(creators: list[ZenodoCreator]) -> Submitter:
    """The responsible submitter: the first creator, who needs an ORCID iD with a valid check digit to publish."""
    first = creators[0]
    if not first.orcid:
        raise invalid("submitter_orcid_missing", f"publishing on Zenodo needs the ORCID iD of the person taking responsibility for the "
                      f"record, the first creator ({first.name}); add it (Settings, or --orcid). Drafts and local work don't need one")
    return Submitter(name=first.name, orcid=identifiers.orcid(first.orcid))


def _valid_submitter(creators: list[ZenodoCreator]) -> Submitter | None:
    try:
        return submitter(creators)
    except ApiError:
        return None


_SUBMITTER_P = re.compile(r"<p><b>Responsible submitter:</b>.*?</p>", re.S)


def submitter_html(s: Submitter) -> str:
    return (f"<p><b>Responsible submitter:</b> {escape(s.name)} (ORCID iD <a href=\"https://orcid.org/{s.orcid}\">{s.orcid}</a>, "
            "entered by the submitter and not confirmed by ORCID sign-in), who takes responsibility for publishing this record. "
            "This doesn't mean that a person reviewed the outputs, mappings or figures.</p>")


def sharing_html(d: PaperSharing | None) -> str:
    """What the record says about a paper file the submitter supplied (#131)."""
    return f"<p><b>Paper source:</b> {escape(paper_sharing.disclosure(d))}</p>" if d else ""


def _load_upstream(pkg: Package) -> dict[str, Any] | None:
    path = pkg.path("evidence/upstream-extraction.json")
    if not path.is_file():
        return None
    try:
        import json

        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def metadata(p: Prepared, creators: list[ZenodoCreator], note: str, excluded: list[str], community: str | None,
             sharing: PaperSharing | None = None, *, upstream: dict[str, Any] | None = None) -> dict[str, Any]:
    work, doi = p.work, p.doi
    src = sharing.source if sharing and doi is None else None
    summary = p.cmp.summary if p.cmp else {}
    total = sum(row.type != "figure" for row in p.cmp.rows) if p.cmp else 0
    v = p.verdict
    if v:
        based = "running the authors' own code."
        outcome = (f"<p><b>Computational verdict ({escape(v.policy)})</b> {escape(verdict_rules.headline(v))} "
                   f"(<code>{escape(v.package_status)}</code>). {escape(v.reason)} This check concerns computational reproducibility "
                   "and does not establish the study's validity.</p>")
        holds = ("frozen targets, entrypoints (<code>original_code.json</code>), any disclosed repairs or translations "
                 "(<code>REPRODUCTION-NOTES.txt</code>) with a patch any reader can apply to the authors' files (<code>repairs/patch.json</code>), "
                 "outputs, <code>verdict.json</code> and <code>report.html</code>.")
    else:
        agent = p.code_origin == "coding_agent_job"
        based = ("rebuilding the analysis from its published data and reported methods." if p.m.reprocrowd.track == "recreation" else
                 "running analysis code on its published data. The package doesn't record whether the code recreates the analysis or is "
                 "the authors' own.")
        based += (" An AI coding agent's job worked on the analysis code before it was run; the record doesn't show who wrote each line."
                  + (" Author code was excluded from the agent's context, which is not verified blinding." if p.m.reprocrowd.track == "recreation" else "")
                  if agent else " The record doesn't show who wrote the analysis code (by hand, outside the app, or before such records were kept).")
        outcome = ""
        a = getattr(p, "attempts", None)
        record = "the record of the first attempt and its revisions (<code>attempts.json</code>), " if a is not None else ""
        holds = f"targets, analysis plan, master script, outputs, comparison, {record}and <code>report.html</code> with target provenance."
        if a is not None:
            after = (" The first attempt was frozen when the comparison with the paper was revealed; any revisions came after it."
                     if a.stage == "revision" else "")
            outcome = (f"<p><b>First attempt and revisions:</b> {escape(a.headline)}{after} <code>attempts.json</code> records what "
                       "the coding agent could not see and why each revision was made.</p>")
    authors = ", ".join(p.authors[:6]) + (" et al." if len(p.authors) > 6 else "")
    by = f"{escape(authors)}{f' ({p.year})' if p.year else ''}".strip()
    cite = f"{by + '. ' if by else ''}<i>{escape(work['title'])}</i>.{f' {escape(p.venue)}.' if p.venue else ''}"
    link = f"https://doi.org/{doi}" if doi else src.url if src else None
    parts = [
        f"<p>A computational reproduction of {cite}{f' <a href=\"{escape(link)}\">{escape(link)}</a>' if link else ''}, {based}</p>",
        sharing_html(sharing),
        outcome,
        f"<p><b>{'Exploratory comparison (separate from the verdict)' if v else 'Result'}:</b> {matched_count(summary)} of {total} match "
        f"({'numbers at printed precision' if p.cmp.settings.rounding == 'reported' else f'numbers rounded to {p.cmp.settings.rounding} decimals'}; text ignoring case and extra whitespace); "
        + (f"{summary['rounding_match']} of them {rounding_rule(p.cmp.settings)}; " if summary.get("rounding_match") else "") +
        f"{summary.get('partial', 0)} more partial ({partial_rule(p.cmp.settings)}). "
        f"Policy {p.cmp.policy}, rounding {p.cmp.rounding_mode}. "
        f"({', '.join(f'{escape(k)}: {v}' for k, v in summary.items())}).</p>" if total else "",
        f"<p><b>Master script:</b> {escape(p.template.label)} (<code>{escape(p.template.command)}</code>).</p>" if p.template else "",
        f"<p><b>Note:</b> {escape(note)}</p>" if note else "",
        submitter_html(sub) if (sub := _valid_submitter(creators)) else "",
        f"<p>The ZIP is a Frictionless data package (<code>datapackage.json</code>) made with ReproCrowd: {holds}</p>",
        "<p><b>Licences:</b> Zenodo shows one licence per record; it applies to the report and analysis outputs. Each file's "
        "licence is listed in <code>licenses.json</code> and takes precedence: metadata CC0-1.0, new analysis code as listed "
        "there (MIT by default), and the article's material and the input data and code keep their original licences.</p>",
        f"<p>Left out of this upload: {escape('; '.join(GROUPS[g] for g in excluded))}. <code>excluded-files.json</code> lists "
        "them with their hashes.</p>" if excluded else "",
    ]
    related = ([{"identifier": doi, "relation": "reviews", "resource_type": "publication-article", "scheme": "doi"}] if doi else
               [{"identifier": src.url, "relation": "reviews", "resource_type": "publication-article", "scheme": "url"}] if src and src.url else [])
    if isinstance(upstream, dict):
        if up_doi := upstream.get("source_doi"):
            related.append({"identifier": identifiers.doi(up_doi), "relation": "isDerivedFrom", "resource_type": "dataset", "scheme": "doi"})
        elif up_url := upstream.get("source_url"):
            related.append({"identifier": up_url, "relation": "isDerivedFrom", "resource_type": "dataset", "scheme": "url"})
    md: dict[str, Any] = {
        "title": f"Computational reproduction of: {work['title']}",
        "upload_type": "publication",
        "publication_type": "report",
        "publication_date": date.today().isoformat(),
        "description": "\n".join(x for x in parts if x),
        "creators": [{k: v for k, v in c.model_dump().items() if v} for c in creators],
        "access_right": "open",
        "license": settings().zenodo_license,
        "keywords": KEYWORDS,
        "related_identifiers": related,
        "notes": f"Made with ReproCrowd {__version__}.",
        "prereserve_doi": True,
    }
    if community:
        md["communities"] = [{"identifier": community}]
    return md


def extraction_metadata(
    meta: Any,
    paper_work: dict[str, Any] | None,
    creators: list[ZenodoCreator],
    note: str = "",
    community: str | None = None,
) -> dict[str, Any]:
    """Zenodo metadata for a standalone ReproCrowd Extraction package deposit."""
    title = (paper_work or {}).get("title") or meta.paper.title or meta.paper.doi or "paper"
    doi = meta.paper.doi or meta.paper.identifiers.get("doi")
    related = (
        [{"identifier": identifiers.doi(doi), "relation": "isSupplementTo", "resource_type": "publication-article", "scheme": "doi"}]
        if doi
        else []
    )
    parts = [
        f"<p>A standalone ReproCrowd extraction package ({meta.target_count} targets"
        f"{f', {meta.plan_step_count} plan steps' if meta.has_analysis_plan else ''}) for <i>{escape(title)}</i>"
        f"{f' <a href=\"https://doi.org/{escape(doi)}\">https://doi.org/{escape(doi)}</a>' if doi else ''}.</p>",
        f"<p><b>Target set hash:</b> <code>{escape(meta.target_set_sha256)}</code>.</p>",
        f"<p><b>Note:</b> {escape(note)}</p>" if note else "",
        submitter_html(sub) if (sub := _valid_submitter(creators)) else "",
        "<p>Contains frozen targets, passage fingerprints (no raw article text unless OA-licensed), "
        "RO-Crate 1.1 metadata (<code>ro-crate-metadata.json</code>), Frictionless manifest (<code>datapackage.json</code>), "
        "and per-file licences (<code>licenses.json</code>).</p>",
    ]
    md: dict[str, Any] = {
        "title": f"ReproCrowd extraction package for: {title}",
        "upload_type": "dataset",
        "publication_date": date.today().isoformat(),
        "description": "\n".join(x for x in parts if x),
        "creators": [{k: v for k, v in c.model_dump().items() if v} for c in creators],
        "access_right": "open",
        "license": "cc-zero",
        "keywords": ["ReproCrowd", "reproduction extraction", "targets"],
        "related_identifiers": related,
        "notes": f"Made with ReproCrowd {__version__}.",
        "prereserve_doi": True,
    }
    if community:
        md["communities"] = [{"identifier": community}]
    return md


# ---------- deposits ----------


def _links(server_url: str, dep: dict[str, Any]) -> tuple[str, str | None]:
    """The page to show (draft: the upload form; published: the record) and the DOI."""
    links = dep.get("links") or {}
    if dep.get("submitted"):
        url = links.get("record_html") or links.get("html") or f"{server_url}/records/{dep['id']}"
        return url, dep.get("doi") or (dep.get("metadata") or {}).get("doi")
    url = links.get("html") or f"{server_url}/uploads/{dep['id']}"
    return url, ((dep.get("metadata") or {}).get("prereserve_doi") or {}).get("doi")


def preview(pkg: Package, exclude: list[str] | None, note: str, creators: list[ZenodoCreator] | None, community: str | None) -> dict[str, Any]:
    """What a deposit would send, without sending anything."""
    sharing = paper_sharing.require(pkg, "zenodo")
    from . import shared_extraction  # avoid import cycles

    shared_extraction.require_current(pkg)
    p = Prepared(pkg, allow_source=True)
    if note:
        paper_export.VerbatimCheck(pkg).check("deposit note", note, next_action="Paraphrase the note and retry.")
    c = contents(pkg, p)
    ex = exclusions(pkg, c, exclude)
    try:
        cr = _creators(creators)
    except ApiError:
        cr = [ZenodoCreator(name="(you)")]
    try:
        sub, problem = submitter(cr).model_dump(), None
    except ApiError as e:
        sub, problem = None, e.message
    return {"metadata": metadata(p, cr, note, ex, community if community is not None else settings().zenodo_community or None, sharing, upstream=_load_upstream(pkg)),
            "contents": c, "exclude": ex, "submitter": sub, "submitter_problem": problem}


def create(pkg: Package, *, token: str | None, sandbox: bool | None, exclude: list[str] | None, note: str,
           creators: list[ZenodoCreator] | None, community: str | None, publish: bool) -> ZenodoDeposit:
    from . import shared_extraction  # avoid import cycles

    url, sb = server(sandbox)
    paper_sharing.require(pkg, "zenodo")
    shared_extraction.require_current(pkg)
    tok = _token(token)
    creators = _creators(creators)
    if publish:
        submitter(creators)  # before anything is uploaded
    community = community if community is not None else settings().zenodo_community or None
    with tempfile.TemporaryDirectory() as tmp:
        # checked and copied together: what is uploaded is the archive that was checked, whatever happens to the package meanwhile
        Prepared(pkg, local_only=True, allow_source=True)  # local refusals first, then OpenAlex (before the lock)
        looked_up = Prepared.lookup(pkg, allow_source=True)
        with pkg.locked():
            sharing = paper_sharing.require(pkg, "zenodo")
            p = Prepared(pkg, looked_up, allow_source=True)
            verify_archive_contents(pkg)
            if note:
                paper_export.VerbatimCheck(pkg).check("deposit note", note, next_action="Paraphrase the note and retry.")
            c = contents(pkg, p)
            ex = exclusions(pkg, c, exclude)
            archive_sha = p.m.reprocrowd.archive.sha256
            if (str(pkg.root), archive_sha) in _creating:
                raise conflict("duplicate_submission", "this archive is being deposited on Zenodo right now")
            for d in p.m.reprocrowd.deposits:
                if d.server == url and d.archive_sha256 == archive_sha and sorted(d.exclude) == sorted(ex) and d.status in ("draft", "published"):
                    raise conflict("duplicate_submission", f"this archive is already on Zenodo ({d.status}, {d.url}); change the package "
                                                           "and create the archive again for a new deposit", {"existing": d.model_dump(mode="json")})
            md = metadata(p, creators, note, ex, community, sharing, upstream=_load_upstream(pkg))
            zip_path, left_out = _publication_zip(pkg, p, archive_path(pkg), set(ex), Path(tmp))
            if zip_path == archive_path(pkg):
                zip_path = Path(shutil.copy2(zip_path, Path(tmp) / zip_path.name))
            _creating.add(key := (str(pkg.root), archive_sha))  # until the draft is recorded: a second request can't pass the check
        try:
            return _upload(pkg, url, sb, tok, md, zip_path, archive_sha, ex, left_out, community, creators, note, publish, sharing)
        finally:
            _creating.discard(key)


#: (package folder, archive hash) of deposits being created
_creating: set[tuple[str, str]] = set()


def _extraction_context(pkg: Package, *, local_only: bool = False) -> tuple[Path, dict[str, Any], Any, dict[str, Any] | None, list[str]]:
    """Validate the standalone extraction archive and resolve its bibliographic context."""
    from . import database, extraction_archive, openalex
    from .schemas.common import Identifier
    from .schemas.extraction_package import ExtractionPackageMeta

    m = pkg.load()
    doi = database._doi(m, allow_source=True)
    path = extraction_archive.archive_path(pkg)
    summary = extraction_archive.inspect(path)
    meta = ExtractionPackageMeta.model_validate(summary["meta"])
    with zipfile.ZipFile(path) as z:
        members = sorted(z.namelist())
    paper_work: dict[str, Any] | None = None
    if not local_only and doi:
        try:
            paper_work = openalex.fetch_work(Identifier(scheme="doi", value=identifiers.doi(doi)))
        except ApiError:
            paper_work = None
    elif not local_only and doi is None and m.reprocrowd.paper_sharing and m.reprocrowd.paper_sharing.source:
        paper_work = paper_sharing.source_work(m.reprocrowd.paper_sharing.source)
    return path, summary, meta, paper_work, members


def preview_extraction(pkg: Package, note: str, creators: list[ZenodoCreator] | None, community: str | None) -> dict[str, Any]:
    """Preview what a standalone Extraction archive deposit would send to Zenodo."""
    sharing = paper_sharing.require(pkg, "zenodo")
    path, summary, meta, paper_work, members = _extraction_context(pkg, local_only=False)
    if note:
        paper_export.VerbatimCheck(pkg).check("deposit note", note, next_action="Paraphrase the note and retry.")
    try:
        cr = _creators(creators)
    except ApiError:
        cr = [ZenodoCreator(name="(you)")]
    try:
        sub, problem = submitter(cr).model_dump(), None
    except ApiError as e:
        sub, problem = None, e.message
    md = extraction_metadata(meta, paper_work, cr, note, community if community is not None else settings().zenodo_community or None)
    if sharing is not None:
        md["description"] = md["description"] + "\n" + sharing_html(sharing)
    return {
        "metadata": md,
        "submitter": sub,
        "submitter_problem": problem,
        "file": path.name,
        "archive_sha256": summary["archive_sha256"],
        "files": members,
    }


def create_extraction(
    pkg: Package,
    *,
    token: str | None,
    sandbox: bool | None,
    note: str,
    creators: list[ZenodoCreator] | None,
    community: str | None,
    publish: bool,
) -> dict[str, Any]:
    """Deposit the standalone Extraction ZIP to Zenodo (draft by default; cleans up empty draft on upload failure)."""
    url, sb = server(sandbox)
    paper_sharing.require(pkg, "zenodo")
    tok = _token(token)
    creators = _creators(creators)
    if publish:
        submitter(creators)
    community = community if community is not None else settings().zenodo_community or None
    # Fetch OpenAlex metadata before taking the package lock so a slow service never blocks the package.
    _, _, _, paper_work, _ = _extraction_context(pkg, local_only=False)
    with tempfile.TemporaryDirectory() as tmp:
        with pkg.locked():
            sharing = paper_sharing.require(pkg, "zenodo")
            path, summary, meta, _, _ = _extraction_context(pkg, local_only=True)
            if note:
                paper_export.VerbatimCheck(pkg).check("deposit note", note, next_action="Paraphrase the note and retry.")
            md = extraction_metadata(meta, paper_work, creators, note, community)
            if sharing is not None:
                md["description"] = md["description"] + "\n" + sharing_html(sharing)
            snap = Path(shutil.copy2(path, Path(tmp) / path.name))
            sha = "sha256:" + sha256_file(snap)
        r = _request("POST", f"{url}/api/deposit/depositions", tok, json={"metadata": md})
        dep = _body(r)
        dep_id = dep.get("id")
        if dep_id is None or not str(dep_id).isdigit():
            raise ApiError(502, "zenodo_error", "Zenodo's answer has no valid deposition id for the new deposit")
        try:
            bucket = (dep.get("links") or {}).get("bucket")
            if not bucket:
                raise ApiError(502, "zenodo_error", "Zenodo's answer has no file bucket for the new deposit")
            with snap.open("rb") as f:
                _request("PUT", f"{bucket}/{snap.name}", tok, content=f, headers={"Content-Type": "application/octet-stream"}, timeout=3600)
        except ApiError:
            try:
                _request("DELETE", f"{url}/api/deposit/depositions/{dep_id}", tok, timeout=15)
            except ApiError:
                pass
            raise
        sub: Submitter | None = None
        published_at: str | None = None
        status = "draft"
        if publish:
            sub = submitter(creators)
            r_pub = _request("POST", f"{url}/api/deposit/depositions/{dep_id}/actions/publish", tok, timeout=120)
            dep = {**_body(r_pub), "submitted": True}
            status = "published"
            published_at = now()
        page, doi = _links(url, dep)
        return {
            "server": url,
            "sandbox": sb,
            "deposition_id": int(dep_id),
            "status": status,
            "title": md["title"],
            "doi": doi,
            "url": page,
            "file": snap.name,
            "sha256": sha,
            "target_set_sha256": meta.target_set_sha256,
            "creators": [c.model_dump() for c in creators],
            "community": community,
            "note": note,
            "created_at": now(),
            "published_at": published_at,
            "submitter": sub.model_dump() if sub else None,
        }


def _upload(pkg: Package, url: str, sb: bool, tok: str, md: dict, zip_path: Path, archive_sha: str, ex: list[str], left_out: list,
            community: str | None, creators: list[ZenodoCreator], note: str, publish: bool,
            sharing: PaperSharing | None = None) -> ZenodoDeposit:
    """Create the draft from the copy checked under the lock, and record it."""
    sha = sha256_file(zip_path)
    r = _request("POST", f"{url}/api/deposit/depositions", tok, json={"metadata": md})
    dep = _body(r)
    try:
        bucket = (dep.get("links") or {}).get("bucket")
        if not bucket:
            raise ApiError(502, "zenodo_error", "Zenodo's answer has no file bucket for the new deposit")
        with zip_path.open("rb") as f:
            _request("PUT", f"{bucket}/{zip_path.name}", tok, content=f, headers={"Content-Type": "application/octet-stream"}, timeout=3600)
    except ApiError:
        # Don't leave an empty draft behind.
        try:
            _request("DELETE", f"{url}/api/deposit/depositions/{dep['id']}", tok, timeout=15)
        except ApiError:
            pass
        raise
    page, doi = _links(url, dep)
    deposit = ZenodoDeposit(id=f"zen-{secrets.token_hex(4)}", server=url, sandbox=sb, deposition_id=int(dep["id"]), status="draft",
                            title=md["title"], doi=doi, url=page, file=zip_path.name, sha256=sha, archive_sha256=archive_sha,
                            exclude=ex, excluded=[r.name for r in left_out], community=community, creators=creators, note=note, created_at=now(),
                            paper_sharing=sharing)
    with pkg.edit() as m:
        m.reprocrowd.deposits.append(deposit)
    if publish:
        deposit = publish_deposit(pkg, deposit.id, tok)
    return deposit


def _with_submitter(url: str, d: ZenodoDeposit, tok: str, s: Submitter, given: ZenodoCreator | None) -> list[ZenodoCreator]:
    """Make the responsible submitter the draft's first creator, and name them in its description, on Zenodo. The draft is
    read from Zenodo, as it may have been edited there or made before the description named the submitter, and written
    back unless it already reads so. Returns the creators as they are now."""
    r = _request("GET", f"{url}/api/deposit/depositions/{d.deposition_id}", tok, timeout=15)
    md = dict(_body(r).get("metadata") or {})
    try:
        remote = [ZenodoCreator.model_validate({k: v for k, v in c.items() if k in ("name", "orcid", "affiliation")})
                  for c in md.get("creators") or [] if isinstance(c, dict)]  # Zenodo's other creator fields aren't ours
    except ValueError:
        remote = list(d.creators)
    first = remote[0] if remote else None
    lead = given or (first if first and first.orcid == s.orcid and first.name == s.name else None) or ZenodoCreator(name=s.name, orcid=s.orcid)
    lead = lead.model_copy(update={"orcid": s.orcid})
    creators = [lead] + [c for c in remote if c.orcid != s.orcid and c.name != lead.name]
    want = [{k: v for k, v in c.model_dump().items() if v} for c in creators]
    description = md.get("description") or ""
    if md.get("creators") == want and submitter_html(s) in description:
        return creators
    md["creators"] = want
    md["description"] = _SUBMITTER_P.sub("", description).rstrip() + "\n" + submitter_html(s)
    _request("PUT", f"{url}/api/deposit/depositions/{d.deposition_id}", tok, json={"metadata": md}, timeout=30)
    return creators


def _find(pkg: Package, dep_id: str) -> ZenodoDeposit:
    d = next((d for d in pkg.load().reprocrowd.deposits if d.id == dep_id), None)
    if d is None:
        raise not_found("deposit", dep_id)
    return d


def _server_of(d: ZenodoDeposit) -> str:
    """The configured server the deposit is on. The record's own ``server`` comes from datapackage.json, which a shared
    package can fill in at will: the token is only ever sent to the configured zenodo.org or sandbox URL."""
    url, _ = server(d.sandbox)
    if d.server.rstrip("/") != url:
        raise conflict("deposit_server_unknown", f"the deposit is recorded on {d.server}, which isn't the configured "
                                                 f"{'Zenodo sandbox' if d.sandbox else 'Zenodo'} server ({url}); it can't be checked or changed from here",
                       {"server": d.server, "configured": url})
    return url


def _update(pkg: Package, dep_id: str, **changes: Any) -> ZenodoDeposit:
    with pkg.edit() as m:
        d = next(d for d in m.reprocrowd.deposits if d.id == dep_id)
        for k, v in changes.items():
            setattr(d, k, v)
        d.checked_at = now()
        return d


def refresh(pkg: Package, dep_id: str, token: str | None) -> ZenodoDeposit:
    """Ask Zenodo about the deposit (it may have been published or deleted on the website)."""
    d = _find(pkg, dep_id)
    if d.status in ("discarded", "gone"):
        return d
    url = _server_of(d)
    r = _request("GET", f"{url}/api/deposit/depositions/{d.deposition_id}", _token(token), ok=(200, 404, 410), timeout=15)
    dep: dict[str, Any] = {}
    page = ""
    doi: str | None = None
    if r.status_code not in (404, 410):
        dep = _body(r)
        page, doi = _links(url, dep)
    with pkg.edit() as m:
        cur = next((x for x in m.reprocrowd.deposits if x.id == dep_id), None)
        if cur is None:
            raise not_found("deposit", dep_id)
        if cur.status in ("discarded", "gone"):
            return cur
        if r.status_code in (404, 410):
            cur.status = "gone"
            cur.checked_at = now()
            return cur
        if dep.get("submitted"):
            cur.status = "published"
            cur.url = page
            cur.doi = doi or cur.doi
            cur.published_at = cur.published_at or now()
            cur.checked_at = now()
            return cur
        if cur.status == "draft":
            cur.url = page
            cur.doi = doi or cur.doi
            cur.checked_at = now()
        return cur


def publish_deposit(pkg: Package, dep_id: str, token: str | None, given: ZenodoCreator | None = None) -> ZenodoDeposit:
    """Publish a draft. The responsible submitter is ``given`` (a request's), else the draft's first creator; either way
    they need an ORCID iD with a valid check digit, and become the record's first creator before it is published."""
    from . import shared_extraction  # avoid import cycles

    d = _find(pkg, dep_id)
    if d.status == "published":
        return d
    if d.status != "draft":
        raise conflict("deposit_not_draft", f"the deposit is {d.status}; only drafts can be published")
    shared_extraction.require_current(pkg)
    evidence.require_fresh_run(pkg)  # before the draft's ZIP is compared and OpenAlex asked; Prepared checks it again under the lock
    url = _server_of(d)
    recorded_archive = pkg.load().reprocrowd.archive
    if not recorded_archive or not recorded_archive.paper_access or recorded_archive.sha256 != d.archive_sha256:
        raise conflict("archive_stale", "the draft holds an older ZIP; discard it and deposit the current ZIP")
    if paper_sharing.package_doi(pkg) is None:  # identified by its declaration alone: a withdrawn one is refused as such, not as no_doi
        paper_sharing.require(pkg, "zenodo")
    looked_up = Prepared.lookup(pkg, allow_source=True) if recorded_archive.paper_access == "open" else None
    with pkg.locked():
        current = pkg.load().reprocrowd.archive
        if not current or current.sha256 != d.archive_sha256:
            raise conflict("archive_stale", "the draft holds an older ZIP; discard it and deposit the current ZIP")
        if paper_sharing.package_doi(pkg) is None:
            paper_sharing.require(pkg, "zenodo")
        Prepared(pkg, looked_up, local_only=looked_up is None, allow_source=True)
        sharing = paper_sharing.require(pkg, "zenodo")
        if sharing is not None and sharing != d.paper_sharing:  # the draft's description and title describe another declaration
            raise conflict("paper_sharing_changed", "the declaration for the paper file changed after this draft was uploaded, so the draft "
                           "describes the earlier one; discard the draft and deposit again")
        s = submitter([given] if given else d.creators or [ZenodoCreator(name="(unnamed)")])  # after the package's own checks
        tok = _token(token)
        creators = _with_submitter(url, d, tok, s, given)
        r = _request("POST", f"{url}/api/deposit/depositions/{d.deposition_id}/actions/publish", tok, timeout=120)
    dep = _body(r)
    page, doi = _links(url, {**dep, "submitted": True})
    return _update(pkg, dep_id, status="published", url=page, doi=doi or d.doi, published_at=now(), creators=creators, submitter=s)


def discard(pkg: Package, dep_id: str, token: str | None) -> ZenodoDeposit:
    """Delete a draft on Zenodo (published records can't be deleted)."""
    d = _find(pkg, dep_id)
    if d.status != "draft":
        raise conflict("deposit_not_draft", f"the deposit is {d.status}; only drafts can be discarded")
    _request("DELETE", f"{_server_of(d)}/api/deposit/depositions/{d.deposition_id}", _token(token), ok=(201, 202, 204, 404, 410), timeout=30)
    return _update(pkg, dep_id, status="discarded")
