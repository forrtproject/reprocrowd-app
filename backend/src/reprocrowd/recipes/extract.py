"""Extraction with a recipe, apart from saving (issue #269): a document, a recipe and a model in; the model's answer and the items
read from it out. Nothing here writes targets or actions: ``Curation.generate`` saves a result to a package, an experiment
keeps it in a folder of its own.

What is checked here needs only the document: the answer is JSON that the recipe's adapter can read, each item has the shape of
the task's item, and each cites only passages the prompt showed. Where a recipe groups items into bundles, each bundle is checked
the same way, and its key, parent and items must fit together in the answer; a bundle that doesn't is rejected with everything in it
and below it. When a large paper is read in chunks, each chunk's bundle keys get its prefix (``C2.B1``), and a finding split between
two chunks stays two bundles. What needs a package (item IDs, bundles, inputs, other targets)
is checked when the items are saved to one.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import Path
from threading import Event
import time
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ValidationError

from .. import llm
from ..cycles import find_cycle
from ..errors import ApiError, invalid, pydantic_errors
from ..extractions import Scope, backmatter_sections, check_scope, effective_scope, float_number, listing_with_ids, mentions
from ..package import Package
from ..schemas.common import LlmCall
from ..schemas.curation import ActionFlatLlmItem, BundledTargetLlmItem, BundleLlmItem, Rejected, TargetLlmItem
from ..schemas.document import Document, ref_kind
from . import Recipe, Task
from .adapters import Converted

#: The shape of one item of each task, whatever the answer format of the recipe. An action is a flat methods unit: the key and
#: depends_on of an older action recipe's answer are ignored, since which step uses which is the workflow code's.
ITEMS: dict[Task, type[BaseModel]] = {"targets": TargetLlmItem, "actions": ActionFlatLlmItem}

#: What a prompt shows besides the document and the answer format: an action prompt lists the package's inputs and targets.
CONTEXT: dict[Task, tuple[str, ...]] = {"targets": (), "actions": ("inputs", "targets")}

#: Automatic parallel section-chunked target extraction thresholds.
CHUNK_MIN_CHARS = 15_000
CHUNK_MIN_GROUPS = 3
CHUNK_MAX_WORKERS = 4
_FLOAT_UNIT_CHARS = 4_000


@dataclass(frozen=True)
class Candidate:
    """One item the recipe's adapter found in the answer."""

    raw: Any  # as the adapter gave it
    item: BaseModel | None  # as the task's item (TargetLlmItem, ActionFlatLlmItem); None when it isn't one
    errors: list[str] = field(default_factory=list)


#: Who chose the passages an extraction shows: nobody, the caller's scope, the selection step (passages.py), nobody because that
#: step failed, or the code, which reads what the selection left out but prints numbers.
SelectedBy = Literal["whole_document", "request", "selection", "fallback", "follow_up"]


@dataclass(frozen=True)
class Selected:
    """How the automated workflow chose an extraction's scope, as recorded with its runs."""

    by: SelectedBy
    call: str | None = None  # the selection's call in llm-calls/
    left_out: list[dict[str, str]] = field(default_factory=list)  # {"id", "title", "reason"}: what this extraction isn't shown
    note: str | None = None  # why the selection couldn't be used


@dataclass(frozen=True)
class Shown:
    """What one call's prompt shows of the document, as recorded with its run (``LlmRun.request["shown"]``)."""

    passages: list[str]  # the ids it may cite, in the document's order
    text: str
    table_cells: bool  # False: tables appear with their caption only
    selected: Selected
    chunk: tuple[int, int] | None = None  # (number, of how many) when a paper was read in chunks

    def record(self) -> dict[str, Any]:
        out = {"selected_by": self.selected.by, "passages": self.passages, "sha256": f"sha256:{hashlib.sha256(self.text.encode()).hexdigest()}",
               "characters": len(self.text), "table_cells": self.table_cells}
        if self.selected.by in ("selection", "fallback", "follow_up"):
            out["selection"] = {"call": self.selected.call, "left_out": self.selected.left_out, "note": self.selected.note}
        return out | ({"chunk": {"number": self.chunk[0], "of": self.chunk[1]}} if self.chunk else {})


@dataclass(frozen=True)
class ChunkExtracted:
    """One chunk of a parallel section-chunked extraction, with its exact scope and unmodified LLM call."""

    scope: Scope
    call: LlmCall
    candidates: list[Candidate]
    bundles: list[Candidate] = field(default_factory=list)
    shown: Shown | None = None


@dataclass(frozen=True)
class Extracted:
    recipe: Recipe
    call: LlmCall  # the model's answer is in call.output; the call's files are in llm-calls/<call.id>/
    answer: Any  # the JSON read from the answer; for a paper read in chunks, one put together from theirs (``chunks`` has the calls)
    candidates: list[Candidate]  # in the answer's order
    #: The bundles the candidates are in (as BundleLlmItem), in the answer's order; empty when the recipe doesn't group items.
    bundles: list[Candidate] = field(default_factory=list)
    #: The effective scope shown to the model (records kept sections/floats when unscoped backmatter exclusion omitted sections).
    scope: Scope = field(default_factory=Scope)
    #: Individual chunk results when parallel section chunking ran (empty for single-call extractions).
    chunks: tuple[ChunkExtracted, ...] = ()
    #: What the call was shown of the document; for a paper read in chunks, what the first chunk was (``chunks`` has the others).
    shown: Shown | None = None

    @property
    def chunk_calls(self) -> tuple[LlmCall, ...]:
        return tuple(ch.call for ch in self.chunks)

    @property
    def items(self) -> list[BaseModel]:
        """The candidates without errors."""
        return [c.item for c in self.candidates if not c.errors]

    @property
    def rejected(self) -> list[Rejected]:
        """Bundles first, then items."""
        return [Rejected(item=c.raw, errors=c.errors) for c in self.bundles + self.candidates if c.errors]


class _CombinedCancel:
    """A read-only Event view that is set when either the caller cancels or a sibling chunk fails."""

    def __init__(self, outer: Event | None, inner: Event):
        self._outer, self._inner = outer, inner

    def is_set(self) -> bool:
        return self._inner.is_set() or (self._outer is not None and self._outer.is_set())


def _non_backmatter_sections(doc: Document):
    skip = backmatter_sections(doc)
    kept = []
    skip_level: int | None = None
    for sec in doc.sections:
        if skip_level is not None and sec.level <= skip_level:
            skip_level = None
        if skip_level is None and sec.id in skip:
            skip_level = sec.level
        if skip_level is None:
            kept.append(sec)
    return kept or list(doc.sections)


def _float_chars(item: object) -> int:
    caption = sum(len(s.text) + 10 for s in getattr(item, "caption", ()))
    rows = sum(sum(len(c) + 1 for c in row) + 1 for row in (getattr(item, "rows", None) or ()))
    return len(getattr(item, "label", "")) + caption + rows + 16


def _partition_weights(weights: list[int], k: int) -> list[tuple[int, int]]:
    """Optimal contiguous partition of ``weights`` into ``k`` non-empty slices minimizing the max slice weight."""
    n = len(weights)
    k = max(1, min(k, n))
    prefix = [0]
    for w in weights:
        prefix.append(prefix[-1] + max(1, w))

    # dp[c][i] = min max-slice weight for partitioning weights[:i] into c chunks
    inf = 10**18
    dp = [[inf] * (n + 1) for _ in range(k + 1)]
    split = [[0] * (n + 1) for _ in range(k + 1)]
    for i in range(1, n + 1):
        dp[1][i] = prefix[i]
    for c in range(2, k + 1):
        for i in range(c, n + 1):
            best, best_j = inf, c - 1
            for j in range(c - 1, i):
                cost = max(dp[c - 1][j], prefix[i] - prefix[j])
                if cost < best:
                    best, best_j = cost, j
            dp[c][i] = best
            split[c][i] = best_j

    bounds: list[tuple[int, int]] = []
    end = n
    for c in range(k, 0, -1):
        start = 0 if c == 1 else split[c][end]
        bounds.append((start, end))
        end = start
    bounds.reverse()
    return bounds


def chunk_scopes(doc: Document, scope: Scope = Scope(), *, min_chars: int = CHUNK_MIN_CHARS, min_groups: int = CHUNK_MIN_GROUPS,
                 max_chunks: int = CHUNK_MAX_WORKERS) -> list[Scope] | None:
    """Partition a large document, or the part of it in ``scope``, into balanced section/float Scopes for parallel target
    extraction. Together they show what ``scope`` shows. Returns None when it is small enough for a single call."""
    full_text, _ = listing_with_ids(doc, scope)
    if len(full_text) <= min_chars:
        return None
    chosen, items_chosen = set(scope.sections), set(scope.items)
    sentences = {sec.id: [s for p in sec.paragraphs for s in p.sentences if scope.empty() or sec.id in chosen or s.id in items_chosen]
                 for sec in doc.sections}
    kept = _non_backmatter_sections(doc) if scope.empty() else [sec for sec in doc.sections if sec.id in chosen or sentences[sec.id]]
    kept_ids = {sec.id for sec in kept if scope.empty() or sec.id in chosen}  # sections shown whole, with their figures and tables
    sec_texts = {sec.id: " ".join(s.text for s in sentences[sec.id]) for sec in kept}
    sec_weights = {sec.id: len(sec.title) + sum(len(s.text) + 12 for s in sentences[sec.id]) for sec in kept}
    has_floats: set[str] = set()
    orphan_floats: list[tuple[str, int]] = []
    for f in [*doc.figures, *doc.tables]:
        if not scope.empty() and f.section not in chosen and items_chosen.isdisjoint([f.id, *(c.id for c in f.caption)]):
            continue  # shown only where a chunk's text mentions it
        w = _float_chars(f)
        owner = f.section if f.section in kept_ids else None
        if owner is None and (num := float_number(f.label)):
            kind = ref_kind(f.id)
            owner = next((sec.id for sec in kept if any(num == m for m in mentions(sec_texts[sec.id], kind))), None)
        if owner is not None:
            sec_weights[owner] += w
            has_floats.add(owner)
        else:
            orphan_floats.append((f.id, w))

    # Each unit is (kind, ids, weight): either one section or a small group of unattached floats.
    units: list[tuple[str, list[str], int]] = []
    for sec in kept:
        if sec.id not in kept_ids:
            units.append(("items", [s.id for s in sentences[sec.id]], max(1, sec_weights[sec.id])))
        elif sentences[sec.id] or sec.id in has_floats:
            units.append(("section", [sec.id], max(1, sec_weights[sec.id])))
    if orphan_floats:
        group_ids: list[str] = []
        group_w = 0
        for fid, w in orphan_floats:
            if group_ids and group_w + w > _FLOAT_UNIT_CHARS:
                units.append(("items", group_ids, max(1, group_w)))
                group_ids, group_w = [], 0
            group_ids.append(fid)
            group_w += w
        if group_ids:
            units.append(("items", group_ids, max(1, group_w)))

    if len(units) < min_groups:
        return None
    bounds = _partition_weights([w for _, _, w in units], min(max_chunks, len(units)))
    scopes: list[Scope] = []
    for start, end in bounds:
        sections: list[str] = []
        items: list[str] = []
        for kind, ids, _ in units[start:end]:
            if kind == "section":
                sections.extend(ids)
            else:
                items.extend(ids)
        scopes.append(Scope(sections=sections, items=items))
    return scopes if len(scopes) >= 2 else None


def _document(recipe: Recipe, doc: Document, scope: Scope) -> tuple[str, set[str]]:
    """The document as the recipe's prompt shows it, and the ids of the passages in it."""
    return listing_with_ids(doc, scope, with_tables=_with_tables(recipe), exclude_backmatter=True)


def _with_tables(recipe: Recipe) -> bool:
    return bool(getattr(recipe.adapter, "WITH_TABLES", True))


def prompt(recipe: Recipe, doc: Document, scope: Scope = Scope(), *, instructions: str = "", template: str | None = None,
           context: Mapping[str, str] | None = None) -> tuple[str, set[str]]:
    """The prompt, and the ids of the passages it shows: the only ones the answer may cite. ``template``: the caller's prompt in
    place of the recipe's; ``context``: the values of ``CONTEXT[recipe.task]``."""
    check_scope(doc, scope)
    context = dict(context or {})
    missing = [k for k in CONTEXT[recipe.task] if k not in context]
    if missing:
        raise invalid("request_invalid", f"a {recipe.task} prompt needs {', '.join(missing)}", {"missing": missing})
    document, supplied = _document(recipe, doc, scope)
    values = {
        "document": document,
        "schema": recipe.schema_text,
        "instructions": f"\nAdditional instructions:\n{instructions.strip()}\n" if instructions.strip() else "",
    } | {k: context[k] for k in CONTEXT[recipe.task]}
    required = ("document", "schema") + CONTEXT[recipe.task]
    return llm.render(template if template is not None else recipe.prompt, values, required=required), supplied


def extract(recipe: Recipe, doc: Document, name: str, *, calls: Package | Path, scope: Scope = Scope(), instructions: str = "",
            template: str | None = None, context: Mapping[str, str] | None = None, profile: str | None = None,
            model: str | None = None, cancel: Event | None = None, selected: Selected | None = None) -> Extracted:
    """Ask a model for ``recipe.task`` in ``doc``, the extraction called ``name``. ``calls``: the package the call is made for, or
    the folder whose llm-calls/ gets its record (``llm.run_outside``). ``selected``: who chose ``scope``
    when it isn't the caller's own choice. The other arguments are as for ``prompt``.

    Raises the errors of ``llm.run``, and ``llm_output_invalid`` when the answer isn't JSON or its adapter can't read it."""
    if recipe.task not in ITEMS:
        raise invalid("request_invalid", f"{recipe.name} doesn't extract targets or actions")
    selected = selected or Selected("whole_document" if scope.empty() else "request")
    if getattr(recipe.adapter, "CHUNKED", False) and template is None:
        check_scope(doc, scope)
        if scopes := chunk_scopes(doc, scope):
            return _extract_chunked(recipe, doc, name, scopes, calls=calls, instructions=instructions, context=context,
                                    profile=profile, model=model, cancel=cancel, selected=selected)
    return _extract_single(recipe, doc, name, calls=calls, scope=scope, instructions=instructions, template=template,
                           context=context, profile=profile, model=model, cancel=cancel, selected=selected)


def _extract_single(recipe: Recipe, doc: Document, name: str, *, calls: Package | Path, scope: Scope = Scope(),
                    instructions: str = "", template: str | None = None, context: Mapping[str, str] | None = None,
                    profile: str | None = None, model: str | None = None, cancel: Any = None, selected: Selected, chunk: tuple[int, int] | None = None) -> Extracted:
    """One call. ``chunk``: (number, of how many) when it reads one chunk of a paper; its number goes before the bundle keys of its
    answer, which are unique in that answer only."""
    key_prefix = _chunk_prefix(chunk[0]) if chunk else ""
    text, supplied = prompt(recipe, doc, scope, instructions=instructions, template=template, context=context)
    index = doc.index()
    shown = Shown([i for i in index if i in supplied], _document(recipe, doc, scope)[0], _with_tables(recipe),
                  selected, chunk)
    shown_scope = effective_scope(doc, scope, exclude_backmatter=True, supplied=supplied)
    common = {"profile_name": profile, "instructions": instructions, "recipe": recipe.use(template), "schema": recipe.schema,
              "model": model, "cancel": cancel}
    if isinstance(calls, Package):
        call = llm.run(calls, recipe.task, text, **common)
    else:
        call = llm.run_outside(calls, recipe.task, text, **common)
    # The call succeeded; problems from here on are the output's fault.
    try:
        answer = llm.output_json(call)
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)])
    try:
        found = recipe.adapter(answer)
    except ValueError as e:
        raise llm.output_invalid(call, "schema", [str(e)])
    resolve_tables = bool(getattr(recipe.adapter, "RESOLVE_TABLE_ROWS", False))
    if found.bundles is None:
        return Extracted(recipe, call, answer, [_candidate(recipe.task, raw, name, index, supplied, resolve_tables=resolve_tables) for raw in found.items],
                         scope=shown_scope, shown=shown)
    if key_prefix:
        found = Converted([_prefixed(raw, key_prefix, "bundle") for raw in found.items],
                          [_prefixed(raw, key_prefix, "key", "parent") for raw in found.bundles])
    bundles = _bundles(found.bundles, name, index, supplied)
    by_key = {c.item.key: c for c in bundles if c.item is not None}
    unreadable = {c.raw["key"] for c in bundles if c.item is None and isinstance(c.raw, dict) and isinstance(c.raw.get("key"), str)}
    items = []
    for raw in found.items:
        c = _candidate(recipe.task, raw, name, index, supplied, BundledTargetLlmItem, resolve_tables=resolve_tables)
        if c.item is not None and c.item.bundle is not None:
            if c.item.bundle in unreadable - set(by_key) or (c.item.bundle in by_key and by_key[c.item.bundle].errors):
                c.errors.append(f"bundle: bundle {c.item.bundle!r} was rejected")
            elif c.item.bundle not in by_key:
                c.errors.append(f"bundle: no bundle {c.item.bundle!r} in the answer")
        items.append(c)
    return Extracted(recipe, call, answer, items, bundles, scope=shown_scope, shown=shown)


def _chunk_prefix(number: int) -> str:
    return f"C{number}."


def _prefixed(raw: Any, prefix: str, *fields: str) -> Any:
    """``raw`` with ``prefix`` before the bundle keys in ``fields``; anything that isn't a key is left for validation to refuse."""
    if not isinstance(raw, dict):
        return raw
    return raw | {k: prefix + raw[k] for k in fields if isinstance(raw.get(k), str) and raw[k]}


def _norm_text(text: str | None) -> str:
    return " ".join((text or "").strip().lower().split())


def _dedup_key(item: TargetLlmItem) -> tuple[Any, ...]:
    refs = tuple(sorted(item.refs))
    if item.type in ("table", "figure"):
        typed = tuple(sorted(r for r in item.refs if ref_kind(r) == item.type))
        return (item.type, typed or refs)
    expected = _norm_text(item.expected) if isinstance(item.expected, str) else str(item.expected)
    return (item.type, _norm_text(item.description), _norm_text(item.unit), expected, item.comparator, refs)


def _joined(answers: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """The answers of a paper's chunks as one answer in their recipe's format, with each chunk's prefix on its bundle keys. Nothing
    is left out: what two chunks report is in it twice."""
    out: dict[str, list[Any]] = {}
    for k, answer in enumerate(answers, 1):
        for name, found in answer.items():
            if isinstance(found, list):
                out.setdefault(name, []).extend(_prefixed(raw, _chunk_prefix(k), "key", "parent", "bundle") for raw in found)
    return out


def _tree_keys(res: Extracted) -> dict[str, tuple[Any, ...]]:
    """For each accepted bundle, by key: what the outermost bundle around it holds, apart from the keys. Equal for bundles of two
    chunks only when the whole finding is repeated: the same descriptions, values, roles, tables and figures, nested the
    same way."""
    bundles = {c.item.key: c.item for c in res.bundles if not c.errors}
    inside: dict[str, list[Any]] = {k: [] for k in bundles}
    for c in res.candidates:
        if c.item is not None and not c.errors and getattr(c.item, "bundle", None) in inside:
            inside[c.item.bundle].append((_dedup_key(c.item), c.item.role))
    below: dict[str, list[str]] = {k: [] for k in bundles}
    for b in bundles.values():
        if b.parent is not None:
            below[b.parent].append(b.key)

    def content(key: str) -> tuple[Any, ...]:
        # repr: the parts mix types (None and text), which don't sort
        return (_norm_text(bundles[key].description), tuple(sorted(map(repr, inside[key]))), tuple(sorted(repr(content(k)) for k in below[key])))

    def outermost(key: str) -> str:
        while (parent := bundles[key].parent) is not None:
            key = parent
        return key

    return {k: content(outermost(k)) for k in bundles}


def _without_emptied(res: Extracted | ChunkExtracted, kept: list[Candidate], dropped: list[Candidate]) -> list[Candidate]:
    """The bundles of a chunk, except those left with nothing in or below them because all of it repeated another chunk."""
    parents = {c.item.key: c.item.parent for c in res.bundles if not c.errors}

    def around(items: list[Candidate]) -> set[str]:
        out: set[str] = set()
        for c in items:
            key = getattr(c.item, "bundle", None)
            while key in parents and key not in out:
                out.add(key)
                key = parents[key]
        return out

    emptied = around(dropped) - around(kept)
    # A bundle that was empty in the answer goes with the emptied bundle it is in: its parent has to be there.
    while more := {k for k, p in parents.items() if p in emptied and k not in emptied}:
        emptied |= more
    return [c for c in res.bundles if c.errors or c.item.key not in emptied]


def _is_cancel_error(exc: BaseException) -> bool:
    return isinstance(exc, ApiError) and exc.code == "llm_call_cancelled"


def _extract_chunked(recipe: Recipe, doc: Document, name: str, scopes: list[Scope], *, calls: Package | Path,
                     instructions: str = "", context: Mapping[str, str] | None = None, profile: str | None = None,
                     model: str | None = None, cancel: Event | None = None, selected: Selected) -> Extracted:
    local_cancel = Event()
    combined = _CombinedCancel(cancel, local_cancel)
    results: list[Extracted | None] = [None] * len(scopes)
    errors: dict[int, BaseException] = {}

    def run_chunk(idx: int, chunk_scope: Scope) -> tuple[int, Extracted]:
        return idx, _extract_single(recipe, doc, name, calls=calls, scope=chunk_scope, instructions=instructions,
                                    template=None, context=context, profile=profile, model=model, cancel=combined, selected=selected,
                                    chunk=(idx + 1, len(scopes)))

    with ThreadPoolExecutor(max_workers=min(CHUNK_MAX_WORKERS, len(scopes))) as pool:
        futures = {pool.submit(copy_context().run, run_chunk, i, sc): i for i, sc in enumerate(scopes)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                _, res = fut.result()
                results[idx] = res
            except BaseException as exc:
                errors[idx] = exc
                local_cancel.set()
    if errors:
        non_cancel = [(idx, exc) for idx, exc in errors.items() if not _is_cancel_error(exc)]
        if non_cancel:
            raise min(non_cancel, key=lambda pair: pair[0])[1]
        raise errors[min(errors)]

    completed = [r for r in results if r is not None]
    doc_pos = {item_id: pos for pos, item_id in enumerate(doc.index())}
    valid: list[tuple[tuple[int, int, int], int, Candidate]] = []
    rejected_by_chunk: list[list[Candidate]] = [[] for _ in completed]
    for chunk_idx, res in enumerate(completed):
        for item_idx, c in enumerate(res.candidates):
            if c.item is not None and not c.errors:
                first_pos = min((doc_pos.get(r, 10**9) for r in c.item.refs), default=10**9)
                valid.append(((first_pos, chunk_idx, item_idx), chunk_idx, c))
            else:
                rejected_by_chunk[chunk_idx].append(c)
    valid.sort(key=lambda pair: pair[0])
    # Deduplicate only across different chunks; never collapse distinct items extracted within the same chunk. What is in a bundle
    # is dropped only with its whole finding, so that no bundle loses some of its values. A table or figure is one target
    # wherever it was read; of its copies, one that belongs to a finding is kept over one that stands on its own.
    trees = [_tree_keys(res) for res in completed]

    def identity(chunk_idx: int, item: TargetLlmItem) -> tuple[Any, ...]:
        key, bundle = _dedup_key(item), getattr(item, "bundle", None)
        return key if bundle is None or item.type in ("table", "figure") else (key, item.role, trees[chunk_idx][bundle])

    source: dict[tuple[Any, ...], tuple[int, bool]] = {}  # the chunk each item is kept from, and whether it is in a bundle there
    for _, chunk_idx, c in valid:
        assert isinstance(c.item, TargetLlmItem)
        key, grouped = identity(chunk_idx, c.item), getattr(c.item, "bundle", None) is not None
        if key not in source or (grouped and not source[key][1]):
            source[key] = (chunk_idx, grouped)
    merged: list[Candidate] = []
    kept_by_chunk: list[list[Candidate]] = [[] for _ in completed]
    dropped_by_chunk: list[list[Candidate]] = [[] for _ in completed]
    for _, chunk_idx, c in valid:
        if source[identity(chunk_idx, c.item)][0] != chunk_idx:
            dropped_by_chunk[chunk_idx].append(c)
            continue
        merged.append(c)
        kept_by_chunk[chunk_idx].append(c)
    for rej in rejected_by_chunk:
        merged.extend(rej)

    chunks = tuple(
        ChunkExtracted(
            scope=scopes[chunk_idx],
            call=res.call,
            candidates=kept_by_chunk[chunk_idx] + rejected_by_chunk[chunk_idx],
            bundles=_without_emptied(res, kept_by_chunk[chunk_idx] + rejected_by_chunk[chunk_idx], dropped_by_chunk[chunk_idx]),
            shown=res.shown,
        )
        for chunk_idx, res in enumerate(completed)
    )
    bundles = [c for ch in chunks for c in ch.bundles]
    answer = _joined([res.answer for res in completed]) if bundles else {"targets": [c.raw for c in merged]}
    return Extracted(recipe, completed[0].call, answer, merged, bundles, chunks=chunks, shown=completed[0].shown)


def _resolve_table_rows(raw: Any, index: Mapping[str, tuple[str, object]]) -> Any:
    """Populate a table target's expected rows deterministically from doc.tables when available."""
    if not isinstance(raw, dict) or raw.get("type") != "table":
        return raw
    refs = raw.get("refs")
    if not isinstance(refs, list):
        return raw
    tab_id = next((r for r in refs if isinstance(r, str) and r in index and index[r][0] == "table"), None)
    if tab_id is None:
        tab_id = next((head for r in refs if isinstance(r, str) and "." in r
                       and (head := r.split(".")[0]) in index and index[head][0] == "table"), None)
    if tab_id is None:
        return raw
    rows = getattr(index[tab_id][1], "rows", None)
    if not rows:
        return raw  # document lacks rows: keep model-supplied rows if present
    return raw | {"expected": [list(row) for row in rows]}


def with_follow_up(first: Extracted, more: Extracted) -> Extracted:
    """``first`` with the items of a second extraction of the same document that aren't in it yet. Each call stays a part of its own, saved
    as a run with what it was shown. ``answer`` has both answers whole, with F. before the second one's bundle keys."""
    parts = first.chunks or (ChunkExtracted(first.scope, first.call, first.candidates, first.bundles, first.shown),)
    known = {_dedup_key(c.item) for c in first.candidates if c.item is not None and not c.errors}
    repeated = [c for c in more.candidates if c.item is not None and not c.errors and _dedup_key(c.item) in known]
    added = []
    for part in more.chunks or (ChunkExtracted(more.scope, more.call, more.candidates, more.bundles, more.shown),):
        kept = [c for c in part.candidates if not any(c is r for r in repeated)]
        dropped = [c for c in part.candidates if any(c is r for r in repeated)]
        added.append(replace(part, candidates=kept, bundles=_without_emptied(part, kept, dropped)))
    answer = {k: [*(first.answer.get(k) or []), *(_prefixed(raw, "F.", "key", "parent", "bundle") for raw in more.answer.get(k) or [])]
              for k in {**first.answer, **more.answer}}
    return replace(first, answer=answer, candidates=first.candidates + [c for part in added for c in part.candidates],
                   bundles=first.bundles + [c for part in added for c in part.bundles], chunks=(*parts, *added))


def _candidate(task: Task, raw: Any, name: str, index: Mapping[str, tuple[str, object]], supplied: set[str],
               model: type[BaseModel] | None = None, *, resolve_tables: bool = False) -> Candidate:
    """``raw`` as ``model`` (default the task's item), and what is wrong with its refs."""
    try:
        prepared = _resolve_table_rows(raw, index) if (task == "targets" and resolve_tables) else raw
        item = (model or ITEMS[task]).model_validate(_sanitize_options(prepared) if task == "targets" else prepared)
    except ValidationError as e:
        return Candidate(raw, None, pydantic_errors(e))
    # A model can only cite what it was shown; another passage of the same extraction is a guess.
    errors = [f"refs: {r!r} is not in {name}" for r in item.refs if r not in index]
    errors += [f"refs: {r!r} is in {name} but not in the text supplied for this request" for r in item.refs if r in index and r not in supplied]
    return Candidate(raw, item, errors)


def _bundles(found: list[Any], name: str, index: Mapping[str, object], supplied: set[str]) -> list[Candidate]:
    """The bundles of an answer, checked like items, then together: a key used twice (which of them an item means can't be told, so
    all of them are rejected), a parent that isn't in the answer, a cycle, and every bundle below a rejected one."""
    out = [_candidate("targets", raw, name, index, supplied, BundleLlmItem) for raw in found]
    keys = Counter(c.item.key for c in out if c.item is not None)
    for c in out:
        if c.item is not None and keys[c.item.key] > 1:
            c.errors.append(f"key: {c.item.key!r} is the key of {keys[c.item.key]} bundles")
    first = {c.item.key: c for c in out if c.item is not None}  # one per key; for a key used twice, a rejected one
    for c in first.values():
        if c.item.parent is not None and c.item.parent not in first:
            c.errors.append(f"parent: no bundle {c.item.parent!r} in the answer")
    parents = {k: [c.item.parent] if c.item.parent in first else [] for k, c in first.items()}
    while cycle := find_cycle(parents):
        for k in set(cycle):
            first[k].errors.append(f"parent: cycle {' → '.join(cycle)}")
            parents[k] = []
    rejected = {k for k, c in first.items() if c.errors}
    while below := [k for k, c in first.items() if k not in rejected and c.item.parent in rejected]:
        for k in below:
            first[k].errors.append(f"parent: bundle {first[k].item.parent!r} was rejected")
            rejected.add(k)
    return out


def _sanitize_options(raw: Any) -> Any:
    """A model's item with ``options`` that aren't a list of strings left out, before the item is validated: a malformed
    list of answers (a null or a number among them) drops the list, never the target."""
    if isinstance(raw, dict) and raw.get("options") is not None:
        opts = raw["options"]
        if not (isinstance(opts, list) and all(isinstance(o, str) for o in opts)):
            return raw | {"options": None}
    return raw
