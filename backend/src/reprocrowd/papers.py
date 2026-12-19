"""A paper folder: one paper's Track A (original code) and Track B (recreation) packages, side by side.

    <paper>/paper.json        which sub-folder holds which track (this module's PaperFile)
    <paper>/original_code/    an ordinary Track A package
    <paper>/recreation/       an ordinary Track B package

The paper folder is not a package, and each package stays an ordinary, separately registered package with its own
manifest, targets, runs, report and archive. ``paper.json`` is the only link: packages are never paired by their DOI.
``other_track(pkg)`` gives the other track's package for the same paper and whether its recorded result is current;
``snapshot(pkg)`` turns it into the badges a report shows for that track (other_track.json). ``update_other(pkg)`` refreshes the
other track's report and other_track.json when those badges change; nothing else in either package is changed.
"""
from __future__ import annotations

import logging
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from . import badges, descriptive, jobs, metadata, report, verdict
from .config import settings
from .errors import ApiError, conflict, not_found
from .package import MANIFEST, Package, Registry, Track, atomic_write, dump_json, sha256_file, slug
from .schemas.badges import OtherTrack
from .schemas.common import Identifier, now
from .schemas.comparison import Comparison
from .schemas.descriptive import Descriptive
from .schemas.original_code import PackageVerdict, ProvisionalVerdict
from .schemas.manifest import unsafe_parts

log = logging.getLogger("reprocrowd.papers")
FILE = "paper.json"
_create_lock = threading.Lock()  # one paper folder is created at a time, so a rollback never removes another request's folders
TRACKS: tuple[Track, ...] = ("original_code", "recreation")
OTHER: dict[str, Track] = {"original_code": "recreation", "recreation": "original_code"}


class PaperFile(BaseModel):
    """``paper.json`` in a paper folder."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["1"] = "1"
    identifier: Identifier | None = None
    created_at: datetime
    packages: dict[Track, str] = Field(description="track → the sub-folder (one path component) that holds its package",
                                       min_length=1)

    def folder(self, root: Path, track: str) -> Path | None:
        name = self.packages.get(track)  # type: ignore[call-overload]
        if not name or name == "." or "/" in name or "\\" in name or unsafe_parts([name]):
            return None
        return root / name


class TrackResult(BaseModel):
    """One track's package of a paper and the result it records. Paths are absolute and given only for files that exist."""

    id: str = Field(description="registered package id")
    path: str = Field(description="package folder")
    track: Track
    current: bool = Field(description="the recorded result (comparison.json, and for Track A verdict.json and provisional.json) is what the "
                                      "package gives now: the checks archiving makes (report.recorded) pass")
    stale_reason: str | None = Field(default=None, description="why it is not current (no report yet, a newer run, changed inputs …)")
    report: str | None = Field(default=None, description="report.html")
    comparison: str | None = Field(default=None, description="comparison.json (absent from a blocked Track A package, which has no results)")
    verdict: str | None = Field(default=None, description="Track A: verdict.json")
    provisional: str | None = Field(default=None, description="Track A: provisional.json (the preliminary, machine-confirmed verdict)")
    descriptive: str | None = Field(default=None, description="Track A: descriptive.json, only while present and current (advisory)")
    descriptive_stale: bool = Field(default=False, description="Track A: descriptive.json is present but out of date or unreadable")


class PaperSummary(BaseModel):
    path: str = Field(description="paper folder")
    identifier: Identifier | None = None
    packages: dict[Track, TrackResult | None] = Field(description="track → its package; null when its folder holds no registered package of that track")


def read(root: Path) -> PaperFile | None:
    """The paper.json of a folder, or None if there is none or it can't be read."""
    try:
        return PaperFile.model_validate_json((root / FILE).read_bytes())
    except (OSError, ValueError):
        return None


def _registered(root: Path) -> Package | None:
    root = root.resolve()
    return next((p for p in Registry().list() if p.root.resolve() == root), None)


def _track_package(paper: PaperFile, paper_root: Path, track: str) -> Package | None:
    """The registered package the paper lists for this track, if it is one of that track."""
    folder = paper.folder(paper_root, track)
    if folder is None or not (folder / MANIFEST).is_file():
        return None
    pkg = _registered(folder)
    try:
        return pkg if pkg is not None and pkg.load().reprocrowd.track == track else None
    except (ApiError, OSError, ValueError):
        return None


def _edited(pkg: Package, m) -> str | None:
    """A recorded file that isn't the one the report registered (edited or removed since)."""
    recorded = {r.path: r for r in m.resources}
    for rel in (report.COMPARISON, verdict.FILE, verdict.PROVISIONAL_FILE):
        p = pkg.path(rel)
        r = recorded.get(rel)
        if p.is_file() != (r is not None) or (r is not None and r.hash != f"sha256:{sha256_file(p)}"):
            return f"{rel} changed since the report; regenerate the report"
    return None


def result(pkg: Package) -> TrackResult:
    """What a package records now. Read-only; never raises for a stale or incomplete package."""
    m = pkg.load()
    track = m.reprocrowd.track
    if track not in TRACKS:
        raise conflict("track_mismatch", f"{pkg.id} has no track")

    def existing(rel: str) -> str | None:
        p = pkg.path(rel)
        return str(p) if p.is_file() else None

    reason = None
    if m.get("report") is None or existing(report.REPORT) is None:
        reason = "there is no report yet"
    else:
        try:
            reason = _edited(pkg, m)
            report.recorded(pkg)
        except ApiError as e:
            reason = reason or e.message
        except Exception as e:  # a lookup never fails because of the package it looks at
            log.warning("recorded result of %s unreadable", pkg.id, exc_info=True)
            reason = reason or f"the recorded result can't be read ({e})"
    desc = None
    if track == "original_code" and existing(descriptive.FILE):
        try:
            stale, _ = descriptive.staleness(pkg)
        except Exception:
            log.warning("descriptive check of %s unreadable", pkg.id, exc_info=True)
            stale = True
        desc = None if stale else existing(descriptive.FILE)
    return TrackResult(id=pkg.id, path=str(pkg.root), track=track, current=reason is None, stale_reason=reason,
                       report=existing(report.REPORT), comparison=existing(report.COMPARISON),
                       verdict=existing(verdict.FILE) if track == "original_code" else None,
                       provisional=existing(verdict.PROVISIONAL_FILE) if track == "original_code" else None, descriptive=desc,
                       descriptive_stale=track == "original_code" and desc is None and existing(descriptive.FILE) is not None)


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
    return _track_package(paper, paper_root, OTHER[track])


def other_track(pkg: Package) -> TrackResult | None:
    """The other track's package for the same paper, with its current result; None when the package isn't in a paper folder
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
    with sibling.locked():  # its files read as one state
        try:
            other = result(sibling)
        except (ApiError, OSError, ValueError):  # removed or broken since it was found
            return None
        missing = "There is no report yet." if other.report is None else None

        def read(kind, model, path, stale: str, parse):
            if not other.current or not path:
                return badges.not_assessed(kind, missing or stale)
            try:
                return parse(model.model_validate_json(Path(path).read_bytes()))
            except (OSError, ValueError):
                log.warning("%s of %s unreadable", path, other.id, exc_info=True)
                return badges.not_assessed(kind, "Its recorded result can't be read.")

        if other.track == "original_code":
            def computational(v: PackageVerdict):
                prov = ProvisionalVerdict.model_validate_json(Path(other.provisional).read_bytes()) if other.provisional else None
                return badges.computational(v, prov)

            bs = [read("computational", PackageVerdict, other.verdict, "Its recorded verdict isn't current.", computational)]
            # the descriptive check doesn't depend on the run or the report: current while descriptive.json is
            try:
                bs.append(badges.descriptive(Descriptive.model_validate_json(Path(other.descriptive).read_bytes())) if other.descriptive
                          else badges.not_assessed("descriptive", "Its descriptive check is out of date." if other.descriptive_stale else "Not run."))
            except (OSError, ValueError):
                log.warning("descriptive check of %s unreadable", other.id, exc_info=True)
                bs.append(badges.not_assessed("descriptive", "Its descriptive check can't be read."))
        else:
            bs = [read("recreation", Comparison, other.comparison, "Its recorded comparison isn't current.", badges.recreation)]
    return OtherTrack(package_id=other.id, track=other.track, folder=Path(other.path).name, taken_at=now(), current=other.current,
                      has_report=other.report is not None, badges=bs)


def update_other(pkg: Package) -> None:
    """After this package's result changed (its report, its descriptive check): if the other track's report shows other badges
    for it than it now has, record and show the new ones there. Call it without holding this package's lock. Never raises: a
    report that can't be re-rendered (out of date itself) is left as it is."""
    try:
        other = other_track(pkg)
        if other is None or other.report is None:
            return
        sibling = Registry().get(other.id)
        fresh = snapshot(sibling)  # reads this package; outside the sibling's lock, as write_report takes it
        if fresh is None:
            return
        with sibling.locked():
            jobs.ensure_idle(sibling)
            stored = report.stored_other_track(sibling)
            if stored is not None and (stored.taken_at > fresh.taken_at  # a later update got there first
                                       or stored.model_dump(exclude={"taken_at"}) == fresh.model_dump(exclude={"taken_at"})):
                return
            html = report.render_html(sibling, other=fresh)
            with sibling.edit() as m:
                report._put_report(sibling, m, html)
                report._put_other_track(sibling, m, fresh)
    except ApiError as e:
        log.info("the other track's report of %s was left as it is: %s", pkg.id, e.message)
    except Exception:
        log.warning("could not update the other track's report of %s", pkg.id, exc_info=True)


def summary(root: Path) -> PaperSummary:
    root = root.expanduser().resolve()
    paper = read(root)
    if paper is None:
        if (root / FILE).exists():
            raise conflict("paper_invalid", f"{root / FILE} can't be read; fix or remove it")
        raise not_found("paper", str(root / FILE))
    packages: dict[Track, TrackResult | None] = {}
    for track in TRACKS:
        p = _track_package(paper, root, track)
        packages[track] = result(p) if p is not None else None
    return PaperSummary(path=str(root), identifier=paper.identifier, packages=packages)


def create(root: Path, identifier: Identifier | None, fetch_metadata: bool = False) -> PaperSummary:
    """A new paper folder with paper.json and an empty, registered package per track (ids ``<slug of folder>-original-code``
    and ``<slug of folder>-recreation``, the slug cut to 34 characters). Refused unless the folder is new or empty; if a
    package or paper.json can't be made, what this call made is unregistered and removed again. A failed metadata fetch keeps
    the paper (its error names the packages to fetch the metadata for)."""
    root = root.expanduser().resolve()
    if not settings().path_allowed(root):
        raise ApiError(403, "path_not_allowed", f"{root} is outside the configured allowed_roots")
    registry = Registry()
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

    with _create_lock:  # the check, both packages and paper.json; not the network calls below
        if (root / FILE).exists():
            raise conflict("paper_exists", f"{root} is already a paper folder")
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise conflict("folder_not_empty", f"{root} exists and is not empty")
        try:
            for track in TRACKS:  # 34 + len("-original-code") = 48, the longest id slug() keeps
                if (root / track).exists():
                    raise conflict("folder_not_empty", f"{root / track} appeared while the paper folder was being made")
                ours.append(root / track)
                made.append(registry.create(root / track, identifier, track=track, pid=f"{slug(root.name, 34)}-{track.replace('_', '-')}"))
            ours.append(root / FILE)
            atomic_write(root / FILE, dump_json(PaperFile(identifier=identifier, created_at=now(), packages={t: t for t in TRACKS})))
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
                raise ApiError(e.status, e.code, f"{e.message}. The paper folder {root} was created without metadata; fetch it with {retry}",
                               {"paper": str(root), "packages": [p.id for p in made]}) from e
    return summary(root)
