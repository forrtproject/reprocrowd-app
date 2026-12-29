"""The backend as a Python library: the same steps as the HTTP service and ``rc``, without a server.

    from reprocrowd import Workspace

    ws = Workspace()  # the user's configuration file; or Workspace(settings) for another
    pkg = ws.create_package("~/papers/phacking", "10.1371/journal.pbio.1002106")
    pkg.add_fulltext("paper.jats.xml")
    pkg.parse_fulltext("ft-paper-jats")
    pkg.extract_targets("ex-paper-jats")
    job = pkg.run()
    for event in job.events():
        print(event.text)
    print(job.wait().status)

A ``Workspace`` is one configuration and the packages registered there; a ``PackageHandle`` is one package, a ``JobHandle``
one job. They hold no state of their own: every call reads the package's files, which the app, ``rc`` and other processes
may change too. Errors are ``ApiError``, with the same ``code`` as the problem the HTTP API would return.

Jobs and automated workflows run in threads of the calling process and end with it: when it exits, those still running are
stopped and recorded as interrupted. Wait for them.

Sharing (Zenodo, GitHub pilots, the package database) isn't offered here; use the app or ``rc``.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from datetime import datetime
import os
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Concatenate, Iterator, Literal, Mapping, ParamSpec, Sequence, TypeVar

from pydantic import BaseModel, ValidationError

from . import (activity, ai_settings, attestations, automation, codegen, config, curation, deps, descriptive, discovery, evidence, extraction_archive, extraction_stage, extractions, figure_check, fulltexts, inputs,
               interpretation, jobs, lifecycle, main_claims, metadata, original_code, original_code_agent, paper_index, papers, recipes, report, run, same_results, scripts, shared_extraction, stages,
               step_settings, usage,
               validation, verdict, versions)
from .config import Settings
from .errors import ApiError, invalid, not_found, request_errors
from .identifiers import parse_identifier
from .package import MANIFEST, Package, Registry, Track
from .papers import PaperSummary
from .recipes.extract import Extracted, extract as run_recipe
from .schemas.ai_settings import Task as AiTask
from .schemas.badges import BadgeKind
from .schemas.automation import AutomationState, Mode
from .schemas.comparison import Comparison, CompareSettings
from .schemas.curation import Action, LlmRun, Ref, Target
from .schemas.descriptive import Descriptive
from .schemas.document import Document
from .schemas.evidence import ExecutionEvidence
from .schemas.history import HistoryComponent, HistoryList
from .history import read_events
from . import package_provenance
from .schemas.package_provenance import BaselineDiff, EditReason, PackageProvenance, ProvenanceComponent
from .schemas.exports import ResultsSchema
from .schemas.interpretation import Interpretation, InterpretationAudience
from .schemas.jobs import Job, JobEvent
from .schemas.manifest import DocumentRole, Manifest, Resource, Role
from .schemas.original_code import DiscoveryReport, OriginalCodeSpec, PackageVerdict, VerdictReview

PathLike = str | os.PathLike[str]
_UNSET: Any = object()  # Omitted track means recreation on creation and no constraint on adoption.
P = ParamSpec("P")
T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)


def _valid(model: type[M], data: Any) -> M:
    """``data`` as ``model``, or the ApiError the HTTP API has for such a request."""
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise invalid("request_invalid", f"invalid {model.__name__}", {"errors": request_errors(e)}) from e


class Workspace:
    """One configuration, and the packages in its registry. ``settings`` default to the configuration in force
    (``config.using``, else the user's file); several workspaces with different settings can be used side by side."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings if settings is not None else config.settings()
        lifecycle.stop_at_exit()

    def create_package(self, path: PathLike, identifier: str | None = None, *, track: Track | None = _UNSET, adopt: bool = False,
                       starts_over: str | None = None, fetch_metadata: bool = False) -> PackageHandle:
        """A new package in ``path`` (a new or empty folder), registered here. ``identifier``: the paper's DOI, OpenAlex id, pmid:…
        or pmcid:…; with ``fetch_metadata``, OpenAlex is asked about it. ``track``: ``recreation`` (the default) or
        ``original_code``, or None for paper-only extraction. ``adopt``: register a folder that already holds a package. ``starts_over``: the id of an earlier
        reproduction of the same paper, which the new package then names."""
        if track is _UNSET:
            track = None if adopt else "recreation"
        ident = parse_identifier(identifier) if identifier else None
        if fetch_metadata and ident is None:
            raise ApiError(400, "no_identifier", "fetch_metadata needs an identifier")
        if adopt and starts_over is not None:
            raise invalid("request_invalid", "starts_over is for a new package; an adopted one stays as it is")
        with config.using(self.settings):
            registry = Registry()
            pkg = registry.create(Path(path), ident, adopt=adopt, track=track,
                                  starts_over=registry.get(starts_over) if starts_over is not None else None)
            if fetch_metadata:
                metadata.fetch(pkg, None, overwrite=False)
        return PackageHandle(self, pkg)

    create = create_package

    def open_package(self, path: PathLike) -> PackageHandle:
        """The package in a folder, registered here if it isn't yet."""
        root = Path(path).expanduser().resolve()
        with config.using(self.settings):
            registry = Registry()
            for pkg in registry.list():
                if pkg.root == root:
                    return PackageHandle(self, pkg)
            if not (root / MANIFEST).exists():
                raise not_found("package", str(root))
            return PackageHandle(self, registry.create(root, None, adopt=True, track=None))

    def package(self, id: str) -> PackageHandle:
        """The registered package with this id."""
        with config.using(self.settings):
            return PackageHandle(self, Registry().get(id))

    def packages(self) -> list[PackageHandle]:
        """Every registered package, including those whose folder is gone."""
        with config.using(self.settings):
            return [PackageHandle(self, pkg) for pkg in Registry().list()]

    def unregister(self, id: str) -> None:
        """Forget a package. Its files stay."""
        with config.using(self.settings):
            Registry().remove(id)

    def create_paper(self, path: PathLike, identifier: str | None = None, *, fetch_metadata: bool = False,
                     checks: list[BadgeKind] | None = None, starts_over: str | None = None) -> PaperSummary:
        """A reproduction folder with a trackless extraction package and a package for each track."""
        ident = parse_identifier(identifier) if identifier else None
        if fetch_metadata and ident is None:
            raise ApiError(400, "no_identifier", "fetch_metadata needs an identifier")
        with config.using(self.settings):
            return papers.create(Path(path), ident, fetch_metadata=fetch_metadata, checks=checks, starts_over=starts_over)

    def paper(self, path: PathLike) -> PaperSummary:
        """A reproduction folder: its packages, and whether each one's recorded result is current."""
        with config.using(self.settings):
            return papers.summary(Path(path))

    def paper_index(
        self,
        doi: str | None = None,
        *,
        zip_paths: Sequence[PathLike] = (),
        include_local: bool = True,
        include_zenodo: bool = False,
        sandbox: bool | None = None,
    ) -> paper_index.PaperIndex:
        """Build a deduplicated per-paper publication index across ZIPs, local packages, and Zenodo."""
        with config.using(self.settings):
            checked = [extraction_archive.resolve_import_path(p) for p in zip_paths]
            return paper_index.build(
                doi,
                zip_paths=checked,
                include_local=include_local,
                include_zenodo=include_zenodo,
                sandbox=sandbox,
            )

    def select_checks(self, path: PathLike, checks: list[BadgeKind]) -> PaperSummary:
        """Save the checks of interest without starting work or changing either package."""
        with config.using(self.settings):
            return papers.select(Path(path), checks)

    def _paper_source(self, path: PathLike) -> PackageHandle:
        with config.using(self.settings):
            return PackageHandle(self, papers.require_extraction(Path(path)))

    def extract_paper(self, path: PathLike, *, extraction: str | None = None, targets_recipe: str | None = None,
                      select_passages: bool = True, link_same_results: bool = True, find_main_claims: bool = True,
                      profile: str | None = None, model: str | None = None,
                      cancel: threading.Event | None = None, breaking: bool = False) -> extraction_stage.ExtractionRun:
        """Run or resume extraction in the paper's trackless package. Calls a model."""
        return self._paper_source(path).extract(
            extraction=extraction, targets_recipe=targets_recipe, select_passages=select_passages,
            link_same_results=link_same_results, find_main_claims=find_main_claims, profile=profile, model=model, cancel=cancel,
            breaking=breaking)

    def paper_extraction(self, path: PathLike) -> extraction_stage.PaperExtraction:
        return self._paper_source(path).extraction()

    def cancel_paper_extraction(self, path: PathLike) -> bool:
        return self._paper_source(path).cancel_extraction()

    def take_paper_snapshot(self, path: PathLike, *, force: bool = False) -> extraction_stage.ExtractionSnapshot:
        return self._paper_source(path).take_snapshot(force=force)

    def add_paper_fulltext(self, path: PathLike, file: PathLike, *, parse: bool = True) -> dict[Track, Resource]:
        """Parse once in the paper package and return the verified copies by track (full texts if unparsed)."""
        paper = self.paper(path)
        with config.using(self.settings):
            file = inputs.paper_source(Path(paper.path), os.fspath(file))
            for record in paper.packages.values():
                if record:
                    versions.ensure_writable(Path(record.path))
            if not any(paper.packages.values()) and not paper.extraction_folder:
                raise not_found("package", paper.path)
            if paper.extraction_folder:
                source = self._paper_source(path)
                ft = source.add_fulltext(file, role="article")
                parsed = parse and ft.format != "pdf"
                if parsed:
                    source.parse_fulltext(ft.name)
                added = {}
                for track, record in paper.packages.items():
                    if record:
                        dst = Registry().get(record.id)
                        try:
                            texts, docs = papers.copy_text_from(source._pkg, dst, fulltext_names=[ft.name], copy_extractions=parsed)
                        except ApiError as e:
                            done = {k: v.name for k, v in added.items()}
                            raise ApiError(e.status, e.code, f"Could not copy {ft.name} to {dst.id}. {e.message}",
                                           {"completed": done, "failed_track": track, "fulltext": ft.name, "cause": e.details}) from e
                        package_provenance.record_person_change(dst, "inputs", "inputs_changed")
                        added[track] = docs[-1] if parsed else texts[-1]
                return added

        # Version 1 has no shared package.
        added = {}
        check_cache: dict = {}
        parse_cache: dict = {}
        with fulltexts.reuse_checks(check_cache), extractions.reuse_parsed(parse_cache):
            for track, record in paper.packages.items():
                if not record:
                    continue
                ft = None
                try:
                    pkg = self.package(record.id)
                    ft = pkg.add_fulltext(file, role="article")
                    added[track] = pkg.parse_fulltext(ft.name) if parse and ft.format != "pdf" else ft
                except ApiError as e:
                    if not added and ft is None:
                        raise
                    done = {k: v.name for k, v in added.items()}
                    retry = f"Parse {ft.name} in {record.id}" if ft else f"Add the full text to {record.id}"
                    raise ApiError(e.status, e.code, f"Completed workspaces: {', '.join(done) or 'none'}. {retry} separately. {e.message}",
                                   {"completed": done, "failed_track": track, "fulltext": ft.name if ft else None,
                                    "cause": e.details}) from e
        if not added:
            raise not_found("package", paper.path)
        return added

    def add_paper_input(self, path: PathLike, file: PathLike, *, role: Role | None = None, note: str = "",
                        unpack: bool = True) -> dict[Track, list[Resource]]:
        """Route author material only to original code. Share study inputs even before both checks are selected."""
        paper = self.paper(path)
        with config.using(self.settings):
            source = inputs.paper_source(Path(paper.path), os.fspath(file))
            authors = role == "code" or (source.is_file() and inputs.guess_role(source.name) == "code")
            if not authors:
                inputs.check_study_inputs(source)
        # Routing applies to the project. Classify members individually and keep ZIP containers as "other".
        project = source.is_dir() or source.suffix.lower() in inputs.ARCHIVE_SUFFIXES
        member_role = None if project else "code" if authors else role
        added = {}
        for track, record in paper.packages.items():
            if record and (not authors or track == "original_code"):
                try:
                    added[track] = self.package(record.id).add_input(source, role=member_role, note=note, unpack=unpack)
                except ApiError as e:
                    if not added:
                        raise
                    raise ApiError(e.status, e.code, f"Already added to the author workspace. Add to {record.id} separately: {e.message}",
                                   e.details) from e
        if not added:
            raise not_found("package", "no registered original_code package" if authors else paper.path)
        return added

    def run_paper(self, path: PathLike, *, checks: list[BadgeKind | Literal["extraction"]] | None = None, allow_execution: bool = False,
                  mode: Literal["full", "review_targets"] = "full", **options: Any) -> dict[str, dict]:
        """Run explicit checks, or selected execution workflows. Only explicit 'descriptive' authorises its model call.
        Fresh tracks share a first snapshot. Request "extraction" explicitly to save one independently; one that checks use stays as it is.
        For this request only, ``allow_execution`` permits installation of required R and Python packages outside
        the sandbox, including those introduced by repairs or translations, and execution of the analysis.
        Wait for each pass and return each outcome independently, including pauses. Options are those of automate()."""
        paper = self.paper(path)
        if checks is None and paper.selected is None:
            raise invalid("request_invalid", "The saved checks can't be read. Choose them with select_checks() or pass checks.")
        if checks is None and not paper.selected:
            raise invalid("request_invalid", "No checks chosen yet. Choose them with select_checks() or pass checks.")
        if checks is None and paper.selected == ["descriptive"]:
            raise invalid("request_invalid", "Opt in with checks=['descriptive'] to run the model assessment.")
        explicit = checks is not None and "extraction" in checks
        requested = papers.selection([k for k in checks if k != "extraction"] if checks is not None else
                                     [k for k in paper.selected or () if k != "descriptive"], allow_none=explicit)
        needs_snapshot = paper.extraction and paper.extraction.latest_snapshot is None and any(
            k != "descriptive" and papers.CHECKS[k] in paper.fresh_tracks for k in requested)

        stop = threading.Event()

        def wait_package(pkg: PackageHandle, *, owned: bool, expected_started_at: datetime | None) -> AutomationState | None:
            while (state := pkg.automation()) is not None and state.status == "running":
                if stop.is_set():
                    if owned and expected_started_at is not None and state.started_at == expected_started_at:
                        try:
                            pkg.cancel_automation(expected_started_at=expected_started_at)
                        except ApiError:
                            pass
                    return pkg.automation()
                stop.wait(0.1)
            return state

        def run_check(kind: str) -> dict:
            extracting = kind == "extraction"
            record = None if extracting else paper.packages[papers.CHECKS[kind]]
            if extracting:
                pid = paper.extraction.package_id if paper.extraction else None
            else:
                pid = record.id if record else None
            if pid is None:
                return {"status": "missing"}
            try:
                pkg = self.package(pid)
                if kind == "descriptive":
                    if record.descriptive:
                        return {"status": "current"}
                    pkg.describe(profile=options.get("llm_profile"), model=options.get("llm_model"))
                    return {"status": "completed"}
                state = pkg.automation()
                if extracting and not (state and state.status == "running") and pkg.shared_extraction().used_by:
                    return {"status": "current", "snapshot": paper.extraction.latest_snapshot}  # running it again could put them out of date
                if state and state.status != "completed" and (
                    (extracting and state.mode != "extraction") or (not extracting and state.mode == "extraction")
                ):
                    detail = ("Another workflow occupies the extraction package." if extracting
                              else "An extraction workflow occupies this track package.")
                    return {"status": "error", "problem": {"code": "automation_paused", "detail": detail}}
                owned = False
                owned_started_at: datetime | None = None
                if state and state.status == "running":
                    pass
                elif state and state.status in ("paused", "failed", "cancelled", "interrupted"):
                    started = pkg.automate("resume", allow_execution=allow_execution and not extracting, **options)
                    owned = True
                    owned_started_at = started.started_at
                elif (extracting and paper.extraction and paper.extraction.latest_snapshot is not None and not paper.extraction.has_unsnapshotted_changes
                        and paper.extraction.status != "stale"):
                    return {"status": "current", "snapshot": paper.extraction.latest_snapshot}
                elif record and record.current:
                    return {"status": "current", "report": record.report}
                else:
                    started = pkg.automate(mode="extraction" if extracting else mode, allow_execution=allow_execution and not extracting, **options)
                    owned = True
                    owned_started_at = started.started_at
                state = wait_package(pkg, owned=owned, expected_started_at=owned_started_at)
                return state.model_dump(mode="json") if state else {"status": "discarded"}
            except ApiError as e:
                return {"status": "error", "problem": {"code": e.code, "detail": e.message}}

        track_a = [k for k in requested if papers.CHECKS[k] == "original_code"]
        track_b = [k for k in requested if papers.CHECKS[k] == "recreation"]
        outcomes = {}
        if explicit or needs_snapshot:
            extraction = run_check("extraction")
            if extraction["status"] not in ("completed", "current"):
                return {"extraction": extraction}
            if explicit:
                outcomes["extraction"] = extraction
        if track_a and track_b:
            def run_lane(lane: list[BadgeKind]) -> list[tuple[BadgeKind, dict]]:
                lane_out: list[tuple[BadgeKind, dict]] = []
                for kind in lane:
                    if stop.is_set():
                        break
                    lane_out.append((kind, run_check(kind)))
                return lane_out

            pool = ThreadPoolExecutor(max_workers=2)
            try:
                fa = pool.submit(copy_context().run, run_lane, track_a)
                fb = pool.submit(copy_context().run, run_lane, track_b)
                pending = {fa, fb}
                while pending:
                    done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                    for fut in done:
                        if fut.exception() is not None:
                            stop.set()
                            fut.result()
                for kind, outcome in [*fa.result(), *fb.result()]:
                    outcomes[kind] = outcome
            except BaseException:
                stop.set()
                raise
            finally:
                pool.shutdown(wait=not stop.is_set(), cancel_futures=stop.is_set())
        else:
            for kind in requested:
                outcomes[kind] = run_check(kind)
        order = ["extraction", *requested] if explicit else requested
        return {k: outcomes[k] for k in order}

    def extract(self, document: Document | PathLike, out: PathLike, *, recipe: str | None = None, name: str | None = None,
                sections: Sequence[str] = (), items: Sequence[str] = (), instructions: str = "", prompt: str | None = None,
                context: Mapping[str, str] | None = None, profile: str | None = None, model: str | None = None) -> Extracted:
        """Ask a model for targets or actions in a document, outside any package, e.g. to compare recipes. Calls a model.

        ``document``: a parsed paper, or the path of one saved as JSON (a package's extractions/*.json); ``name``: what refs call
        it (default the file's name without .json, or "document"). ``recipe``: the name of a registered recipe (``recipes.RECIPES``);
        default the default for targets.
        ``out``: the folder whose llm-calls/ gets the call's record. ``context``: what an action prompt shows besides the document
        (``recipes.extract.CONTEXT``). Nothing else is written; the result has the answer, the items read from it and those rejected, and,
        for a recipe that groups them (such as ``targets/inland-slate-thistle``), the bundles they are in."""
        chosen = recipes.get(recipe if recipe is not None else recipes.DEFAULTS["targets"])
        if isinstance(document, Document):
            doc, name = document, name or "document"
        else:
            path = Path(document).expanduser()
            try:
                doc = Document.model_validate_json(path.read_bytes())
            except OSError as e:
                raise invalid("request_invalid", f"can't read {path}: {e}") from e
            except ValidationError as e:
                raise invalid("request_invalid", f"{path} is no parsed document", {"errors": request_errors(e)}) from e
            name = name or path.name.removesuffix(".json")
        folder = Path(out).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        with config.using(self.settings):
            return run_recipe(chosen, doc, name, calls=folder, scope=extractions.Scope(list(sections), list(items)),
                              instructions=instructions, template=prompt, context=context, profile=profile, model=model)


def _step(write: bool, component: ProvenanceComponent | None = None, reason: EditReason = "changed_by_person") -> Callable[[Callable[Concatenate[PackageHandle, P], T]], Callable[Concatenate[PackageHandle, P], T]]:
    """A method that runs with its workspace's configuration, on a package whose version allows it (versions.ensure_access)."""

    def wrap(method: Callable[Concatenate[PackageHandle, P], T]) -> Callable[Concatenate[PackageHandle, P], T]:
        @wraps(method)
        def call(self: PackageHandle, /, *args: P.args, **kwargs: P.kwargs) -> T:
            with config.using(self.workspace.settings):
                versions.ensure_access(self._pkg.root, write=write)
                result = method(self, *args, **kwargs)
                if component:
                    package_provenance.record_person_change(self._pkg, component, reason)
                return result

        return call

    return wrap


_reads, _changes = _step(write=False), _step(write=True)


_input_change = _step(True, "inputs", "inputs_changed")
_edit_extraction = _step(True, "extraction")
_rerun_extraction = _step(True, "extraction", "rerun_by_person")
_edit_code = _step(True, "code")


def _builds_on_targets(method: Callable[Concatenate[PackageHandle, P], T]) -> Callable[Concatenate[PackageHandle, P], T]:
    """A method that makes something from the targets: a check first takes the paper's extraction, or is refused if the one it took has
    changed since (``extraction_outdated``; see ``use_extraction``)."""

    @wraps(method)
    def call(self: PackageHandle, /, *args: P.args, **kwargs: P.kwargs) -> T:
        shared_extraction.use(self._pkg)
        return method(self, *args, **kwargs)

    return call


class PackageHandle:
    """One package of a workspace. Methods that call a model, run code or download say so; nothing else does.

    Methods that change a paper's extraction, or have a model do it, take ``breaking``. While checks use the extraction they are refused
    (``extraction_in_use``) without ``breaking=True``, since the change puts those checks out of date. The same argument allows a change of
    the AI settings that results were made with (``ai_settings_in_use``), which naming another profile or model for a run also is."""

    def __init__(self, workspace: Workspace, pkg: Package):
        self.workspace, self._pkg = workspace, pkg

    def __repr__(self) -> str:
        return f"<PackageHandle {self.id!r} at {str(self.path)!r}>"

    @property
    def id(self) -> str:
        return self._pkg.id

    @property
    def path(self) -> Path:
        return self._pkg.root

    # ---------- the package ----------

    def version(self) -> versions.PackageVersion:
        """Whether this version of ReproCrowd can change the package, only read it, or neither."""
        return versions.check(self._pkg.root)

    def validate(self) -> validation.ValidationReport:
        """Integrity, schemas and references of the whole package."""
        with config.using(self.workspace.settings):
            return validation.validate_package(self._pkg)

    @_reads
    def manifest(self) -> Manifest:
        return self._pkg.load()

    @_reads
    def provenance(self) -> PackageProvenance:
        """Local workflow attribution, current differences and baseline availability."""
        return package_provenance.get(self._pkg)

    @_reads
    def provenance_diff(self) -> BaselineDiff:
        """File differences and history since the pure AI baseline."""
        return package_provenance.diff_from_baseline(self._pkg)

    @_changes
    def restore_pure_ai_baseline(self) -> PackageProvenance:
        """Restore the captured products, retaining local edit history."""
        return package_provenance.restore_baseline(self._pkg)

    @_reads
    def history(self, component: HistoryComponent | None = None, limit: int | None = None, since_seq: int | None = None) -> HistoryList:
        """Local package changes after since_seq, oldest first."""
        return read_events(self._pkg, component=component, limit=limit, since_seq=since_seq)

    @_reads
    def stages(self) -> list[stages.StageState]:
        """Where each stage of the workflow stands, in order. A stage that is out of date puts every stage below it out of date."""
        return stages.stages(self._pkg)

    @_reads
    def activity(self) -> activity.PackageActivity:
        """Where the package stands: its last run, comparison, verdict and report."""
        return activity.activity(self._pkg)

    @_changes
    def fetch_metadata(self, identifier: str | None = None, *, overwrite: bool = False) -> dict[str, Any]:
        """Ask OpenAlex about the paper. ``identifier`` defaults to the package's."""
        return metadata.fetch(self._pkg, identifier, overwrite)

    # ---------- the paper and the inputs ----------

    @_reads
    def fulltexts(self) -> list[Resource]:
        return self._pkg.load().by_kind("fulltext")

    @_input_change
    def add_fulltext(self, path: PathLike, *, name: str | None = None, role: DocumentRole | None = None) -> Resource:
        """Copy a full text into the package: JATS, TEI, Docling JSON, PDF, DOCX or Markdown."""
        return fulltexts.add_local(self._pkg, os.fspath(path), name, role)

    @_reads
    def fulltext_candidates(self) -> dict[str, Any]:
        """Full texts of the paper found online (asks OpenAlex and Europe PMC)."""
        return fulltexts.list_candidates(self._pkg)

    @_input_change
    def fetch_fulltext(self, candidate: str, *, name: str | None = None, role: DocumentRole | None = None) -> Resource:
        """Download one of ``fulltext_candidates``, by its id."""
        return fulltexts.add_candidate(self._pkg, candidate, name, role)

    @_input_change
    def convert_fulltext(self, fulltext: str, converter: Literal["grobid", "docling"], *, name: str | None = None,
                         role: DocumentRole | None = None) -> Resource:
        """Convert a PDF with a configured converter."""
        return fulltexts.convert(self._pkg, fulltext, converter, name, role)

    @_reads
    def extractions(self) -> list[Resource]:
        return self._pkg.load().by_kind("extraction")

    @_input_change
    def parse_fulltext(self, fulltext: str, *, name: str | None = None, replace: bool = False) -> Resource:
        """Parse a full text into an extraction, whose passages targets and actions refer to."""
        return extractions.parse(self._pkg, fulltext, name, replace)

    @_input_change
    def reconcile_fulltexts(self, fulltexts: Sequence[str], *, instructions: str = "", prompt: str | None = None, profile: str | None = None,
                            model: str | None = None, name: str | None = None, replace: bool = False) -> Resource:
        """Merge several full texts into one extraction. Calls a model."""
        with ai_settings.use(self._pkg, "extraction", profile, model, remakes=False) as choice:
            profile, model = choice
            return extractions.reconcile(self._pkg, list(fulltexts), prompt=prompt, instructions=instructions, profile=profile, name=name,
                                         replace=replace, model=model)

    @_reads
    def document(self, extraction: str) -> Document:
        """The content of an extraction."""
        return extractions.get(self._pkg, extraction)[1]

    @_reads
    def inputs(self) -> list[Resource]:
        return self._pkg.load().by_kind("input")

    @_input_change
    def add_input(self, path: PathLike, *, role: Role | None = None, note: str = "", unpack: bool = True) -> list[Resource]:
        """Copy a data or code file, a folder or an archive into the package. ``role``: guessed from the file's name if None."""
        return inputs.add(self._pkg, os.fspath(path), role, note, unpack)

    # ---------- targets and actions ----------

    @_reads
    def targets(self, *, include_disabled: bool = False) -> list[Target]:
        """The results to reproduce, with edits applied."""
        return [t for t, _ in curation.Curation(shared_extraction.targets_of(self._pkg), "targets").effective(include_disabled)]

    @_edit_extraction
    def add_target(self, *, breaking: bool = False, **fields: Any) -> Target:
        """Add a target by hand. ``fields`` are those of ``schemas.curation.TargetFields``."""
        shared_extraction.allow_change(self._pkg, breaking)
        return curation.Curation(self._pkg, "targets").add(fields)

    @_edit_extraction
    def edit_target(self, id: str, *, breaking: bool = False, **changes: Any) -> Target:
        """Change a target, or leave one a model extracted out with ``disabled=True``. A model's own version is kept."""
        shared_extraction.allow_change(self._pkg, breaking)
        return curation.Curation(self._pkg, "targets").patch(id, changes)[0]

    @_rerun_extraction
    def extract_targets(self, extraction: str, *, sections: Sequence[str] = (), items: Sequence[str] = (), instructions: str = "",
                        prompt: str | None = None, profile: str | None = None, model: str | None = None, recipe: str | None = None,
                        breaking: bool = False) -> LlmRun:
        """Extract targets from an extraction, or only some of its ``sections`` or passages (``items``). Calls a model. ``recipe``: a
        registered recipe (``recipes.RECIPES``), default the default; one that groups targets adds its bundles too."""
        shared_extraction.allow_change(self._pkg, breaking)
        return self._extract("targets", extraction, sections, items, instructions, prompt, profile, model, recipe, breaking)

    @_changes
    def extract(self, *, extraction: str | None = None, targets_recipe: str | None = None, select_passages: bool = True, link_same_results: bool = True,
                find_main_claims: bool = True, profile: str | None = None, model: str | None = None, cancel: threading.Event | None = None,
                breaking: bool = False) -> extraction_stage.ExtractionRun:
        """Extract what the paper alone determines: the targets, the numbers that report the same result, and the main claims. Needs the
        paper's parsed text, but no track, data or code. Calls a model, and returns when it is done. What is there already and still
        fits is kept, so calling it again resumes a run that stopped. ``cancel`` stops it, as does ``cancel_extraction`` from another thread."""
        shared_extraction.allow_change(self._pkg, breaking)
        with ai_settings.use(self._pkg, "extraction", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return extraction_stage.run(self._pkg, extraction_stage.Options(
                extraction=extraction, targets_recipe=targets_recipe, select_passages=select_passages, link_same_results=link_same_results,
                find_main_claims=find_main_claims, llm_profile=profile, llm_model=model), cancel)

    @_reads
    def extraction(self) -> extraction_stage.PaperExtraction:
        """Everything extracted from the paper, as it holds now, with a hash of its content."""
        return extraction_stage.load(shared_extraction.targets_of(self._pkg))

    @_changes
    def take_snapshot(self, *, force: bool = False) -> extraction_stage.ExtractionSnapshot:
        return extraction_stage.take_snapshot(self._pkg, force=force)

    @_reads
    def snapshots(self) -> list[extraction_stage.ExtractionSnapshotSummary]:
        return extraction_stage.list_snapshots(self._pkg)

    @_reads
    def snapshot(self, number: int) -> extraction_stage.ExtractionSnapshot:
        return extraction_stage.get_snapshot(self._pkg, number)

    @_reads
    def snapshot_ref(self) -> extraction_stage.ExtractionSnapshotRef | None:
        return extraction_stage.snapshot_ref(self._pkg)

    @_reads
    def evaluate_extraction(self, reference_path: PathLike, *, snapshot: int | None = None):
        """Score the live extraction or an immutable snapshot deterministically against an external reference JSON."""
        from . import extraction_eval

        return extraction_eval.evaluate_package(self._pkg, os.fspath(reference_path), snapshot=snapshot)

    @_reads
    def ai_settings(self) -> ai_settings.AiSettings:
        """The profile, model and effort of each kind of task, one set for a paper and all its checks. They follow the service's defaults
        until something runs, which fixes them."""
        return ai_settings.view(self._pkg)

    @_changes
    def set_ai_settings(self, task: AiTask, profile: str | None = None, model: str | None = None, *, breaking: bool = False) -> ai_settings.AiSettings:
        """Change them for one task; without a profile and model, to the service's default."""
        return ai_settings.change(self._pkg, {task: (profile, model)}, breaking=breaking)

    @_reads
    def shared_extraction(self) -> shared_extraction.SharedExtraction:
        """All checks of a paper use its extraction. For a check: whether it uses the extraction as it is now. For the extraction: which
        checks a change would make out of date."""
        return shared_extraction.status(self._pkg)

    @_changes
    def use_extraction(self) -> extraction_stage.ExtractionSnapshotRef | None:
        """Bring a check up to date with the paper's extraction. What it made from an earlier version is kept, and is out of date until
        it is made again. None if there is nothing to take."""
        return shared_extraction.use(self._pkg, update=True)

    @_changes
    def apply_snapshot(self, source_package: str, number: int, *, overwrite: bool = False, breaking: bool = False) -> extraction_stage.ExtractionSnapshotRef:
        shared_extraction.refuse_own(self._pkg)
        shared_extraction.allow_change(self._pkg, breaking)
        src = self.workspace.package(source_package)
        return extraction_stage.apply_snapshot(self._pkg, src.snapshot(number), src_pkg=src._pkg, overwrite=overwrite)

    @_reads
    def cancel_extraction(self) -> bool:
        """Stop a running ``extract`` in this process. False: none is running."""
        return extraction_stage.cancel(self._pkg)

    @_rerun_extraction
    def find_same_results(self, *, profile: str | None = None, model: str | None = None, breaking: bool = False) -> same_results.SameResults:
        """Ask a model which printed numbers report the same result, with every value hidden from it. Keeps what a person decided."""
        shared_extraction.allow_change(self._pkg, breaking)
        with ai_settings.use(self._pkg, "extraction", profile, model, breaking=breaking, remakes=False) as choice:
            profile, model = choice
            return same_results.find(self._pkg, profile=profile, model=model)

    @_edit_extraction
    def decide_same_results(self, action: same_results.Action, members: Sequence[str], others: Sequence[str] = (), *,
                            breaking: bool = False) -> same_results.SameResults:
        """Link (``same``) or separate (``different``) numbers by key, such as ``T001`` or ``T006[3,1]``, or ``undo`` that. With
        ``others``, only pairs of a member and one of the others are meant."""
        shared_extraction.allow_change(self._pkg, breaking)
        return same_results.decide(self._pkg, action, members, others)

    @_reads
    def same_results(self) -> same_results.SameResults:
        """The linked and uncertain numbers as they hold for the current targets, and whether their values agree."""
        return same_results.load(shared_extraction.targets_of(self._pkg))

    @_rerun_extraction
    def find_main_claims(self, *, profile: str | None = None, model: str | None = None, breaking: bool = False) -> main_claims.MainClaims:
        """Ask a model for the paper's main claims, as quotes, and the targets and table cells that directly support each. Keeps what a
        person decided."""
        shared_extraction.allow_change(self._pkg, breaking)
        with ai_settings.use(self._pkg, "extraction", profile, model, breaking=breaking, remakes=False) as choice:
            profile, model = choice
            return main_claims.find(self._pkg, profile=profile, model=model)

    @_edit_extraction
    def add_main_claim(self, quotes: Sequence[Ref], *, direct: Sequence[str] = (), context: Sequence[str] = (),
                       not_extracted: Sequence[Ref] = (), breaking: bool = False) -> main_claims.MainClaims:
        """Add a claim by hand: the sentences that state it and, by key (``T001``, or ``T006[3,1]`` for a table cell), the estimates that
        support it directly and those that are only context. ``not_extracted``: where the paper reports one that isn't a target."""
        shared_extraction.allow_change(self._pkg, breaking)
        return main_claims.add(self._pkg, quotes, direct, context, not_extracted)

    @_edit_extraction
    def correct_main_claim(self, id: str, quotes: Sequence[Ref], *, direct: Sequence[str] = (), context: Sequence[str] = (),
                           not_extracted: Sequence[Ref] = (), breaking: bool = False) -> main_claims.MainClaims:
        """Replace a claim's sentences and links, as in ``add_main_claim``."""
        shared_extraction.allow_change(self._pkg, breaking)
        return main_claims.correct(self._pkg, id, quotes, direct, context, not_extracted)

    @_edit_extraction
    def remove_main_claim(self, id: str, *, breaking: bool = False) -> main_claims.MainClaims:
        """Say that a claim isn't a main claim; a later search doesn't bring it back."""
        shared_extraction.allow_change(self._pkg, breaking)
        return main_claims.remove(self._pkg, id)

    @_edit_extraction
    def restore_main_claim(self, id: str, *, breaking: bool = False) -> main_claims.MainClaims:
        """Undo a correction or a removal."""
        shared_extraction.allow_change(self._pkg, breaking)
        return main_claims.restore(self._pkg, id)

    @_reads
    def main_claims(self) -> main_claims.MainClaims:
        """The paper's main claims as they hold for the current text and targets."""
        return main_claims.load(shared_extraction.targets_of(self._pkg))

    @_rerun_extraction
    @_builds_on_targets
    def find_step_settings(self, *, profile: str | None = None, model: str | None = None, breaking: bool = False) -> step_settings.StepSettings:
        """Ask a model which decisions each analysis step needs and whether the paper settles them, with the paper's results hidden
        from it. Keeps what a person decided."""
        with ai_settings.use(self._pkg, "extraction", profile, model, breaking=breaking, remakes=False) as choice:
            profile, model = choice
            return step_settings.find(self._pkg, profile=profile, model=model)

    @_reads
    def step_settings(self) -> step_settings.StepSettings:
        """The settings of the current analysis steps, each unambiguous, unspecified or assumed, and what the current code assumes."""
        return step_settings.load(self._pkg)

    @_edit_extraction
    @_builds_on_targets
    def add_step_setting(self, **fields: Any) -> step_settings.StepSettings:
        """Add a setting by hand. ``fields`` are those of ``schemas.step_settings.SettingFields``, without ``chosen_by``."""
        return step_settings.add(self._pkg, fields)

    @_edit_extraction
    @_builds_on_targets
    def edit_step_setting(self, id: str, *, removed: bool | None = None, **changes: Any) -> step_settings.StepSettings:
        """Correct a setting, choose its ``value``, or take it out with ``removed=True``. The model's own version is kept."""
        return step_settings.edit(self._pkg, id, changes, removed=removed)

    @_edit_extraction
    @_builds_on_targets
    def reset_step_setting(self, id: str) -> step_settings.StepSettings:
        """Forget what a person changed in a setting. One that a person added is deleted."""
        return step_settings.reset(self._pkg, id)

    @_changes
    @_builds_on_targets
    def freeze_targets(self) -> ResultsSchema:
        """Fix the enabled targets as those the analysis has to produce."""
        return curation.freeze_targets(self._pkg)

    @_reads
    def actions(self, *, include_disabled: bool = False) -> list[Action]:
        """The steps of the analysis, with edits applied."""
        return [a for a, _ in curation.Curation(self._pkg, "actions").effective(include_disabled)]

    @_edit_extraction
    @_builds_on_targets
    def add_action(self, **fields: Any) -> Action:
        """Add an action by hand. ``fields`` are those of ``schemas.curation.ActionFields``."""
        return curation.Curation(self._pkg, "actions").add(fields)

    @_edit_extraction
    @_builds_on_targets
    def edit_action(self, id: str, **changes: Any) -> Action:
        """Change an action, or leave one a model extracted out with ``disabled=True``. A model's own version is kept."""
        return curation.Curation(self._pkg, "actions").patch(id, changes)[0]

    @_rerun_extraction
    @_builds_on_targets
    def extract_actions(self, extraction: str, *, sections: Sequence[str] = (), items: Sequence[str] = (), instructions: str = "",
                        prompt: str | None = None, profile: str | None = None, model: str | None = None, recipe: str | None = None,
                        breaking: bool = False) -> LlmRun:
        """Extract the steps of the analysis, like ``extract_targets``. Calls a model."""
        return self._extract("actions", extraction, sections, items, instructions, prompt, profile, model, recipe, breaking)

    def _extract(self, kind: str, extraction: str, sections: Sequence[str], items: Sequence[str], instructions: str, prompt: str | None,
                 profile: str | None, model: str | None, recipe: str | None, breaking: bool) -> LlmRun:
        with ai_settings.use(self._pkg, "extraction", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return curation.Curation(self._pkg, kind).generate(extraction, extractions.Scope(list(sections), list(items)), instructions=instructions,
                                                               prompt=prompt, profile=profile, model=model, recipe=recipe)

    # ---------- the analysis ----------

    @_edit_code
    @_builds_on_targets
    def write_script(self, template: str | None = None, *, on_modified: scripts.OnModified = "refuse") -> list[Path]:
        """Write the workflow and its files from a template (default: targets where R is installed, otherwise snakemake), and
        freeze the targets. ``on_modified``: what to do with files edited since they were written (refuse, keep, overwrite).
        Returns the files written."""
        template = scripts.default_template() if template is None else template
        return [self._pkg.path(f) for f in scripts.write(self._pkg, template, on_modified)["files"]]

    @_reads
    def original_code(self) -> OriginalCodeSpec:
        """How the authors' code is run and where its results are (original-code packages)."""
        return original_code.get_spec(self._pkg)

    @_edit_code
    @_builds_on_targets
    def set_original_code(self, spec: OriginalCodeSpec | Mapping[str, Any]) -> OriginalCodeSpec:
        return original_code.save_spec(self._pkg, _valid(OriginalCodeSpec, spec))

    @_changes
    def discover_original_code(self) -> DiscoveryReport:
        """Scan the inputs for the authors' scripts. Runs none of them."""
        return discovery.discover(self._pkg)

    @_changes
    @_builds_on_targets
    def generate_code(self, *, instructions: str = "", allow_exec: bool = False, blind: bool = True, profile: str | None = None,
                      model: str | None = None, breaking: bool = False) -> JobHandle:
        """Start the coding agent on the master script. Calls a model. ``allow_exec``: the agent may also run commands.
        ``blind``: keep the reported values from a first attempt."""
        with ai_settings.use(self._pkg, "coding", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return self._started_job(codegen.start(self._pkg, profile=profile, allow_exec=allow_exec, instructions=instructions, model=model, blind=blind))

    @_changes
    @_builds_on_targets
    def assist_original_code(self, *, instructions: str = "", allow_install: bool = False, profile: str | None = None,
                             model: str | None = None, breaking: bool = False) -> JobHandle:
        """Start the agent that proposes how to run the authors' code. Calls a model."""
        with ai_settings.use(self._pkg, "coding", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return self._started_job(original_code_agent.start(self._pkg, profile=profile, model=model, allow_install=allow_install, instructions=instructions))

    @_changes
    def install_dependencies(self, *, r: Sequence[str] = (), python: Sequence[str] = (), r_forge: Sequence[str] = (), r_github: Sequence[str] = (),
                             allow_github: bool = False, scope: deps.Scope | None = None, from_discovery: bool = False) -> JobHandle:
        """Install packages the authors' code needs. Downloads and runs their installers."""
        with ai_settings.use(self._pkg):
            return self._started_job(deps.start(self._pkg, r=list(r), python=list(python), r_forge=list(r_forge), r_github=list(r_github),
                                                allow_github=allow_github, scope=scope, from_discovery=from_discovery))

    @_changes
    @_builds_on_targets
    def run(self, *, runs: int = 1, allow_unconfined: bool = False) -> JobHandle:
        """Run the analysis (recreation: the master script; original code: the authors' scripts) on this computer. ``runs=2``
        checks that it gives the same results twice. ``allow_unconfined``: run the authors' code even where there is no
        sandbox."""
        with ai_settings.use(self._pkg):
            return self._started_job(run.start(self._pkg, runs=runs, allow_unconfined=allow_unconfined))

    def _started_job(self, job: Job) -> JobHandle:
        package_provenance.manual_job(self._pkg, job.type)
        return JobHandle(self, job.id)

    @_reads
    def jobs(self) -> list[JobHandle]:
        """Every job of the package, oldest first."""
        return [JobHandle(self, job.id) for job in jobs.list_jobs(self._pkg)]

    @_reads
    def job(self, id: str) -> JobHandle:
        return JobHandle(self, jobs.load(self._pkg, id).id)

    # ---------- the automated workflow ----------

    @_changes
    def automate(self, action: Literal["start", "resume"] = "start", *, mode: Mode = "full", allow_execution: bool = False,
                 breaking: bool = False, expected_started_at: datetime | str | None = None,
                 expected_updated_at: datetime | str | None = None, **options: Any) -> AutomationState:
        """Start the automated workflow, or resume a stopped one: every step up to the local report, pausing where a person is
        needed. May call models. For this request only, ``allow_execution`` permits installing required R and Python
        packages outside the sandbox and running the analysis. Renew consent on resume. ``options`` are those of
        ``schemas.automation.AutomationOptions``. Returns at once; see ``wait_for_automation``."""
        shared_extraction.allow_change(self._pkg, breaking)
        payload: dict[str, Any] = {"action": action, "mode": mode, "allow_execution": allow_execution, **options}
        if expected_started_at is not None:
            payload["expected_started_at"] = expected_started_at
        if expected_updated_at is not None:
            payload["expected_updated_at"] = expected_updated_at
        return automation.submit(self._pkg, _valid(automation.AutomationRequest, payload), breaking=breaking)

    @_reads
    def automation(self) -> AutomationState | None:
        """The automated workflow's state; None if it never ran here."""
        return automation.status(self._pkg)

    def wait_for_automation(self, timeout: float | None = None) -> AutomationState | None:
        """Block until the automated workflow isn't running (completed, paused, failed …). TimeoutError after ``timeout`` seconds."""
        end = None if timeout is None else time.monotonic() + timeout
        while (state := self.automation()) is not None and state.status == "running":
            if end is not None and time.monotonic() >= end:
                raise TimeoutError(f"the Full AI run of {self.id} is still running after {timeout:g} s")
            time.sleep(0.1)
        return state

    @_changes
    def cancel_automation(self, *, expected_started_at: datetime | None = None) -> AutomationState | None:
        return automation.cancel(self._pkg, expected_started_at=expected_started_at)

    @_changes
    def discard_automation(self) -> None:
        """Forget a stopped workflow, so that a new one can start. The package's files are kept."""
        automation.discard(self._pkg)

    # ---------- results ----------

    @_reads
    def compare(self, *, rounding: Literal["reported"] | int = "reported", partial_units: int = 5) -> Comparison:
        """Compare the results with the targets. Ends the blinded first attempt. ``rounding``: to the decimals the paper reports,
        or to a number of decimals; ``partial_units``: how many units of the last digit off still count as partial (0 to 9)."""
        return run.comparison(self._pkg, _valid(CompareSettings, {"rounding": rounding, "partial_units": partial_units}))

    @_changes
    def compare_figures(self, targets: Sequence[str] | None = None, *, profile: str | None = None,
                        model: str | None = None) -> figure_check.FigureComparisons:
        """Ask a model to compare new or changed figures. The advice stays local. Few profiles take images, so naming one here doesn't change
        the reproduction's AI settings."""
        with ai_settings.use_once(self._pkg, "extraction", profile, model) as choice:
            profile, model = choice
            return figure_check.compare(self._pkg, only=targets, profile=profile, model=model)

    @_reads
    def figure_comparison(self) -> figure_check.FigureComparisons:
        """Read the saved figure comparisons and check whether each is stale."""
        return figure_check.load(self._pkg)

    @_reads
    def verdict(self) -> PackageVerdict:
        """The Computational verdict with counts, attribution and repeat findings for each claim."""
        original_code.require_track(self._pkg)
        return verdict.evaluate(self._pkg)

    @_changes
    def endorse_verdict(self, expected: PackageVerdict, *, reviewed_by: str) -> VerdictReview:
        """Endorse the Computational assessment you reviewed. Regenerate the report to include the review."""
        return attestations.endorse(self._pkg, expected=expected, reviewed_by=reviewed_by)

    @_reads
    def evidence(self) -> ExecutionEvidence:
        """What ran, with which files, and whether they changed since."""
        return evidence.get(self._pkg)

    @_reads
    def usage(self) -> usage.UsageReport:
        """Models asked for and reported per call, and the tokens where the CLI says."""
        return usage.report(self._pkg)

    @_changes
    def interpret(self, *, audience: InterpretationAudience | None = None, instructions: str = "", prompt: str | None = None,
                  profile: str | None = None, model: str | None = None, breaking: bool = False) -> Interpretation:
        """Interpret the current local and linked checks, including Descriptive alone. Choose an audience or a custom prompt."""
        with ai_settings.use(self._pkg, "interpretation", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return interpretation.generate(self._pkg, audience=audience, instructions=instructions, prompt=prompt, profile=profile, model=model)[0]

    @_changes
    def describe(self, *, instructions: str = "", prompt: str | None = None, profile: str | None = None, model: str | None = None,
                 paper_budget: int | None = None, code_budget: int | None = None, breaking: bool = False) -> Descriptive:
        """Write the optional descriptive check of the authors' code against the paper. Calls a model."""
        with ai_settings.use(self._pkg, "descriptive", profile, model, breaking=breaking) as choice:
            profile, model = choice
            return descriptive.generate(self._pkg, instructions=instructions, prompt=prompt, profile=profile, model=model,
                                        paper_budget=paper_budget, code_budget=code_budget)[0]

    @_changes
    def write_report(self, *, rounding: Literal["reported"] | int = "reported", partial_units: int = 5) -> Path:
        """Write report.html, with the comparison or verdict it shows."""
        settings = _valid(CompareSettings, {"rounding": rounding, "partial_units": partial_units})
        result = report.write_report(self._pkg, settings)
        if settings != CompareSettings():
            package_provenance.record_person_change(self._pkg, "report", "changed_by_person")
        return self._pkg.path(result["path"])

    @_changes
    def write_archive(self) -> Path:
        """Write the shareable ZIP of the package. Uploads nothing."""
        report.write_archive(self._pkg)
        return report.archive_path(self._pkg)

    @_changes
    def export_extraction(self, *, include_plan: bool = True):
        """Write a standalone Extraction ZIP (targets, optional plan, fingerprints, RO-Crate)."""
        return extraction_archive.export(self._pkg, include_plan=include_plan)

    @_changes
    def import_extraction(
        self,
        zip_path: Path,
        *,
        source_doi: str | None = None,
        source_url: str | None = None,
        overwrite: bool = False,
        note: str = "",
        breaking: bool = False,
    ):
        """Import a validated standalone Extraction ZIP and record upstream lineage."""
        shared_extraction.allow_change(self._pkg, breaking)
        resolved = extraction_archive.resolve_import_path(zip_path)
        return extraction_archive.import_into(
            self._pkg,
            resolved,
            source_doi=source_doi,
            source_url=source_url,
            overwrite=overwrite,
            note=note,
        )


class JobHandle:
    """One job of a package, whoever started it."""

    def __init__(self, package: PackageHandle, id: str):
        self.package, self.id = package, id

    def __repr__(self) -> str:
        return f"<JobHandle {self.id!r} of {self.package.id!r}>"

    def record(self) -> Job:
        """The job's record as it is now: its status, result and error."""
        return jobs.load(self.package._pkg, self.id)

    def wait(self, timeout: float | None = None) -> Job:
        """Block until the job has ended and the next one can start. Returns its record, whether it succeeded or not (``status``).
        TimeoutError after ``timeout`` seconds; the job goes on."""
        return jobs.wait(self.package._pkg, self.id, timeout)

    def events(self, after: int = 0) -> Iterator[JobEvent]:
        """What the job reports, as it comes in, until it has ended. ``after``: skip the events up to this number."""
        progress = jobs.Progress(self.package._pkg, self.id, after)
        while True:
            yield from progress.poll()
            if progress.final:
                return
            time.sleep(0.2)

    def output(self) -> str:
        """Everything the job has written so far."""
        p = self.package._pkg.path(self.record().stdout)
        return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""

    def cancel(self) -> Job:
        """Ask the job to stop. Only the process that started it can (``job_elsewhere``)."""
        return jobs.cancel(self.package._pkg, self.id)
