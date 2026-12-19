"""Copy a submitted pilot run into the pilots repository's own release: the script of that repository's GitHub Action.

Anyone with a GitHub account can submit. The ReproCrowd app publishes a run's files as a release in the submitter's
fork of the pilots repository (the repository's owner, who can't fork it, uploads a draft release here instead) and
posts a run comment on the reproduction's issue. This script runs on that comment with the repository's GITHUB_TOKEN:
it checks the run, copies the files into an immutable pre-release here, numbers the run (v1, v2, …), labels the issue,
updates the issue's table of runs and replies.

Before anything is copied:
- the comment is by the issue's author or a maintainer, and no earlier issue claims the reproduction ID;
- the files come from the commenter's own repository (or a maintainer's draft here), found by the run's tag, never
  from a URL in the comment;
- the reproduction ID and run key agree in the issue, the comment, the tag and pilot.json;
- the run is under MAX_RUN bytes, checked before downloading;
- every file is listed in pilot.json and matches its SHA-256 there and GitHub's digest; the ZIP is readable and holds
  datapackage.json, comparison.json and licenses.json, and licenses.json follows the licence policy for every file; each
  JSON file is read from the ZIP only up to MAX_JSON bytes unpacked, and one that can't be read is refused, not a crash;
- a ZIP of an original-code package (track in its datapackage.json) also holds verdict.json, whose status follows from its
  claims; only a blocked one may lack comparison.json. A provisional.json next to it (the preliminary verdict, which counts
  a model's unconfirmed mappings and suggested blockers) is checked the same way and against verdict.json: its status may
  differ only as the claims do, never past a fact about the package that kept the official one from a positive status; a
  claim may differ from the official one only where a model's unconfirmed mapping or a suggested blocker for an unmapped
  target decided it, labelled machine (or a model-mapped figure awaits a person's attestation); a run whose
  preliminary result rests on such machine-confirmed claims carries it, labelled, in the notes, and its issue is labelled
  machine-confirmed while it is the latest run.
The release notes describe how the run was made only from the ZIP: its recorded track (a missing one stays unknown) and, for
other tracks than original code, what its execution evidence records about the code (``code_origin``), never who wrote it.
A refused run gets one reply with the reason; nothing is copied. Only this Action's own replies mark a run as answered.

Source: backend/src/reprocrowd/pilot_copy.py in forrtproject/reprocrowd-app, where it is tested. The pilots repository
runs a copy as .github/scripts/pilot_copy.py. Needs Python 3.10+ and httpx; imports nothing else from ReproCrowd.
"""
from __future__ import annotations

import hashlib
import io
import json
import lzma
import os
import re
import zipfile
import zlib
from typing import Any, Iterable, Iterator

import httpx

MAX_RUN = 200 * 1024**2  # bytes per run, all files together
RID = r"repro-[0-9a-f]{10}"
ISSUE_RE = re.compile(rf"<!-- reprocrowd-pilot:({RID}) -->")
RUN_RE = re.compile(rf"<!-- reprocrowd-pilot-run:({RID}):([0-9a-f]{{12}}) -->")
FILES_RE = re.compile(r"<!-- reprocrowd-pilot-files:([A-Za-z0-9-]+/[A-Za-z0-9_.-]+) -->")
SUMMARY_RE = re.compile(r"<!-- reprocrowd-summary: (\{.*?\}) -->")
ISSUE_OF_RE = re.compile(r"<!-- reprocrowd-pilot-issue:(\d+) -->")  # in each copied release: the issue that owns the reproduction
RUNS_START, RUNS_END = "<!-- reprocrowd-runs -->", "<!-- /reprocrowd-runs -->"
DOI_CHAR = r"[^\s<>\[\]()`|]"  # what pilot.json and the links accept in a DOI
DOI_RE = re.compile(rf"^10\.\d{{4,9}}/{DOI_CHAR}+$")
POLICY_RE = re.compile(r"^reprocrowd-compare/\d+$")
CODE_LICENCES = {"MIT", "CC-BY-4.0"}
MAX_JSON = 20 * 1024**2  # JSON files are read from the ZIP only up to this size, unpacked
#: What reading a submitted ZIP or parsing its JSON may raise: a damaged, encrypted, truncated or oddly compressed member, or
#: a broken LZMA stream, or JSON nested too deeply (RecursionError and NotImplementedError are RuntimeErrors). Each is a refusal, never a failed Action.
UNREADABLE = (KeyError, ValueError, EOFError, OSError, RuntimeError, zipfile.BadZipFile, zlib.error, lzma.LZMAError)
#: What the archived execution evidence (evidence/execution.json, ``code_origin``) may say about the code a run ran; never who
#: wrote each line. A ZIP without a known value (one made before it was recorded) is described as not recorded.
CODE_ORIGINS = ("authors_code", "coding_agent_job", "not_recorded")
ORIGINAL_CODE_DISCLAIMER = (
    "**Pilot record — unreviewed.** Made with ReproCrowd by running the authors' own code on their published data. "
    "The verdict records which reported results reproduced in one environment, disclosing any approved repairs, "
    "translations, result provenance, and blockers. It is not peer review, a certificate of the study's validity, or an endorsement.")
VERDICT_POLICY = "reprocrowd-verdict/2"
PROVISIONAL_POLICY = "reprocrowd-provisional/2"
#: Policies of ZIPs made by earlier app versions, refused with a request to regenerate: reprocrowd-verdict/1 gave a translation and an
#: approved change one status.
OLD_VERDICT_POLICY, OLD_PROVISIONAL_POLICY = "reprocrowd-verdict/1", "reprocrowd-provisional/1"
OLD_POLICY_HINT = "update ReproCrowd, regenerate the report and submit the run again"
MACHINE_LABEL = "machine-confirmed"
CLAIM_STATUSES = ("verified", "verified_within_rounding", "different_specification", "unverifiable_blocked", "failed_verification")
POSITIVE = ("reproduced_original", "reproduced_with_technical_adaptations", "reproduced_with_translation", "reproduced_with_approved_changes",
            "reproduced_with_translation_and_approved_changes", "partial_reproduction")
#: How the release notes name a package status (verdict.PACKAGE_LABEL). An approved change records a change to the code, not an error by its authors.
PACKAGE_LABEL = {
    "reproduced_original": "reproduced with the authors' unmodified code", "reproduced_with_technical_adaptations": "reproduced with technical adaptations only",
    "reproduced_with_translation": "reproduced with an approved translation of the authors' code",
    "reproduced_with_approved_changes": "reproduced with approved changes that may affect results",
    "reproduced_with_translation_and_approved_changes": "reproduced with an approved translation and approved changes that may affect results",
    "partial_reproduction": "partially reproduced", "blocked": "blocked", "failed_reproduction": "did not reproduce", "inconclusive": "inconclusive",
    "stale_or_invalid": "stale or invalid",
    # runs copied under reprocrowd-verdict/1, which gave both one status
    "reproduced_with_code_corrections": "reproduced with approved changes or an approved translation (this policy doesn't tell them apart)"}
PACKAGE_STATUSES = (*POSITIVE, "blocked", "failed_reproduction", "inconclusive", "stale_or_invalid")
#: verdict.decide_package's reason for a package that ran completely, confined and repeatably, with no verified claim.
NO_TARGET_VERIFIED = "No target could be verified."
#: The codes of a blocker that stops a claim at tier 2 (verdict._blocker_for: a person's declaration, the backend's finding about
#: the code or the run, an accepted suggestion, or no runnable code): a blocked package's claims all stop at one. Some also
#: occur at tier 3, so this is necessary, not sufficient.
BLOCKERS = ("no_author_code", "unsupported_language", "missing_runtime", "missing_dependency", "missing_input", "private_data",
            "license_restricted", "entrypoint_failed", "inaccessible_output", "isolation_unavailable", "rds_requires_sandbox",
            "unverified_extraction", "not_computed_by_code", "no_enabled_entrypoint")
#: Blockers a person can declare: the only suggested blockers the preliminary verdict counts as accepted.
DECLARABLE = ("private_data", "license_restricted", "missing_input", "inaccessible_output", "not_computed_by_code")
#: What a model's unconfirmed mapping may change in a preliminary claim: how it is decided, never the facts of the run.
DECIDED = {"status", "reason", "match_basis", "bound_satisfied", "blocker_code", "suggested_blocker", "figure_attestation"}
#: Where a claim stops once the run's value was extracted by the mapping a person confirmed (or, provisionally, counted) but
#: can't be compared: verdict._unverified_value, the table check of verdict._claim and decide_claim's later tier-3 rules.
#: Every other code of a blocked claim (unconfirmed_mapping, figure_pending_visual, and the stops before the mapping is
#: reached) means the mapping didn't decide it.
AFTER_CONFIRMATION = ("missing", "bound_in_output", "unparsable", "insufficient_precision", "incomplete_table_extraction", "provenance_unknown",
                      "unverified_extraction")
#: Provenance a verified claim may have, by what a package that holds only claims up to it may be called; a translation that also rests
#: on an approved change counts as both.
VERBATIM, TECHNICAL = ("unmodified_author_code",), ("technical_adaptation",)
TRANSLATED, CHANGED = ("translated", "translated_with_approved_change"), ("approved_change", "translated_with_approved_change")
MAINTAINERS = ("OWNER", "MEMBER", "COLLABORATOR")
ACTION_LOGIN = "github-actions[bot]"  # the Action comments as this account; replies by anyone else are ignored
THIRD_PARTY_KINDS = {"fulltext", "extraction", "figure", "input"}  # reprocrowd-licensing/1: not relicensed; every other kind is ours
GENERATED = {"datapackage.json": "manifest", "licenses.json": "export", "report.html": "report", "comparison.json": "report",
             "evidence/execution.json": "report",
             "other_track.json": "report"}  # files the app writes itself: their kind (so their licence) is fixed; any may be absent
#: a recreation's record of its blinded first attempt and informed revisions: optional (older and hand-coded packages lack it), and
#: its kind, so its licence (CC0), fixed when present
GENERATED_RECREATION = {**GENERATED, "attempts.json": "export"}
GENERATED_ORIGINAL_CODE = {**GENERATED, "verdict.json": "report", "provisional.json": "report", "original_code.json": "curation",
                           "attestations.json": "curation", "REPRODUCTION-NOTES.txt": "export"}
LABELS = {"reprocrowd-pilot": ("1d76db", "A ReproCrowd pilot record (one issue per reproduction)"),
          "unreviewed": ("fbca04", "Not reviewed: a numeric match is not a scientific certificate"),
          "synthetic": ("cccccc", "Synthetic test fixture of the publication workflow, not research"),
          MACHINE_LABEL: ("d4c5f9", "Latest run's preliminary result rests on a model's mappings or blockers no person has reviewed")}


def doi_tag(doi: str) -> str:
    """How a pilot issue's title names its paper."""
    return f"(doi:{doi})"


def doi_url(doi: str) -> str:
    """How pilot issues and releases link their paper."""
    return f"https://doi.org/{doi}"


def names_paper(title: str, body: str, doi: str) -> bool:
    """Whether a pilot issue is about the paper with this (lower-case) DOI: its title carries doi_tag, or, as titles are
    cut at 240 characters, its description links doi_url (not followed by more DOI characters)."""
    return doi_tag(doi) in title.lower() or re.search(re.escape(doi_url(doi)) + rf"(?!{DOI_CHAR})", body, re.I) is not None


def issue_mark(rid: str) -> str:
    return f"<!-- reprocrowd-pilot:{rid} -->"


def run_mark(rid: str, key: str) -> str:
    return f"<!-- reprocrowd-pilot-run:{rid}:{key} -->"


def files_mark(repo: str) -> str:
    return f"<!-- reprocrowd-pilot-files:{repo} -->"


def release_mark(tag: str) -> str:
    return f"<!-- reprocrowd-pilot-release:{tag} -->"


def refused_mark(tag: str) -> str:
    return _reply_mark(tag, "refused")


def _reply_mark(tag: str, outcome: str) -> str:
    return f"<!-- reprocrowd-pilot-{outcome}:{tag} -->"


def disclaimer(track: str | None, code_origin: str | None = None) -> str:
    """The public description of how a run was made, from its recorded track and execution evidence only: a track that wasn't
    recorded stays unknown, and a code-generation job is told apart from authorship and from the automatic comparison."""
    if track == "original_code":
        return ORIGINAL_CODE_DISCLAIMER
    agent = code_origin == "coding_agent_job"
    method = ("by recreating the analysis from the article and published data" if track == "recreation" else
              "from a package that doesn't record whether its analysis recreates the study or runs the authors' code")
    code = ("An AI coding agent's job worked on the analysis code before the app ran it; the record doesn't show who wrote each line."
            if agent else "The record doesn't show who wrote the analysis code that the app ran (by hand, outside the app, or before such records were kept).")
    blinding = " Author code was excluded from the agent's context, which is not verified blinding." if agent and track == "recreation" else ""
    return (f"**Pilot record — unreviewed, machine-run.** Made with ReproCrowd {method}. {code} Every match is machine-confirmed: the "
            "app compared the submitted values with their targets, and no person confirmed that each value belongs to the right target. "
            "Agreement shows that this code reproduced the reported values under the recorded comparison settings. It is not peer review, "
            f"a certificate of the study's validity, or an endorsement.{blinding}")


def code_origin_of(evidence: Any, track: Any) -> str | None:
    """``code_origin`` of archived execution evidence, if it is one of CODE_ORIGINS; anything else (older evidence) counts as unknown.
    ``authors_code`` holds only for a ZIP whose manifest ``track`` is original code, whatever the evidence itself claims."""
    origin = evidence.get("code_origin") if isinstance(evidence, dict) else None
    if origin == "authors_code" and track != "original_code":
        return None
    return origin if origin in CODE_ORIGINS else None


def summary_line(s: dict[str, Any]) -> str:
    """Original code: the verdict, with the exploratory comparison's counts kept apart."""
    v = s.get("verdict")
    if not v:
        return _comparison_line(s)
    counts = v["counts"]
    line = (f"verdict **{_status_label(v['package_status'])}** (`{v['package_status']}`): of {v['total']} targets {counts['verified'] + counts['verified_within_rounding']} verified "
            f"({counts['verified_within_rounding']} within rounding), {counts['failed_verification']} failed, "
            f"{counts['different_specification']} of a different specification, {counts['unverifiable_blocked']} unverifiable or blocked "
            f"(`{v['policy']}`)")
    if p := s.get("provisional"):
        pc = p["counts"]
        line += (f". **Preliminary, machine-confirmed — not reviewed by a person:** **{_status_label(p['package_status'])}** (`{p['package_status']}`): "
                 f"{pc['verified'] + pc['verified_within_rounding']} verified, {pc['failed_verification']} failed, "
                 f"{pc['different_specification']} of a different specification, {pc['unverifiable_blocked']} unverifiable or blocked; "
                 f"{p['machine_confirmed']} of {p['total']} rest{'s' if p['machine_confirmed'] == 1 else ''} on a model's unconfirmed mappings or suggested blockers (`{p['policy']}`)")
    return f"{line}. Exploratory comparison, not part of the verdict: {_comparison_line(s) if s.get('policy') else 'none, there are no results'}"


def _status_label(status: Any) -> str:
    return PACKAGE_LABEL.get(status) or str(status).replace("_", " ")


def _summary_text(s: dict[str, Any]) -> str:
    return f"{summary_line(s)}." + (f" Policy `{s['policy']}`." if s.get("policy") or not s.get("verdict") else "")


def _comparison_line(s: dict[str, Any]) -> str:
    if not s.get("numeric"):
        return "no results to compare automatically (figures need visual comparison)"
    rounding = s.get("rounding", "reported")
    how = "numbers at printed precision" if rounding == "reported" else f"numbers rounded to {rounding} decimals"
    return (f"{s['match']} of {s['numeric']} match ({how}; text ignoring case and extra whitespace); {s['within']} more within "
            f"{s['threshold']:g}% (exploratory)")


class Refused(Exception):
    """The run is not copied; the message is the reply."""


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, token: str | None, api: str = "https://api.github.com", agent: str = "reprocrowd-pilot-copy", timeout: float = 120):
        """Without a token, for public reads only. ``timeout`` (seconds) applies to each request unless it passes its own."""
        self.api, self.timeout = api.rstrip("/"), timeout
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": agent}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def request(self, method: str, url: str, ok: tuple[int, ...] = (200, 201, 204), **kw) -> httpx.Response:
        url = url if url.startswith("http") else self.api + url
        r = httpx.request(method, url, headers={**self.headers, **kw.pop("headers", {})}, timeout=kw.pop("timeout", self.timeout),
                          follow_redirects=True, **kw)
        if r.status_code not in ok:
            raise GitHubError(r.status_code, f"GitHub returned HTTP {r.status_code} for {method} {url.split('?')[0]}: {r.text[:300]}")
        return r

    def json(self, method: str, url: str, **kw) -> Any:
        return self.request(method, url, **kw).json()

    def paged(self, url: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        params = {"per_page": 100, **(params or {})}
        while next_url:
            r = self.request("GET", next_url, params=params)
            yield from r.json()
            next_url, params = r.links.get("next", {}).get("url"), None


def handle(api: Api, repo: str, issue: dict[str, Any], comment: dict[str, Any]) -> str | None:
    """Process one comment. Returns the reply posted, or None (not a run comment, or already answered)."""
    m = RUN_RE.search(comment.get("body") or "")
    if not m or "pull_request" in issue:
        return None
    rid, key = m.groups()
    tag = f"{rid}-{key}"
    # only the Action's own replies count: anyone can paste a reply's marker into a comment
    replies = [c.get("body") or "" for c in api.paged(f"/repos/{repo}/issues/{issue['number']}/comments")
               if (c.get("user") or {}).get("login") == ACTION_LOGIN]
    if any(_reply_mark(tag, "copied") in b for b in replies):
        return None
    try:
        url, version, count = _copy(api, repo, issue, comment, rid, key, tag)
        body = (f"{_reply_mark(tag, 'copied')}\nRun **v{version}** is copied to [release {tag}]({url}): {count} files, each matching "
                "its SHA-256 in `pilot.json` and GitHub's digest. Published releases here are immutable.")
    except Refused as e:
        body = f"{_reply_mark(tag, 'refused')}\nRun `{tag}` was **not copied**: {e}"
        if body in replies:
            return None
    api.request("POST", f"/repos/{repo}/issues/{issue['number']}/comments", json={"body": body})
    return body


def _copy(api: Api, repo: str, issue: dict[str, Any], comment: dict[str, Any], rid: str, key: str, tag: str) -> tuple[str, int, int]:
    author = comment["user"]["login"]
    maintainer = comment.get("author_association") in MAINTAINERS
    im = ISSUE_RE.search(issue.get("body") or "")
    if not im or im.group(1) != rid:
        raise Refused(f"this issue is not the record of reproduction `{rid}`")
    if author.lower() != issue["user"]["login"].lower() and not maintainer:
        raise Refused(f"only the issue's author or a maintainer can add runs to it; submit your own reproduction as a new issue")
    ours = [r for r in api.paged(f"/repos/{repo}/releases") if (r.get("tag_name") or "").startswith(rid + "-")]
    # issue bodies can be edited by their authors; releases can't
    owner = owner_issue(ours, rid)
    if owner is not None and owner != issue["number"]:
        raise Refused(f"reproduction `{rid}` belongs to #{owner}")
    fm = FILES_RE.search(comment["body"])
    src = fm.group(1) if fm else None
    here = bool(src) and src.lower() == repo.lower()
    if src is None or (here and not maintainer) or (not here and src.split("/")[0].lower() != author.lower()):
        raise Refused("the files must be in a release of the commenter's own repository")
    central = next((r for r in ours if r["tag_name"] == tag), None)
    if central and not central.get("draft"):  # copied before, but a later step or the reply failed: finish them
        pilot = _pilot(_download(api, repo, _named(central, "pilot.json")))
        _check_assets(central, pilot)
        _label(api, repo, issue["number"], pilot)
        _update_runs(api, repo, issue["number"], rid)
        return central["html_url"], _version(central) or 0, len(central["assets"])
    if here:
        if central is None:
            raise Refused(f"there is no draft release `{tag}` in this repository")
        source, src_repo = central, repo
    else:
        r = api.request("GET", f"/repos/{src}/releases/tags/{tag}", ok=(200, 404))
        if r.status_code == 404:
            raise Refused(f"{src} has no published release `{tag}`")
        source, src_repo = r.json(), src
    assets = source.get("assets") or []
    total = sum(a.get("size") or 0 for a in assets)
    if total > MAX_RUN:
        raise Refused(f"the run's files total {total:,} bytes; the limit is {MAX_RUN:,}")
    pilot = _pilot(_download(api, src_repo, _named(source, "pilot.json")))
    if (pilot.get("reproduction_id"), pilot.get("run_key"), pilot.get("tag")) != (rid, key, tag):
        raise Refused("`pilot.json` names a different reproduction or run")
    _validate(pilot)
    data = {a["name"]: _download(api, src_repo, a) for a in assets}
    _check_assets(source, pilot, data)
    summary, code = _from_zip(next(b for n, b in data.items() if n.endswith(".zip")))
    version = 1 + max((_version(r) or 0 for r in ours if not r.get("draft")), default=0)
    body = _release_body(pilot, summary | {"version": version, "run_key": key}, code, author, issue["number"],
                         [(n, len(b), hashlib.sha256(b).hexdigest()) for n, b in data.items()])
    branch = api.json("GET", f"/repos/{repo}").get("default_branch") or "main"
    keep = {"tag_name": tag, "target_commitish": branch}  # GitHub drops a draft's tag when it is edited without tag_name
    if here:
        rel = central
    else:
        if central:  # a draft left by an interrupted copy
            api.request("DELETE", f"/repos/{repo}/releases/{central['id']}", ok=(204, 404))
        rel = api.json("POST", f"/repos/{repo}/releases", json=keep | {"name": f"{rid} (copy in progress)", "body": release_mark(tag),
                                                                      "draft": True, "prerelease": True, "make_latest": "false"})
        upload = rel["upload_url"].split("{")[0]
        for name, b in data.items():
            api.request("POST", upload, params={"name": name}, content=b, timeout=600,
                        headers={"Content-Type": "application/zip" if name.endswith(".zip") else "application/json" if name.endswith(".json") else "text/html"})
    rel = api.json("GET", f"/repos/{repo}/releases/{rel['id']}")
    _check_assets(rel, pilot, data)
    rel = api.json("PATCH", f"/repos/{repo}/releases/{rel['id']}", json=keep | {
        "name": f"{rid} v{version} (pilot, unreviewed)", "body": body, "draft": False, "prerelease": True, "make_latest": "false"})
    if rel.get("tag_name") != tag:
        raise RuntimeError(f"GitHub published the release under the tag {rel.get('tag_name')!r} instead of {tag!r}")
    _label(api, repo, issue["number"], pilot)
    _update_runs(api, repo, issue["number"], rid)
    return rel["html_url"], version, len(data)


def _named(release: dict[str, Any], name: str) -> dict[str, Any]:
    a = next((a for a in release.get("assets") or [] if a["name"] == name), None)
    if a is None:
        raise Refused(f"the release has no `{name}`")
    return a


def _download(api: Api, repo: str, asset: dict[str, Any]) -> bytes:
    return api.request("GET", f"/repos/{repo}/releases/assets/{asset['id']}", headers={"Accept": "application/octet-stream"}).content


def _pilot(raw: bytes) -> dict[str, Any]:
    """pilot.json, refused unless it is an object whose assets map file names to digests."""
    try:
        pilot = json.loads(raw)
    except (ValueError, RecursionError):
        raise Refused("`pilot.json` isn't valid JSON")
    assets = pilot.get("assets") if isinstance(pilot, dict) else None
    if not isinstance(assets, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in assets.items()):
        raise Refused("`pilot.json` must be a JSON object whose `assets` map file names to SHA-256 digests")
    return pilot


def _check_assets(release: dict[str, Any], pilot: dict[str, Any], data: dict[str, bytes] | None = None) -> None:
    want = pilot.get("assets") or {}
    have = {a["name"]: a for a in release.get("assets") or []}
    if set(have) != set(want) | {"pilot.json"}:
        raise Refused("the release's files differ from the list in `pilot.json`")
    for name, a in have.items():
        digest = a.get("digest")
        if a.get("state") != "uploaded" or not digest:
            raise Refused(f"`{name}` is incomplete or has no SHA-256 digest on GitHub")
        if data is not None and digest != "sha256:" + hashlib.sha256(data[name]).hexdigest():
            raise Refused(f"`{name}` doesn't match GitHub's digest")
        if name != "pilot.json" and digest != want[name]:
            raise Refused(f"`{name}` doesn't match its SHA-256 in `pilot.json`")
    zips = [n for n in have if n.endswith(".zip")]
    if len(zips) != 1:
        raise Refused("a run has exactly one ZIP")
    if data is not None:
        with _open_zip(data[zips[0]]) as z:
            names = set(z.namelist())
        if not {"datapackage.json", "licenses.json"} <= names or not names & {"comparison.json", "verdict.json"}:
            raise Refused("the ZIP lacks `datapackage.json`, `licenses.json` or `comparison.json`")


def _validate(pilot: dict[str, Any]) -> None:
    """pilot.json is the submitter's: of its values, only the DOI and the synthetic flag reach the release notes."""
    paper = pilot.get("paper")
    if not isinstance(paper, dict) or not DOI_RE.match(str(paper.get("doi") or "")) or type(pilot.get("synthetic", False)) is not bool:
        raise Refused("`pilot.json` has a DOI or synthetic flag this repository doesn't accept")


def _from_zip(zipped: bytes) -> tuple[dict[str, Any], str]:
    """The comparison summary and the new code's licence, from the archived comparison.json and licenses.json (never
    from pilot.json), checked before they reach the release notes."""
    with _open_zip(zipped) as z:
        members = set(z.namelist())
        track = _track(_json_member(z, "datapackage.json")) if "datapackage.json" in members else None
        original = track == "original_code"
        verdict = provisional = None
        if original:
            if "verdict.json" not in members:
                raise Refused("the ZIP of an original-code package lacks a readable `verdict.json`")
            raw = _json_member(z, "verdict.json")
            verdict = _verdict(raw)
            if "provisional.json" in members:
                provisional = provisional_summary(_json_member(z, "provisional.json"), raw)
        if "licenses.json" not in members or ("comparison.json" not in members and not (verdict and verdict["package_status"] == "blocked")):
            raise Refused("the ZIP lacks a readable `comparison.json` or `licenses.json`")
        cmp = _json_member(z, "comparison.json") if "comparison.json" in members else {"summary": {}, "rows": []}
        origin = None
        if not original and "evidence/execution.json" in members:
            try:
                origin = code_origin_of(_json_member(z, "evidence/execution.json"), track)
            except Refused:  # optional evidence: an unreadable one counts as not recorded, and the run is still copied
                origin = None
        lic = _json_member(z, "licenses.json")
    if not isinstance(cmp, dict) or not isinstance(lic, dict):
        raise Refused("`comparison.json` and `licenses.json` must be JSON objects")
    s, st, rows, files = cmp.get("summary"), cmp.get("settings") or {}, cmp.get("rows"), lic.get("files")
    rounding = st.get("rounding", "reported") if isinstance(st, dict) else None
    ok = (isinstance(s, dict) and all(type(v) is int for v in s.values()) and isinstance(rows, list) and all(isinstance(r, dict) for r in rows)
          and isinstance(st, dict) and type(st.get("threshold", 0)) in (int, float) and (rounding == "reported" or type(rounding) is int)
          and (cmp.get("policy") is None or bool(POLICY_RE.match(str(cmp["policy"]))))
          and lic.get("policy") == "reprocrowd-licensing/1" and isinstance(files, list) and all(isinstance(f, dict) for f in files))
    if not ok:
        raise Refused("the archived `comparison.json` or `licenses.json` has values this repository doesn't accept")
    code = sorted({str(f.get("license")) for f in files if f.get("kind") in ("script", "code")})
    generated = GENERATED_ORIGINAL_CODE if original else GENERATED_RECREATION
    wrong = [str(f.get("path")) for f in files if f.get("license") != _policy_licence(f, code, generated)]
    unlisted = members - {str(f.get("path")) for f in files} - {"excluded-files.json"}
    if not set(code) <= CODE_LICENCES or wrong or unlisted:
        raise Refused("`licenses.json` doesn't follow policy `reprocrowd-licensing/1` or doesn't list every file "
                      f"({', '.join(f'`{p}`' for p in sorted(wrong + list(unlisted))[:5]) or 'code licence'})")
    summary = {"match": s.get("match", 0), "within": s.get("within", 0), "numeric": sum(r.get("type") != "figure" for r in rows),
               "threshold": st.get("threshold", 0), "rounding": rounding, "policy": cmp.get("policy")}
    if verdict is not None:
        summary |= {"track": "original_code", "verdict": verdict}
    else:  # any other track counts as not recorded
        summary |= {"track": "recreation" if track == "recreation" else None, "code_origin": origin or "not_recorded"}
    if provisional is not None:
        summary["provisional"] = provisional
    return summary, code[0] if len(code) == 1 else ("none in this package" if not code else "per file, see `licenses.json`")


def _open_zip(zipped: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(zipped))
    except UNREADABLE:
        raise Refused("the ZIP can't be read")


def _json_member(z: zipfile.ZipFile, name: str) -> Any:
    """A JSON file of the ZIP, refused with its own name if it can't be read, rather than as a missing comparison. It is read
    only up to MAX_JSON bytes unpacked, whatever size its header gives, and only if stored or deflated."""
    try:
        if z.getinfo(name).compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            # the app writes only these; for the others zipfile can't bound what one read unpacks (a few KB of BZIP2 or LZMA
            # can unpack to gigabytes), and their decompressors raise errors of their own
            raise Refused(f"`{name}` in the ZIP isn't stored or deflated")
        with z.open(name) as f:
            raw = f.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise Refused(f"`{name}` in the ZIP is over {MAX_JSON // 1024**2} MiB")
        return json.loads(raw)
    except UNREADABLE:
        raise Refused(f"`{name}` in the ZIP isn't readable JSON")


def _track(manifest: Any) -> Any:
    meta = manifest.get("reprocrowd") if isinstance(manifest, dict) else None
    return meta.get("track") if isinstance(meta, dict) else None


def _follows(v: dict[str, Any], run: dict[str, Any]) -> bool:
    """Whether a verdict's status and counts follow from its claims (verdict.json, or provisional.json with the run facts,
    confinement and repeatability, of the verdict.json it sits next to)."""
    claims, counts = v.get("claims"), v.get("counts")
    if not (isinstance(claims, list) and all(isinstance(c, dict) and c.get("status") in CLAIM_STATUSES for c in claims)
            and all(isinstance(c.get("target_id"), str) and c["target_id"] for c in claims) and len({c["target_id"] for c in claims}) == len(claims)
            and isinstance(counts, dict) and set(counts) == set(CLAIM_STATUSES) and all(type(n) is int for n in counts.values())
            and v.get("track") == "original_code" and v.get("package_status") in PACKAGE_STATUSES and isinstance(v.get("basis"), dict)
            and type(v.get("total_targets")) is int and v["total_targets"] == len(claims)
            and all(counts[s] == sum(c["status"] == s for c in claims) for s in CLAIM_STATUSES)):
        return False
    status = v["package_status"]
    stale = [c.get("blocker_code") == "stale_or_invalid" for c in claims]
    if status == "stale_or_invalid" or any(stale):  # a problem with the package stops every claim at tier 1, and only it does
        return status == "stale_or_invalid" and all(stale) and all(c["status"] == "unverifiable_blocked" for c in claims)
    if status == "blocked":  # a blocker on every target (or no code to run, which a submitted run can't have)
        return bool(claims) and all(c["status"] == "unverifiable_blocked" and c.get("blocker_code") in BLOCKERS for c in claims)
    implied = _implied(v, run)
    if status == "inconclusive":  # facts verdict.json records only in its reason (no run, an incomplete run) make any package so
        return implied != "failed_reproduction"
    return status == implied


def _implied(v: dict[str, Any], run: dict[str, Any]) -> str:
    """The status verdict.decide_package gives a package that ran (completely) on these claims, from its rule on failed claims
    on, with the confinement and repeatability of ``run``: what the claims imply when no fact verdict.json records only in its
    reason decides it."""
    claims = v["claims"]
    verified = [c for c in claims if c["status"] in ("verified", "verified_within_rounding")]
    if v["counts"]["failed_verification"]:
        return "failed_reproduction"
    if not (verified and run.get("confined") is True and run.get("claim_determinism_status") == "identical"
            and all(c.get("provenance") in VERBATIM + TECHNICAL + TRANSLATED + CHANGED for c in verified)):
        return "inconclusive"
    if len(verified) < len(claims):
        return "partial_reproduction"
    translated, changed = (any(c.get("provenance") in kind for c in verified) for kind in (TRANSLATED, CHANGED))
    if translated or changed:
        return ("reproduced_with_translation_and_approved_changes" if translated and changed else
                "reproduced_with_translation" if translated else "reproduced_with_approved_changes")
    return "reproduced_with_technical_adaptations" if any(c.get("provenance") in TECHNICAL for c in verified) else "reproduced_original"


def _status_as_official(p: dict[str, Any], v: dict[str, Any]) -> bool:
    """Whether the preliminary status differs from the official one only as their claims do. Both are computed on the same
    package and run, so every fact about them is shared: a validation problem, the code, the run and whether it completed,
    confinement and repeatability. Only claims the model decided differ."""
    ps, vs = p["package_status"], v["package_status"]
    same_claims = all(not _differ(c, o) for c, o in zip(p["claims"], v["claims"]))
    # a claim the model's mapping decided is past the confirmation step, so never blocked at tier 2: nor is its package
    may_block = not any(o.get("blocker_code") == "unconfirmed_mapping" for o in v["claims"])
    if vs in ("stale_or_invalid", "blocked", "failed_reproduction") or ps == "stale_or_invalid" or same_claims:
        return ps == vs
    if vs in POSITIVE:  # nothing but its claims decided the official status: so the claims alone decide the preliminary one
        return ps == _implied(p, v)
    if v.get("reason") == NO_TARGET_VERIFIED and not any(c["status"] in ("verified", "verified_within_rounding") for c in v["claims"]):
        # inconclusive only because no claim verified: the preliminary claims decide it (blocked if a blocker covers each)
        return ps == _implied(p, v) or (ps == "blocked" and may_block)
    return ps not in POSITIVE and (ps != "blocked" or may_block)  # inconclusive for a fact the claims don't show (an incomplete run): the preliminary one is too


def _differ(c: dict[str, Any], official: dict[str, Any]) -> set[str]:
    """The fields in which a preliminary claim differs from the official one, but for its ``confirmation``; a missing field
    counts as null."""
    return {k for k in (set(c) | set(official)) - {"confirmation"} if c.get(k) != official.get(k)}


def _verdict(v: Any) -> dict[str, Any]:
    """The status and counts of verdict.json, refused unless they follow from its claims. Nothing else of it reaches the notes."""
    if isinstance(v, dict) and v.get("policy") == OLD_VERDICT_POLICY:
        raise Refused(f"the archived `verdict.json` follows `{OLD_VERDICT_POLICY}`; {OLD_POLICY_HINT}")
    if not (isinstance(v, dict) and v.get("policy") == VERDICT_POLICY and _follows(v, v)):
        raise Refused("the archived `verdict.json` has values this repository doesn't accept")
    return {"policy": VERDICT_POLICY, "package_status": v["package_status"], "total": len(v["claims"]),
            "counts": {s: v["counts"][s] for s in CLAIM_STATUSES}}


def provisional_summary(p: Any, v: dict[str, Any]) -> dict[str, Any] | None:
    """The preliminary status and counts of provisional.json, refused unless they follow from its claims and it sits next to
    this verdict.json (``v``, already checked): same basis, official status and targets, and each claim the official one
    except where the preliminary layer may decide it (_as_official). None when no claim rests on a model's unconfirmed work,
    as the preliminary result is then the official one. Nothing else of it reaches the notes."""
    if isinstance(p, dict) and p.get("policy") == OLD_PROVISIONAL_POLICY:
        raise Refused(f"the archived `provisional.json` follows `{OLD_PROVISIONAL_POLICY}`; {OLD_POLICY_HINT}")
    claims = p.get("claims") if isinstance(p, dict) else None
    ok = (isinstance(claims, list) and p.get("policy") == PROVISIONAL_POLICY and _follows(p, v)
          and p.get("official_status") == v.get("package_status") and p.get("basis") == v.get("basis")
          and [c.get("target_id") for c in claims] == [c.get("target_id") for c in v["claims"]] and _status_as_official(p, v)
          and all(c.get("confirmation") in ("person", "machine", None) for c in claims)
          and all(type(p.get(f"{who}_confirmed")) is int and p[f"{who}_confirmed"] == sum(c.get("confirmation") == who for c in claims)
                  for who in ("machine", "person")))
    if not ok:
        raise Refused("the archived `provisional.json` has values this repository doesn't accept")
    for i, (c, official) in enumerate(zip(claims, v["claims"])):
        if not _as_official(c, official):
            tid = c.get("target_id")
            name = f"`{tid}`" if isinstance(tid, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", tid) else f"number {i + 1}"
            raise Refused(f"claim {name} of the archived `provisional.json` differs from the official one in `verdict.json` beyond what "
                          "a model's unconfirmed mapping or a suggested blocker may decide")
    if not p["machine_confirmed"]:
        return None
    return {"policy": PROVISIONAL_POLICY, "package_status": p["package_status"], "total": len(claims),
            "counts": {s: p["counts"][s] for s in CLAIM_STATUSES}, "machine_confirmed": p["machine_confirmed"],
            "person_confirmed": p["person_confirmed"]}


def _as_official(c: dict[str, Any], official: dict[str, Any]) -> bool:
    """Whether a preliminary claim may stand next to the official claim on its target. It is the official claim (but for its
    ``confirmation``) unless the official claim stopped at
    - a model's mapping no person confirmed (``unconfirmed_mapping``): counted, labelled machine, it may decide the claim
      differently (DECIDED), but not the facts of the run, and a claim it decided either has a status of its own or stops
      at a value that can't be compared (AFTER_CONFIRMATION); or, for a figure, it may leave the claim awaiting a person's
      attestation (``figure_pending_visual``), unlabelled, as no one stands behind it;
    - a target without a mapping (``no_mapping``) that a suggested blocker covers: counted as accepted, labelled machine, the
      claim is blocked by that suggestion, which must be one a person could declare."""
    differ = _differ(c, official)
    machine = c.get("confirmation") == "machine"
    if official.get("status") == "unverifiable_blocked" and official.get("blocker_code") == "unconfirmed_mapping":
        if machine:  # the model's mapping decided it: past the confirmation step, so not stopped before or at it
            code = c.get("blocker_code")
            return differ <= DECIDED and (code in AFTER_CONFIRMATION if c.get("status") == "unverifiable_blocked" else code is None)
        return c.get("confirmation") is None and (not differ or (
            differ <= {"reason", "blocker_code"} and c.get("type") == "figure" and c.get("blocker_code") == "figure_pending_visual"))
    suggested = official.get("suggested_blocker")
    if official.get("status") == "unverifiable_blocked" and official.get("blocker_code") == "no_mapping" and isinstance(suggested, str) and suggested and machine:
        return differ <= {"reason", "blocker_code", "suggested_blocker"} and c.get("blocker_code") in DECLARABLE and c.get("suggested_blocker") is None
    if differ or machine:
        return False
    # unchanged: labelled person only if a person's mapping or declaration could have decided it, never for a stop before
    # the mapping is reached (no mapping, no run, a failed entrypoint, a figure awaiting attestation, ...)
    code = c.get("blocker_code")
    return c.get("confirmation") is None or c.get("status") != "unverifiable_blocked" or code in AFTER_CONFIRMATION or code in DECLARABLE


def _version(release: dict[str, Any]) -> int | None:
    m = re.search(r"\bv(\d+)\b", release.get("name") or "")
    return int(m.group(1)) if m else None


_WRONG = object()  # no licence value equals it


def _policy_licence(f: dict[str, Any], code: list[str], generated: dict[str, str] = GENERATED) -> object:
    """The licence policy reprocrowd-licensing/1 gives this entry (any listed code licence for code), or _WRONG if the
    entry's kind or rights contradict the policy (third-party rights only for the article's material and inputs)."""
    kind = f.get("kind")
    if not isinstance(kind, str) or generated.get(str(f.get("path")), kind) != kind or f.get("rights") != ("third-party" if kind in THIRD_PARTY_KINDS else "ours"):
        return _WRONG
    if f.get("rights") != "ours":
        return None
    if f.get("kind") in ("script", "code"):
        return f.get("license") if f.get("license") in code else None
    return "CC-BY-4.0" if f.get("kind") in ("output", "report") else "CC0-1.0"


def _release_body(pilot: dict[str, Any], s: dict[str, Any], code: str, author: str, issue: int, files: list[tuple[str, int, str]]) -> str:
    synthetic = "> [!CAUTION]\n> **SYNTHETIC test fixture — not a research result.**\n\n" if pilot.get("synthetic") else ""
    rows = "\n".join(f"| `{n}` | {size} | `{sha}` |" for n, size, sha in files)
    return (f"{synthetic}> [!WARNING]\n> {disclaimer(s.get('track'), s.get('code_origin'))}\n\n"
            f"**Run v{s['version']}** of reproduction `{pilot['reproduction_id']}` (run key `{pilot['run_key']}`) of "
            f"{doi_url(pilot['paper']['doi'])}, submitted by [{author}](https://github.com/{author}) in #{issue}.\n\n"
            f"{_summary_text(s)}\n\n| File | Bytes | SHA-256 |\n|---|---:|---|\n{rows}\n\n"
            f"Licences (policy `reprocrowd-licensing/1`, each file listed in `licenses.json`): metadata and `pilot.json` CC0-1.0; "
            f"report, comparison, evidence and outputs CC-BY-4.0; new analysis code {code}. The article's material and the input "
            "data and code keep their original licences.\n\n"
            f"{release_mark(pilot['tag'])}\n<!-- reprocrowd-pilot-issue:{issue} -->\n<!-- reprocrowd-summary: {json.dumps(s, sort_keys=True)} -->\n")


def _label(api: Api, repo: str, number: int, pilot: dict[str, Any]) -> None:
    names = ["reprocrowd-pilot", "unreviewed"] + (["synthetic"] if pilot.get("synthetic") else [])
    for name in names:
        if api.request("GET", f"/repos/{repo}/labels/{name}", ok=(200, 404)).status_code == 404:
            color, desc = LABELS[name]
            api.request("POST", f"/repos/{repo}/labels", ok=(201, 422), json={"name": name, "color": color, "description": desc})
    api.request("POST", f"/repos/{repo}/issues/{number}/labels", json={"labels": names})


def copied_runs(releases: Iterable[dict[str, Any]], rid: str) -> list[dict[str, Any]]:
    """A reproduction's runs copied into the pilots repository, newest first, read from its releases: issue bodies can be
    edited by their authors, releases can't. Each run: its summary, version, tag, url, date and the issue it was copied
    for (release_issue)."""
    runs = []
    for r in releases:
        body = r.get("body") or ""
        m = SUMMARY_RE.search(body)
        if r.get("draft") or not (r.get("tag_name") or "").startswith(rid + "-") or not m or _version(r) is None:
            continue
        runs.append({**json.loads(m.group(1)), "version": _version(r), "tag": r["tag_name"], "url": r["html_url"],
                     "date": (r.get("published_at") or "")[:10], "issue": release_issue(r)})
    return sorted(runs, key=lambda r: -r["version"])


def release_issue(release: dict[str, Any]) -> int | None:
    """The issue a copied (published) release of the pilots repository was made for."""
    m = ISSUE_OF_RE.search(release.get("body") or "")
    return int(m.group(1)) if m and not release.get("draft") else None


def owner_issue(releases: Iterable[dict[str, Any]], rid: str) -> int | None:
    """The issue that owns a reproduction: the one its copied releases name. Any published release of the reproduction
    that names an issue counts, with or without a summary (the Action refuses runs for any other issue)."""
    return next((n for r in releases if (r.get("tag_name") or "").startswith(rid + "-") and (n := release_issue(r)) is not None), None)


def _machine_label(api: Api, repo: str, issue: dict[str, Any], latest: dict[str, Any] | None) -> None:
    """The issue carries MACHINE_LABEL while its latest copied run's preliminary result rests on machine-confirmed claims. GitHub
    label names ignore case, so the label counts in any case and is removed by the name the issue gives it."""
    want = bool(latest and latest.get("provisional"))
    have = [n for label in issue.get("labels") or [] if isinstance(label, dict) and isinstance(n := label.get("name"), str) and n.lower() == MACHINE_LABEL]
    if want == bool(have):
        return
    number = issue["number"]
    if not want:
        for name in have:
            api.request("DELETE", f"/repos/{repo}/issues/{number}/labels/{name}", ok=(200, 404))
        return
    if api.request("GET", f"/repos/{repo}/labels/{MACHINE_LABEL}", ok=(200, 404)).status_code == 404:
        color, desc = LABELS[MACHINE_LABEL]
        api.request("POST", f"/repos/{repo}/labels", ok=(201, 422), json={"name": MACHINE_LABEL, "color": color, "description": desc})
    api.request("POST", f"/repos/{repo}/issues/{number}/labels", json={"labels": [MACHINE_LABEL]})


def _update_runs(api: Api, repo: str, number: int, rid: str) -> None:
    runs = copied_runs(api.paged(f"/repos/{repo}/releases"), rid)
    issue = api.json("GET", f"/repos/{repo}/issues/{number}")
    _machine_label(api, repo, issue, runs[0] if runs else None)
    lines = [RUNS_START]
    if runs:
        latest = runs[0]
        lines += [f"### Latest run: v{latest['version']} ({latest['date']})", "", _summary_text(latest), "",
                  "### All runs", "", "| Run | Date | Exact | Within | Release |", "|---|---|---:|---:|---|"]
        lines += [f"| v{r['version']} | {r['date']} | {r['match']}/{r['numeric']} | {r['within']} | [{r['tag']}]({r['url']}) |" for r in runs[:100]]
    lines.append(RUNS_END)
    old = issue.get("body") or ""
    section = "\n".join(lines)
    if RUNS_START in old and RUNS_END in old:
        new = old[:old.index(RUNS_START)] + section + old[old.index(RUNS_END) + len(RUNS_END):]
    else:
        new = old.rstrip() + "\n\n" + section + "\n"
    if len(new) > 65_000:  # GitHub's limit; cutting could drop the end marker. The runs stay listed in the releases and comments.
        print(f"The table of runs doesn't fit in #{number}'s description; left unchanged.")
        return
    api.request("PATCH", f"/repos/{repo}/issues/{number}", json={"body": new})


def main() -> None:
    """The Action: on a new comment, or on a manual run for one issue (workflow_dispatch with inputs.issue)."""
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        event = json.load(f)
    repo = os.environ["GITHUB_REPOSITORY"]
    api = Api(os.environ["GITHUB_TOKEN"], os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    if "comment" in event:
        pairs = [(event["issue"], event["comment"])]
    else:
        number = int(event["inputs"]["issue"])
        issue = api.json("GET", f"/repos/{repo}/issues/{number}")
        pairs = [(issue, c) for c in api.paged(f"/repos/{repo}/issues/{number}/comments")]
    for issue, comment in pairs:
        reply = handle(api, repo, issue, comment)
        if reply:
            print(reply.split("\n", 1)[1])


if __name__ == "__main__":
    main()
