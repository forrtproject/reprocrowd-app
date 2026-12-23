"""Local workflow attribution. Lock order is package, provenance, then history."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from typing import get_args

from . import attempts, files, history, jobs, locks, scripts, staging, versions
from .curation import Curation
from .errors import ApiError, conflict
from .package import MANIFEST, Package
from .schemas.manifest import Manifest, unsafe_parts
from .schemas.common import now
from .schemas.history import FileChange
from .schemas.package_provenance import (
    BaselineDiff, BaselineFile, ComponentProvenance, EditReason, PackageProvenance, ProvenanceComponent, PureAiBaseline,
    ExportedComponentProvenance, ExportedEditProvenance, RedactedFileChange, RedactedHistoryEvent,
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


def _component(rel: str, recreation: bool, kind: str | None) -> ProvenanceComponent | None:
    key = rel.casefold()
    if key.startswith("inputs/") or key == "inputs":
        return "inputs"
    if not history._tracked(rel) or key == MANIFEST:
        return None
    if key in _EXTRACTION:
        return "extraction"
    if key in _RUN:
        return "run"
    if key == "report.html":
        return "report"
    if key in _CODE or key.startswith("ports/"):
        return "code"
    if recreation and (kind in ("script", "code") or (kind is None and (
            attempts._diffable(rel) or key in {"requirements.txt", "snakefile", "makefile"}))):
        return "code"
    return None


def _paths(pkg: Package, *, include_inputs: bool = True) -> dict[str, ProvenanceComponent]:
    """Include new scripts even before :sync, but exclude products a run registered as outputs."""
    manifest = pkg.load()
    recreation = manifest.reprocrowd.track != "original_code"
    kinds = {Stage.key(r.path): r.reprocrowd.kind for r in manifest.resources}
    paths = {}

    def keep(directory) -> bool:
        rel = directory.relative_to(pkg.root).as_posix()
        top = rel.split("/")[0].casefold()
        if top == "inputs":
            return include_inputs
        return rel.casefold() == "outputs" or ((recreation or top == "ports") and history._tracked(rel + "/file"))

    def unreadable(error):
        raise conflict("baseline_corrupt", "Cannot enumerate package files safely") from error

    for base, dirs, names in pkg.root.walk(on_error=unreadable):
        for d in dirs.copy():
            directory = base / d
            if staging._is_link(directory, directory.lstat()):
                dirs.remove(d)
                names.append(d)
            elif not keep(directory):
                dirs.remove(d)
        for name in names:
            rel = (base / name).relative_to(pkg.root).as_posix()
            if (component := _component(rel, recreation, kinds.get(Stage.key(rel)))) and (
                    component != "inputs" or include_inputs):
                paths[rel] = component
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


def _inspect(pkg: Package, state: PackageProvenance, *, persist: bool = True,
             verified: dict[str, bytes] | None = None) -> BaselineDiff:
    baseline = state.baseline
    assert baseline is not None
    diff = BaselineDiff(baseline_id=baseline.id, captured_at=baseline.captured_at)
    expected = {Stage.key(f.path): (f.path, f.component, f.sha256) for f in baseline.files}
    expected.update({Stage.key(p): (p, "inputs", h) for p, h in baseline.input_hashes.items()})
    paths = _paths(pkg)
    current = {Stage.key(p): (p, c) for p, c in paths.items()}
    if len(current) != len(paths) or len(expected) != len(baseline.files) + len(baseline.input_hashes):
        raise conflict("baseline_corrupt", "Ambiguous package paths")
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
                if component == "inputs" or not _link_at(pkg, path):
                    blockers.append(f"Cannot safely read {path}")
        if before == after and after is not None:
            continue
        part = state.components[component]
        part.changed_files.append(path)
        if component == "inputs":
            diff.input_mismatches.append(path)
            change = "added" if key not in expected else "missing" if key not in current else "changed"
            blockers.append(f"Input {change}: {path}")
        elif key not in expected:
            diff.added.append(path)
        elif key not in current:
            diff.deleted.append(path)
        else:
            diff.modified.append(path)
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
        writable = persist and versions.check(pkg.root).access == "writable"
        for component, changes in external.items():
            event = history.record_event(pkg, actor="external", action="changed_outside_app", component=component,
                                         files=changes) if writable else None
            _mark(state, [component], "changed_outside_app", event.id if event else None)
        if writable:
            _save(pkg, state)
    for f in baseline.files:
        data = history.read_blob(pkg, f.blob) if f.blob == f.sha256 else None
        if data is None:
            if _oversized(f.path) not in blockers:
                blockers.append(f"Missing or corrupt baseline blob: {f.path}")
        elif verified is not None:
            # A case-folded match can have a different spelling even on a case-sensitive volume.
            live = current.get(Stage.key(f.path))
            verified[live[0] if live else f.path] = data
    state.restore_blockers = blockers
    state.can_restore_baseline = state.mode == "edited_ai" and not blockers
    diff.can_restore_baseline = state.can_restore_baseline
    diff.restore_blockers = blockers
    diff.by_component = {k: v.changed_files for k, v in state.components.items() if v.changed_files}
    for group in (diff.added, diff.deleted, diff.modified, diff.input_mismatches):
        group.sort()
    return diff


def get(pkg: Package, *, persist: bool = True) -> PackageProvenance:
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
            _inspect(pkg, state, persist=persist)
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


def _baseline_state(pkg: Package) -> PackageProvenance:
    try:
        state = _load(pkg)
    except (ValueError, OSError) as exc:
        raise conflict("baseline_corrupt", "Cannot read the baseline safely") from exc
    if not state or not state.baseline:
        raise conflict("baseline_missing", "This package has no pure AI baseline")
    manifest = pkg.load()
    recreation = manifest.reprocrowd.track != "original_code"
    kinds = {Stage.key(r.path): r.reprocrowd.kind for r in manifest.resources}
    keys = set()
    for f in state.baseline.files:
        key = Stage.key(f.path)
        parts = f.path.split("/")
        if (unsafe_parts(parts) or staging._bad_name(f.path) or not all(parts)
                or key in keys or f.component == "inputs"
                or _component(f.path, recreation, kinds.get(key)) != f.component):
            raise conflict("baseline_corrupt", f"Invalid baseline path: {f.path}")
        keys.add(key)
    for key in keys:
        parts = key.split("/")
        if any("/".join(parts[:i]) in keys for i in range(1, len(parts))):
            raise conflict("baseline_corrupt", f"Conflicting baseline paths: {key}")
    if any(not p.casefold().startswith("inputs/") or unsafe_parts(p.split("/")) for p in state.baseline.input_hashes):
        raise conflict("baseline_corrupt", "Invalid baseline input path")
    return state


def diff_from_baseline(pkg: Package) -> BaselineDiff:
    with pkg.locked(), locks.provenance_lock(pkg.root):
        state = _baseline_state(pkg)
        diff = _inspect(pkg, state, persist=False)
        diff.events_since_baseline = history.read_events(pkg, since_seq=state.baseline.event_seq).events
        if versions.check(pkg.root).access != "writable":
            diff.restore_blockers.append("Package is read-only")
        if locks.probe(locks.job_slot(pkg.root)):
            diff.restore_blockers.append("A job is running")
        if locks.probe(locks.automation_slot(pkg.root)) is not False:
            diff.restore_blockers.append("The automated workflow may be running")
        for path in diff.deleted:
            try:
                _obstruction(pkg, path)
            except ApiError as exc:
                diff.restore_blockers.append(exc.message)
        if diff.restore_blockers:
            diff.can_restore_baseline = False
        return diff


def _link_at(pkg: Package, path: str) -> bool:
    with history._pinned_parent(pkg, path) as (name, fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        return staging._is_link(pkg.root / path, st)


def _obstruction(pkg: Package, path: str) -> str | None:
    """Find the first link or empty directory to remove, without traversing it."""
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        rel = "/".join(parts[:i])
        with history._pinned_parent(pkg, rel) as (name, fd):
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            if staging._is_link(pkg.root / rel, st):
                return rel
            if stat.S_ISDIR(st.st_mode):
                if rel != path:
                    continue
                with history._pinned_parent(pkg, rel + "/file") as (_, directory):
                    if os.listdir(directory if directory is not None else pkg.root / rel):
                        raise conflict("baseline_corrupt", f"Cannot replace non-empty directory: {rel}")
                return rel
            if rel != path or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise conflict("baseline_corrupt", f"Unsafe restore target: {rel}")
    return None


def _remove(pkg: Package, rel: str) -> None:
    with history._pinned_parent(pkg, rel) as (name, fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY:
            os.rmdir(name, dir_fd=fd)  # includes Windows directory junctions
        else:
            os.unlink(name, dir_fd=fd)


def restore_baseline(pkg: Package) -> PackageProvenance:
    with pkg.locked():
        versions.ensure_writable(pkg.root)
        jobs.ensure_idle(pkg)
        if locks.probe(locks.automation_slot(pkg.root)) is not False:
            raise conflict("automation_running", "Wait for the automated workflow to finish before restoring")
        with locks.provenance_lock(pkg.root), locks.history_lock(pkg.root):
            state = _baseline_state(pkg)
            baseline = state.baseline
            verified: dict[str, bytes] = {}
            diff = _inspect(pkg, state, persist=False, verified=verified)
            if len(verified) != len(baseline.files) or any(
                    _oversized(f.path) in diff.restore_blockers for f in baseline.files):
                raise conflict("baseline_corrupt", "Cannot verify baseline files", diff.restore_blockers)
            if diff.input_mismatches:
                raise conflict("baseline_inputs_changed", "Inputs differ from the baseline", diff.input_mismatches)
            if diff.restore_blockers:
                raise conflict("baseline_corrupt", "Cannot read current files safely", diff.restore_blockers)
            if state.mode == "pure_ai" and not diff.by_component:
                return state

            # Preflight the history destinations and all paths before replacing any product.
            try:
                history._next_seq(pkg)
                tracked = history._state(pkg) or {}
            except (OSError, ValueError) as exc:
                raise conflict("baseline_corrupt", "Cannot safely update the package history") from exc
            remove = set(diff.added)
            changes = []
            expected = {Stage.key(f.path): f for f in baseline.files}
            for path in sorted(diff.added + diff.modified + diff.deleted):
                before = None
                if blocker := _obstruction(pkg, path):
                    remove.add(blocker)
                else:
                    before = history._disk_change(pkg, path, None)
                target = expected.get(Stage.key(path))
                changes.append(FileChange(path=path, before_sha256=before.after_sha256 if before else None,
                                          before_blob=before.after_blob if before else None,
                                          after_sha256=target.sha256 if target else None,
                                          after_blob=target.blob if target else None))

            # Drop stale spellings left in tracked_state by a case-only rename or deleted post-baseline product.
            live_names = {Stage.key(p): p for p in verified}
            stale_removed: dict[str, bytes | None] = {}
            seen_changes = {c.path for c in changes}
            for path, digest in tracked.items():
                key = Stage.key(path)
                live = live_names.get(key)
                if live and live != path:
                    changes.append(FileChange(path=path, before_sha256=digest))
                    if live not in diff.modified:
                        target = expected[key]
                        changes.append(FileChange(path=live, after_sha256=target.sha256, after_blob=target.blob))
                elif live is None and key not in expected and path.casefold() != "datapackage.json" and history._tracked(path):
                    stale_removed[path] = None
                    if path not in seen_changes:
                        changes.append(FileChange(path=path, before_sha256=digest))
                        seen_changes.add(path)

            for path in sorted(remove):
                _remove(pkg, path)
            for path, data in verified.items():
                history._replace(pkg, path, data)
            files.sync(pkg, restored=verified | stale_removed | dict.fromkeys(diff.added))
            history.record_event(pkg, action="baseline_restored", actor="person", component="package",
                                 files=changes, detail=baseline.id)
            restored = PackageProvenance(mode="pure_ai", started_at=state.started_at, baseline=baseline,
                                         components=_components())
            if baseline.input_hashes:
                restored.components["inputs"].status = "pure_ai"
            for f in baseline.files:
                restored.components[f.component].status = "pure_ai"
            _save(pkg, restored)
            return restored


# History is user-editable. Only publish known action names and machine-generated identifiers.
_PUBLIC_ACTION = re.compile(
    r"package_created|changed_outside_app|baseline_(captured|restored)|automation_(started|resumed|completed|paused|failed|cancelled)"
    r"|(run|codegen|original_code_assist|install_deps)_(started|finished)|(comparison|report|verdict)_generated"
    r"|(targets|actions|same_results|main_claims|step_settings)_(chunk|edited|generated|updated)"
    r"|(inputs|fulltexts?|extractions|figures)_(added|removed|updated)"
    r"|(package|code|results|run|report|assessment|publication|original_code|attempts|extraction)_updated"
)


def export_redacted(pkg: Package, m: Manifest) -> ExportedEditProvenance:
    """Project onto this ZIP's inventory. Inputs stay private even in the full copy."""
    from .publication_archive import _LOCAL, _PAPER_KINDS

    private = {p.casefold() for p in _LOCAL}
    public = {r.path for r in m.resources if r.reprocrowd.kind not in _PAPER_KINDS | {"input"}
              and r.path.casefold() not in private
              and r.path.casefold().split("/")[0] not in history._PRIVATE | {".reprocrowd", "targets"}}
    # finish() writes the generated report resource right after calling export_redacted().
    report_res = m.get("report") or pkg.load().get("report")
    if report_res is not None and report_res.path.casefold() not in private:
        public.add(report_res.path)
    state = get(pkg, persist=False)
    parts = {}
    for key, part in state.components.items():
        paths = [p for p in part.changed_files if p in public]
        parts[key] = ExportedComponentProvenance(
            component=key, status=part.status, edited_at=part.edited_at, reasons=part.reasons,
            changed_files=paths, private_changed_count=len(part.changed_files) - len(paths))
    events = []
    for e in history.read_events(pkg).events:
        events.append(RedactedHistoryEvent(
            seq=e.seq, at=e.at, actor=e.actor, component=e.component,
            action=e.action if _PUBLIC_ACTION.fullmatch(e.action) else "updated",
            job_id=e.job_id if re.fullmatch(r"job-[0-9]{8}-[0-9]{6}-[a-f0-9]{4}", e.job_id or "") else None,
            llm_call_id=e.llm_call_id if re.fullmatch(r"(reconcile|targets|actions|interpretation|descriptive)-[0-9]{8}T[0-9]{6}-[a-f0-9]{4}", e.llm_call_id or "") else None,
            automation_id=e.automation_id if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+]00:00)", e.automation_id or "") else None,
            files=[RedactedFileChange(path=f.path if f.path in public else None, private=f.path not in public,
                                      before_sha256=f.before_sha256, after_sha256=f.after_sha256) for f in e.files]))
    return ExportedEditProvenance(
        mode=state.mode, baseline_captured_at=state.baseline.captured_at if state.baseline else None,
        edited_at=state.edited_at, reasons=state.reasons, components=parts, events=events)


def for_report(pkg: Package, *, changed_settings: bool) -> PackageProvenance:
    """Preview attribution without recording edits during a render."""
    state = get(pkg, persist=False)
    # Automation captures the baseline only after writing its report, including on resume.
    if state.mode == "pure_ai":
        for name in _products(pkg, include_inputs=True):
            state.components[name].status = "pure_ai"
    if state.components["report"].status == "not_run":
        state.components["report"].status = state.mode
    # The API and library record this intervention only after a successful write.
    if changed_settings and state.mode != "custom":
        _mark(state, ["report"], "changed_by_person", None)
    return state
