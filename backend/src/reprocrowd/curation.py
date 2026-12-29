"""Targets and actions: manual items, LLM runs, and non-destructive edits (see schemas/curation.py).

Both kinds share all logic; a ``Spec`` says what differs (models, id prefix), and a recipe how a model is asked (recipes/).
Semantic checks that no schema can express (references resolve, inputs exist, produced targets exist) are in ``Context`` and
are also used by validation.py. Actions are a flat list: which step uses which is the workflow code's (_targets.R, Snakefile).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, replace
from functools import cached_property
from threading import Event
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

from . import jobs, llm, paper_export, providers, recipes, recreation, versions
from .numbers import parse_printed
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .extractions import Passages, Scope, listing_with_ids
from .extractions import get as get_extraction
from . import history
from .package import Package
from .recipes import extract
from .schemas.common import now
from .schemas.document import Document
from .schemas.manifest import Resource
from .schemas.curation import (
    Action,
    ActionFields,
    ActionFlatLlmItem,
    ActionsFile,
    LlmEntry,
    LlmRun,
    Ref,
    Rejected,
    Target,
    TargetBundle,
    TargetFields,
    answer_key,
    bundle_errors,
    with_ancestors,
    TargetLlmItem,
    TargetsFile,
)
from .writer import producer
from .schemas.exports import ExtractionScope, ItemOrigin, LeftOutTarget, Paper, PassageRef, ResultsSchema, TargetSelection
from .schemas.manifest import Manifest, OtherMeta

Kind = Literal["targets", "actions"]


@dataclass(frozen=True)
class Spec:
    kind: Kind
    file_model: type[BaseModel]
    item: type[BaseModel]
    fields: type[BaseModel]
    llm_item: type[BaseModel]
    prefix: str
    width: int


CURATIONS: dict[str, Spec] = {
    "targets": Spec("targets", TargetsFile, Target, TargetFields, TargetLlmItem, "T", 3),
    "actions": Spec("actions", ActionsFile, Action, ActionFields, ActionFlatLlmItem, "A", 2),
}


class GeneratedRun[T: (Target, Action)](LlmRun[T]):
    verbatim_findings: list[paper_export.VerbatimFinding]


# ---------- semantic checks ----------


class Context:
    """Looks things up for semantic checks; loads and indexes each extraction at most once."""

    def __init__(self, pkg: Package):
        self.pkg = pkg
        self.manifest = pkg.load()
        self.passages = Passages(pkg)

    @cached_property
    def upstream_passages(self) -> set[tuple[str, str]]:
        path = self.pkg.path("evidence/upstream-paper.json")
        if not path.is_file():
            return set()
        from .schemas.paper import PaperEvidence

        try:
            ev = PaperEvidence.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            return set()
        return {(p.extraction, p.id) for p in ev.passages}

    def ref_errors(self, refs: list[Ref]) -> list[str]:
        errors = []
        for ref in refs:
            local = self.passages.doc(ref.extraction) is not None
            if local and ref.id in self.passages.index(ref.extraction):
                continue
            if (ref.extraction, ref.id) in self.upstream_passages:  # an imported extraction's fingerprint
                continue
            errors.append(f"refs: {ref.id!r} is not in {ref.extraction}" if local else f"refs: no extraction {ref.extraction!r}")
        return errors

    @cached_property
    def action_inputs(self) -> dict[str, Resource]:
        inputs = self.manifest.by_kind("input")
        if self.manifest.reprocrowd.track == "original_code":
            return {r.name: r for r in inputs}
        return {r.name: r for r in inputs if recreation.selected(self.pkg, r)}

    def input_names(self, named: Sequence[str]) -> list[str]:
        """Inputs as a model names them, by name or by path, as the names of the package's inputs (unknown ones as named)."""
        by_path = {r.path.removeprefix("inputs/"): r.name for r in self.action_inputs.values()}
        return [by_path.get(i.removeprefix("inputs/"), i) for i in named]

    @cached_property
    def target_ids(self) -> set[str]:
        return {t.id for t, _ in Curation(self.pkg, "targets").effective(include_disabled=True)}

    def item_errors(self, spec: Spec, item: BaseModel, bundles: Sequence[TargetBundle] = (), *, refs: bool = True) -> list[str]:
        """``bundles``: those a target may be in; ``refs``: whether to check the item's refs."""
        errors = self.ref_errors(item.refs) if refs else []
        if spec.kind == "targets" and item.bundle is not None and item.bundle not in {b.id for b in bundles}:
            errors.append(f"bundle: no bundle {item.bundle!r}")
        if spec.kind == "actions":
            inputs = self.action_inputs
            errors += [f"inputs: no available input {i!r}" for i in item.inputs if i not in inputs]
            errors += [f"produces: no target {t!r}" for t in item.produces if t not in self.target_ids]
        return errors


# ---------- the curated collection ----------


class Curation:
    def __init__(self, pkg: Package, kind: str):
        if kind not in CURATIONS:
            raise not_found("collection", kind)
        self.pkg, self.spec = pkg, CURATIONS[kind]

    @property
    def rel(self) -> str:
        return f"{self.spec.kind}.json"

    def load(self) -> Any:
        return self._mark_issued(versions.read(self.spec.kind, self.pkg.read_json(self.rel)))

    def _save(self, f: BaseModel, *, shared: bool = False) -> None:
        """``shared``: the targets come from the paper's extraction, the only ones a check that shares it may have."""
        if self.spec.kind == "targets" and not shared:
            from . import shared_extraction  # avoid import cycles

            shared_extraction.refuse_own(self.pkg)
        self._mark_issued(f)
        with self.pkg.edit() as m:
            meta = m.get(self.spec.kind).reprocrowd
            self.pkg.write_json(m, self.spec.kind, self.rel, f, schema=self.spec.kind, meta=meta)

    # ----- views -----

    def _effective_of(self, f, include_disabled: bool) -> list[tuple[Any, dict]]:
        out: list[tuple[Any, dict]] = [(i, {"source": "manual"}) for i in f.manual]
        for run in f.llm_runs:
            for e in run.entries:
                disabled = run.disabled or e.disabled
                if disabled and not include_disabled:
                    continue
                item = self.spec.item.model_validate(e.base.model_dump() | (e.edit or {}))
                origin = {"source": "llm", "run": run.id, "edited": bool(e.edit), "disabled": disabled}
                if disabled and (reason := left_out_reason(run, e)):
                    origin["disabled_reason"] = reason
                out.append((item, origin))
        return out

    def effective(self, include_disabled: bool = False) -> list[tuple[Any, dict]]:
        """Manual items plus enabled LLM entries with their edits applied; origin says where each came from."""
        return self._effective_of(self.load(), include_disabled)

    def verbatim_findings(self) -> list[paper_export.VerbatimFinding]:
        with self.pkg.locked():
            return self._verbatim_for(self.load())

    def _verbatim_for(self, f) -> list[paper_export.VerbatimFinding]:
        items = [item for item, _ in self._effective_of(f, include_disabled=True)]
        if self.spec.kind == "targets":
            return paper_export.workflow_text_findings(self.pkg, targets=items, bundles=f.bundles)
        return paper_export.workflow_text_findings(self.pkg, actions=items)

    def edit_bundle(self, bid: str, values: dict[str, str | None]) -> TargetBundle:
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            f = self.load()
            for idx, bundle in enumerate(f.bundles):
                if bundle.id == bid:
                    updated = TargetBundle.model_validate(bundle.model_dump() | values)
                    f.bundles[idx] = updated
                    self._save(f)
                    return updated
        raise not_found("target bundle", bid)

    def link_consistency_token(self) -> tuple[str | None, str | None, str]:
        """Digest of the inputs read by deferred action-to-target linking; call under ``pkg.locked()``."""
        from . import same_results

        def digest(rel: str) -> str | None:
            p = self.pkg.path(rel)
            return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None

        return (digest("targets.json"), digest(self.rel), canonical_sha256(same_results.number_groups(self.pkg)))

    def finish_pending_action_links(self, *, profile: str | None, model: str | None, cancel: Event,
                                    preflight: bool = True, expected_token: tuple[str | None, str | None, str] | None = None) -> None:
        """Complete the links of a concurrent extraction that was paused for a wording edit.
        Releases the package lock during model calls so cancellation and shutdown proceed promptly."""
        pending_runs: list[tuple[str, str, str, list[Action], extract.Extracted]] = []
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            if cancel.is_set():
                raise conflict("llm_call_cancelled", "The action linking call was cancelled.")
            token = self.link_consistency_token()
            if expected_token is not None and token != expected_token:
                raise conflict("curation_changed", "The targets or actions changed while linking; resume to link against the current wording.")
            saved = self.load()
            targets = [t for t, _ in Curation(self.pkg, "targets").effective()]
            all_actions: list[Action] = []
            for run in saved.llm_runs:
                if run.disabled or not run.request.get("pending_link"):
                    continue
                source = run.request["extraction"]
                actions = [Action.model_validate(entry.base.model_dump() | (entry.edit or {}))
                           for entry in run.entries if not entry.disabled]
                all_actions.extend(actions)
                candidates = []
                for action in actions:
                    item = ActionFlatLlmItem.model_construct(kind=action.kind, summary=action.summary,
                                                             refs=[ref.id for ref in action.refs if ref.extraction == source], produces=action.produces)
                    candidates.append(extract.Candidate({}, item))
                recipe = self.recipe(run.call.recipe.name if run.call.recipe else None)
                pending = extract.Extracted(recipe=recipe, call=run.call, answer=None, candidates=candidates)
                pending_runs.append((run.id, run.call.id, source, actions, pending))
            if not pending_runs:
                return
            if preflight:
                paper_export.require_workflow_text(self.pkg, targets=targets, actions=all_actions)

        # Call the model outside pkg.locked() so cancel()/stop_all() are never blocked.
        computed: list[tuple[str, str, dict[str, list[str]]]] = []
        for run_id, call_id, source, actions, pending in pending_runs:
            result = link_actions_to_targets(self.pkg, source, pending, targets, profile=profile, model=model,
                                             cancel=cancel, preflight=False)
            if cancel.is_set():
                raise conflict("llm_call_cancelled", "The action linking call was cancelled.")
            links = {action.id: candidate.item.produces for action, candidate in zip(actions, result.candidates)}
            computed.append((run_id, call_id, links))

        # Re-acquire pkg.locked(), verify neither cancel nor curation changed, then commit.
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            if cancel.is_set():
                raise conflict("llm_call_cancelled", "The action linking call was cancelled.")
            if self.link_consistency_token() != token:
                raise conflict("curation_changed", "The targets or actions changed while linking; resume to link against the current wording.")
            saved = self.load()
            by_id = {run.id: run for run in saved.llm_runs}
            for run_id, call_id, links in computed:
                run = by_id.get(run_id)
                if run is None or run.disabled or not run.request.get("pending_link"):
                    raise conflict("curation_changed", "The targets or actions changed while linking; resume to link against the current wording.")
                for entry in run.entries:
                    if entry.base.id in links and "produces" not in (entry.edit or {}):
                        entry.base.produces = links[entry.base.id]
                del run.request["pending_link"]
                with history.actor_context("model", llm_call_id=call_id):
                    self._save(saved)

    def _all_ids(self, f) -> set[str]:
        return {i.id for i in f.manual} | {e.base.id for r in f.llm_runs for e in r.entries}

    def _mark_issued(self, f) -> Any:
        """Raise ``last_item``/``last_run``/``last_bundle`` to the numbers the file holds. Done on every load and save, so they are
        recorded before anything is deleted and deleted ids are never issued again (files from before these fields
        existed get them on their first save). A stopgap until ids are content-based, see issue #65."""
        nums = [int(i[1:]) for i in self._all_ids(f) if re.fullmatch(rf"{self.spec.prefix}\d+", i)]
        f.last_item = max([f.last_item, *nums])
        f.last_run = max([f.last_run, *(int(r.id[3:]) for r in f.llm_runs)])
        if self.spec.kind == "targets":
            f.last_bundle = max([f.last_bundle, *(int(b.id[1:]) for b in f.bundles)])
        return f

    def _next_ids(self, f, n: int) -> list[str]:
        start = self._mark_issued(f).last_item + 1  # ids are never reused, not even those of deleted items
        return [f"{self.spec.prefix}{k:0{self.spec.width}d}" for k in range(start, start + n)]

    def _drop_figures(self, ids: set[str]) -> None:
        """Remove the cropped figures of deleted targets (figures.py stores them by target id)."""
        names = {f"figure-{i.lower()}" for i in ids} if self.spec.kind == "targets" else set()
        if names & {r.name for r in self.pkg.load().resources}:
            with self.pkg.edit() as m:
                for name in names:
                    if m.get(name) is not None:
                        self.pkg.remove(m, name)

    def _bundles(self, f) -> list[TargetBundle]:
        return f.bundles if self.spec.kind == "targets" else []

    def _drop_bundles(self, f, run_id: str) -> None:
        """Remove the bundles of a deleted run that nothing left needs: no target (in its current or its extracted version, which
        dropping an edit restores) and no bundle that stays is in them."""
        used = {t.bundle for t in f.manual}
        for e in (e for r in f.llm_runs for e in r.entries):
            used |= {e.base.bundle, (e.edit or {}).get("bundle")}
        used |= {b.id for b in f.bundles if b.run != run_id}
        f.bundles = with_ancestors(f.bundles, used - {None})

    def _locate(self, f, item_id: str) -> tuple[Any, LlmRun | None, LlmEntry | None]:
        for i in f.manual:
            if i.id == item_id:
                return i, None, None
        for run in f.llm_runs:
            for e in run.entries:
                if e.base.id == item_id:
                    return None, run, e
        raise not_found(self.spec.kind[:-1], item_id)

    def _check(self, f, item: BaseModel, ctx: Context | None = None) -> None:
        ctx = ctx or Context(self.pkg)
        if self.spec.kind == "targets" and item.external_id is not None:
            other = next((t.id for t, _ in self._effective_of(f, True) if t.id != item.id and t.external_id == item.external_id), None)
            if other:
                raise conflict("duplicate_external_id", f"{item.id}: external_id {item.external_id!r} already belongs to {other}")
        errors = ctx.item_errors(self.spec, item, self._bundles(f))
        if errors:
            raise invalid("invalid_reference", f"{item.id}: references don't resolve", {"errors": errors})

    # ----- manual items -----

    def add(self, data: dict[str, Any]) -> Any:
        with self.pkg.locked():
            # Track B keeps manual target changes during code generation and checks for stale code before launch.
            jobs.ensure_idle(self.pkg, allow_codegen=self.spec.kind == "targets")
            f = self.load()
            try:
                fields = self.spec.fields.model_validate(data)
                item = self.spec.item.model_validate(fields.model_dump() | {"id": self._next_ids(f, 1)[0]})
            except ValidationError as e:
                raise invalid("schema_invalid", f"invalid {self.spec.kind[:-1]}", {"errors": pydantic_errors(e)})
            f.manual.append(item)
            self._check(f, item)
            self._save(f)
            return item

    def delete(self, item_id: str) -> None:
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            f = self.load()
            item, run, _ = self._locate(f, item_id)
            if run is not None:
                raise conflict("llm_entry", f"{item_id} comes from LLM run {run.id}; disable it instead (PATCH disabled: true)")
            users = self._users(item_id)
            if users:
                raise conflict("in_use", f"{item_id} is used by {', '.join(users)}", {"used_by": users})
            f.manual = [i for i in f.manual if i.id != item_id]
            self._save(f)
            self._drop_figures({item_id})

    def _users(self, item_id: str) -> list[str]:
        """The actions that compute a target; nothing uses an action (which step uses which is the workflow code's)."""
        if self.spec.kind != "targets":
            return []
        actions = [a for a, _ in Curation(self.pkg, "actions").effective(include_disabled=True)]
        return [a.id for a in actions if item_id in a.produces]

    # ----- edits (JSON merge patch) -----

    def patch(self, item_id: str, patch: dict[str, Any]) -> tuple[Any, dict]:
        editable = set(self.spec.fields.model_fields)
        control = {"disabled", "disabled_reason"}
        unknown = set(patch) - editable - control
        if unknown:
            raise invalid("schema_invalid", f"cannot change {', '.join(sorted(unknown))}", {"editable": sorted(editable | control)})
        changes = {k: v for k, v in patch.items() if k not in control}
        if self.spec.kind == "targets" and changes.get("type", "number") != "number":
            # Number-only fields don't carry over to another type; explicitly sent ones are validated as usual.
            for k in ("printed", "decimals", "comparator"):
                changes.setdefault(k, None)
            if changes["type"] == "figure":
                changes.setdefault("expected", None)
        if self.spec.kind == "targets" and changes.get("type", "categorical") != "categorical":
            changes.setdefault("options", None)  # only a categorical claim chooses among answers
        if self.spec.kind == "targets" and "expected" in changes:
            # An edited value replaces the previous printed token and derived precision.
            changes.setdefault("printed", None)
            changes.setdefault("decimals", None)
        if self.spec.kind == "targets" and (changes.get("type", "number") != "number" or ("bundle" in changes and changes["bundle"] is None)):
            changes.setdefault("role", None)  # only a number in a bundle has one
        with self.pkg.locked():
            # Track B keeps manual target changes during code generation and checks for stale code before launch.
            jobs.ensure_idle(self.pkg, allow_codegen=self.spec.kind == "targets")
            f = self.load()
            item, run, entry = self._locate(f, item_id)
            # The operator typed with a number's value ("< .05") replaces the stored comparator. Only for number
            # targets (the type in this edit, else the stored one: a manual item's, or an LLM entry's base plus edit,
            # since _locate returns no item for those): other types' text stays text.
            if self.spec.kind == "targets" and "expected" in changes and "comparator" not in changes:
                stored_type = item.type if run is None else (entry.edit or {}).get("type", entry.base.type)
                typed = None
                if changes.get("type", stored_type) == "number":
                    try:
                        typed = parse_printed(changes["expected"]).comparator
                    except ValueError:
                        pass  # validation reports the unparsable value
                if typed is not None:
                    changes["comparator"] = typed
            try:
                if run is None:
                    if control & set(patch):
                        raise conflict("manual_item", "manual items are deleted, not disabled")
                    new = self.spec.item.model_validate(item.model_dump() | changes)
                    f.manual = [new if i.id == item_id else i for i in f.manual]
                else:
                    base = entry.base.model_dump()
                    edit = {**(entry.edit or {}), **changes}
                    edit = {k: v for k, v in edit.items() if base.get(k) != v}  # an edit back to the LLM value is no edit
                    new = self.spec.item.model_validate(base | edit)
                    entry.edit = edit or None
                    if "disabled" in patch:
                        entry.disabled = bool(patch["disabled"])
                    if "disabled_reason" in patch:
                        entry.disabled_reason = _reason(patch["disabled_reason"])
                    if not entry.disabled:
                        if _reason(patch.get("disabled_reason")):
                            raise invalid("reason_without_disable", f"{item_id} is used; a reason is given only when leaving it out")
                        entry.disabled_reason = None  # a reason describes a current exclusion only
            except ValidationError as e:
                raise invalid("target_contradiction" if any(x["type"] == "target_contradiction" for x in e.errors()) else "schema_invalid", f"{item_id}: the edited item is invalid", {"errors": pydantic_errors(e)})
            self._check(f, new)
            self._save(f)
            return next((i, o) for i, o in self._effective_of(f, True) if i.id == item_id)

    def drop_overlay(self, item_id: str) -> Any:
        """Restore an LLM entry: drop the user's edit and re-enable it."""
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            f = self.load()
            _, run, entry = self._locate(f, item_id)
            if run is None:
                raise conflict("manual_item", f"{item_id} was added by hand; it has no LLM version to restore")
            entry.edit, entry.disabled, entry.disabled_reason = None, False, None
            self._check(f, entry.base)
            self._save(f)
            return entry.base

    # ----- LLM runs -----

    def get_run(self, run_id: str) -> LlmRun:
        run = next((r for r in self.load().llm_runs if r.id == run_id), None)
        if run is None:
            raise not_found("run", run_id)
        return run

    def patch_run(self, run_id: str, disabled: bool, reason: str | None = None) -> LlmRun:
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            f = self.load()
            run = next((r for r in f.llm_runs if r.id == run_id), None)
            if run is None:
                raise not_found("run", run_id)
            if not disabled and _reason(reason):
                raise invalid("reason_without_disable", f"{run_id} is used; a reason is given only when leaving it out")
            run.disabled = disabled
            run.disabled_reason = _reason(reason) if disabled else None
            self._save(f)
            return run

    def delete_run(self, run_id: str) -> None:
        """Delete a whole LLM run, its entries with their figures, and the bundles only they were in (unlike disabling, this can't be undone).
        Their ids and the run's number are not issued again."""
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            f = self.load()
            run = next((r for r in f.llm_runs if r.id == run_id), None)
            if run is None:
                raise not_found("run", run_id)
            ids = {e.base.id for e in run.entries}
            users: set[str] = set()
            for item_id in ids:
                users |= set(self._users(item_id))
            if users:
                raise conflict("in_use", f"run {run_id} contains items used by {', '.join(sorted(users))}", {"used_by": sorted(users)})
            f.llm_runs = [r for r in f.llm_runs if r.id != run_id]
            if self.spec.kind == "targets":
                self._drop_bundles(f, run_id)
            self._save(f)
            self._drop_figures(ids)

    def recipe(self, name: str | None = None) -> recipes.Recipe:
        """How a model is asked for these items, and how its answer is read: the registered recipe ``name``, default the default."""
        return recipes.get(name, self.spec.kind)

    def render_prompt(self, extraction: str, scope: Scope, *, instructions: str, prompt: str | None, recipe: str | None = None) -> str:
        """The full prompt of a run; nothing is written."""
        chosen = self.recipe(recipe)
        _, doc = self._extraction(extraction)
        return extract.prompt(chosen, doc, scope, instructions=instructions, template=prompt, context=self._context(check_text=False))[0]

    def _extraction(self, name: str) -> tuple[Resource, Document]:
        with self.pkg.locked():  # the hash and the text read together
            return get_extraction(self.pkg, name)

    def _context(self, *, check_text: bool = True) -> dict[str, str]:
        """What a prompt of this kind shows from the package besides the document (extract.CONTEXT)."""
        return {"inputs": self._inputs_listing(check_text=check_text),
                "targets": self._targets_listing(check_text=check_text)} if self.spec.kind == "actions" else {}

    def extract_only(self, extraction: str, scope: Scope, *, instructions: str = "", prompt: str | None = None,
                     profile: str | None = None, model: str | None = None, cancel: Event | None = None,
                     recipe: str | None = None, context: Mapping[str, str] | None = None,
                     selected: extract.Selected | None = None) -> tuple[extract.Extracted, str]:
        """Run the extraction model call without saving yet; returns ``(extracted, source_hash)``."""
        chosen = self.recipe(recipe)
        resource, doc = self._extraction(extraction)
        result = extract.extract(chosen, doc, extraction, calls=self.pkg, scope=scope, instructions=instructions, template=prompt,
                                 context=self._context() if context is None else context, profile=profile, model=model, cancel=cancel,
                                 selected=selected)
        return result, resource.hash

    def generate(self, extraction: str, scope: Scope, *, instructions: str, prompt: str | None, profile: str | None,
                 model: str | None = None, cancel: Event | None = None, recipe: str | None = None) -> GeneratedRun:
        """Ask a model for items in an extraction (recipes.extract) and save them, with the run's record, to the package. ``recipe``:
        the name of a registered recipe for these items; default the default."""
        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
        if self.spec.kind == "targets":
            from . import shared_extraction  # avoid import cycles

            shared_extraction.refuse_own(self.pkg)  # before the call, not after it
        result, source_hash = self.extract_only(extraction, scope, instructions=instructions, prompt=prompt, profile=profile,
                                                model=model, cancel=cancel, recipe=recipe)
        return self._save_run(result, extraction, result.scope, source_hash, cancel, check=True)

    def _save_run(self, result: extract.Extracted, extraction: str, scope: Scope, source_hash: str, cancel: Event | None,
                  *, check: bool = False, pending_link: bool = False) -> LlmRun:
        """The items of ``result`` that the package accepts, with IDs, and the rest as rejected, saved as a new run. Its bundles are
        added to the file's, with IDs too; a bundle in which (and below which) no item was accepted is rejected.
        When parallel section chunking produced multiple chunks, each chunk is recorded as its own LlmRun with its exact scope and call
        in one atomic save, returning the first saved run."""
        parts = result.chunks or (extract.ChunkExtracted(scope=scope, call=result.call, candidates=result.candidates, bundles=result.bundles,
                                                         shown=result.shown),)

        with self.pkg.locked():
            jobs.ensure_idle(self.pkg)
            if cancel is not None and cancel.is_set():
                raise ApiError(409, "llm_call_cancelled", "The LLM call was cancelled.", {"call": result.call.id})
            now_there = self.pkg.load().get(extraction)
            if (now_there is None or now_there.reprocrowd.kind != "extraction"
                    or not self.pkg.path(now_there.path).is_file() or now_there.hash != source_hash):
                # The model cited passage ids of the text it was shown; under other text they would point at other words.
                raise conflict("extraction_changed", f"{extraction} changed while the model read it; nothing was added. Generate "
                               "again to use its current text", {"call": result.call.id, "extraction": extraction})
            f = self.load()
            ids = iter(self._next_ids(f, sum(len(part.candidates) for part in parts)))  # consumed by accepted items only: no gaps
            new_id = next(ids, None)
            ctx = Context(self.pkg)
            external = {t.external_id for t, _ in self._effective_of(f, True) if t.external_id} if self.spec.kind == "targets" else set()
            saved_runs: list[LlmRun] = []
            for part in parts:
                request = {"extraction": extraction, "scope": {"sections": part.scope.sections, "items": part.scope.items}}
                if pending_link:
                    request["pending_link"] = True
                if part.shown is not None:
                    request["shown"] = part.shown.record()
                run_id = f"run{self._mark_issued(f).last_run + 1}"  # numbers of deleted runs are not reused either
                bundles = self._new_bundles(f, part.bundles, extraction, run_id)  # by key in the answer
                entries, rejected = [], []
                for c in part.candidates:
                    errors = list(c.errors)
                    # An item in a bundle that won't be saved was rejected in recipes.extract; it can't be made an item of the package.
                    if c.item is not None and getattr(c.item, "bundle", None) in (None, *bundles):
                        try:
                            item = self._from_llm(c.item, new_id, extraction, ctx, {k: b.id for k, b in bundles.items()})
                            # Its refs were checked against the text the model was shown (recipes.extract).
                            errors += ctx.item_errors(self.spec, item, self._bundles(f) + list(bundles.values()), refs=False)
                            if self.spec.kind == "targets" and item.external_id in external:
                                errors.append(f"external_id: {item.external_id!r} is already used by another target")
                        except ValidationError as e:
                            errors += pydantic_errors(e)
                        except ValueError as e:
                            errors.append(str(e))
                    if errors:
                        rejected.append(Rejected(item=c.raw, errors=errors))
                    else:
                        entries.append(LlmEntry[self.spec.item](base=item))
                        if self.spec.kind == "targets" and item.external_id:
                            external.add(item.external_id)
                        new_id = next(ids, None)
                if part.bundles:
                    entries, kept_bundles, unused = self._keep_bundles(f, bundles, entries)
                    f.bundles.extend(kept_bundles)
                    rejected = [Rejected(item=c.raw, errors=c.errors or ["no accepted target is in this bundle or below it"])
                                for c in part.bundles if c.errors or c.item.key in unused] + rejected
                # The run record travels with the package (archive, deposit): keep the answer, not the CLI's tool outputs.
                kept = part.call.model_copy(update={"output": providers.recorded_output(part.call.output, part.call.output_format)})
                run = LlmRun[self.spec.item](id=run_id, request=request, call=kept, entries=entries, rejected=rejected)
                f.llm_runs.append(run)
                saved_runs.append(run)
            first = saved_runs[0]
            if check:
                first = GeneratedRun[self.spec.item](**first.model_dump(), verbatim_findings=self._verbatim_for(f))
            with history.actor_context("model", llm_call_id=first.call.id):
                self._save(f)
                for extra in saved_runs[1:]:
                    history.note(self.pkg, self.spec.kind + "_chunk", "extraction", llm_call_id=extra.call.id)
            return first

    def _new_bundles(self, f, found: list[extract.Candidate], extraction: str, run_id: str) -> dict[str, TargetBundle]:
        """The accepted bundles of an answer, by their key in it, with the next free IDs."""
        accepted = [c.item for c in found if not c.errors]
        start = self._mark_issued(f).last_bundle + 1 if accepted else 0
        ids = {b.key: f"B{start + k:03d}" for k, b in enumerate(accepted)}
        return {b.key: TargetBundle(id=ids[b.key], parent=ids.get(b.parent) if b.parent else None, kind=b.kind, description=b.description,
                                    measure=b.measure or None, method=b.method or None, run=run_id,
                                    refs=[Ref(extraction=extraction, id=r) for r in b.refs]) for b in accepted}

    def _keep_bundles(self, f, bundles: dict[str, TargetBundle], entries: list[LlmEntry]) -> tuple[list[LlmEntry], list[TargetBundle], set[str]]:
        """The bundles an accepted target is in or below, numbered again so that IDs have no gaps; the entries with those IDs; and
        the keys of the bundles left out."""
        keep = with_ancestors(bundles.values(), {e.base.bundle for e in entries if e.base.bundle is not None})
        start = self._mark_issued(f).last_bundle + 1
        new = {b.id: f"B{start + k:03d}" for k, b in enumerate(keep)}
        kept = [b.model_copy(update={"id": new[b.id], "parent": new.get(b.parent) if b.parent else None}) for b in keep]
        entries = [LlmEntry[Target](base=e.base.model_copy(update={"bundle": new[e.base.bundle]})) if e.base.bundle else e for e in entries]
        return entries, kept, {k for k, b in bundles.items() if b.id not in new}

    def _from_llm(self, it: BaseModel, new_id: str, extraction: str, ctx: Context,
                  bundle_ids: dict[str, str] | None = None) -> BaseModel:
        """A model's item (extract.ITEMS, BundledTargetLlmItem) as an item of the package, with its ID, its refs into ``extraction`` and
        the ID of its bundle (``bundle_ids``: by key in the answer)."""
        data = it.model_dump(exclude={"refs"}) | {"id": new_id, "refs": [{"extraction": extraction, "id": r} for r in it.refs]}
        if data.get("bundle") is not None:
            data["bundle"] = (bundle_ids or {})[data["bundle"]]  # recipes.extract rejected items in a bundle that isn't there
        if self.spec.kind == "targets":
            data = _normalize_target(data)
        else:
            data["inputs"] = ctx.input_names(it.inputs)
        return self.spec.item.model_validate(data)

    def _inputs_listing(self, *, check_text: bool = True) -> str:
        from .data_sources import source_kind
        from .paper_export import require_workflow_text

        # Show explicitly identified observations first. The planner gets metadata only, never participants' rows.
        inputs = [r for r in Context(self.pkg).action_inputs.values() if r.reprocrowd.used and r.reprocrowd.role != "code"]
        if check_text:
            require_workflow_text(self.pkg, inputs=inputs)
        inputs.sort(key=lambda r: ("raw", "unknown", "processed").index(source_kind(r.reprocrowd.note)))
        rows = [f"- {r.name}: {r.path} [{r.reprocrowd.role}]{' — ' + r.reprocrowd.note if r.reprocrowd.note else ''}"
                for r in inputs]
        return "\n".join(rows) or "(no input files)"

    def _targets_listing(self, *, check_text: bool = True) -> str:
        from . import same_results  # avoid import cycle
        from .paper_export import require_workflow_text

        targets = [t for t, _ in Curation(self.pkg, "targets").effective()]
        if check_text:
            require_workflow_text(self.pkg, targets=targets)
        linked = same_results.number_groups(self.pkg)
        rows = [f"- {t.id} ({t.type}): {t.description}" + (f" (same result as {linked[t.id][0]}: the same step produces both)" if linked.get(t.id, [t.id])[0] != t.id else "")
                for t in targets]
        return "\n".join(rows) or "(no targets defined yet)"


_LINK_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "each", "between", "using", "across", "based",
    "compute", "calculate", "report", "reported", "results", "result", "value", "values", "model", "data",
})


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _LINK_STOPWORDS}


def link_actions_to_targets(pkg: Package, extraction: str, actions_result: extract.Extracted, targets: Sequence[Target],
                            *, profile: str | None = None, model: str | None = None, cancel: Event | None = None,
                            preflight: bool = True) -> extract.Extracted:
    """Bind target IDs to extracted actions' ``produces`` after concurrent targets+actions extraction.

    Fast path: if there is a single valid analysis action, assign all unassigned targets deterministically (zero LLM calls).
    Multi-action path: issue a compact LLM linking call sending only target IDs/descriptions and action summaries,
    falling back deterministically on ref/section/token overlap for any remaining unassigned targets.
    Targets that report the same result are matched once, and the step that computes one of them produces them all."""
    from . import same_results  # avoid import cycle
    from .paper_export import require_workflow_text

    if not targets:
        return actions_result
    # The actions that passed the recipe's checks and read only available inputs (as Curation._save_run requires), each with a
    # label for the linking call (A1, A2, … in the answer's order).
    ctx = Context(pkg)
    valid_indices = [idx for idx, c in enumerate(actions_result.candidates) if not c.errors and isinstance(c.item, ActionFlatLlmItem)
                     and all(i in ctx.action_inputs for i in ctx.input_names(c.item.inputs))]
    if not valid_indices:
        return actions_result
    valid_actions = [actions_result.candidates[idx].item for idx in valid_indices]
    label = {idx: f"A{n}" for n, idx in enumerate(valid_indices, 1)}

    if preflight:
        require_workflow_text(pkg, targets=targets, actions=valid_actions)
    by_id = {t.id: t for t in targets}
    already: set[str] = set()
    for item in valid_actions:
        already.update(tid for tid in item.produces if tid in by_id)
    linked = {t: [i for i in ids if i in by_id] for t, ids in same_results.number_groups(pkg).items() if t in by_id}
    unassigned = [t for t in targets if already.isdisjoint(linked.get(t.id, [t.id])) and linked.get(t.id, [t.id])[0] == t.id]

    producers = [idx for idx in valid_indices if actions_result.candidates[idx].item.kind == "analysis"] or valid_indices
    added: dict[str, list[str]] = {}

    if not unassigned:
        pass
    elif len(producers) == 1:
        added[label[producers[0]]] = [t.id for t in unassigned]
    else:
        producer_items = [(label[idx], actions_result.candidates[idx].item) for idx in producers]
        producer_keys = {key for key, _ in producer_items}
        target_lines = "\n".join(
            f"- {t.id} ({t.type}): {t.description}" + (f" [refs: {', '.join(r.id for r in t.refs)}]" if t.refs else "")
            for t in unassigned
        )
        action_lines = "\n".join(
            f"- {key} ({a.kind}): {a.summary} [refs: {', '.join(a.refs)}]"
            for key, a in producer_items
        )
        link_prompt = (
            "Match each reproduction target below to the analysis action(s) that compute it.\n\n"
            f"Targets:\n{target_lines}\n\n"
            f"Actions:\n{action_lines}\n\n"
            'Output ONLY one JSON object mapping action keys to arrays of target IDs, e.g. '
            '{"links": {"A2": ["T001", "T002"]}}. Include every target at least once where an action computes it.'
        )
        assigned: set[str] = set()
        try:
            call = llm.run(pkg, "actions", link_prompt, profile_name=profile, instructions="",
                           recipe=actions_result.recipe.use(link_prompt), read_files=False, model=model, cancel=cancel)
            raw_out = llm.output_json(call)
            links = raw_out.get("links") if isinstance(raw_out, dict) else None
            if isinstance(links, dict):
                for key, tids in links.items():
                    if key in producer_keys and isinstance(tids, list):
                        valid_tids = [tid for tid in tids if isinstance(tid, str) and tid in by_id]
                        if valid_tids:
                            added.setdefault(key, []).extend(valid_tids)
                            assigned.update(valid_tids)
        except ApiError as exc:
            if exc.code == "llm_call_cancelled":
                raise
            log.warning("target-to-action linking LLM call failed (%s: %s); falling back to deterministic matching", exc.code, exc.message)
        except ValueError as exc:
            log.warning("target-to-action linking LLM returned unreadable JSON (%s); falling back to deterministic matching", exc)

        # Deterministic ref/section/token-overlap fallback for any target not yet assigned.
        remaining = [t for t in unassigned if t.id not in assigned]
        if remaining:
            try:
                _, doc = get_extraction(pkg, extraction)
            except (ApiError, ValueError, OSError):
                doc = None
            action_info = []
            for key, a in producer_items:
                a_refs = set(a.refs)
                a_secs = {doc.section_of(r) for r in a_refs} - {None} if doc else set()
                action_info.append((key, a_refs, a_secs, _tokens(a.summary)))
            for t in remaining:
                t_refs = {r.id for r in t.refs if r.extraction == extraction}
                t_secs = {doc.section_of(r) for r in t_refs} - {None} if doc else set()
                t_toks = _tokens(t.description)
                best_key = action_info[-1][0]
                best_score = -1
                for key, a_refs, a_secs, a_toks in action_info:
                    score = 10 * len(t_refs & a_refs) + 3 * len(t_secs & a_secs) + len(t_toks & a_toks)
                    if score > best_score:
                        best_score = score
                        best_key = key
                added.setdefault(best_key, []).append(t.id)

    # Linked targets that the model had given to different steps go to the step of the first of them.
    asked = {tid for tids in added.values() for tid in tids}
    owner = {tid: next((i for given in (already, asked) for i in ids if i in given), tid) for tid, ids in linked.items()}
    updated: list[extract.Candidate] = []
    changed = False
    for idx, c in enumerate(actions_result.candidates):
        if idx in label:
            existing_valid = [tid for tid in c.item.produces if tid in by_id]
            extra_valid = [tid for tid in added.get(label[idx], ()) if tid in by_id]
            produces = list(dict.fromkeys([*existing_valid, *extra_valid]))
            produces = list(dict.fromkeys(i for tid in produces if owner.get(tid, tid) in produces for i in [tid, *linked.get(tid, ())]))
            if produces != c.item.produces:
                changed = True
                new_item = c.item.model_copy(update={"produces": produces})
                new_raw = {**c.raw, "produces": produces} if isinstance(c.raw, dict) else c.raw
                updated.append(extract.Candidate(new_raw, new_item, list(c.errors)))
                continue
        updated.append(c)
    if not changed:
        return actions_result
    return replace(actions_result, candidates=updated)


def ran_recipe(run: LlmRun, recipe: str) -> bool:
    """Whether the run asked with the recipe called ``recipe``, in its own words."""
    use = run.call.recipe
    return use is not None and use.name == recipe and not use.custom_prompt


def left_out_reason(run, entry) -> str | None:
    """Why an extracted item is left out: its run's reason when the whole run is, else (or when the run gave none) its own."""
    return (run.disabled_reason if run.disabled else None) or (entry.disabled_reason if entry.disabled else None)


def _reason(text: str | None) -> str | None:
    """A reason for leaving an item out, trimmed; empty means none."""
    return (text or "").strip() or None


def _normalize_target(d: dict[str, Any]) -> dict[str, Any]:
    # TargetFields owns numeric normalization, including LLM strings and precision.
    if d["type"] != "number":
        d["comparator"], d["decimals"] = None, None
    if d["type"] != "categorical":
        d["options"] = None
    elif d.get("options") is not None:
        # A model's list that isn't a valid set of answers is dropped, not the target: the answer is what matters.
        opts = d["options"]  # a list of strings (recipes.extract)
        keys = [answer_key(o) for o in opts]
        if not (2 <= len(keys) <= 8 and len(set(keys)) == len(keys) and answer_key(d.get("expected")) in keys
                and all(0 < len(o.strip()) <= 200 for o in opts)):
            d["options"] = None
    return d


# ---------- importing, freezing and blinding targets ----------


def import_targets(pkg: Package, items: list[dict[str, Any]], source_namespace: str = "") -> dict[str, Any]:
    """Add targets that have ids in another system, all or nothing. ``external_id`` is stored as ``namespace:id``, so two
    sources may use the same ids. Importing the same items again changes nothing; the same id with other content, or an id
    twice in one import, is refused. Returns how many were added and the local id of every item by its own external id."""
    cur = Curation(pkg, "targets")
    prefix = f"{source_namespace}:" if source_namespace else ""
    with pkg.locked():
        jobs.ensure_idle(pkg)
        f = cur.load()
        stored = {t.external_id: t for t, _ in cur.effective(include_disabled=True) if t.external_id}
        ids = iter(cur._next_ids(f, len(items)))
        ctx = Context(pkg)
        id_map: dict[str, str] = {}
        new: list[Target] = []
        errors: list[str] = []
        clashes: list[str] = []
        for i, data in enumerate(items):
            ext = data.get("external_id")
            if not isinstance(ext, str) or not ext.strip():
                errors.append(f"items.{i}: external_id is required")
                continue
            if ext in id_map:
                clashes.append(f"{ext}: more than once in this import")
                continue
            try:
                fields = TargetFields.model_validate(data | {"external_id": prefix + ext})
            except ValidationError as e:
                errors += [f"{ext}: {msg}" for msg in pydantic_errors(e)]
                continue
            known = stored.get(prefix + ext)
            if known is not None:
                if fields.model_dump() != known.model_dump(exclude={"id"}):
                    clashes.append(f"{ext}: already imported as {known.id} with different content")
                id_map[ext] = known.id
                continue
            item = Target.model_validate(fields.model_dump() | {"id": next(ids)})
            errors += [f"{ext}: {msg}" for msg in ctx.item_errors(cur.spec, item, bundles=f.bundles)]
            id_map[ext] = item.id
            new.append(item)
        if clashes:
            raise conflict("duplicate_external_id", "nothing was imported: external ids are repeated or already stand for other targets", {"errors": clashes})
        if errors:
            raise invalid("schema_invalid", "nothing was imported: some targets are invalid", {"errors": errors})
        if new:
            f.manual += new
            cur._save(f)
    return {"imported": len(new), "id_map": id_map}


def paper_of(m: Manifest) -> Paper:
    meta = m.reprocrowd
    doi = meta.identifiers.get("doi") or (meta.identifier.value if meta.identifier and meta.identifier.scheme == "doi" else None)
    return Paper(doi=doi, title=m.title, identifier=meta.identifier, identifiers=meta.identifiers)


def canonical_sha256(data: Any) -> str:
    """Hash of JSON-like data, independent of key order and formatting."""
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def target_set_sha256(targets: list[Target]) -> str:
    """Hash of the targets themselves; the paper's metadata is left out, so fetching it doesn't change the set."""
    return canonical_sha256([t.model_dump(mode="json", exclude_none=True) for t in sorted(targets, key=lambda t: t.id)])


def load_frozen(pkg: Package) -> ResultsSchema | None:
    p = pkg.path("results_schema.json")
    return ResultsSchema.model_validate(pkg.read_json("results_schema.json")) if p.exists() else None


def _title(text: str, words: int = 8) -> str:
    """A section title or float label short enough never to count as a quotation of the paper in the shareable package."""
    parts = text.split()
    return " ".join(parts[:words]) + ("…" if len(parts) > words else "")


def _not_shown(pkg: Package, extraction: str, scope: Scope) -> list[PassageRef] | None:
    """Sections, figures and tables of an extraction that a run with this scope was not shown (see listing_with_ids)."""
    if scope.empty():
        return []
    try:
        _, doc = get_extraction(pkg, extraction)
        _, shown = listing_with_ids(doc, scope)
    except (ApiError, ValueError, OSError):
        return None
    # a section of which only some sentences were marked counts as not shown: the rest of it was not
    out = [PassageRef(id=sec.id, title=_title(sec.title)) for sec in doc.sections
           if sec.id not in scope.sections and not all(s.id in shown for p in sec.paragraphs for s in p.sentences)]
    return out + [PassageRef(id=f.id, title=_title(f.label)) for f in [*doc.figures, *doc.tables] if f.id not in shown]


def target_selection(pkg: Package) -> TargetSelection:
    """The scope of the check: which targets are selected, which extracted ones are left out (and why), and what each
    extraction run was shown. Call under the package lock, with the targets about to be frozen."""
    f = Curation(pkg, "targets").load()
    passages = Passages(pkg)

    def where(refs: list[Ref]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for ref in refs:
            doc = passages.doc(ref.extraction)
            if doc is None:
                continue
            head = ref.id.split(".")[0]
            title = (next((x.label for x in [*doc.figures, *doc.tables] if x.id == head), None)
                     or next((x.title for x in doc.sections if x.id == head), None))
            if title and title not in seen:
                seen.add(title)
                out.append(_title(title))
        return out

    selected = sorted(i.id for i in f.manual) + [e.base.id for r in f.llm_runs if not r.disabled for e in r.entries if not e.disabled]
    left_out, runs = [], []
    for r in f.llm_runs:
        for e in r.entries:
            if r.disabled or e.disabled:
                t = Target.model_validate(e.base.model_dump() | (e.edit or {}))
                left_out.append(LeftOutTarget(id=t.id, type=t.type, description=t.description, refs=t.refs, where=where(t.refs), run=r.id,
                                              left_out="run" if r.disabled else "entry",
                                              reason=left_out_reason(r, e)))
        scope = Scope(list((r.request.get("scope") or {}).get("sections") or []), list((r.request.get("scope") or {}).get("items") or []))
        extraction = r.request.get("extraction")
        if isinstance(extraction, str):
            runs.append(ExtractionScope(run=r.id, extraction=extraction, whole_document=scope.empty(), sections=scope.sections, items=scope.items,
                                        not_shown=_not_shown(pkg, extraction, scope), left_out=r.disabled))
    return TargetSelection(selected=sorted(selected), by_hand=sorted(i.id for i in f.manual), left_out=sorted(left_out, key=lambda x: x.id),
                           extraction_runs=runs)


def active_bundles(pkg: Package, targets: Sequence[Target]) -> list[TargetBundle]:
    """The bundles these targets are in, and those that enclose them: what is frozen with the targets."""
    bundles = Curation(pkg, "targets").load().bundles
    errors = bundle_errors(bundles, targets)
    active = with_ancestors(bundles, {t.bundle for t in targets if t.bundle is not None})
    if active:
        ctx = Context(pkg)
        errors += [f"{b.id}: {e}" for b in active for e in ctx.ref_errors(b.refs)]
    if errors:
        raise invalid("invalid_reference", "the bundles in targets.json have references that don't resolve", {"errors": errors})
    return active


def refrozen(before: ResultsSchema, selection: TargetSelection, bundles: list[TargetBundle]) -> ResultsSchema:
    """``before``, frozen from the same targets, with what no run reads (evidence.NOT_LAUNCHED_SCHEMA) as it is now; itself when
    that is the same. A file frozen before the selection was kept gets none: a run recorded from it holds the hash of its bytes."""
    now_: dict[str, Any] = {"selection": selection} if before.selection is not None and before.selection != selection else {}
    if before.bundles != bundles:
        now_["bundles"] = bundles
    return before.model_copy(update=now_) if now_ else before


def item_origins(pkg: Package, kind: Kind, ids: list[str]) -> list[ItemOrigin]:
    """Where each item came from, as the curation says now: call when freezing them, so the record stays with the frozen item."""
    f = Curation(pkg, kind).load()
    want = set(ids)
    found = {i.id: ItemOrigin(id=i.id, source="manual") for i in f.manual}
    for r in f.llm_runs:
        c = r.call
        extraction = r.request.get("extraction")
        for e in r.entries:
            if e.base.id not in want:
                continue
            try:
                edited = bool(e.edit) and type(e.base).model_validate(e.base.model_dump() | e.edit) != e.base  # an edit put back is none
            except ValidationError:
                edited = True
            found[e.base.id] = ItemOrigin(id=e.base.id, source="model_edited" if edited else "model", run=r.id,
                                          extraction=extraction if isinstance(extraction, str) else None, llm_call=c.id, task=c.task,
                                          recipe=c.recipe, profile=c.profile, model_requested=c.model or None, model_reported=c.model_used)
    return [found.get(i) or ItemOrigin(id=i, source="unknown") for i in ids]


def freeze_targets(pkg: Package) -> ResultsSchema:
    """Write the enabled targets to results_schema.json, without needing actions or a master script. In an original-code
    package, mapping confirmations given for another set of targets are cleared."""
    from . import original_code  # avoid import cycles
    from .paper_export import require_workflow_text

    cur = Curation(pkg, "targets")
    with pkg.locked():
        jobs.ensure_idle(pkg)
        everything = cur.effective(include_disabled=True)
        targets = sorted((t for t, o in everything if not o.get("disabled")), key=lambda t: t.id)
        bundles, selection = active_bundles(pkg, targets), target_selection(pkg)
        require_workflow_text(pkg, targets=targets, bundles=bundles, left_out=((t.id, t.description) for t in selection.left_out))
        frozen = ResultsSchema(paper=paper_of(pkg.load()), results=targets, bundles=bundles, target_set_sha256=target_set_sha256(targets),
                               disabled_targets=sorted(t.id for t, o in everything if o.get("disabled")), selection=selection,
                               producer=producer(), origins=item_origins(pkg, "targets", [t.id for t in targets]))
        try:
            before = load_frozen(pkg)
        except (OSError, ValueError):  # unreadable or not a valid results schema: rewritten below
            before = None
        same = ("paper", "results", "target_set_sha256", "disabled_targets")
        if before is not None and all(getattr(before, k) == getattr(frozen, k) for k in same):
            # The same targets and exclusions: the file keeps what it recorded (the version and the origins that froze them), so
            # a run and a verdict made from it stay current. A changed selection (a reason, a paraphrased description) or bundle
            # is written into the kept file: no run reads them, only the report, which goes stale.
            assert frozen.selection is not None
            frozen = refrozen(before, frozen.selection, frozen.bundles)
            if frozen is not before:
                with pkg.edit() as m:
                    pkg.write_json(m, "results-schema", "results_schema.json", frozen, schema="results-schema", meta=OtherMeta(kind="export", added_at=now()))
        else:
            with pkg.edit() as m:
                pkg.write_json(m, "results-schema", "results_schema.json", frozen, schema="results-schema", meta=OtherMeta(kind="export", added_at=now()))
        original_code.on_freeze(pkg, frozen)
    return frozen


#: What a target says about the result's value, or may quote from the paper. Refs are kept: they are ids, not text.
BLINDED_FIELDS = {"expected", "printed", "note"}
#: Left out of the blinded view too: it doesn't show the bundles, and each target's description stands on its own.
_GROUPING_FIELDS = {"bundle", "role"}


def blinded(target: Target) -> dict[str, Any]:
    """A target without its reported value, for mapping outputs to targets without knowing the answer. A categorical
    target's options are sorted: the order they were extracted in could give the paper's answer away."""
    out = target.model_dump(mode="json", exclude=BLINDED_FIELDS | _GROUPING_FIELDS) | {"blinded": True}
    if out.get("options"):
        out["options"] = sorted(out["options"], key=lambda o: (answer_key(o), o))
    return out
