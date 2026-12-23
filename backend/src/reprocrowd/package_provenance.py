"""Local workflow attribution. Lock order is package, provenance, then history."""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from typing import get_args

from . import attempts, history, jobs, locks, scripts, versions
from .curation import Curation
from .package import Package
from .schemas.common import now
from .schemas.history import FileChange
from .schemas.package_provenance import (
    BaselineFile, ComponentProvenance, EditReason, PackageProvenance, ProvenanceComponent, PureAiBaseline,
)
from .staging import Stage

FILE = f"{history.FOLDER}/provenance.json"
_EXTRACTION = history._CURATION | {"results_schema.json", "analysis_plan.json"}
_RUN = {"outputs/results.json", "comparison.json", "verdict.json", "attempts.json"}
_CODE = {"original_code.json", "repairs.json"}
# Re-freezing targets, writing a report and refreshing its advisory sections can
# legitimately replace these files. Only trust the exact bytes the app registered.
_REFRESHABLE = {"results_schema.json", "report.html", "comparison.json", "verdict.json"}


def _load(pkg: Package) -> PackageProvenance | None:
    with locks.history_lock(pkg.root):
        try:
            with history._open(pkg, FILE) as stream:
                data = stream.read()
        except FileNotFoundError:
            data = None
        # Never turn a forged record into an authorised replacement during an agent job.
        guard = history._guards.get(pkg.root)
        if guard and guard.expected.get(FILE) != (history._digest(data) if data is not None else None):
            raise OSError("unexpected change to package provenance")
        return PackageProvenance.model_validate_json(data) if data is not None else None


def _save(pkg: Package, state: PackageProvenance) -> None:
    with locks.history_lock(pkg.root):
        history._replace(pkg, FILE, state.model_dump_json(exclude_none=True).encode())


def _components() -> dict[ProvenanceComponent, ComponentProvenance]:
    return {c: ComponentProvenance(component=c, status="not_run") for c in get_args(ProvenanceComponent)}


def _curated(pkg: Package) -> bool:
    # Creation writes two empty files. Even deleted items leave issued IDs behind.
    for kind in ("targets", "actions"):
        f = Curation(pkg, kind).load()
        if f.manual or f.llm_runs or f.last_item or f.last_run:
            return True
    return False


def _products(pkg: Package, *, include_inputs: bool = False) -> set[ProvenanceComponent]:
    paths = _paths(pkg, include_inputs=include_inputs)
    found = {c for p, c in paths.items() if p.casefold() not in ("targets.json", "actions.json")}
    if _curated(pkg):
        found.add("extraction")
    if scripts.current_template(pkg):
        found.add("code")
    for job in jobs.list_jobs(pkg):
        if job.type in ("codegen", "original_code_assist"):
            found.add("code")
        elif job.type == "run":
            found.add("run")
    return found


def has_results(pkg: Package) -> bool:
    return bool(_products(pkg))


def _paths(pkg: Package, *, include_inputs: bool = True) -> dict[str, ProvenanceComponent]:
    """Include new scripts even before :sync, but exclude products a run registered as outputs."""
    manifest = pkg.load()
    recreation = manifest.reprocrowd.track != "original_code"
    kinds = {Stage.key(r.path): r.reprocrowd.kind for r in manifest.resources}
    paths = {}

    def keep(directory) -> bool:
        rel = directory.relative_to(pkg.root).as_posix()
        top = rel.split("/")[0].casefold()
        if directory.is_junction():
            return False
        if top == "inputs":
            return include_inputs
        return rel.casefold() == "outputs" or ((recreation or top == "ports") and history._tracked(rel + "/file"))

    for base, dirs, names in pkg.root.walk():
        dirs[:] = [d for d in dirs if keep(base / d)]
        for name in names:
            rel = (base / name).relative_to(pkg.root).as_posix()
            key = rel.casefold()
            if key.startswith("inputs/"):
                paths[rel] = "inputs"
            elif not history._tracked(rel):
                continue
            elif key in _EXTRACTION:
                paths[rel] = "extraction"
            elif key in _RUN:
                paths[rel] = "run"
            elif key == "report.html":
                paths[rel] = "report"
            elif key in _CODE or key.startswith("ports/"):
                paths[rel] = "code"
            elif recreation:
                kind = kinds.get(Stage.key(rel))
                if kind in ("script", "code") or (kind is None and (
                        attempts._diffable(rel) or key in {"requirements.txt", "snakefile", "makefile"})):
                    paths[rel] = "code"
    return paths


def _custom(pkg: Package) -> PackageProvenance:
    found = _products(pkg, include_inputs=True)
    state = PackageProvenance(mode="custom", components=_components())
    for c in found:
        state.components[c].status = "custom"
    return state


@history._best_effort
def begin_auto(pkg: Package, *, full: bool, resumes: bool, automation_id: str | None = None) -> None:
    with pkg.locked(), locks.provenance_lock(pkg.root):
        state = _load(pkg)
        if state is None:
            if full and not has_results(pkg):
                _save(pkg, PackageProvenance(mode="pure_ai", started_at=now(), components=_components()))
            else:
                _save(pkg, _custom(pkg))
            return
        if state.mode == "custom":
            return
        if state.baseline and state.mode == "pure_ai":
            _inspect(pkg, state)
        if not full:
            record_person_change(pkg, "extraction", "review_requested")
        elif not resumes and (products := _products(pkg)):
            record_person_change(pkg, sorted(products), "rerun_by_person")


def _oversized(path: str) -> str:
    return f"{path} exceeds the history blob size limit"


@history._best_effort
def capture_baseline(pkg: Package, *, automation_id: str | None = None) -> None:
    with pkg.locked(), locks.provenance_lock(pkg.root):
        state = _load(pkg)
        if not state or state.mode != "pure_ai" or not has_results(pkg):
            return
        baseline = PureAiBaseline(id=uuid.uuid4().hex, captured_at=now(), automation_id=automation_id, event_seq=0)
        state.components = _components()
        state.restore_blockers = []
        changes = []
        for path, component in sorted(_paths(pkg).items()):
            if component == "inputs":
                with history._open(pkg, path) as stream:
                    baseline.input_hashes[path] = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                change = history._disk_change(pkg, path, None)
                if change is None:
                    raise OSError(f"{path} disappeared during baseline capture")
                if not change.after_blob:
                    # Keep the content address for drift checks, never store the oversized blob.
                    state.restore_blockers.append(_oversized(path))
                digest = change.after_sha256
                baseline.files.append(BaselineFile(path=path, component=component, sha256=digest, blob=digest))
                changes.append(change)
            state.components[component].status = "pure_ai"
        event = history.record_event(pkg, action="baseline_captured", actor="automation", component="package",
                                     automation_id=automation_id, files=changes, detail=baseline.id)
        baseline.event_seq = event.seq
        state.baseline = baseline
        _save(pkg, state)


def _mark(state: PackageProvenance, components: Sequence[ProvenanceComponent], reason: EditReason, event_id: str | None):
    stamp = now()
    if state.mode != "custom":
        state.mode = "edited_ai"
        state.edited_at = state.edited_at or stamp
        if reason not in state.reasons:
            state.reasons.append(reason)
    for name in components:
        part = state.components[name]
        part.status = state.mode
        part.edited_at = part.edited_at or stamp
        if reason not in part.reasons:
            part.reasons.append(reason)
        if event_id and event_id not in part.event_ids:
            part.event_ids.append(event_id)


@history._best_effort
def record_person_change(pkg: Package, component: ProvenanceComponent | Sequence[ProvenanceComponent],
                         reason: EditReason, *, event_id: str | None = None) -> None:
    # Only checking setup needs package files. In particular a job's worker
    # can already hold the package lock for preparation. The caller needs its
    # job ID immediately to be able to cancel that preparation.
    setup = reason == "inputs_changed"
    with pkg.locked() if setup else nullcontext(), locks.provenance_lock(pkg.root):
        state = _load(pkg)
        if setup and (state is None or not has_results(pkg)):
            return
        if state is None:
            # get() fills in the other custom components from live products.
            state = PackageProvenance(mode="custom", components=_components())
        _mark(state, [component] if isinstance(component, str) else component, reason, event_id)
        _save(pkg, state)


def _inspect(pkg: Package, state: PackageProvenance) -> None:
    baseline = state.baseline
    assert baseline is not None
    expected = {Stage.key(f.path): (f.path, f.component, f.sha256) for f in baseline.files}
    expected.update({Stage.key(p): (p, "inputs", h) for p, h in baseline.input_hashes.items()})
    current = {Stage.key(p): (p, c) for p, c in _paths(pkg).items()}
    registered = {Stage.key(r.path): r.hash for r in pkg.load().resources}
    # Only files omitted at capture are permanent. Recheck all current obstacles.
    oversized = {_oversized(f.path) for f in baseline.files}
    blockers = [b for b in state.restore_blockers if b in oversized]
    for part in state.components.values():
        part.changed_files.clear()
    external = {}
    for key in sorted(expected.keys() | current.keys()):
        path, component = current.get(key) or expected[key][:2]
        before = expected[key][2] if key in expected else None
        after = None
        if key in current:
            try:
                with history._open(pkg, path) as stream:
                    after = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            except (OSError, ValueError):
                blockers.append(f"Cannot safely read {path}")
        if before == after and after is not None:
            continue
        part = state.components[component]
        part.changed_files.append(path)
        if component == "inputs":
            change = "added" if key not in expected else "missing" if key not in current else "changed"
            blockers.append(f"Input {change}: {path}")
        if path.casefold() in _REFRESHABLE and after and registered.get(key) == after:
            continue
        if part.status != "edited_ai":
            external.setdefault(component, []).append(FileChange(path=path, before_sha256=before, after_sha256=after))
    for part in state.components.values():
        part.changed_files.sort()
    # An interrupted resume may already have saved products since the consent
    # checkpoint. Recognise only the exact bytes recorded by that same pass.
    if external and baseline.automation_id:
        automated = {}
        for event in history.read_events(pkg, since_seq=baseline.event_seq).events:
            if event.automation_id == baseline.automation_id and event.actor != "external":
                automated.update((Stage.key(f.path), f.after_sha256) for f in event.files)
        for component, changes in list(external.items()):
            pending = [f for f in changes if not f.after_sha256 or automated.get(Stage.key(f.path)) != f.after_sha256]
            if pending:
                external[component] = pending
            else:
                del external[component]
    if external:
        writable = versions.check(pkg.root).access == "writable"
        for component, changes in external.items():
            event = history.record_event(pkg, actor="external", action="changed_outside_app", component=component,
                                         files=changes) if writable else None
            _mark(state, [component], "changed_outside_app", event.id if event else None)
        if writable:
            _save(pkg, state)
    for f in baseline.files:
        if f.blob != f.sha256 or history.read_blob(pkg, f.blob) is None:
            if _oversized(f.path) not in blockers:
                blockers.append(f"Missing or corrupt baseline blob: {f.path}")
    state.restore_blockers = blockers
    state.can_restore_baseline = state.mode == "edited_ai" and not blockers


def get(pkg: Package) -> PackageProvenance:
    with pkg.locked(), locks.provenance_lock(pkg.root):
        state = _load(pkg)
        if state is None:
            return _custom(pkg)
        if state.mode == "custom":
            for name, part in _custom(pkg).components.items():
                if part.status == "custom":
                    state.components[name].status = "custom"
        # During consent resume the workflow itself changes the previous snapshot.
        elif state.baseline and not (state.mode == "pure_ai" and locks.probe(locks.automation_slot(pkg.root))):
            _inspect(pkg, state)
        return state


def manual_job(pkg: Package, kind: str) -> None:
    if kind == "codegen":
        # A recreation coding job opens or joins an attempt as well as editing code.
        record_person_change(pkg, ["code", "run"], "rerun_by_person")
    elif kind != "install_deps":
        record_person_change(pkg, "run" if kind == "run" else "code", "rerun_by_person")


@history._best_effort
def check_sync(pkg: Package, found: dict[str, list[str]]) -> None:
    """Sync leaves changed inputs unregistered. Inspect disk even for an empty sync."""
    state = get(pkg)
    if state.mode == "pure_ai" and not state.baseline and has_results(pkg):
        paths = _paths(pkg)
        components = {paths[p] for group in found.values() for p in group if p in paths}
        if components:
            record_person_change(pkg, sorted(components), "changed_outside_app")
