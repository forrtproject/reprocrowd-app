"""One extraction per paper: every check of a version 2 reproduction folder works from ``<paper>/extraction/``.

A check never has targets of its own. It takes the paper's when it starts to build on them (``use``), as a numbered snapshot that is
saved by the way, and refuses to change them (``refuse_own``). If the extraction changes afterwards, whatever the check made from it is
out of date until ``use(update=True)`` brings it up to date. That compares contents, so undoing a change makes a check current again.
Such a change is therefore refused while a check uses the extraction, unless the caller says that it is meant (``allow_change``).

A package without a paper folder, or in a version 1 folder, has no shared extraction and keeps its own targets.

Lock order: nothing here may be called while holding the check's package lock, except ``refuse_own`` and ``source_of``.
Interpretation may read ``outdated`` with both locks already held (nonblocking acquisition of the extraction lock).
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from . import ai_settings, automation, curation, extraction_stage, locks, papers, report
from .curation import Curation
from .errors import ApiError, conflict
from .package import Package
from .schemas.badges import BadgeKind
from .schemas.extraction_snapshot import ExtractionSnapshotRef

Use = Literal["own", "unused", "current", "outdated", "unavailable"]
#: The checks that work from targets, by track. The descriptive check reads the paper and the scripts, no targets.
CHECKS: dict[papers.Track, BadgeKind] = {"original_code": "computational", "recreation": "recreation"}
OUTDATED = "The paper's extraction changed since this check used it"
CHANGED = f"{OUTDATED}. Bring the check up to date."
RERUN = "The paper's extraction changed, and this check hasn't run with it yet. Run it again."
UNAVAILABLE = "The paper's shared extraction package is missing, unregistered, or unreadable"


class SharedExtraction(BaseModel):
    extraction: str | None = Field(description="the package of the paper's extraction; null when this package keeps its own targets or its paper's extraction is unavailable")
    use: Use | None = Field(description="how this check stands to it. own: it keeps its own targets; unused: it hasn't built on the extraction yet; "
                                        "current: it uses the extraction as it is now; outdated: the extraction changed since; "
                                        "unavailable: the paper's declared extraction is missing, unregistered, or unreadable. "
                                        "null for the extraction itself")
    rerun: bool = Field(description="this check took a change of the extraction and hasn't run with it yet, so its results are from before")
    taken_at: datetime | None = Field(default=None, description="when this check took the extraction it has now: what failed or stopped earlier did so with "
                                      "another one. null while it has taken none")
    target_count: int = Field(description="targets in use in the paper's extraction")
    used_by: list[BadgeKind] = Field(description="the checks that use the extraction as it is now: changing it makes them out of date")


def source_of(pkg: Package) -> Package | None:
    """The paper's extraction that this check works from. None: the package keeps its own targets, or is the extraction itself."""
    return papers.extraction_for(pkg)


def refuse_own(pkg: Package) -> None:
    if (source := source_of(pkg)) is not None:
        raise conflict("extraction_shared", "All checks of a paper share its extraction, so its targets can't be changed in one of them. "
                       "Change them in the paper's extraction.", {"extraction": source.id})
    if papers.missing_extraction(pkg):
        raise conflict("extraction_unavailable", f"{UNAVAILABLE}. Restore or re-register the paper's extraction before editing targets.")


def _fresh(pkg: Package) -> bool:
    cur = Curation(pkg, "targets")
    return extraction_stage.is_fresh(cur) and not cur.load().bundles


def state(pkg: Package) -> Use:
    source = source_of(pkg)
    if source is None:
        return "unavailable" if papers.missing_extraction(pkg) else "own"
    if _fresh(pkg):
        return "unused"
    if _fresh(source):
        return "own"  # made before the paper's checks shared an extraction; ``use`` hands its targets to the paper
    shared = extraction_stage.load(source)  # one lock at a time
    if not extraction_stage.texts_unchanged(source, shared):
        return "outdated"  # its text was edited by hand: the recorded hashes still say otherwise
    return "current" if extraction_stage.load(pkg).sha256 == shared.sha256 else "outdated"


def changed(pkg: Package) -> str | None:
    """That the extraction changed since the check took it, is unavailable, or None."""
    now = state(pkg)
    if now == "unavailable":
        return UNAVAILABLE
    return CHANGED if now == "outdated" else None


def outdated(pkg: Package) -> str | None:
    """Why what the check made no longer counts, or None: the extraction changed or is unavailable, or the check took the change and hasn't run with it yet."""
    if source_of(pkg) is None:
        return UNAVAILABLE if papers.missing_extraction(pkg) else None
    if why := changed(pkg):
        return why
    ref, frozen = extraction_stage.snapshot_ref(pkg), curation.load_frozen(pkg)
    if ref is None or frozen is None:
        return None
    targets = [t for t, _ in Curation(pkg, "targets").effective()]
    written = pkg.path(report.REPORT)
    shown = report.shown_snapshot(written.read_text(encoding="utf-8")) if written.is_file() else None
    if (curation.target_set_sha256(frozen.results) != curation.target_set_sha256(targets)
            or written.is_file() and (shown is None or shown[1] != ref.snapshot_sha256)):
        return RERUN
    return None


def require_current(pkg: Package) -> None:
    """Before the results are shared."""
    if state(pkg) == "unavailable":
        raise conflict("extraction_unavailable", f"{UNAVAILABLE}. Restore or re-register it before sharing.")
    if why := outdated(pkg):
        raise conflict("extraction_outdated", why)
    if why := ai_settings.outdated(pkg):
        raise conflict("ai_settings_changed", why)


def targets_of(pkg: Package) -> Package:
    """Where to read the check's targets: the paper's extraction until the check has started to use it."""
    source = source_of(pkg)
    return source if source is not None and _fresh(pkg) else pkg


def _is_shared(pkg: Package) -> bool:
    """Whether this is the extraction that a paper's checks work from."""
    if pkg.load().reprocrowd.track is not None:
        return False
    own = papers.extraction_package(pkg.root.resolve().parent)
    return own is not None and own.root.resolve() == pkg.root.resolve()


def allow_change(pkg: Package, breaking: bool) -> None:
    """Before a person or a script changes targets, links or claims, or has a model do it: refuse to put checks out of date
    (``extraction_in_use``), unless ``breaking`` says that this is meant. It can't be asked under a package lock (see above), so callers
    ask first, not the code that saves."""
    if breaking or not _is_shared(pkg) or not (used := users(pkg)):
        return
    names = " and ".join(k.capitalize() for k in used)
    one = len(used) == 1
    raise conflict("extraction_in_use", f"The {names} {'check uses' if one else 'checks use'} this extraction, and changing it would put "
                   f"{'it' if one else 'them'} out of date. Nothing was changed.", {"used_by": used})


def reviewing(pkg: Package, auto: automation.AutomationState | None) -> bool:
    """Whether the check only waits for its targets to be reviewed, with nothing built on them. It takes the reviewed ones when it goes on."""
    paused = auto is not None and auto.status == "paused" and auto.problem is not None and auto.problem.code == "targets_review"
    return paused and not pkg.path("results_schema.json").exists()


def users(source: Package) -> list[BadgeKind]:
    """The checks that a change to this extraction makes out of date. One that waits for its targets to be reviewed isn't among them."""
    paper = papers.read(source.root.resolve().parent)
    if paper is None or papers.extraction_package(source.root.resolve().parent) is None:
        return []
    found = []
    for track, kind in CHECKS.items():
        folder = paper.folder(source.root.resolve().parent, track)
        pkg = papers._listed_package(paper, source.root.resolve().parent, track) if folder else None
        try:
            if pkg is None or state(pkg) != "current":
                continue
            waits = reviewing(pkg, automation.status(pkg))
        except (ApiError, OSError, ValueError):
            continue  # what can't be read can't be brought out of date
        if not waits:
            found.append(kind)
    return found


def status(pkg: Package) -> SharedExtraction:
    source = source_of(pkg)
    if source is None:
        if papers.missing_extraction(pkg):
            return SharedExtraction(extraction=None, use="unavailable", rerun=False, target_count=0, used_by=[])
        if not _is_shared(pkg):
            return SharedExtraction(extraction=None, use="own", rerun=False, target_count=0, used_by=[])
        source = pkg
    ref = None if source is pkg else extraction_stage.snapshot_ref(pkg)
    return SharedExtraction(extraction=source.id, use=None if source is pkg else (use := state(pkg)), taken_at=ref and ref.applied_at,
                            rerun=source is not pkg and use == "current" and outdated(pkg) is not None,
                            target_count=len(Curation(source, "targets").effective()), used_by=users(source))


def _adopt(pkg: Package, source: Package) -> None:
    """Hand targets from before the extraction was shared to the paper: this check's, else the other track's."""
    for donor in (pkg, papers.sibling_package(pkg)):
        if donor is not None and Curation(donor, "targets").effective():
            extraction_stage.apply_snapshot(source, extraction_stage.take_snapshot(donor), src_pkg=donor, overwrite=True)
            return


def use(pkg: Package, *, update: bool = False) -> ExtractionSnapshotRef | None:
    """Work from the paper's extraction as it is now; call before the check builds on its targets. A check that used an earlier version is
    refused (``extraction_outdated``) unless ``update``: what it made is kept, and is out of date until it is made again.
    None: nothing to take (no shared extraction, an empty one, or it is in use already)."""
    source = source_of(pkg)
    if source is None:
        if papers.missing_extraction(pkg):
            raise conflict("extraction_unavailable", f"{UNAVAILABLE}. Restore or re-register it before updating this check.")
        return None
    now = state(pkg)
    if now == "current" and extraction_stage.snapshot_ref(pkg) is not None:
        return None
    if now == "outdated" and not update:
        raise conflict("extraction_outdated", f"{OUTDATED}. Bring the check up to date first.", {"extraction": source.id})
    # Never half an extraction: whoever writes one holds this slot.
    slot = locks.hold(locks.automation_slot(source.root))
    if slot is None:
        raise conflict("automation_running", "The paper's extraction is still running. Wait for it to finish.", {"extraction": source.id})
    try:
        if _fresh(source):
            _adopt(pkg, source)
            if state(pkg) == "current" and extraction_stage.snapshot_ref(pkg) is not None:
                return None
        if not Curation(source, "targets").effective():
            if now == "unused":
                return None
            raise extraction_stage.Stopped("targets_empty", "The paper's extraction has no targets in use. Add or enable some there.")
        return extraction_stage.apply_snapshot(pkg, extraction_stage.take_snapshot(source), src_pkg=source, overwrite=True)
    finally:
        slot.release()


def ensure(pkg: Package, options: extraction_stage.Options, ask: extraction_stage.Asking) -> list[str]:
    """For an automated workflow: finish the paper's extraction if that is still to be done, waiting for one that runs, and use it. Returns
    warnings."""
    source = source_of(pkg)
    if source is None and papers.missing_extraction(pkg):
        raise conflict("extraction_unavailable", f"{UNAVAILABLE}. Restore or re-register it before running this check.")
    assert source is not None and ask.cancel is not None
    while True:
        try:
            warnings: list[str] = []
            if _fresh(source):
                use(pkg, update=True)  # hands over earlier targets, if there are any
            if not source.load().by_kind("extraction") and pkg.load().by_kind("extraction"):
                papers.copy_text_from(pkg, source, copy_extractions=True)  # the paper was added to this check alone
            if extraction_stage.is_fresh(Curation(source, "targets")) or extraction_stage.latest_snapshot(source) is None:
                warnings = extraction_stage.run(source, options, ask.cancel).warnings
            elif kept := extraction_stage.kept_targets_warning(Curation(source, "targets"), options.targets_recipe):
                warnings = [kept]
            if ai_settings.outdated(source):  # only a person decides to change it: that puts the paper's other checks out of date too
                warnings = [*warnings, "The paper's extraction was made with other AI settings than are set now, and was used as it is. Run it again to replace it."]
            use(pkg, update=True)
            return warnings
        except ApiError as e:
            if e.code != "automation_running":
                raise
        if ask.cancel.wait(0.5):
            raise conflict("llm_call_cancelled", "Cancelled while waiting for the paper's extraction.")
