"""Deposits on Zenodo (zenodo.org, or its sandbox for testing), through Zenodo's deposit API.

A deposit is made as a **draft**: the record with its metadata and the package ZIP, and a reserved DOI. The user
can look at it on Zenodo, and publish it there or through ``…/deposits/{id}:publish``. Publishing registers the
DOI, and a published record can't be deleted any more; that is why it is a separate, explicit step.

Preconditions are those of the package database (``database.Prepared``): a DOI, a last run that succeeded, an
up-to-date archive, and the work's OpenAlex record, from which the bibliographic metadata comes. In addition, the
paper's text must have been retrieved for the DOI (e.g. its JATS XML from Europe PMC), not taken from the user's disk:
a local file may be unpublished research (a draft, a manuscript under review), and nothing ties it to the DOI. Zenodo and
GitHub pilots refuse these reproductions (``local_fulltexts``).

The shareable archive already applies the paper access policy. Only the inputs group can be excluded
from the upload. It is included by default unless the original-code source prohibits or restricts redistribution.
A copy lists what was left out (with hashes, without notes) in ``excluded-files.json``. Its datapackage.json, licenses.json,
inputs.json and report.html describe the files it holds; ``zip_inventory.check`` (``rc check-zip``) confirms that offline.
The preview names what such a copy still says about the files it leaves out (``RETAINED``).

The service never stores the user's Zenodo token: clients send it with each request (``zenodo_token``), and
``[zenodo] token`` in the config is only the fallback for local CLI use.
"""
from __future__ import annotations

import hashlib
import json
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

from . import __version__, identifiers, licensing, paper_export, verdict as verdict_rules, zip_inventory
from .config import settings
from .database import Prepared, verify_archive_contents
from .errors import ApiError, conflict, invalid, not_found
from .package import MANIFEST, Package, sha256_file
from .report import _filesize, archive_path
from .schemas.common import now
from .schemas.manifest import Resource, ZenodoCreator, ZenodoDeposit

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


def find(doi: str, sandbox: bool | None = None) -> list[dict[str, Any]]:
    """Published ReproCrowd records that relate to the paper with this DOI (public search, no token)."""
    url, _ = server(sandbox)
    doi = identifiers.doi(doi)
    q = f'metadata.related_identifiers.identifier:"{doi}" AND keywords:"ReproCrowd"'
    # Zenodo caps unauthenticated /api/records requests at size=25.
    r = _request("GET", f"{url}/api/records", params={"q": q, "size": 25, "sort": "mostrecent"}, timeout=15)
    out = []
    for h in _body(r).get("hits", {}).get("hits", []):
        md = h.get("metadata") or {}
        out.append({
            "id": h.get("id"),
            "doi": h.get("doi") or md.get("doi"),
            "title": md.get("title"),
            "creators": [c.get("name") for c in md.get("creators") or []],
            "published": md.get("publication_date"),
            "url": (h.get("links") or {}).get("self_html") or (h.get("links") or {}).get("html") or f"{url}/records/{h.get('id')}",
        })
    return out


# ---------- what goes into the upload ----------


#: Origins of full texts that come from the user's disk rather than from the published paper.
LOCAL_ORIGINS = ("local", "upload")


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


def _check_published_paper(pkg: Package) -> None:
    """Refuse packages whose paper text came from the user's disk: only reproductions of published papers go to Zenodo."""
    names = local_fulltexts(pkg)
    if names:
        raise conflict("local_paper_text", "the paper's text in this package comes from a file on your computer "
                       f"({', '.join(names)}), not from the published paper; only reproductions of published papers, started "
                       "from their DOI, can be deposited on Zenodo, because a record there is public and permanent",
                       {"fulltexts": names})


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
            groups[g]["retained"] = RETAINED.get(g, [])
            groups[g]["bytes"] += r.bytes or 0
        files.append(entry(r.path, r.bytes, g))
    default = ["inputs"] if licensing.redistribution_restricted(pkg) else []
    return {"groups": groups, "paper_license": p.paper_license, "default_exclude": [g for g in default if groups[g]["resources"]], "files": files}


def exclusions(pkg: Package, c: dict[str, Any], exclude: list[str] | None) -> list[str]:
    """The groups to leave out: the default, or the caller's choice, which must leave out inputs that may not be redistributed."""
    if exclude is None:
        return c["default_exclude"]
    if "inputs" not in exclude and licensing.redistribution_restricted(pkg):
        raise conflict("redistribution_restricted", "the licence recorded for the authors' code and data doesn't allow redistributing them; "
                       "leave out the inputs (exclude: inputs)")
    return [g for g in exclude if c["groups"][g]["resources"]]


#: What a copy without some files still says about them, shown before the upload (#175).
RETAINED = {
    "inputs": [
        "excluded-files.json names each left-out file with its path, size, SHA-256 and source (an id or URL, never a local "
        "path), without its note",
        "report.html lists them as left out of this upload, without their notes; its counts describe the full package",
        "evidence/execution.json keeps the run's record of the files it read (paths and hashes): what was run, not what is shared",
    ],
}
EXCLUDED_FILE = "excluded-files.json"


def _dump(data: Any) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def _excluded_listing(left_out: list[Resource]) -> bytes:
    """The record of what a copy leaves out: enough to identify each file, no notes or local file names."""
    files = []
    for r in left_out:
        o = r.reprocrowd.origin
        src = getattr(o, "id", None) or getattr(o, "url", None)
        files.append({"name": r.name, "path": r.path, "kind": r.reprocrowd.kind, "group": _group(r),
                      **({"role": r.reprocrowd.role} if getattr(r.reprocrowd, "role", None) else {}),
                      "bytes": r.bytes, "hash": r.hash, **({"source": src} if src else {})})
    return _dump({"note": "Files of the package that this copy leaves out; their hashes identify them. Their notes are not included.",
                  "files": files})


_ROW = '<tr data-resource="{name}">'


def _report_without(html: str, left_out: list[Resource], changed: dict[str, bytes]) -> str:
    """report.html with the left-out files marked as such in its file list, their notes removed, a line saying so, and the
    sizes and hashes of the files the copy rewrites (``changed``: path → new content, keyed by resource name)."""
    for name, data in changed.items():
        start = html.find(_ROW.format(name=escape(name)))
        if start < 0:
            continue
        end = html.find("</tr>", start)
        cells = html[start:end].split("<td")
        digest = hashlib.sha256(data).hexdigest()
        cells[-2] = f' class="n">{_filesize(len(data))}</td>'
        cells[-1] = f' class="hash" title="sha256:{digest}">{digest[:12]}…</td>'
        html = html[:start] + "<td".join(cells) + html[end:]
    for r in left_out:
        start = html.find(_ROW.format(name=escape(r.name)))
        end = html.find("</tr>", start)
        if start < 0 or end < 0:
            raise conflict("report_stale", "the report predates the marking of files left out of an upload; regenerate the report and "
                           "the ZIP, then try again")
        row = (f'{_ROW.format(name=escape(r.name))}<td>{escape(r.path)}</td><td>{escape(r.reprocrowd.kind)} · left out of this upload</td>'
               f'<td>See <code>{EXCLUDED_FILE}</code></td><td class="n">{_filesize(r.bytes or 0)}</td><td class="hash" title="{escape(r.hash)}">'
               f'{escape(r.hash.removeprefix("sha256:")[:12])}…</td>')
        html = html[:start] + row + html[end:]
    marker = "<!-- upload-exclusions -->"
    if marker not in html:
        raise conflict("report_stale", "the report predates the marking of files left out of an upload; regenerate the report and the ZIP")
    n = len(left_out)
    note = (f'<p class="prose src-note" style="margin:0 0 .4rem"><b>This copy leaves out {n} file{"s" if n != 1 else ""}</b> of the package '
            f'(see <code>{EXCLUDED_FILE}</code> for {"their hashes" if n != 1 else "its hash"}). The counts below describe the full package; '
            f'the list marks {"the files" if n != 1 else "the file"} left out.</p>')
    return html.replace(marker, note, 1)


def _publication_zip(p: Prepared, archive: Path, exclude: set[str], out_dir: Path) -> tuple[Path, list[Resource]]:
    """The archive without the excluded groups (the archive itself if nothing is left out). The copy's manifest, licence
    inventory, input list and report describe the files it holds, plus ``excluded-files.json``, which lists the others by hash
    without their notes; ``zip_inventory.check`` confirms it before it is used."""
    left_out = [r for r in p.archive.resources if _group(r) in exclude]
    if not left_out:
        return archive, []
    out = out_dir / archive.name
    names = {r.name for r in left_out}
    skip = {r.path for r in left_out}
    with zipfile.ZipFile(archive) as src:
        manifest = json.loads(src.read(MANIFEST))
        rewritten: dict[str, bytes] = {}
        members = set(src.namelist())
        if "inputs.json" in members:
            inputs_list = json.loads(src.read("inputs.json"))
            inputs_list["inputs"] = [e for e in inputs_list.get("inputs") or [] if e.get("path") not in skip]
            rewritten["inputs.json"] = _dump(inputs_list)
        lic = json.loads(src.read(licensing.FILE))
        lic["files"] = sorted([f for f in lic.get("files") or [] if f.get("path") not in skip]
                              + [{"path": EXCLUDED_FILE, "kind": "export", "rights": "ours", "license": licensing.METADATA,
                                  "note": "the record of files this copy leaves out"}], key=lambda f: f["path"])
        rewritten[licensing.FILE] = _dump(lic)
        resources = [r for r in manifest.get("resources", []) if r.get("name") not in names]
        if "report.html" in members:
            changed = {r["name"]: rewritten[r["path"]] for r in resources if r.get("path") in rewritten}
            rewritten["report.html"] = _report_without(src.read("report.html").decode("utf-8"), left_out, changed).encode("utf-8")
        rewritten[EXCLUDED_FILE] = _excluded_listing(left_out)
        # dated like the archive's own exports, so the same archive always gives the same copy
        made = next((r["reprocrowd"]["added_at"] for r in resources if r.get("path") == licensing.FILE and r.get("reprocrowd", {}).get("added_at")),
                    None) or now().isoformat().replace("+00:00", "Z")
        for r in resources:
            if r.get("path") in rewritten:
                r["bytes"], r["hash"] = len(rewritten[r["path"]]), "sha256:" + hashlib.sha256(rewritten[r["path"]]).hexdigest()
        data = rewritten[EXCLUDED_FILE]
        resources.append({"name": "excluded-files", "path": EXCLUDED_FILE, "type": "json", "format": "json", "mediatype": "application/json",
                          "bytes": len(data), "hash": "sha256:" + hashlib.sha256(data).hexdigest(),
                          "reprocrowd": {"kind": "export", "added_at": made}})
        manifest["resources"] = resources
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(src.getinfo(MANIFEST), _dump(manifest))
            for info in src.infolist():
                if info.filename == MANIFEST or info.filename in skip:
                    continue
                if info.filename in rewritten:
                    z.writestr(info, rewritten.pop(info.filename))
                    continue
                with src.open(info) as f, z.open(info, "w") as dest:
                    shutil.copyfileobj(f, dest)
            z.writestr(zipfile.ZipInfo(EXCLUDED_FILE), rewritten.pop(EXCLUDED_FILE))
    if problems := zip_inventory.check(out):
        raise ApiError(500, "upload_inventory_mismatch", "the copy for the upload doesn't describe its own files: " + "; ".join(problems[:5]),
                       {"problems": problems})
    return out, left_out


# ---------- metadata ----------


def _creators(given: list[ZenodoCreator] | None) -> list[ZenodoCreator]:
    creators = given or [ZenodoCreator.model_validate(c) for c in settings().zenodo_creators]
    if not creators:
        raise invalid("zenodo_creators_missing", "name at least one creator (you, as you want to appear on the record)")
    return creators


def metadata(p: Prepared, creators: list[ZenodoCreator], note: str, excluded: list[str], community: str | None) -> dict[str, Any]:
    work, doi = p.work, p.doi
    summary = p.cmp.summary if p.cmp else {}
    total = sum(row.type != "figure" for row in p.cmp.rows) if p.cmp else 0
    v = p.verdict
    if v:
        based = "running the authors' own code."
        counts = "; ".join(f"{n} {k.replace('_', ' ')}" for k, n in v.counts.items() if n) or "none"
        noun = "target" if v.total_targets == 1 else "targets"
        label = verdict_rules.PACKAGE_LABEL.get(v.package_status, v.package_status)
        outcome = (f"<p><b>Verdict ({escape(v.policy)}):</b> {escape(label)} (<code>{escape(v.package_status)}</code>). "
                   f"{escape(v.reason)} Of {v.total_targets} {noun}: {escape(counts)}. Not a certificate of the study's validity.</p>")
        holds = ("frozen targets, entrypoints (<code>original_code.json</code>), any disclosed repairs or translations "
                 "(<code>REPRODUCTION-NOTES.txt</code>), outputs, verdict, any preliminary verdict that counts a model's unconfirmed mappings "
                 "(<code>provisional.json</code>, machine-confirmed and not reviewed by a person), and <code>report.html</code>.")
    else:
        based = "rebuilding the analysis from its published data and reported methods."
        outcome = ""
        holds = ("targets, analysis plan, master script, outputs, comparison, and <code>report.html</code> with target provenance.")
    authors = ", ".join(p.authors[:6]) + (" et al." if len(p.authors) > 6 else "")
    cite = f"{escape(authors)}{f' ({p.year})' if p.year else ''}. <i>{escape(work['title'])}</i>.{f' {escape(p.venue)}.' if p.venue else ''}"
    parts = [
        f"<p>A computational reproduction of {cite} <a href=\"https://doi.org/{escape(doi)}\">https://doi.org/{escape(doi)}</a>, "
        f"{based}</p>",
        outcome,
        f"<p><b>{'Exploratory comparison (separate from the verdict)' if v else 'Result'}:</b> {summary.get('match', 0)} of {total} match "
        f"({'numbers at printed precision' if p.cmp.settings.rounding == 'reported' else f'numbers rounded to {p.cmp.settings.rounding} decimals'}; text ignoring case and extra whitespace); "
        f"{summary.get('within', 0)} more within {p.cmp.settings.threshold}% (exploratory). "
        f"Policy {p.cmp.policy}, rounding {p.cmp.rounding_mode}. "
        f"({', '.join(f'{escape(k)}: {v}' for k, v in summary.items())}).</p>" if total else "",
        f"<p><b>Master script:</b> {escape(p.template.label)} (<code>{escape(p.template.command)}</code>).</p>" if p.template else "",
        f"<p><b>Note:</b> {escape(note)}</p>" if note else "",
        f"<p>The ZIP is a Frictionless data package (<code>datapackage.json</code>) made with ReproCrowd: {holds}</p>",
        "<p><b>Licences:</b> Zenodo shows one licence per record; it applies to the report and analysis outputs. Each file's "
        "licence is listed in <code>licenses.json</code> and takes precedence: metadata CC0-1.0, new analysis code as listed "
        "there (MIT by default), and the article's material and the input data and code keep their original licences.</p>",
        f"<p>Left out of this upload: {escape('; '.join(GROUPS[g] for g in excluded))}. <code>excluded-files.json</code> lists "
        "them with their hashes.</p>" if excluded else "",
    ]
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
        "related_identifiers": [{"identifier": doi, "relation": "reviews", "resource_type": "publication-article", "scheme": "doi"}],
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
    _check_published_paper(pkg)
    p = Prepared(pkg)
    if note:
        paper_export.VerbatimCheck(pkg).check("deposit note", note, next_action="Paraphrase the note and retry.")
    c = contents(pkg, p)
    ex = exclusions(pkg, c, exclude)
    try:
        cr = _creators(creators)
    except ApiError:
        cr = [ZenodoCreator(name="(you)")]
    return {"metadata": metadata(p, cr, note, ex, community if community is not None else settings().zenodo_community or None),
            "contents": c, "exclude": ex}


def create(pkg: Package, *, token: str | None, sandbox: bool | None, exclude: list[str] | None, note: str,
           creators: list[ZenodoCreator] | None, community: str | None, publish: bool) -> ZenodoDeposit:
    url, sb = server(sandbox)
    _check_published_paper(pkg)
    tok = _token(token)
    creators = _creators(creators)
    community = community if community is not None else settings().zenodo_community or None
    with tempfile.TemporaryDirectory() as tmp:
        # checked and copied together: what is uploaded is the archive that was checked, whatever happens to the package meanwhile
        Prepared(pkg, local_only=True)  # local refusals first, then OpenAlex (before the lock)
        looked_up = Prepared.lookup(pkg)
        with pkg.locked():
            p = Prepared(pkg, looked_up)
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
            md = metadata(p, creators, note, ex, community)
            zip_path, left_out = _publication_zip(p, archive_path(pkg), set(ex), Path(tmp))
            if zip_path == archive_path(pkg):
                zip_path = Path(shutil.copy2(zip_path, Path(tmp) / zip_path.name))
            _creating.add(key := (str(pkg.root), archive_sha))  # until the draft is recorded: a second request can't pass the check
        try:
            return _upload(pkg, url, sb, tok, md, zip_path, archive_sha, ex, left_out, community, creators, note, publish)
        finally:
            _creating.discard(key)


#: (package folder, archive hash) of deposits being created
_creating: set[tuple[str, str]] = set()


def _upload(pkg: Package, url: str, sb: bool, tok: str, md: dict, zip_path: Path, archive_sha: str, ex: list[str], left_out: list,
            community: str | None, creators: list[ZenodoCreator], note: str, publish: bool) -> ZenodoDeposit:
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
                            exclude=ex, excluded=[r.name for r in left_out], community=community, creators=creators, note=note, created_at=now())
    with pkg.edit() as m:
        m.reprocrowd.deposits.append(deposit)
    if publish:
        deposit = publish_deposit(pkg, deposit.id, tok)
    return deposit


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
    if r.status_code in (404, 410):
        return _update(pkg, dep_id, status="gone")
    dep = _body(r)
    page, doi = _links(url, dep)
    if dep.get("submitted"):
        return _update(pkg, dep_id, status="published", url=page, doi=doi or d.doi, published_at=d.published_at or now())
    return _update(pkg, dep_id, url=page, doi=doi or d.doi)


def publish_deposit(pkg: Package, dep_id: str, token: str | None) -> ZenodoDeposit:
    d = _find(pkg, dep_id)
    if d.status == "published":
        return d
    if d.status != "draft":
        raise conflict("deposit_not_draft", f"the deposit is {d.status}; only drafts can be published")
    url = _server_of(d)
    recorded_archive = pkg.load().reprocrowd.archive
    if not recorded_archive or not recorded_archive.paper_access or recorded_archive.sha256 != d.archive_sha256:
        raise conflict("archive_stale", "the draft holds an older ZIP; discard it and deposit the current ZIP")
    looked_up = Prepared.lookup(pkg) if recorded_archive.paper_access == "open" else None
    with pkg.locked():
        current = pkg.load().reprocrowd.archive
        if not current or current.sha256 != d.archive_sha256:
            raise conflict("archive_stale", "the draft holds an older ZIP; discard it and deposit the current ZIP")
        Prepared(pkg, looked_up, local_only=looked_up is None)
        r = _request("POST", f"{url}/api/deposit/depositions/{d.deposition_id}/actions/publish", _token(token), timeout=120)
    dep = _body(r)
    page, doi = _links(url, {**dep, "submitted": True})
    return _update(pkg, dep_id, status="published", url=page, doi=doi or d.doi, published_at=now())


def discard(pkg: Package, dep_id: str, token: str | None) -> ZenodoDeposit:
    """Delete a draft on Zenodo (published records can't be deleted)."""
    d = _find(pkg, dep_id)
    if d.status != "draft":
        raise conflict("deposit_not_draft", f"the deposit is {d.status}; only drafts can be discarded")
    _request("DELETE", f"{_server_of(d)}/api/deposit/depositions/{d.deposition_id}", _token(token), ok=(201, 202, 204, 404, 410), timeout=30)
    return _update(pkg, dep_id, status="discarded")
