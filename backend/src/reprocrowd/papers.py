"""A reproduction folder: one paper's Track A (original code) and Track B (recreation) packages, side by side.

    <paper>/paper.json        which sub-folder holds which track (this module's PaperFile)
    <paper>/extraction/       the trackless paper extraction package (version 2)
    <paper>/original_code/    an ordinary Track A package
    <paper>/recreation/       an ordinary Track B package

The reproduction folder is not a package, and each package stays an ordinary, separately registered package with its own
manifest, targets, runs, report and archive. ``paper.json`` is the only link: packages are never paired by their DOI.
``other_track(pkg)`` gives the other track's package for the same paper and whether its recorded result is current;
``snapshot(pkg)`` turns it into the badges a report shows for that track (other_track.json). ``update_other(pkg)`` refreshes the
other track's report and other_track.json when those badges change; nothing else in either package is changed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from . import badges, descriptive, jobs, metadata, report, verdict, versions
from .config import settings
from .errors import ApiError, conflict, invalid, not_found
from .package import MANIFEST, Package, Registry, Track, atomic_write, dump_json, sha256_file, slug
from .locks import file_lock, lock_dir, package_lock
from .schemas.automation import AutomationState
from .schemas.badges import Badge, BadgeKind, OtherTrack
from .schemas.common import Identifier, now
from .schemas.comparison import Comparison
from .schemas.exports import ResultsSchema
from .schemas.original_code import PackageVerdict
from .schemas.paper_folder import PaperChecks, PaperFile

log = logging.getLogger("reprocrowd.papers")
FILE = "paper.json"
CHOICES = "paper-checks.json"
TRACKS: tuple[Track, ...] = ("original_code", "recreation")
OTHER: dict[str, Track] = {"original_code": "recreation", "recreation": "original_code"}


class TrackResult(BaseModel):
    """One track's package of a paper and the result it records. Paths are absolute and given only for files that exist."""

    id: str = Field(description="registered package id")
    path: str = Field(description="package folder")
    track: Track
    current: bool = Field(description="the recorded result (comparison.json, and for Computational verdict.json) is what the "
                                      "package gives now: the checks archiving makes (report.recorded) pass")
    stale_reason: str | None = Field(default=None, description="why it is not current (no report yet, a newer run, changed inputs …)")
    report: str | None = Field(default=None, description="report.html")
    comparison: str | None = Field(default=None, description="comparison.json (absent from a blocked Track A package, which has no results)")
    verdict: str | None = Field(default=None, description="Computational verdict.json")
    descriptive: str | None = Field(default=None, description="Track A: descriptive.json, only while present and current (advisory)")
    descriptive_stale: bool = Field(default=False, description="Track A: descriptive.json is present but out of date or unreadable")


CHECKS: dict[BadgeKind, Track] = {"computational": "original_code", "descriptive": "original_code", "recreation": "recreation"}


class CheckResult(BaseModel):
    # paused, failed, interrupted and cancelled are the automated workflow's own statuses, as its card shows them.
    status: Literal["in_progress", "skipped", "blocked", "ready", "running", "paused", "failed", "interrupted", "cancelled", "stale",
                    "completed"]
    detail: str = ""
    needs_scripts: bool = False
    badge: Badge | None = None
    attempts: str | None = None
    coverage: str | None = None
    evidence: str | None = None


class ExtractionStatus(BaseModel):
    package_id: str
    path: str
    status: Literal["not_started", "running", "completed", "stale", "failed", "paused", "cancelled", "interrupted"]
    stage: str | None = None
    detail: str = ""
    target_count: int = 0
    bundle_count: int = 0
    same_result_groups: int = 0
    main_claims_count: int = 0
    latest_snapshot: int | None = None
    latest_snapshot_sha256: str | None = None
    has_unsnapshotted_changes: bool = False


class PaperSummary(BaseModel):
    fresh_tracks: list[Track] = Field(default_factory=list, description="registered tracks that have never had targets")
    extraction_folder: str | None = None
    extraction: ExtractionStatus | None = None
    title: str | None = None
    scripts: int = 0
    data_files: int = 0
    folders: dict[Track, str]
    selected: list[BadgeKind] | None = Field(description="the checks of interest (none yet in a new paper); null when paper-checks.json "
                                                        "can't be read, which chooses nothing")
    checks: dict[BadgeKind, CheckResult]
    path: str = Field(description="reproduction folder")
    identifier: Identifier | None = None
    packages: dict[Track, TrackResult | None] = Field(description="track → its package; null when its folder holds no registered package of that track")


def read(root: Path) -> PaperFile | None:
    """The paper.json of a folder, or None if there is none or it can't be read."""
    try:
        root = root.resolve()
        path = root / FILE
        if not settings().path_allowed(path) or versions.regular_stat(root, path) is None:
            return None
        paper = versions.read("paper", json.loads(path.read_bytes()))
        assert isinstance(paper, PaperFile)
        return paper
    except (OSError, ValueError):
        return None


def _registered(root: Path, by_root: dict[Path, Package] | None = None) -> Package | None:
    resolved = root.resolve()
    if by_root is not None:
        return by_root.get(resolved)
    return next((p for p in Registry().list() if p.root.resolve() == resolved), None)


def _listed_package(paper: PaperFile, paper_root: Path, track: str | None, by_root: dict[Path, Package] | None = None) -> Package | None:
    """Match the listed folder and manifest track, including a trackless extraction."""
    folder = paper.folder(paper_root, track) if track else paper.extraction_folder(paper_root)
    if folder is None or folder.resolve() != folder or versions.regular_stat(folder, folder / MANIFEST) is None:
        return None
    pkg = _registered(folder, by_root)
    try:
        return pkg if pkg is not None and pkg.load().reprocrowd.track == track else None
    except (ApiError, OSError, ValueError):
        return None


def extraction_package(root: Path, by_root: dict[Path, Package] | None = None) -> Package | None:
    """The registered trackless package explicitly listed in paper.json."""
    root = root.expanduser().resolve()
    paper = read(root)
    return _listed_package(paper, root, None, by_root) if paper else None


def require_extraction(root: Path) -> Package:
    """Resolve a paper operation with the same path and version errors as the overview."""
    root = root.expanduser().resolve()
    pkg = _listed_package(_load(root), root, None)
    if pkg is None:
        raise not_found("paper extraction package", str(root))
    return pkg


def extraction_for(pkg: Package) -> Package | None:
    """Resolve the extraction only for a track listed under its own name."""
    track = pkg.load().reprocrowd.track
    root = pkg.root.resolve()
    paper = read(root.parent)
    if not track or not paper or paper.folder(root.parent, track) != root:
        return None
    return _listed_package(paper, root.parent, None)


def missing_extraction(pkg: Package) -> bool:
    """Whether ``pkg`` is a track listed under its own name in a v2 paper whose declared extraction package is missing, unregistered, or unreadable."""
    track = pkg.load().reprocrowd.track
    root = pkg.root.resolve()
    paper = read(root.parent)
    if not track or not paper or paper.folder(root.parent, track) != root or paper.extraction_folder(root.parent) is None:
        return False
    return _listed_package(paper, root.parent, None) is None


def _edited(pkg: Package, m) -> str | None:
    """A recorded file that isn't the one the report registered (edited or removed since)."""
    recorded = {r.path: r for r in m.resources}
    for rel in (report.COMPARISON, verdict.FILE):
        p = pkg.path(rel)
        r = recorded.get(rel)
        if p.is_file() != (r is not None) or (r is not None and r.hash != f"sha256:{sha256_file(p)}"):
            return f"{rel} changed since the report; regenerate the report"
    return None


def _execution(pkg: Package, m, outdated: str | None) -> tuple[Comparison | None, PackageVerdict | None, str | None]:
    """Use the same requirements for execution evidence in the overview, badges and interpretations."""
    if m.get("report") is None or not pkg.path(report.REPORT).is_file():
        return None, None, "there is no report yet"
    try:
        if reason := outdated or _edited(pkg, m):
            return None, None, reason
        cmp, v = report.recorded(pkg)
        return cmp, v, None
    except ApiError as e:
        return None, None, e.message
    except Exception as e:  # a lookup never fails because of the package it looks at
        log.warning("recorded result of %s unreadable", pkg.id, exc_info=True)
        return None, None, f"the recorded result can't be read ({e})"


def current_execution(pkg: Package) -> tuple[Comparison | None, PackageVerdict | None, str | None]:
    """Read while holding the extraction and check locks. Descriptive has its own freshness rules."""
    return _execution(pkg, pkg.load(), _outdated(pkg))


def _result(pkg: Package, outdated: str | None) -> tuple[TrackResult, Comparison | None, PackageVerdict | None]:
    """What a package records now, plus the verified comparison/verdict when current. Never raises for stale/incomplete.
    ``outdated``: ``_outdated(pkg)``, found before taking the package's lock."""
    m = pkg.load()
    track = m.reprocrowd.track
    if track not in TRACKS:
        raise conflict("track_mismatch", f"{pkg.id} has no track")

    def existing(rel: str) -> str | None:
        p = pkg.path(rel)
        return str(p) if p.is_file() else None

    cmp, v, reason = _execution(pkg, m, outdated)
    desc = None
    if track == "original_code" and existing(descriptive.FILE):
        try:
            stale, _ = descriptive.staleness(pkg)
        except Exception:
            log.warning("descriptive check of %s unreadable", pkg.id, exc_info=True)
            stale = True
        desc = None if stale else existing(descriptive.FILE)
    tr = TrackResult(id=pkg.id, path=str(pkg.root), track=track, current=reason is None, stale_reason=reason,
                     report=existing(report.REPORT), comparison=existing(report.COMPARISON),
                     verdict=existing(verdict.FILE) if track == "original_code" else None,
                     descriptive=desc,
                     descriptive_stale=track == "original_code" and desc is None and existing(descriptive.FILE) is not None)
    return tr, cmp, v


def result(pkg: Package) -> TrackResult:
    """What a package records now. Read-only; never raises for a stale or incomplete package."""
    return _result(pkg, _outdated(pkg))[0]


def _outdated(pkg: Package) -> str | None:
    """Why nothing the check made counts any more: the extraction it shares with the paper's other checks has changed, or the AI settings it
    was made with. Reads the extraction package too, so call it before taking this package's lock."""
    from . import ai_settings, shared_extraction

    try:
        return shared_extraction.outdated(pkg) or ai_settings.outdated(pkg)
    except (ApiError, OSError, ValueError):
        log.warning("the extraction that %s shares is unreadable", pkg.id, exc_info=True)
        return "The paper's extraction can't be read, so it isn't known whether this check's results still count."


def _reviewing(pkg: Package, outdated: str | None, state: AutomationState | None) -> bool:
    """Whether the check only waits for its targets to be reviewed, so that a change leaves nothing of it out of date."""
    from . import shared_extraction

    return outdated != shared_extraction.UNAVAILABLE and shared_extraction.reviewing(pkg, state)


def superseded(pkg: Package, outdated: str | None, at: datetime | None) -> bool:
    """Whether a failure or stop at ``at`` no longer counts. What a check is made from being out of date puts everything below it out of
    date, however that ended. Once the check took the changed extraction, only what ended before that is; a later failure is of the new one.
    ``outdated``: ``_outdated(pkg)``."""
    from . import ai_settings, extraction_stage, shared_extraction

    if outdated is None:
        return False
    if outdated != shared_extraction.RERUN or at is None or ai_settings.outdated(pkg):
        return True
    ref = extraction_stage.snapshot_ref(pkg)
    return ref is None or at < ref.applied_at


def outdated_work(pkg: Package) -> str | None:
    """Why what a check made no longer counts, as its status on the paper's page says, or None. Call it before taking the package's lock."""
    from . import automation

    if pkg.load().reprocrowd.track not in TRACKS or not (outdated := _outdated(pkg)):
        return None
    return None if _reviewing(pkg, outdated, automation.status(pkg)) else outdated


def _sibling(pkg: Package) -> Package | None:
    """The other track's registered package for the same paper (see other_track)."""
    try:
        track = pkg.load().reprocrowd.track
    except (ApiError, OSError, ValueError):
        return None
    if track not in TRACKS:
        return None
    pkg_root = pkg.root.resolve()
    paper_root = pkg_root.parent
    paper = read(paper_root)
    folder = paper.folder(paper_root, track) if paper is not None else None
    if paper is None or folder is None or folder.resolve() != pkg_root:
        return None
    return _listed_package(paper, paper_root, OTHER[track])


def sibling_package(pkg: Package) -> Package | None:
    """The other track's registered package for the same paper, or None."""
    return _sibling(pkg)


def _matches_recipe(runs, recipe: str) -> bool:
    from .curation import ran_recipe

    used = [r for r in runs if not r.disabled and any(not e.disabled for e in r.entries)]
    return bool(used) and all(ran_recipe(r, recipe) for r in used)


def copy_matching_targets(pkg: Package, extraction: str, *, recipe: str | None = None) -> bool:
    """Copy curated targets from the sibling track when its referenced extraction has the exact same content SHA-256
    as ``extraction`` in ``pkg``. ``recipe``: the recipe someone chose for the targets; the targets are
    copied then only if every enabled one that a model extracted comes from it, so that the choice isn't passed over. None: whatever recipe they come from. Runs at curation time before Track B blinding/codegen/run. Returns True when copied."""
    from .curation import Curation
    from .schemas.curation import Ref, TargetsFile, with_ancestors

    cur = Curation(pkg, "targets")
    with pkg.locked():
        f = cur.load()
        if f.manual or f.llm_runs or f.last_item or f.last_run:
            return False
        my_ex = pkg.load().get(extraction)
        if my_ex is None or my_ex.reprocrowd.kind != "extraction" or not pkg.path(my_ex.path).is_file():
            return False
        my_hash = f"sha256:{sha256_file(pkg.path(my_ex.path))}"

    sibling = _sibling(pkg)
    if sibling is None:
        return False

    with sibling.locked():
        try:
            sib_m = sibling.load()
            sib_track = sib_m.reprocrowd.track
            sib_hashes = {
                r.name: f"sha256:{sha256_file(sibling.path(r.path))}"
                for r in sib_m.by_kind("extraction")
                if sibling.path(r.path).is_file()
            }
            matching = {name for name, digest in sib_hashes.items() if digest == my_hash}
            if not matching:
                return False
            sib_cur = Curation(sibling, "targets")
            sib_f = sib_cur.load()
        except (ApiError, OSError, ValueError):
            return False

        effective = sib_cur._effective_of(sib_f, include_disabled=False)
        if not effective:
            return False
        # Require every enabled target to cite an extraction whose content SHA-256 matches this package's extraction.
        # Unreferenced manual targets (e.g. hand-added test targets with no extraction ref) are never copied.
        for item, _ in effective:
            if not item.refs or any(ref.extraction not in matching for ref in item.refs):
                return False
        if recipe is not None and not _matches_recipe(sib_f.llm_runs, recipe):
            return False
        active_bundle_ids = {item.bundle for item, _ in effective if item.bundle is not None}
        active_bundles = with_ancestors(sib_f.bundles, active_bundle_ids)
        if any(ref.extraction not in matching for b in active_bundles for ref in b.refs):
            return False

        def rebind_refs(refs: list[Ref]) -> list[Ref]:
            return [r.model_copy(update={"extraction": extraction}) for r in refs]

        def rebind_edit(edit: dict | None) -> dict | None:
            if not edit or "refs" not in edit or not isinstance(edit["refs"], list):
                return dict(edit) if edit else None
            rebound = [
                (r | {"extraction": extraction}) if isinstance(r, dict) else r
                for r in edit["refs"]
            ]
            return {**edit, "refs": rebound}

        copied_runs = []
        copied_run_ids: set[str] = set()
        for r in sib_f.llm_runs:
            orig_ex = r.request.get("extraction")
            if orig_ex not in matching:
                continue
            refs_ok = all(
                all(ref.extraction in matching for ref in e.base.refs)
                and all(
                    isinstance(er, dict) and er.get("extraction") in matching
                    for er in ((e.edit or {}).get("refs") or ())
                )
                for e in r.entries
            )
            if not refs_ok:
                continue
            entries = [
                e.model_copy(update={
                    "base": e.base.model_copy(update={"refs": rebind_refs(e.base.refs)}),
                    "edit": rebind_edit(e.edit),
                })
                for e in r.entries
            ]
            req = {
                **r.request,
                "extraction": extraction,
                "copied_from": {"package": sibling.id, "track": sib_track, "extraction": orig_ex, "sha256": my_hash},
            }
            copied_runs.append(r.model_copy(update={"request": req, "entries": entries}))
            copied_run_ids.add(r.id)

        note_tag = f"Copied from sibling track ({sib_track})"
        copied_manual = []
        for item in sib_f.manual:
            if not item.refs or any(ref.extraction not in matching for ref in item.refs):
                continue
            note = f"{item.note}; {note_tag}" if (item.note or "").strip() else note_tag
            copied_manual.append(item.model_copy(update={"refs": rebind_refs(item.refs), "note": note}))

        used_bundles = {item.bundle for item in copied_manual if item.bundle}
        for r in copied_runs:
            for e in r.entries:
                if e.base.bundle:
                    used_bundles.add(e.base.bundle)
                if e.edit and isinstance(e.edit.get("bundle"), str):
                    used_bundles.add(e.edit["bundle"])
        copied_bundles = [
            b.model_copy(update={
                "refs": rebind_refs(b.refs),
                "run": b.run if b.run in copied_run_ids else None,
            })
            for b in with_ancestors(sib_f.bundles, used_bundles)
            if all(ref.extraction in matching for ref in b.refs)
        ]

        copied = TargetsFile(manual=copied_manual, llm_runs=copied_runs, bundles=copied_bundles)
        cur._mark_issued(copied)
        expected_ids = {item.id for item, _ in effective}
        copied_effective = cur._effective_of(copied, include_disabled=False)
        copied_ids = {item.id for item, _ in copied_effective}
        if not copied_effective or copied_ids != expected_ids:
            return False

    with pkg.locked():
        f_now = cur.load()
        if f_now.manual or f_now.llm_runs or f_now.last_item or f_now.last_run:
            return False
        ex_now = pkg.load().get(extraction)
        if ex_now is None or not pkg.path(ex_now.path).is_file():
            return False
        if f"sha256:{sha256_file(pkg.path(ex_now.path))}" != my_hash:
            return False
        cur._save(copied)
        if copied.manual or any(r.disabled or any(e.edit or e.disabled for e in r.entries) for r in copied.llm_runs):
            from . import package_provenance
            package_provenance.record_person_change(pkg, "extraction", "copied_edits")
        log.info("copied targets for %s from sibling %s (%s)", pkg.id, sibling.id, my_hash)
        return True


def other_track(pkg: Package) -> TrackResult | None:
    """The other track's package for the same paper, with its current result; None when the package isn't in a reproduction folder
    (``paper.json`` in its parent folder, listing it for its own track), the paper lists no other track, or that folder holds
    no registered package of the other track. Packages without a track are never paired."""
    other = _sibling(pkg)
    try:
        return result(other) if other is not None else None
    except (ApiError, OSError, ValueError):  # removed or broken since it was found
        return None


def snapshot(pkg: Package) -> OtherTrack | None:
    """The other track's badges for this package's report, or None when there is no other track. Reads the other package
    (and takes its lock), so call it before taking this package's lock: two reports written at once could otherwise deadlock."""
    sibling = _sibling(pkg)
    if sibling is None:
        return None
    outdated = _outdated(sibling)
    with sibling.locked():  # its files read as one state
        try:
            other = _result(sibling, outdated)[0]
        except (ApiError, OSError, ValueError):  # removed or broken since it was found
            return None
        missing = "There is no report yet." if other.report is None else None

        def read(kind, model, path, stale: str, parse):
            if not other.current or not path:
                return badges.not_assessed(kind, missing or stale)
            try:
                raw = Path(path).read_bytes()
                return parse(versions.read("comparison", json.loads(raw)) if model is Comparison else model.model_validate_json(raw))
            except (OSError, ValueError):
                log.warning("%s of %s unreadable", path, other.id, exc_info=True)
                return badges.not_assessed(kind, "Its recorded result can't be read.")

        if other.track == "original_code":
            bs = [read("computational", PackageVerdict, other.verdict, "Its recorded verdict isn't current.", badges.computational)]
            # the descriptive check doesn't depend on the run or the report: current while descriptive.json is
            try:
                bs.append(badges.descriptive(versions.read("descriptive", json.loads(Path(other.descriptive).read_bytes()))) if other.descriptive
                          else badges.not_assessed("descriptive", "Its descriptive check is out of date." if other.descriptive_stale else "Not run."))
            except (OSError, ValueError):
                log.warning("descriptive check of %s unreadable", other.id, exc_info=True)
                bs.append(badges.not_assessed("descriptive", "Its descriptive check can't be read."))
        else:
            bs = [read("recreation", Comparison, other.comparison, "Its recorded comparison isn't current.", badges.recreation)]
    return OtherTrack(package_id=other.id, track=other.track, folder=Path(other.path).name, taken_at=now(), current=other.current,
                      has_report=other.report is not None, badges=bs)


def _refresh_other_track(target: Package) -> None:
    if versions.check(target.root).access != "writable":
        return
    fresh = snapshot(target)  # reads the sibling; outside target's lock, as write_report takes it
    if fresh is None:
        return
    with report.lock_for_update(target):
        jobs.ensure_idle(target)
        stored = report.stored_other_track(target)
        if stored is not None and stored.taken_at > fresh.taken_at:
            return
        if stored is not None and stored.model_dump(exclude={"taken_at"}) == fresh.model_dump(exclude={"taken_at"}):
            # The same badge can hide a different estimate or method. Withdraw any interpretation of the old evidence.
            report.reconcile(target)
            return
        html = report.render_html(target, other=fresh)
        with target.edit() as m:
            report._put_report(target, m, html)
            report._put_other_track(target, m, fresh)


def update_other(pkg: Package) -> None:
    """After this package's result changed (its report, its descriptive check): if the other track's report shows other badges
    for it than it now has, record and show the new ones there. Call it without holding this package's lock. Never raises: a
    report that can't be re-rendered (out of date itself) is left as it is."""
    try:
        other = other_track(pkg)
        if other is None:
            return
        if other.report is not None:
            try:
                _refresh_other_track(Registry().get(other.id))
            except ApiError as e:
                log.info("the other track's report of %s was left as it is: %s", pkg.id, e.message)
            except Exception:
                log.warning("could not update the other track's report of %s", pkg.id, exc_info=True)
        # The sibling may have finished a check since we took its snapshot. A Descriptive
        # check can change the badges here even when the sibling has no report of its own.
        if pkg.path(report.REPORT).is_file():
            _refresh_other_track(pkg)
    except ApiError as e:
        log.info("the other track's report of %s was left as it is: %s", pkg.id, e.message)
    except Exception:
        log.warning("could not update the other track's report of %s", pkg.id, exc_info=True)


def linked_root(pkg: Package, track: Track | None) -> str | None:
    root = pkg.root.resolve()
    paper = read(root.parent)
    if paper and (paper.folder(root.parent, track) if track else paper.extraction_folder(root.parent)) == root:
        return str(root.parent)
    return None


def _is_link(path: Path, st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or os.path.isjunction(path)


def _link_free_regular(pkg: Package, rel: str, *, require_single_link: bool = True) -> Path | None:
    """Return resolved path when ``pkg.path(rel)`` is a link-free regular file inside ``pkg.root``."""
    root = pkg.root.resolve()
    try:
        p = pkg.path(rel)
    except ApiError:
        return None
    parts = p.relative_to(pkg.root).parts
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            return None
        if _is_link(cur, st) or not stat.S_ISDIR(st.st_mode):
            return None
    target = cur / parts[-1]
    try:
        st = target.lstat()
    except OSError:
        return None
    if _is_link(target, st) or not stat.S_ISREG(st.st_mode):
        return None
    if require_single_link and st.st_nlink != 1:
        return None
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return resolved


def _link_free_dir(root: Path, rel_dir: str) -> Path | None:
    """Return path when ``root / rel_dir`` (and every existing component under ``root``) is a link-free directory."""
    root_resolved = root.resolve()
    cur = root_resolved
    for part in Path(rel_dir).parts:
        cur = cur / part
        if os.path.lexists(cur):
            try:
                st = cur.lstat()
            except OSError:
                return None
            if _is_link(cur, st) or not stat.S_ISDIR(st.st_mode):
                return None
    try:
        resolved = cur.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root_resolved):
        return None
    return cur


def _read_regular_bytes(path: Path, *, require_single_link: bool = True) -> bytes | None:
    """Read bytes from an already-validated regular file without following a trailing symlink."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (require_single_link and st.st_nlink != 1):
            return None
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return f.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _copy_verified_atomic(src_path: Path, dest_dir: Path, dest_path: Path, expected_hash: str, label: str) -> None:
    """Copy a validated regular file atomically into ``dest_dir`` and verify SHA-256 before moving into place."""
    if os.path.lexists(dest_path):
        raise conflict("package_invalid", f"destination path {dest_path.name} already exists or is a link")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        src_fd = os.open(src_path, flags)
    except OSError as e:
        raise conflict("package_invalid", f"{label} is not a readable regular file") from e
    tmp_path: Path | None = None
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise conflict("package_invalid", f"{label} is not a regular single-link file")
        dst_fd, tmp_name = tempfile.mkstemp(dir=dest_dir, prefix=f".{dest_path.name}.")
        tmp_path = Path(tmp_name)
        h = hashlib.sha256()
        with os.fdopen(src_fd, "rb") as src, os.fdopen(dst_fd, "wb") as dst:
            src_fd = -1
            for chunk in iter(lambda: src.read(1 << 20), b""):
                h.update(chunk)
                dst.write(chunk)
        if f"sha256:{h.hexdigest()}" != expected_hash:
            raise conflict("package_invalid", f"{label} changed while copying")
        if os.path.lexists(dest_path):
            raise conflict("package_invalid", f"destination path {dest_path.name} appeared while copying")
        os.replace(tmp_path, dest_path)
        tmp_path = None
    finally:
        if src_fd >= 0:
            os.close(src_fd)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def copy_sibling_text(dst_pkg: Package, *, fulltext_names: list[str] | None = None,
                      copy_extractions: bool = True) -> tuple[list, list]:
    """Prefer the paper's converted texts. Fall back to the other track when extraction lacks a requested text."""
    def _fulltext_names(pkg: Package | None) -> set[str]:
        return {r.name for r in pkg.load().by_kind("fulltext")} if pkg is not None else set()

    ext_pkg = extraction_for(dst_pkg)
    ext_names = _fulltext_names(ext_pkg)
    sib_pkg = _sibling(dst_pkg)
    sib_names = _fulltext_names(sib_pkg)
    if ext_names and (fulltext_names is None or all(n in ext_names for n in fulltext_names)):
        src_pkg = ext_pkg
    elif sib_names and (fulltext_names is None or all(n in sib_names for n in fulltext_names)):
        src_pkg = sib_pkg
    elif ext_names:
        src_pkg = ext_pkg
    elif sib_pkg is not None:
        src_pkg = sib_pkg
    else:
        raise not_found("sibling", dst_pkg.id)
    assert src_pkg is not None
    return copy_text_from(src_pkg, dst_pkg, fulltext_names=fulltext_names, copy_extractions=copy_extractions)


def copy_text_from(src_pkg: Package, dst_pkg: Package, *, fulltext_names: list[str] | None = None,
                   copy_extractions: bool = True) -> tuple[list, list]:
    """Copy verified full texts and parses in canonical package lock order."""
    texts, docs = copy_verified_text(src_pkg, dst_pkg, fulltext_names=fulltext_names, copy_extractions=copy_extractions)
    return list(texts.values()), docs


def copy_verified_text(src_pkg: Package, dst_pkg: Package, *, fulltext_names: list[str] | None, copy_extractions: bool) -> tuple[dict, list]:
    """Copy verified text and conversion ancestors, keyed by original name."""
    from . import extractions
    from .schemas.document import Document
    from .schemas.manifest import ConvertedOrigin, ExtractionMeta, unsafe_parts

    first, second = sorted((src_pkg, dst_pkg), key=lambda p: str(p.root.resolve()))
    with first.locked(), second.locked():
        versions.ensure_readable(src_pkg.root)
        versions.ensure_writable(dst_pkg.root)
        jobs.ensure_idle(dst_pkg)
        src_m = src_pkg.load()
        src_fts = {r.name: r for r in src_m.by_kind("fulltext")}
        if fulltext_names is not None:
            missing = [n for n in fulltext_names if n not in src_fts]
            if missing:
                raise not_found("full text", missing[0])
            requested_names = list(fulltext_names)
        else:
            requested_names = [r.name for r in src_m.by_kind("fulltext")]

        # Transitively include conversion ancestors in topological order so ConvertedOrigin.source always remaps.
        selected: list = []
        seen_selected: set[str] = set()

        def include_with_ancestors(name: str, stack: set[str]) -> None:
            if name in stack:
                raise conflict("package_invalid", f"cyclic conversion provenance for {name} in {src_pkg.id}")
            if name in seen_selected:
                return
            r = src_fts.get(name)
            if r is None:
                raise conflict("package_invalid", f"conversion source {name} is missing in {src_pkg.id}")
            if isinstance(r.reprocrowd.origin, ConvertedOrigin):
                include_with_ancestors(r.reprocrowd.origin.source, stack | {name})
            seen_selected.add(name)
            selected.append(r)

        for name in requested_names:
            include_with_ancestors(name, set())

        # Validate every selected source fulltext before touching the destination package.
        validated_sources: list[tuple[object, Path, str]] = []
        for r in selected:
            src_path = _link_free_regular(src_pkg, r.path, require_single_link=True)
            if src_path is None:
                raise conflict("package_invalid", f"{r.path} in {src_pkg.id} is missing or not a regular file")
            basename = Path(r.path).name
            if not basename or basename in (".", "..") or "/" in basename or "\\" in basename or unsafe_parts([basename]):
                raise conflict("package_invalid", f"{r.path} in {src_pkg.id} has an invalid filename")
            if f"sha256:{sha256_file(src_path)}" != r.hash:
                raise conflict("package_invalid", f"{r.path} in {src_pkg.id} is missing or changed")
            validated_sources.append((r, src_path, basename))

        # Validate every eligible source parse extraction before touching the destination package.
        verified_extractions: list[tuple[object, Document]] = []
        if copy_extractions:
            for ex in src_m.by_kind("extraction"):
                if ex.reprocrowd.method != "parse" or not ex.reprocrowd.fulltexts:
                    continue
                if not all(n in seen_selected for n in ex.reprocrowd.fulltexts):
                    continue
                ex_src_path = _link_free_regular(src_pkg, ex.path, require_single_link=True)
                if ex_src_path is None:
                    raise conflict("package_invalid", f"{ex.path} in {src_pkg.id} is missing or not a regular file")
                ex_raw = _read_regular_bytes(ex_src_path, require_single_link=True)
                if ex_raw is None or f"sha256:{hashlib.sha256(ex_raw).hexdigest()}" != ex.hash:
                    raise conflict("package_invalid", f"{ex.path} in {src_pkg.id} changed since it was recorded")
                try:
                    doc = Document.model_validate_json(ex_raw)
                except ValueError as e:
                    raise conflict("package_invalid", f"{ex.path} in {src_pkg.id} is not a valid extraction: {e}") from e
                if doc.source.method != "parse" or doc.source.fulltexts != ex.reprocrowd.fulltexts:
                    raise conflict("package_invalid", f"{ex.path} in {src_pkg.id} does not match its recorded parse provenance")
                verified_extractions.append((ex, doc))

        name_map: dict[str, str] = {}
        copied_fts = {}
        created_files: list[Path] = []
        try:
            with dst_pkg.edit() as dst_m:
                for r, src_path, basename in validated_sources:
                    dup = next((x for x in dst_m.by_kind("fulltext") if x.hash == r.hash), None)
                    if dup is not None:
                        dup_path = _link_free_regular(dst_pkg, dup.path, require_single_link=True)
                        if dup_path is None or f"sha256:{sha256_file(dup_path)}" != dup.hash:
                            raise conflict("package_invalid", f"{dup.path} in {dst_pkg.id} is missing or changed")
                        name_map[r.name] = dup.name
                        copied_fts[r.name] = dup
                        continue
                    fulltext_dir = _link_free_dir(dst_pkg.root, "fulltext")
                    if fulltext_dir is None:
                        raise conflict("package_invalid", f"fulltext directory in {dst_pkg.id} is not a regular directory")
                    fulltext_dir.mkdir(parents=True, exist_ok=True)
                    fulltext_dir = _link_free_dir(dst_pkg.root, "fulltext")
                    if fulltext_dir is None:
                        raise conflict("package_invalid", f"fulltext directory in {dst_pkg.id} is not a regular directory")
                    rel = dst_pkg.free_path(f"fulltext/{basename}")
                    dest_path = dst_pkg.path(rel)
                    if dest_path.parent.resolve() != fulltext_dir.resolve() or os.path.lexists(dest_path):
                        raise conflict("package_invalid", f"{rel} in {dst_pkg.id} is not a valid destination path")
                    _copy_verified_atomic(src_path, fulltext_dir, dest_path, r.hash, f"{r.path} in {src_pkg.id}")
                    created_files.append(dest_path)
                    rname = Package.free_name(dst_m, r.name)
                    meta = r.reprocrowd.model_copy(deep=True, update={"added_at": now()})
                    if isinstance(meta.origin, ConvertedOrigin):
                        if meta.origin.source not in name_map:
                            raise conflict("package_invalid", f"conversion source {meta.origin.source} could not be mapped")
                        meta.origin = meta.origin.model_copy(update={"source": name_map[meta.origin.source]})
                    described = dst_pkg.describe(rname, rel, type=r.type, format=r.format,
                                                 mediatype=r.mediatype, meta=meta)
                    if described.hash != r.hash:
                        raise conflict("package_invalid", f"{rel} in {dst_pkg.id} changed after copying")
                    copied = dst_pkg.put(dst_m, described)
                    name_map[r.name] = copied.name
                    copied_fts[r.name] = copied
        except BaseException:
            for p in created_files:
                p.unlink(missing_ok=True)
            raise

        copied_exs = []
        if verified_extractions:
            for ex, doc in verified_extractions:
                mapped_fts = [name_map[n] for n in ex.reprocrowd.fulltexts]
                if mapped_fts != doc.source.fulltexts:
                    doc = doc.model_copy(update={"source": doc.source.model_copy(update={"fulltexts": mapped_fts})})
                expected_bytes = dump_json(doc)
                dst_m = dst_pkg.load()
                existing = dst_m.get(ex.name)
                if existing is not None and existing.reprocrowd.kind == "extraction":
                    ex_dst_path = _link_free_regular(dst_pkg, existing.path, require_single_link=True)
                    if ex_dst_path is None:
                        raise conflict("package_invalid", f"{existing.path} in {dst_pkg.id} is missing or not a regular file")
                    dst_raw = _read_regular_bytes(ex_dst_path, require_single_link=True)
                    if dst_raw is None or f"sha256:{hashlib.sha256(dst_raw).hexdigest()}" != existing.hash:
                        raise conflict("package_invalid", f"{existing.path} in {dst_pkg.id} changed since it was recorded")
                    if dst_raw == expected_bytes:
                        copied_exs.append(existing)
                        continue
                ex_dir = _link_free_dir(dst_pkg.root, "extractions")
                if ex_dir is None:
                    raise conflict("package_invalid", f"extractions directory in {dst_pkg.id} is not a regular directory")
                ex_name = ex.name if existing is None else Package.free_name(dst_m, ex.name)
                dest_ex_path = dst_pkg.path(dst_pkg.free_path(f"extractions/{ex_name}.json"))
                if os.path.lexists(dest_ex_path):
                    raise conflict("package_invalid", f"{dest_ex_path.name} in {dst_pkg.id} is a symbolic link")
                meta = ExtractionMeta(added_at=now(), method="parse", fulltexts=mapped_fts)
                copied_exs.append(extractions._store(dst_pkg, ex_name, doc, meta, replace=False))
        return copied_fts, copied_exs


def _check(pkg: Package, record: TrackResult, kind: BadgeKind, selected: bool, state: AutomationState | None,
           *, cmp: Comparison | None = None, v: PackageVerdict | None = None, outdated: str | None = None) -> CheckResult:
    # Never request a comparison or generate a report here. Either would reveal a blinded first attempt.
    from . import ai_settings, original_code, recreation, shared_extraction

    if kind == "descriptive":
        if record.descriptive_stale:
            why = ai_settings.outdated(pkg, ("descriptive",))
            if not why or why not in (descriptive.staleness(pkg)[1] or ""):  # the sources changed, whatever the settings are
                why = "The paper, scripts or assessment changed. Review the sources and regenerate."
            return CheckResult(status="stale", detail=why)
        if record.descriptive:
            saved = descriptive.get(pkg)
            c = saved.coverage
            return CheckResult(status="completed", badge=badges.descriptive(saved), evidence=record.descriptive,
                               detail=f"{len(c.scripts)} script{'s' if len(c.scripts) != 1 else ''} inspected, {len(c.omitted)} omitted. Paper coverage: "
                                      + ("complete." if c.paper_complete else "excerpts only."))
        if not selected:
            return CheckResult(status="skipped")
        try:
            complete, omitted_count = descriptive.check_eligibility(pkg)  # same local eligibility checks as preview, no provider
        except ApiError as e:
            if e.code != "descriptive_inputs_missing":
                raise
            # Extraction names such as "manuscript" can also contain "script".
            prefix = "no readable author scripts found among used inputs"
            if e.message.startswith(prefix):
                return CheckResult(status="blocked", needs_scripts=True,
                                   detail="Add or select readable author scripts." + e.message.removeprefix(prefix))
            return CheckResult(status="blocked", detail="Add readable paper text or parse the article.")
        return CheckResult(status="ready", detail="Review the sources and choose a model to start.",
                           coverage=None if complete else f"Partial coverage with default limits. Scripts omitted: {omitted_count}.")

    if state and state.status == "running":
        return CheckResult(status="running", detail=state.stage)
    if (active := jobs.active(pkg)) and active.type == "run":
        return CheckResult(status="running", detail="Analysis in progress.")
    if record.current:
        from . import coverage

        frozen = ResultsSchema.model_validate(pkg.read_json("results_schema.json"))
        cur_cmp = cmp if cmp is not None else (versions.read("comparison", pkg.read_json(report.COMPARISON)) if record.comparison else None)
        shown = None
        if kind == "computational":
            shown = v if v is not None else PackageVerdict.model_validate(pkg.read_json(verdict.FILE))
            status = {"blocked": "blocked", "stale_or_invalid": "stale"}.get(shown.package_status, "completed")
            badge = badges.computational(shown)
            check = CheckResult(status=status, badge=badge, evidence=record.report, detail=badge.line)
        else:
            check = CheckResult(status="completed", badge=badges.recreation(cur_cmp), evidence=record.report)
        scope = coverage.build(frozen, cur_cmp, shown)
        omitted = f"{scope.left_out} left out" if scope.recorded else "earlier selection not recorded"
        check.coverage = f"{scope.selected} selected · {omitted} · {scope.unchecked_count} unchecked"
        return check
    if record.report:
        reason = record.stale_reason or "Regenerate the report."
        return CheckResult(status="stale", detail=_sentence(reason))
    if not selected:
        return CheckResult(status="skipped")
    if outdated and outdated != shared_extraction.RERUN and not _reviewing(pkg, outdated, state):
        return CheckResult(status="stale", detail=outdated)  # however its last run ended: that was with other targets
    if state and (state.problem or state.status in ("failed", "interrupted", "cancelled")):
        if outdated == shared_extraction.RERUN and superseded(pkg, outdated, state.updated_at):
            return CheckResult(status="stale", detail=outdated)
        # Resume is still required even when the user has since fixed the prerequisite.
        if kind == "recreation" and state.problem and state.problem.code == "inputs_missing" and any(
                r.reprocrowd.role == "data" and recreation.selected(pkg, r) for r in pkg.load().by_kind("input")):
            return CheckResult(status="paused", detail="Study data added. Resume the workflow.")
        return _stopped(state)
    from . import evidence

    latest = evidence.latest_run(pkg)
    if latest and outdated:
        return CheckResult(status="stale", detail=outdated)
    if latest or record.verdict or record.comparison:
        return CheckResult(status="in_progress", detail="Review the run and generate a report to record the outcome.")
    m = pkg.load()
    used = [r for r in m.by_kind("input") if r.reprocrowd.used]
    if kind == "recreation":
        if not any(r.reprocrowd.role == "data" and recreation.selected(pkg, r) for r in used):
            return CheckResult(status="blocked", detail="Add study data for an independent implementation.")
    else:
        spec = original_code.load_spec(pkg)
        if not spec or not any(e.enabled for e in spec.entrypoints):
            code = any(recreation.author_code(r) for r in used)
            return CheckResult(status="blocked", detail=("Open the workflow to set up the scripts, required inputs and runtime." if code
                                                       else "Add the authors’ scripts and any required inputs."))
    if not m.by_kind("extraction"):
        return CheckResult(status="blocked", detail="Parse the article to extract results automatically.")
    return CheckResult(status="ready", detail="Review the inputs before starting. Execution requires permission.")


def _sentence(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:].rstrip(".") + "." if text else ""


def _stopped(state: AutomationState) -> CheckResult:
    """A stopped workflow as its own status, why it stopped, and what to do next (its card in the workflow has the details)."""
    p = state.problem
    if p and p.place == "settings" and (p.data.get("stderr") or p.data.get("stdout")):  # a model command that ran and failed
        then = "Open the workflow for the command’s output; change the profile if that is the cause, then resume."
    elif p and p.place == "settings":  # a profile that can't do the job, before any command ran
        then = "Change the profile in the workflow or in ⚙ Settings, then resume."
    elif state.status == "paused":
        then = "Open the workflow to continue."
    elif state.status == "failed":
        then = "Open the workflow for the details, then resume to try again."
    else:
        then = "Open the workflow to resume."
    why = _sentence(p.detail) if p else "The app closed while it was running." if state.status == "interrupted" else ""
    return CheckResult(status=state.status, detail=f"{why} {then}".strip())


def _status(pkg: Package, record: TrackResult, kind: BadgeKind, selected: bool, state: AutomationState | None,
            *, cmp: Comparison | None = None, v: PackageVerdict | None = None, outdated: str | None = None) -> CheckResult:
    from . import attempts

    try:
        check = _check(pkg, record, kind, selected, state, cmp=cmp, v=v, outdated=outdated)
        if kind == "recreation" and (history := attempts.summarize(pkg)):
            check.attempts = history.headline
            if history.stage == "first" and check.status in ("ready", "in_progress"):
                check.status = "in_progress"
                check.detail = "Review the run before revealing the comparison."
        return check
    except ApiError as e:
        return CheckResult(status="blocked", detail=e.message)
    except (OSError, ValueError) as e:
        return CheckResult(status="blocked", detail=f"Could not read the evidence: {e}")


def _load(root: Path) -> PaperFile:
    root = root.expanduser().resolve()
    for p in (root, root / FILE):  # paper.json may be a link
        if not settings().path_allowed(p):
            raise ApiError(403, "path_not_allowed", f"{p.resolve()} is outside the configured allowed_roots")
    paper = read(root)
    if paper is None:
        if (root / FILE).exists():
            versions.ensure_paper_readable(root / FILE)
            raise conflict("paper_invalid", f"{root / FILE} can't be read; fix or remove it")
        raise not_found("paper", str(root / FILE))
    return paper


def _extraction_status(pkg: Package) -> ExtractionStatus:
    from . import ai_settings, extraction_stage

    status = ExtractionStatus(package_id=pkg.id, path=str(pkg.root), status="not_started")
    try:
        with pkg.locked():
            versions.ensure_readable(pkg.root)
            result = extraction_stage.load(pkg)
            status.target_count = len(result.targets)
            status.bundle_count = len(result.bundles)
            status.same_result_groups = len(result.same_results.linked)
            status.main_claims_count = len(result.main_claims.claims)
            if result.targets:
                status.status = "completed"
            progress = extraction_stage.progress(pkg)
            if progress:
                status.status, status.stage, status.detail = progress
            if status.status == "completed" and (why := ai_settings.outdated(pkg)):
                status.status, status.detail = "stale", why
            latest = extraction_stage.latest_snapshot(pkg)
            if latest:
                status.latest_snapshot = latest.number
                status.latest_snapshot_sha256 = latest.sha256
            status.has_unsnapshotted_changes = extraction_stage.has_unsnapshotted_changes(pkg, result, latest)
    except (ApiError, OSError, ValueError) as e:
        status.status = "failed"
        status.detail = str(e)
    return status


def summary(root: Path) -> PaperSummary:
    root = root.expanduser().resolve()
    paper = _load(root)
    try:
        if not settings().path_allowed(root / CHOICES):
            raise ApiError(403, "path_not_allowed", "Check selection outside allowed_roots")
        if versions.regular_stat(root, root / CHOICES) is None:
            (root / CHOICES).lstat()  # absent is a legacy folder, a link or other special file is invalid
            raise ValueError("invalid choices file")
        data = json.loads((root / CHOICES).read_bytes())
        if isinstance(data, dict) and data.get("schema_version") == "1":
            if not data.get("checks"):
                raise ValueError("a version 1 choices file names at least one check")
            data = {**data, "schema_version": "2"}  # version 1 is version 2 with at least one check
        selected: list[BadgeKind] | None = PaperChecks.model_validate(data).checks
    except FileNotFoundError:
        selected = PaperChecks().checks  # existing reproduction folders
    except (OSError, ValueError):
        # Never choose execution workflows on the strength of unreadable state.
        selected = None
    from . import automation, curation, extraction_stage, recreation

    fresh_tracks = []
    title = None
    scripts = data_files = 0
    packages: dict[Track, TrackResult | None] = {}
    checks = {}
    folders = {}
    by_root = {p.root.resolve(): p for p in Registry().list()}
    for track in TRACKS:
        folder = paper.folder(root, track)
        if folder and folder.resolve() == folder:
            folders[track] = str(folder)
        pkg = _registered(folder, by_root) if track in folders else None
        kinds = [k for k, t in CHECKS.items() if t == track]
        version = versions.check(pkg.root) if pkg and pkg.root.is_dir() else None
        if version and version.access in ("newer", "unsupported") and pkg.summary()["track"] == track:
            packages[track] = TrackResult(id=pkg.id, track=track, path=str(pkg.root), current=False, stale_reason=version.message)
            for kind in kinds:
                checks[kind] = CheckResult(status="blocked", detail=version.message)
            continue
        if not pkg or not _listed_package(paper, root, track, by_root):
            packages[track] = None
            for kind in kinds:
                checks[kind] = CheckResult(status="blocked", detail=f"No registered {track} package. Open its folder from the library.")
            continue
        state = automation.status(pkg)  # automation takes its own lock before package operations
        outdated = _outdated(pkg)
        with pkg.locked():
            m = pkg.load()
            title = title or m.title
            if track == "original_code":
                scripts = sum(r.reprocrowd.used and recreation.author_code(r) for r in m.by_kind("input"))
            else:
                data_files = sum(r.reprocrowd.role == "data" and recreation.selected(pkg, r) for r in m.by_kind("input"))
            record, cur_cmp, cur_v = _result(pkg, outdated)
            try:
                if (not version or version.access == "writable") and extraction_stage.is_fresh(curation.Curation(pkg, "targets")):
                    fresh_tracks.append(track)
            except (ApiError, OSError, ValueError):
                pass  # unreadable targets never authorise fresh extraction
            packages[track] = record
            for kind in kinds:
                check = _status(pkg, record, kind, kind in (selected or ()), state, cmp=cur_cmp, v=cur_v, outdated=outdated)
                if version and version.access == "read_only":
                    if check.status in ("completed", "stale", "blocked") and (check.evidence or check.status == "stale"):
                        check.detail = f"Read-only. {check.detail}".strip()
                    elif check.status != "skipped":
                        check = CheckResult(status="blocked", detail=version.message)
                checks[kind] = check
    folder = paper.extraction_folder(root)
    source = _listed_package(paper, root, None, by_root)
    return PaperSummary(fresh_tracks=fresh_tracks, extraction_folder=str(folder) if folder and folder.resolve() == folder else None,
                        extraction=_extraction_status(source) if source else None,
                        path=str(root), folders=folders, title=title, identifier=paper.identifier, packages=packages, selected=selected, checks=checks,
                        scripts=scripts, data_files=data_files)


def selection(checks: list[BadgeKind], *, allow_none: bool = False) -> list[BadgeKind]:
    if (not checks and not allow_none) or any(k not in CHECKS for k in checks):
        raise invalid("request_invalid", "Choose computational, descriptive or recreation.")
    return list(dict.fromkeys(checks))


def select(root: Path, checks: list[BadgeKind]) -> PaperSummary:
    root = root.expanduser().resolve()
    with package_lock(root):
        _load(root)
        atomic_write(root / CHOICES, dump_json(PaperChecks(checks=selection(checks))))
    return summary(root)


def create(root: Path, identifier: Identifier | None, fetch_metadata: bool = False, *, checks: list[BadgeKind] | None = None,
           starts_over: str | None = None) -> PaperSummary:
    """Register extraction and both tracks together. A failed metadata fetch leaves them available for retry."""
    root = root.expanduser().resolve()
    if not settings().path_allowed(root):
        raise ApiError(403, "path_not_allowed", f"{root} is outside the configured allowed_roots")
    registry = Registry()
    earlier = registry.get(starts_over) if starts_over else None
    chosen = PaperChecks(checks=selection(checks, allow_none=True)) if checks is not None else PaperChecks()
    made: list[Package] = []
    ours: list[Path] = []  # what this call creates (track folders, paper.json); only these are removed on failure

    def rollback() -> None:  # before paper.json exists: the packages were created a moment ago, under the lock
        for pkg in made:
            try:
                registry.remove(pkg.id)
            except ApiError:
                pass  # unregistered meanwhile
        for p in ours:
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)

    # Keep the same lock before and after the first package creates root (package_lock would switch to its inode).
    key = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
    with file_lock(lock_dir() / f"paper-create-{key}.lock"):
        if (root / FILE).exists():
            raise conflict("paper_exists", f"{root} is already a reproduction folder")
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise conflict("folder_not_empty", f"{root} exists and is not empty")
        try:
            for track in (*TRACKS, None):  # 34 + len("-original-code") = 48, the longest id slug() keeps
                folder = root / (track or "extraction")
                if os.path.lexists(folder):
                    raise conflict("folder_not_empty", f"{folder} appeared while the reproduction folder was being made")
                made.append(registry.create(folder, identifier, track=track, starts_over=earlier, pid=f"{slug(root.name, 34)}-{folder.name.replace('_', '-')}"))
                ours.append(folder)
            ours.append(root / CHOICES)
            atomic_write(root / CHOICES, dump_json(chosen))
            ours.append(root / FILE)
            atomic_write(root / FILE, dump_json(PaperFile(identifier=identifier, created_at=now(), extraction="extraction", packages={t: t for t in TRACKS})))
        except BaseException:
            rollback()
            raise
    if fetch_metadata:
        # The paper exists and its packages may already be in use, so a failed fetch removes nothing: it says how to retry.
        for pkg in made:
            try:
                metadata.fetch(pkg, None, overwrite=False)
            except ApiError as e:
                retry = "; ".join(f"rc metadata fetch {p.id}" for p in made)
                raise ApiError(e.status, e.code, f"{e.message}. The reproduction folder {root} was created without metadata; fetch it with {retry}",
                               {"paper": str(root), "packages": [p.id for p in made]}) from e
    return summary(root)
