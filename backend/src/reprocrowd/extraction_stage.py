"""Extraction: what the paper alone determines, before either track.

The parts, in order: the passages each extraction reads, the targets, the numbers that report the same result, and the main claims. Each
is saved in the package as soon as it is done. None of them reads the package's track, inputs or author code. The analysis plan and what
the paper leaves open in it depend on the data and the blinded view, so they are the recreation's.

The automated workflow of both tracks calls these parts, in its own order. ``run`` does them without a track. It holds the package's
automation slot meanwhile, so neither runs during the other. There is no record of a run: what is saved says what is left to do.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from threading import Event
from typing import Any, Literal

from pydantic import Field

from . import curation, jobs, locks, main_claims, paper_export, passages, recipes, same_results, scripts
from .curation import Curation
from .errors import ApiError, conflict
from .package import Package
from .schemas.common import Model
from .schemas.curation import Target, TargetBundle
from .schemas.exports import ItemOrigin
from .schemas.main_claims import MainClaimsRun

Kind = Literal["targets", "actions"]
STOP_WAIT_S = 10


class Stopped(ApiError):
    """The stage can't go on until a person acts; ``hint`` says how."""

    def __init__(self, code: str, message: str, *, hint: str | None = None, **details: Any):
        super().__init__(409, code, message, details)
        self.hint = hint


@dataclass(frozen=True)
class Asking:
    """Which model the calls of a run go to, and what stops them."""

    profile: str | None = None
    model: str | None = None
    cancel: Event | None = None


def source(pkg: Package, name: str | None = None, kind: Kind = "targets") -> str:
    """The parsed text to read: ``name``, or the only one."""
    names = [r.name for r in pkg.load().by_kind("extraction")]
    if name is not None:
        if name not in names:
            raise Stopped("source_missing", f"There is no extraction {name!r}.", extractions=names)
        return name
    if len(names) == 1:
        return names[0]
    if not names:
        fts = [r.name for r in pkg.load().by_kind("fulltext")]
        hint = (f"Parse the paper first: rc extract parse {pkg.id} {fts[0]}" if fts else
                f"Add the paper's full text, then parse it: rc fulltext add {pkg.id} PAPER.pdf, then rc extract parse {pkg.id} FULLTEXT")
        raise Stopped("source_missing", f"The {kind} are extracted from the paper's parsed text, and this package has none yet.", hint=hint, fulltexts=fts)
    raise Stopped("source_ambiguous", f"The package has several extractions; choose the one to extract the {kind} from.",
                  hint=f"Pass --extraction (one of {', '.join(names)}).", extractions=names)


def is_fresh(cur: Curation) -> bool:
    """Whether there never were any items. A set that someone emptied or disabled isn't fresh and is never extracted again."""
    f = cur.load()
    return not f.manual and not f.llm_runs and not f.last_item and not f.last_run


def require_items(cur: Curation, *, fresh: bool) -> list:
    """The items in use; Stopped if there are none."""
    kind = cur.spec.kind
    f = cur.load()
    items = [i for i, _ in cur.effective()]
    if not items:
        rejected = sum(len(r.rejected) for r in f.llm_runs)
        if not f.manual and not any(r.entries for r in f.llm_runs):
            detail = f"The extraction found no usable {kind}" + (f" ({rejected} rejected as invalid)" if rejected else "") + "."
        else:
            detail = f"All {kind} are disabled or deleted; the automated workflow doesn't extract them again over your choices."
        raise Stopped(f"{kind}_empty", detail, hint=f"Add or enable {kind} (rc {kind[:-1]} add / rc {kind[:-1]} edit), then resume.",
                      rejected=rejected, fresh=fresh)
    return items


def select_passages(pkg: Package, extraction: str, ask: Asking) -> passages.Chosen | None:
    """What the extractions read of the paper; None: all of it."""
    return passages.select(pkg, extraction, profile=ask.profile, model=ask.model, cancel=ask.cancel)


def extract(cur: Curation, extraction: str, chosen: passages.Chosen | None, ask: Asking, *, recipe: str | None = None) -> list[str]:
    """Extract the items from the chosen passages and save them. Returns warnings."""
    result, sha256, warnings = passages.read(cur, extraction, chosen, profile=ask.profile, model=ask.model, cancel=ask.cancel, recipe=recipe)
    cur._save_run(result, extraction, result.scope, sha256, ask.cancel)
    return warnings


def kept_targets_warning(cur: Curation, recipe: str | None) -> str | None:
    if recipe and not any(curation.ran_recipe(r, recipe) for r in cur.load().llm_runs):
        kind = cur.spec.kind
        return f"kept the existing {kind}; recipe {recipe} applies only to a package without {kind}"
    return None


def link_same_results(pkg: Package, ask: Asking, *, catch_up: bool = False, workflow_preflight: bool = False,
                      targets: list[Target] | None = None) -> str | None:
    """Link the numbers that report the same result, so that the plan and the code compute it once. A failure is returned as a warning.
    ``catch_up``: only if the targets as they are now were never searched, such as after a stop during the search or an edit in the
    review, and there is no script yet: new links would change the plan it was written for."""
    def skip_search() -> None:
        if workflow_preflight:
            checked = targets if targets is not None else [t for t, _ in Curation(pkg, "targets").effective()]
            paper_export.require_workflow_text(pkg, targets=checked, bundles=curation.active_bundles(pkg, checked))

    if catch_up and scripts.current_template(pkg) is not None:
        return skip_search()
    try:
        if catch_up:
            found = same_results.load(pkg)
            if found.search is not None and not found.stale:
                return skip_search()
        same_results.find(pkg, profile=ask.profile, model=ask.model, cancel=ask.cancel, workflow_preflight=workflow_preflight)
    except ApiError as e:
        if e.code in ("llm_call_cancelled", "verbatim_overlap", "paper_scan_failed"):
            raise
        if e.code != "nothing_to_link":
            return f"The numbers that report the same result were not linked: {e.message}"
    return None


def needs_main_claims(pkg: Package) -> bool:
    found = main_claims.load(pkg)
    return found.search is None or found.stale


def search_main_claims(pkg: Package, ask: Asking) -> MainClaimsRun:
    """Automation keeps the answer in memory until the blinded attempt finishes."""
    return main_claims.search(pkg, profile=ask.profile, model=ask.model, cancel=ask.cancel)


def find_main_claims(pkg: Package, ask: Asking) -> str | None:
    """Find the paper's main claims, unless the last search still holds for the targets. Nothing in either workflow reads them, so a
    failure is returned as a warning."""
    try:
        if needs_main_claims(pkg):
            main_claims.find(pkg, profile=ask.profile, model=ask.model, cancel=ask.cancel)
    except ApiError as e:
        if e.code in ("llm_call_cancelled", "verbatim_overlap", "paper_scan_failed"):
            raise
        if e.code != "no_cited_targets":
            return f"The search for the paper's main claims failed: {e.message}"
    return None


# ---------- without a track ----------


class Options(Model):
    """The names are those of the automated workflow's options (schemas.automation.AutomationOptions)."""

    extraction: str | None = Field(default=None, description="the parsed text to read, when there are several")
    targets_recipe: str | None = Field(default=None, description="the recipe to extract the targets with; null: the default")
    select_passages: bool = Field(default=True, description="ask a model first which passages to read; false, or a short text: read it whole")
    link_same_results: bool = Field(default=True, description="link the numbers that report the same result")
    find_main_claims: bool = Field(default=True, description="find the paper's main claims and the estimates behind them")
    llm_profile: str | None = Field(default=None, description="LLM profile, by default the default one")
    llm_model: str | None = Field(default=None, description="override the profile's model")


class SourceText(Model):
    extraction: str
    sha256: str
    cited: bool = Field(description="a target, bundle or claim cites a passage of it")


class ExtractionCall(Model):
    """A run that extracted targets."""

    run: str
    call: str
    recipe: str | None
    model: str
    shown: dict[str, Any] | None = Field(description="what its prompt showed of the text; null: not recorded")


class PaperExtraction(Model):
    """What was extracted from the paper, as it holds now: for a person, a track or a benchmark."""

    sha256: str = Field(description="hash of the cited texts, targets, bundles, links and claims, whoever and whichever run they came from")
    texts: list[SourceText]
    targets: list[Target]
    bundles: list[TargetBundle]
    origins: list[ItemOrigin] = Field(description="where each target came from")
    calls: list[ExtractionCall]
    same_results: same_results.SameResults
    main_claims: main_claims.MainClaims


class ExtractionRun(Model):
    result: PaperExtraction
    warnings: list[str] = Field(description="what was left out or failed without stopping the run")


_lock = threading.Condition()
_running: dict[str, Event] = {}  # automation slot -> what stops the run this process has there
_stopping = False


def start_accepting() -> None:
    global _stopping
    with _lock:
        _stopping = False


def run(pkg: Package, options: Options, cancel: Event | None = None) -> ExtractionRun:
    """Extract what is missing, and return when it is done. A part that still fits is kept, so running it again resumes a stopped run."""
    recipes.get(options.targets_recipe, "targets")  # an unknown recipe is refused before any call
    stop = cancel or Event()
    slot_path = locks.automation_slot(pkg.root)
    with _lock:
        if _stopping:
            raise ApiError(503, "automation_stopping", "The service is stopping. Run the extraction again after it restarts.")
        slot = None if str(slot_path) in _running else locks.hold(slot_path)
        if slot is None:
            raise conflict("automation_running", "the automated workflow or an extraction is already running in this package; wait for it, or cancel it where it was started")
        _running[str(slot_path)] = stop
    try:
        jobs.ensure_idle(pkg)
        warnings = _run(pkg, options, Asking(options.llm_profile, options.llm_model, stop))
        return ExtractionRun(result=load(pkg), warnings=warnings)
    finally:
        with _lock:
            _running.pop(str(slot_path), None)
            slot.release()
            _lock.notify_all()


def _run(pkg: Package, options: Options, ask: Asking) -> list[str]:
    def go_on() -> None:
        if ask.cancel is not None and ask.cancel.is_set():
            raise conflict("llm_call_cancelled", "The extraction was cancelled. Finished parts are kept; run it again to go on.")

    warnings: list[str | None] = []
    cur = Curation(pkg, "targets")
    go_on()
    if fresh := is_fresh(cur):
        extraction = source(pkg, options.extraction)
        chosen = select_passages(pkg, extraction, ask) if options.select_passages else None
        warnings.append(chosen.warning if chosen else None)
        go_on()
        warnings += extract(cur, extraction, chosen, ask, recipe=options.targets_recipe)
    else:
        warnings.append(kept_targets_warning(cur, options.targets_recipe))
    require_items(cur, fresh=fresh)
    go_on()
    if options.link_same_results:
        warnings.append(link_same_results(pkg, ask, catch_up=True))
        go_on()
    if options.find_main_claims:
        warnings.append(find_main_claims(pkg, ask))
        go_on()
    return [w for w in warnings if w]


def cancel(pkg: Package) -> bool:
    """Stop the run this process has in the package. False: there is none."""
    with pkg.locked(), _lock:  # a part checks for this under the package's lock before it saves
        stop = _running.get(str(locks.automation_slot(pkg.root)))
        if stop is not None:
            stop.set()
        return stop is not None


def stop_all() -> None:
    """Stop every run of this process, before the service ends."""
    global _stopping
    with _lock:
        _stopping = True
        for stop in _running.values():
            stop.set()
        _lock.wait_for(lambda: not _running, timeout=STOP_WAIT_S)


def load(pkg: Package) -> PaperExtraction:
    """What was extracted, as it holds for the current text and targets. Calls no model and writes nothing."""
    with pkg.locked():
        cur = Curation(pkg, "targets")
        targets = sorted((t for t, _ in cur.effective()), key=lambda t: t.id)
        bundles = curation.active_bundles(pkg, targets)
        links, claims = same_results.load(pkg), main_claims.load(pkg)
        cited = {r.extraction for item in [*targets, *bundles] for r in item.refs}
        cited.update(p.extraction for c in claims.claims for p in [*c.quotes, *c.not_extracted])
        texts = [SourceText(extraction=r.name, sha256=r.hash, cited=r.name in cited) for r in pkg.load().by_kind("extraction")]
        origins = curation.item_origins(pkg, "targets", [t.id for t in targets])
        calls = [ExtractionCall(run=r.id, call=r.call.id, recipe=r.call.recipe.name if r.call.recipe else None, model=r.call.model, shown=r.request.get("shown"))
                 for r in cur.load().llm_runs if not r.disabled]

    def keys(groups: list[same_results.LinkedGroup]) -> list[list[str]]:
        return sorted(sorted(m.key for m in g.members) for g in groups)

    # Hash the effective content independently of call IDs, timestamps and attribution.
    content = {
        "texts": sorted([t.extraction, t.sha256] for t in texts if t.cited),
        "targets": [t.model_dump(mode="json", exclude_none=True) for t in targets],
        "bundles": [b.model_dump(mode="json", exclude_none=True, exclude={"run"}) for b in sorted(bundles, key=lambda b: b.id)],
        "linked": keys(links.linked),
        "unsure": keys(links.unsure),
        "separated": sorted(sorted(p) for p in links.separated),
        "claims": [{
            "quotes": [[q.extraction, q.id] for q in c.quotes],
            "direct": sorted(e.key for e in c.direct),
            "context": sorted(e.key for e in c.context),
            "not_extracted": sorted([p.extraction, p.id] for p in c.not_extracted),
        } for c in claims.claims],
    }
    return PaperExtraction(sha256=curation.canonical_sha256(content), texts=texts, targets=targets, bundles=bundles, origins=origins, calls=calls,
                           same_results=links, main_claims=claims)
