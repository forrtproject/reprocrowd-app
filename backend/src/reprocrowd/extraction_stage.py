"""Extraction: what the paper alone determines, before either track.

The parts, in order: the passages each extraction reads, the targets, the numbers that report the same result, and the main claims. Each
is saved in the package as soon as it is done. None of them reads the package's track, inputs or author code. The analysis plan and what
the paper leaves open in it depend on the data and the blinded view, so they are the recreation's.

The automated workflow of both tracks calls these parts, in its own order. ``run`` does them without a track. It holds the package's
automation slot meanwhile, so neither runs during the other. There is no record of a run: what is saved says what is left to do.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any, Callable, Literal

from pydantic import Field

from . import ai_settings, curation, extractions, history, jobs, locks, main_claims, package_provenance, paper_export, papers, passages, recipes, same_results, scripts, versions
from .curation import Curation
from .errors import ApiError, conflict, invalid, not_found
from .package import Package, atomic_write, dump_json, sha256_file
from .schemas.common import Model, now
from .schemas.curation import Target, TargetBundle, TargetsFile
from .schemas.exports import ItemOrigin
from .schemas.extraction_snapshot import ExtractionCall, ExtractionSnapshot, ExtractionSnapshotRef, ExtractionSnapshotSummary, SnapshotDocument
from .schemas.main_claims import MainClaimsFile, MainClaimsRun
from .schemas.manifest import ExtractionMeta, RESOURCE_NAME
from .schemas.same_results import SameResultsFile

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
            detail = f"All {kind} are disabled or deleted; Full AI doesn't extract them again over your choices."
        raise Stopped(f"{kind}_empty", detail, hint=f"Add or enable {kind} (rc {kind[:-1]} add / rc {kind[:-1]} edit), then resume.",
                      rejected=rejected, fresh=fresh)
    return items


def select_passages(pkg: Package, extraction: str, ask: Asking) -> passages.Chosen | None:
    """What the extractions read of the paper; None: all of it."""
    return passages.select(pkg, extraction, profile=ask.profile, model=ask.model, cancel=ask.cancel)


def extract(cur: Curation, extraction: str, chosen: passages.Chosen | None, ask: Asking, *, recipe: str | None = None,
            replaces: list[str] | None = None) -> list[str]:
    """Extract the items from the chosen passages and save them. ``replaces``: the runs left out once that found something. Returns warnings."""
    result, sha256, warnings = passages.read(cur, extraction, chosen, profile=ask.profile, model=ask.model, cancel=ask.cancel, recipe=recipe)
    before = {r.id for r in cur.load().llm_runs}
    cur._save_run(result, extraction, result.scope, sha256, ask.cancel)
    if replaces and not any(r.entries for r in cur.load().llm_runs if r.id not in before):
        return [*warnings, f"Found no usable {cur.spec.kind} with the new AI settings, so the earlier ones are still used."]
    for run_id in replaces or []:
        cur.patch_run(run_id, True, ai_settings.REPLACED)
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
# Transient feedback only. Saved targets and snapshots remain the source of truth after restart.
Progress = tuple[Literal["running", "paused", "failed", "cancelled", "interrupted"], str, str]
_progress: dict[Path, Progress] = {}


def progress(pkg: Package) -> Progress | None:
    with _lock:
        return _progress.get(pkg.root)


def clear_progress(pkg: Package) -> None:
    """Drop a finished or failed direct-extraction status unless a direct run holds this package's slot."""
    slot_key = str(locks.automation_slot(pkg.root))
    with _lock:
        if slot_key not in _running:
            _progress.pop(pkg.root, None)


def _stage(pkg: Package, stage: str) -> None:
    with _lock:
        _progress[pkg.root] = ("running", stage, "")


def start_accepting() -> None:
    global _stopping
    with _lock:
        _stopping = False


def run(pkg: Package, options: Options, cancel: Event | None = None) -> ExtractionRun:
    """Extract what is missing, and return when it is done. A part that still fits is kept, so running it again resumes a stopped run.
    Targets that were made with other AI settings are extracted anew."""
    recipes.get(options.targets_recipe, "targets")  # an unknown recipe is refused before any call
    from . import shared_extraction  # avoid import cycles

    shared_extraction.refuse_own(pkg)
    stop = cancel or Event()
    slot_path = locks.automation_slot(pkg.root)
    with _lock:
        if _stopping:
            raise ApiError(503, "automation_stopping", "The service is stopping. Run the extraction again after it restarts.")
        slot = None if str(slot_path) in _running else locks.hold(slot_path)
        if slot is None:
            raise conflict("automation_running", "a Full AI run or an extraction is already running in this package; wait for it, or cancel it where it was started")
        _running[str(slot_path)] = stop
        _progress[pkg.root] = ("running", "starting", "")
    try:
        jobs.ensure_idle(pkg)
        warnings = run_steps(pkg, options, Asking(options.llm_profile, options.llm_model, stop), lambda stage: _stage(pkg, stage))
        result = ExtractionRun(result=load(pkg), warnings=warnings)
        with _lock:
            _progress.pop(pkg.root, None)
        return result
    except BaseException as e:
        with _lock:
            _, stage, _ = _progress[pkg.root]
            if isinstance(e, ApiError) and e.code == "llm_call_cancelled":
                state = "cancelled"
            elif isinstance(e, Stopped):
                state = "paused"
            else:
                state = "failed" if isinstance(e, Exception) else "interrupted"
            _progress[pkg.root] = (state, stage, str(e))
        raise
    finally:
        with _lock:
            _running.pop(str(slot_path), None)
            slot.release()
            _lock.notify_all()


def run_steps(pkg: Package, options: Options, ask: Asking,
              stage: Callable[[Literal["passages", "targets", "same_results", "main_claims"]], None]) -> list[str]:
    """Run inside the caller's automation slot, reporting progress to that caller."""
    def go_on() -> None:
        if ask.cancel is not None and ask.cancel.is_set():
            raise conflict("llm_call_cancelled", "The extraction was cancelled. Finished parts are kept; run it again to go on.")

    warnings: list[str | None] = []
    cur = Curation(pkg, "targets")
    go_on()
    old = ai_settings.superseded(pkg, "targets", options.llm_profile, options.llm_model)
    fresh = is_fresh(cur) or bool(old)
    stage("passages" if fresh and options.select_passages else "targets")
    if fresh:
        extraction = source(pkg, options.extraction)
        chosen = None
        if options.select_passages:
            chosen = select_passages(pkg, extraction, ask)
            stage("targets")
        warnings.append(chosen.warning if chosen else None)
        go_on()
        warnings += extract(cur, extraction, chosen, ask, recipe=options.targets_recipe, replaces=old)
    else:
        warnings.append(kept_targets_warning(cur, options.targets_recipe))
    require_items(cur, fresh=fresh)
    go_on()
    if options.link_same_results:
        stage("same_results")
        warnings.append(link_same_results(pkg, ask, catch_up=True))
        go_on()
    if options.find_main_claims:
        stage("main_claims")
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


def running() -> list[Path]:
    """The package folder of every run this process has now."""
    with _lock:
        return [root for root, (status, _, _) in _progress.items() if status == "running"]


def stop_all() -> None:
    """Stop every run of this process, before the service ends."""
    global _stopping
    with _lock:
        _stopping = True
        for stop in _running.values():
            stop.set()
        _lock.wait_for(lambda: not _running, timeout=STOP_WAIT_S)


def _canonical_text_digest(pkg: Package, r) -> str:
    """Hash an extraction JSON independently of destination fulltext resource labels."""
    raw = pkg.path(r.path).read_bytes()
    try:
        doc = json.loads(raw)
        source = doc.get("source") if isinstance(doc, dict) else None
        if isinstance(source, dict) and isinstance(source.get("fulltexts"), list):
            doc = {**doc, "source": {**source, "fulltexts": []}}
            return "sha256:" + curation.canonical_sha256(doc)
    except (OSError, ValueError):
        pass
    return r.hash


def load(pkg: Package) -> PaperExtraction:
    """What was extracted, as it holds for the current text and targets. Calls no model and writes nothing."""
    with pkg.locked():
        m = pkg.load()
        cur = Curation(pkg, "targets")
        targets = sorted((t for t, _ in cur.effective()), key=lambda t: t.id)
        bundles = curation.active_bundles(pkg, targets)
        links, claims = same_results.load(pkg), main_claims.load(pkg)
        cited = {r.extraction for item in [*targets, *bundles] for r in item.refs}
        cited.update(p.extraction for c in claims.claims for p in [*c.quotes, *c.not_extracted])
        ext_resources = m.by_kind("extraction")
        texts = [SourceText(extraction=r.name, sha256=r.hash, cited=r.name in cited) for r in ext_resources]
        canonical_texts = sorted([r.name, _canonical_text_digest(pkg, r)] for r in ext_resources if r.name in cited)
        origins = curation.item_origins(pkg, "targets", [t.id for t in targets])
        calls = [ExtractionCall(run=r.id, call=r.call.id, recipe=r.call.recipe.name if r.call.recipe else None, model=r.call.model, shown=r.request.get("shown"))
                 for r in cur.load().llm_runs if not r.disabled]

    def keys(groups: list[same_results.LinkedGroup]) -> list[list[str]]:
        return sorted(sorted(m.key for m in g.members) for g in groups)

    # Hash the effective content independently of call IDs, timestamps and attribution.
    content = {
        "texts": canonical_texts,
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


# ---------- immutable local snapshots ----------

SNAPSHOT_DIR = "snapshots"
SNAPSHOT_REF_FILE = "extraction_snapshot.json"


def _local_path(pkg: Package, rel: str) -> Path:
    path = pkg.path(rel)
    if papers._link_free_dir(pkg.root, str(Path(rel).parent)) is None or (
        os.path.lexists(path) and papers._link_free_regular(pkg, rel) is None
    ):
        raise conflict("package_invalid", f"{rel} must be a regular file without links")
    return path


def _read_local(pkg: Package, rel: str, schema: str | None = None):
    path = _local_path(pkg, rel)
    if not path.exists():
        return None
    raw = papers._read_regular_bytes(path)
    try:
        if raw is None or not isinstance(data := json.loads(raw), dict):
            raise ValueError
        return versions.read(schema, data) if schema else data
    except ValueError as e:
        raise conflict("package_invalid", f"Cannot read {rel}") from e


def _numbers(pkg: Package) -> list[int]:
    folder = papers._link_free_dir(pkg.root, SNAPSHOT_DIR)
    if folder is None:
        raise conflict("package_invalid", "snapshots must be a directory without links")
    return sorted(int(p.stem) for p in folder.glob("*.json") if re.fullmatch(r"[1-9][0-9]*", p.stem))


def get_snapshot(pkg: Package, number: int) -> ExtractionSnapshot:
    if type(number) is not int or number < 1:
        raise invalid("invalid_number", "Snapshot numbers start at 1")
    with pkg.locked():
        snap = _read_local(pkg, f"{SNAPSHOT_DIR}/{number}.json", "extraction-snapshot")
        if snap is None:
            raise not_found("snapshot", str(number))
        if snap.number != number:
            raise conflict("package_invalid", "The snapshot number does not match its filename")
        return snap


def latest_snapshot(pkg: Package) -> ExtractionSnapshot | None:
    """Read only the newest snapshot for the paper overview."""
    with pkg.locked():
        last = max(_numbers(pkg), default=0)
        return get_snapshot(pkg, last) if last else None


def snapshot_ref(pkg: Package) -> ExtractionSnapshotRef | None:
    with pkg.locked():
        return _read_local(pkg, SNAPSHOT_REF_FILE, "extraction-snapshot-ref")


def list_snapshots(pkg: Package) -> list[ExtractionSnapshotSummary]:
    with pkg.locked():
        return [snapshot_summary(get_snapshot(pkg, number)) for number in _numbers(pkg)]


def snapshot_summary(snap: ExtractionSnapshot) -> ExtractionSnapshotSummary:
    return ExtractionSnapshotSummary(
        number=snap.number, taken_at=snap.taken_at, sha256=snap.sha256, source_package=snap.source_package,
        has_person_edits=snap.has_person_edits, target_count=len(snap.targets), bundle_count=len(snap.bundles),
        document_hashes={d.name: d.sha256 for d in snap.documents},
        has_same_results=snap.same_results is not None, has_main_claims=snap.main_claims is not None)


def _person_edits(tf: TargetsFile, links: SameResultsFile | None, claims: MainClaimsFile | None) -> bool:
    return bool(tf.manual or any(r.disabled or any(e.disabled or e.edit for e in r.entries) for r in tf.llm_runs)
                or links and (links.same or links.different) or claims and (claims.person or claims.removed))


def _cited_extractions(cur: Curation, tf: TargetsFile, claims: MainClaimsFile | None) -> set[str]:
    # Keep citations that disabling a run or editing its base temporarily hides.
    items = [t for t, _ in cur._effective_of(tf, include_disabled=True)]
    items.extend(e.base for run in tf.llm_runs for e in run.entries)
    cited = {ref.extraction for item in [*items, *tf.bundles] for ref in item.refs}
    if claims:
        all_claims = [*claims.person, *claims.removed, *(claims.run.claims if claims.run else [])]
        all_claims.extend(c.replaces for c in claims.person if c.replaces)
        cited.update(p.extraction for c in all_claims for p in [*c.quotes, *c.not_extracted])
    return cited


def _documents(pkg: Package, tf: TargetsFile, claims: MainClaimsFile | None) -> list[SnapshotDocument]:
    cited = _cited_extractions(Curation(pkg, "targets"), tf, claims)
    manifest = pkg.load()
    docs = []
    for name in sorted(cited):
        r = manifest.get(name)
        if not r or r.reprocrowd.kind != "extraction":
            raise conflict("extraction_changed", f"Missing cited extraction {name}")
        raw = papers._read_regular_bytes(_local_path(pkg, r.path))
        if raw is None or "sha256:" + hashlib.sha256(raw).hexdigest() != r.hash:
            raise conflict("extraction_changed", f"{name} differs from its manifest")
        try:
            document = versions.read("document", json.loads(raw))
        except ValueError as e:
            raise conflict("package_invalid", f"Cannot read cited extraction {name}") from e
        docs.append(SnapshotDocument(name=name, sha256=r.hash, method=r.reprocrowd.method,
                                     fulltexts=r.reprocrowd.fulltexts, document=document))
    return docs


def texts_unchanged(pkg: Package, extraction: PaperExtraction) -> bool:
    """Whether the texts that the extraction cites are still the files the package recorded."""
    paths = {r.name: r.path for r in pkg.load().by_kind("extraction")}
    for text in extraction.texts:
        if not text.cited:
            continue
        raw = papers._read_regular_bytes(_local_path(pkg, paths[text.extraction])) if text.extraction in paths else None
        if raw is None or "sha256:" + hashlib.sha256(raw).hexdigest() != text.sha256:
            return False
    return True


def snapshot_matches(snapshot: ExtractionSnapshot, result: PaperExtraction, edited: bool, selection: dict | None) -> bool:
    """The same criteria govern snapshot reuse and the paper overview."""
    return (snapshot.sha256 == result.sha256 and snapshot.has_person_edits == edited
            and snapshot.passages_selection == selection)


def has_unsnapshotted_changes(pkg: Package, result: PaperExtraction, latest: ExtractionSnapshot | None) -> bool:
    """Called under the package lock with the current extraction and latest snapshot."""
    if latest is None:
        return bool(result.targets)
    edited = _person_edits(Curation(pkg, "targets").load(), _read_local(pkg, same_results.FILE, "same-results"),
                           _read_local(pkg, main_claims.FILE, "main-claims"))
    return not snapshot_matches(latest, result, edited, _read_local(pkg, passages.FILE))


def take_snapshot(pkg: Package, *, force: bool = False) -> ExtractionSnapshot:
    with pkg.locked():
        versions.ensure_writable(pkg.root)
        jobs.ensure_idle(pkg)
        extractions.refuse_replaced_extractions(pkg)
        result = load(pkg)
        if not result.targets:
            raise Stopped("targets_empty", "Enable or add a target before taking a snapshot.")
        tf = Curation(pkg, "targets").load()
        links = _read_local(pkg, same_results.FILE, "same-results")
        claims = _read_local(pkg, main_claims.FILE, "main-claims")
        selection = _read_local(pkg, passages.FILE)
        docs = _documents(pkg, tf, claims)
        edited = _person_edits(tf, links, claims)
        last = max(_numbers(pkg), default=0)
        if last and not force:
            previous = get_snapshot(pkg, last)
            if snapshot_matches(previous, result, edited, selection):
                clear_progress(pkg)
                return previous
        snap = ExtractionSnapshot(
            number=last + 1, taken_at=now(), sha256=result.sha256, source_package=pkg.id, has_person_edits=edited,
            documents=docs, targets=result.targets, bundles=tf.bundles, llm_runs=tf.llm_runs, manual=tf.manual,
            origins=result.origins, calls=result.calls, same_results=links, main_claims=claims, passages_selection=selection,
            last_item=tf.last_item, last_run=tf.last_run, last_bundle=tf.last_bundle)
        path = _local_path(pkg, f"{SNAPSHOT_DIR}/{snap.number}.json")
        path.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
            tmp.write(dump_json(snap.model_dump(mode="json")))
            tmp.close()
            try:
                os.link(tmp.name, path)  # publish complete bytes without replacing even a dangling link
            except FileExistsError as e:
                raise conflict("snapshot_exists", f"Snapshot {snap.number} already exists") from e
        history.record_event(pkg, action="snapshot_taken", component="extraction", detail=str(snap.number))
        clear_progress(pkg)
        return snap


def _verify_snapshot_hash(snap: ExtractionSnapshot, tf: TargetsFile) -> None:
    """Recompute the snapshot's effective-content SHA-256 in a scratch package before writing anything to dst_pkg."""
    from .package import init_package

    with tempfile.TemporaryDirectory(prefix="reprocrowd-snap-verify-") as tmpdir:
        scratch_root = Path(tmpdir) / "pkg"
        init_package(scratch_root, "verify", None, track=None)
        scratch = Package("verify", scratch_root)
        missing = _cited_extractions(Curation(scratch, "targets"), tf, snap.main_claims) - {d.name for d in snap.documents}
        if missing:
            raise conflict("package_invalid", f"Snapshot omits cited extractions: {', '.join(sorted(missing))}")
        for doc in snap.documents:
            if (not re.fullmatch(RESOURCE_NAME, doc.name) or doc.method != doc.document.source.method
                    or doc.fulltexts != doc.document.source.fulltexts
                    or "sha256:" + hashlib.sha256(dump_json(doc.document)).hexdigest() != doc.sha256):
                raise conflict("package_invalid", f"Invalid snapshot document {doc.name}")
            document = doc.document.model_copy(deep=True)
            meta = ExtractionMeta(added_at=now(), method=doc.method, fulltexts=list(doc.fulltexts), llm_call=document.source.llm_call)
            extractions._store(scratch, doc.name, document, meta, replace=False)
        Curation(scratch, "targets")._save(tf)
        for rel, value in ((same_results.FILE, snap.same_results), (main_claims.FILE, snap.main_claims)):
            if value is not None:
                atomic_write(scratch.path(rel), dump_json(value))
        computed = load(scratch)
        if computed.sha256 != snap.sha256:
            raise conflict("package_invalid", "The snapshot's content does not match its recorded sha256")


def _apply_documents(pkg: Package, snap: ExtractionSnapshot, src: Package | None, overwrite: bool) -> None:
    manifest = pkg.load()
    pending = []
    needed = set()
    source = src.load() if src else None
    # Preflight every document (and action citation) before copying full texts or writing anything.
    actions_file = Curation(pkg, "actions").load()
    action_refs = {
        ref.extraction
        for item in actions_file.manual
        for ref in item.refs
    } | {
        ref.extraction
        for run in actions_file.llm_runs
        for entry in run.entries
        for ref in entry.base.refs
    } | {
        er["extraction"]
        for run in actions_file.llm_runs
        for entry in run.entries
        for er in ((entry.edit or {}).get("refs") or ())
        if isinstance(er, dict) and isinstance(er.get("extraction"), str)
    }
    for doc in snap.documents:
        if (not re.fullmatch(RESOURCE_NAME, doc.name) or doc.method != doc.document.source.method
                or doc.fulltexts != doc.document.source.fulltexts
                or "sha256:" + hashlib.sha256(dump_json(doc.document)).hexdigest() != doc.sha256):
            raise conflict("package_invalid", f"Invalid snapshot document {doc.name}")
        existing = manifest.get(doc.name)
        if existing:
            if existing.reprocrowd.kind != "extraction":
                raise conflict("name_taken", f"{doc.name} is not an extraction")
            if not existing.path.startswith("extractions/"):
                raise conflict("package_invalid", f"Unexpected extraction path {existing.path}")
            path = _local_path(pkg, existing.path)
            if path.is_file() and existing.hash == doc.sha256 == "sha256:" + sha256_file(path):
                continue
            if not overwrite:
                raise conflict("extraction_changed", f"{doc.name} differs from the snapshot")
            if doc.name in action_refs:
                raise conflict("in_use", f"Extraction {doc.name!r} is cited by analysis actions; cannot overwrite it with different content.")
        else:
            _local_path(pkg, f"extractions/{doc.name}.json")
        original = source.get(doc.name) if source else None
        copy = bool(original and original.reprocrowd.kind == "extraction" and original.hash == doc.sha256
                    and original.reprocrowd.fulltexts == doc.fulltexts)
        if copy:
            path = _local_path(src, original.path)
            copy = path.is_file() and "sha256:" + sha256_file(path) == doc.sha256
        if copy:
            needed.update(doc.fulltexts)
        pending.append((doc, existing, copy))

    copied = {}
    if needed:
        copied, _ = papers.copy_verified_text(src, pkg, fulltext_names=sorted(needed), copy_extractions=False)
    for doc, existing, copy in pending:
        # Without the original package the embedded document stands alone. Never
        # attribute it to a destination full text on the basis of its name alone.
        names = [copied[n].name for n in doc.fulltexts] if copy else []
        document = doc.document.model_copy(deep=True)
        document.source.fulltexts = names
        meta = ExtractionMeta(added_at=now(), method=doc.method, fulltexts=names, llm_call=document.source.llm_call)
        if existing:
            # Explicit overwrite replaces the citing targets curation too. Register the
            # new text after any frozen products so replaced_after_freezing sees it.
            with pkg.edit() as m:
                pkg.write_json(m, doc.name, existing.path, document, schema="document", meta=meta)
        else:
            extractions._store(pkg, doc.name, document, meta, replace=overwrite)


def apply_snapshot(dst_pkg: Package, snap: ExtractionSnapshot, *, src_pkg: Package | None = None,
                   overwrite: bool = False) -> ExtractionSnapshotRef:
    packages = [dst_pkg, src_pkg] if src_pkg else [dst_pkg]
    with ExitStack() as stack:
        for pkg in sorted(packages, key=lambda p: str(p.root.resolve())):
            stack.enter_context(pkg.locked())
        versions.ensure_writable(dst_pkg.root)
        jobs.ensure_idle(dst_pkg)
        if src_pkg:
            versions.ensure_readable(src_pkg.root)
        cur = Curation(dst_pkg, "targets")
        for rel in (cur.rel, "results_schema.json", same_results.FILE, main_claims.FILE, passages.FILE, SNAPSHOT_REF_FILE):
            _local_path(dst_pkg, rel)
        before = cur.load()
        if not overwrite:
            frozen = curation.load_frozen(dst_pkg)
            if (before.manual or before.llm_runs or before.last_item or before.last_run or before.bundles or frozen and frozen.results
                    or _person_edits(before, same_results._load(dst_pkg), main_claims._load(dst_pkg))):
                edited = [e.base.id for r in before.llm_runs for e in r.entries if r.disabled or e.disabled or e.edit]
                raise conflict("targets_exist", "Applying would replace existing targets or decisions. Review them before overwriting.",
                               {"manual": [t.id for t in before.manual], "edited": edited})

        tf = TargetsFile(manual=snap.manual, bundles=snap.bundles, llm_runs=snap.llm_runs,
                         last_item=max(before.last_item, snap.last_item), last_run=max(before.last_run, snap.last_run),
                         last_bundle=max(before.last_bundle, snap.last_bundle))
        if (sorted((t for t, _ in cur._effective_of(tf, False)), key=lambda t: t.id) != snap.targets
                or _person_edits(tf, snap.same_results, snap.main_claims) != snap.has_person_edits):
            raise conflict("package_invalid", "The snapshot disagrees with its curation records")
        _verify_snapshot_hash(snap, tf)
        tf.llm_runs = [run.model_copy(update={"request": {**run.request, "copied_from_snapshot": {
            "source_package": snap.source_package, "number": snap.number, "sha256": snap.sha256}}}) for run in tf.llm_runs]
        _apply_documents(dst_pkg, snap, src_pkg, overwrite)
        cur._save(tf, shared=True)
        for rel, value in ((same_results.FILE, snap.same_results), (main_claims.FILE, snap.main_claims),
                           (passages.FILE, snap.passages_selection)):
            path = dst_pkg.path(rel)
            if value is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, dump_json(value))
            if rel != passages.FILE:
                history.local_saved(dst_pkg, rel)
        ref = ExtractionSnapshotRef(source_package=snap.source_package, snapshot_number=snap.number, snapshot_sha256=snap.sha256,
                                    taken_at=snap.taken_at, applied_at=datetime.now(timezone.utc),  # full precision, as jobs: it is compared with them
                                    document_hashes={d.name: d.sha256 for d in snap.documents},
                                    has_person_edits=snap.has_person_edits)
        atomic_write(dst_pkg.path(SNAPSHOT_REF_FILE), dump_json(ref))
        ev = history.record_event(dst_pkg, action="extraction_snapshot_applied", component="extraction",
                                  detail=f"{snap.source_package} snapshot {snap.number}")
        if snap.has_person_edits:
            package_provenance.record_person_change(dst_pkg, "extraction", "copied_edits", event_id=ev.id)
        return ref
