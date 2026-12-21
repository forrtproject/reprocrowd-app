"""Extraction with a recipe, apart from saving (issue #269): a document, a recipe and a model in; the model's answer and the items
read from it out. Nothing here writes targets or actions: ``Curation.generate`` saves a result to a package, an experiment
keeps it in a folder of its own.

What is checked here needs only the document: the answer is JSON that the recipe's adapter can read, each item has the shape of
the task's item, and each cites only passages the prompt showed. Where a recipe groups items into bundles, each bundle is checked
the same way, and its key, parent and items must fit together in the answer; a bundle that doesn't is rejected with everything in it
and below it. What needs a package (item IDs, bundles, inputs, other targets,
an action's dependencies) is checked when the items are saved to one.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from threading import Event
import time
from typing import Any, Mapping

from pydantic import BaseModel, ValidationError

from .. import llm
from ..cycles import find_cycle
from ..errors import ApiError, invalid, pydantic_errors
from ..extractions import Scope, check_scope, effective_scope, float_number, listing_with_ids, mentions
from ..package import Package
from ..schemas.common import LlmCall
from ..schemas.curation import ActionLlmItem, BundledTargetLlmItem, BundleLlmItem, Rejected, TargetLlmItem
from ..schemas.document import Document, ref_kind
from . import Recipe, Task

#: The shape of one item of each task, whatever the answer format of the recipe.
ITEMS: dict[Task, type[BaseModel]] = {"targets": TargetLlmItem, "actions": ActionLlmItem}

#: What a prompt shows besides the document and the answer format: an action prompt lists the package's inputs and targets.
CONTEXT: dict[Task, tuple[str, ...]] = {"targets": (), "actions": ("inputs", "targets")}

#: Automatic parallel section-chunked target extraction thresholds.
CHUNK_MIN_CHARS = 15_000
CHUNK_MIN_GROUPS = 3
CHUNK_MAX_WORKERS = 4
_FLOAT_UNIT_CHARS = 4_000
_BACKMATTER = re.compile(
    r"^\s*(?:[\dIVX]+(?:\.\d+)*\.?\s*)?(?:references|bibliography|works\s+cited|acknowledg(?:e)?ments?|"
    r"funding|competing\s+interests?|conflicts?\s+of\s+interest|author\s+contributions?|declarations?|ethics\s+statement)\s*$",
    re.I,
)


@dataclass(frozen=True)
class Candidate:
    """One item the recipe's adapter found in the answer."""

    raw: Any  # as the adapter gave it
    item: BaseModel | None  # as the task's item (TargetLlmItem, ActionLlmItem); None when it isn't one
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ChunkExtracted:
    """One chunk of a parallel section-chunked extraction, with its exact scope and unmodified LLM call."""

    scope: Scope
    call: LlmCall
    candidates: list[Candidate]
    bundles: list[Candidate] = field(default_factory=list)


@dataclass(frozen=True)
class Extracted:
    recipe: Recipe
    call: LlmCall  # the model's answer is in call.output; the call's files are in llm-calls/<call.id>/
    answer: Any  # the JSON read from the answer
    candidates: list[Candidate]  # in the answer's order
    #: The bundles the candidates are in (as BundleLlmItem), in the answer's order; empty when the recipe doesn't group items.
    bundles: list[Candidate] = field(default_factory=list)
    #: The effective scope shown to the model (records kept sections/floats when unscoped backmatter exclusion omitted sections).
    scope: Scope = field(default_factory=Scope)
    #: Individual chunk results when parallel section chunking ran (empty for single-call extractions).
    chunks: tuple[ChunkExtracted, ...] = ()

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
    kept = []
    skip_level: int | None = None
    for sec in doc.sections:
        if skip_level is not None and sec.level <= skip_level:
            skip_level = None
        if skip_level is None and _BACKMATTER.match(sec.title or ""):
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


def chunk_scopes(doc: Document, *, min_chars: int = CHUNK_MIN_CHARS, min_groups: int = CHUNK_MIN_GROUPS,
                 max_chunks: int = CHUNK_MAX_WORKERS) -> list[Scope] | None:
    """Partition a large document into balanced section/float Scopes for parallel target extraction.
    Returns None when the document is small enough for a single call."""
    full_text, _ = listing_with_ids(doc, Scope())
    if len(full_text) <= min_chars:
        return None
    kept = _non_backmatter_sections(doc)
    kept_ids = {sec.id for sec in kept}
    sec_texts = {sec.id: " ".join(s.text for p in sec.paragraphs for s in p.sentences) for sec in kept}
    sec_weights = {
        sec.id: len(sec.title) + sum(len(s.text) + 12 for p in sec.paragraphs for s in p.sentences)
        for sec in kept
    }
    has_floats: set[str] = set()
    orphan_floats: list[tuple[str, int]] = []
    for f in [*doc.figures, *doc.tables]:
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
        if any(p.sentences for p in sec.paragraphs) or sec.id in has_floats:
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


def prompt(recipe: Recipe, doc: Document, scope: Scope = Scope(), *, instructions: str = "", template: str | None = None,
           context: Mapping[str, str] | None = None) -> tuple[str, set[str]]:
    """The prompt, and the ids of the passages it shows: the only ones the answer may cite. ``template``: the caller's prompt in
    place of the recipe's; ``context``: the values of ``CONTEXT[recipe.task]``."""
    check_scope(doc, scope)
    context = dict(context or {})
    missing = [k for k in CONTEXT[recipe.task] if k not in context]
    if missing:
        raise invalid("request_invalid", f"a {recipe.task} prompt needs {', '.join(missing)}", {"missing": missing})
    with_tables = bool(getattr(recipe.adapter, "WITH_TABLES", True))
    document, supplied = listing_with_ids(doc, scope, with_tables=with_tables, exclude_backmatter=True)
    values = {
        "document": document,
        "schema": recipe.schema_text,
        "instructions": f"\nAdditional instructions:\n{instructions.strip()}\n" if instructions.strip() else "",
    } | {k: context[k] for k in CONTEXT[recipe.task]}
    required = ("document", "schema") + CONTEXT[recipe.task]
    return llm.render(template if template is not None else recipe.prompt, values, required=required), supplied


def extract(recipe: Recipe, doc: Document, name: str, *, calls: Package | Path, scope: Scope = Scope(), instructions: str = "",
            template: str | None = None, context: Mapping[str, str] | None = None, profile: str | None = None,
            model: str | None = None, cancel: Event | None = None) -> Extracted:
    """Ask a model for ``recipe.task`` in ``doc``, the extraction called ``name``. ``calls``: the package the call is made for, or
    the folder whose llm-calls/ gets its record (``llm.run_outside``). The other arguments are as for ``prompt``.

    Raises the errors of ``llm.run``, and ``llm_output_invalid`` when the answer isn't JSON or its adapter can't read it."""
    if getattr(recipe.adapter, "CHUNKED", False) and scope.empty() and template is None:
        if scopes := chunk_scopes(doc):
            return _extract_chunked(recipe, doc, name, scopes, calls=calls, instructions=instructions, context=context,
                                    profile=profile, model=model, cancel=cancel)
    return _extract_single(recipe, doc, name, calls=calls, scope=scope, instructions=instructions, template=template,
                           context=context, profile=profile, model=model, cancel=cancel)


def _extract_single(recipe: Recipe, doc: Document, name: str, *, calls: Package | Path, scope: Scope = Scope(),
                    instructions: str = "", template: str | None = None, context: Mapping[str, str] | None = None,
                    profile: str | None = None, model: str | None = None, cancel: Any = None) -> Extracted:
    text, supplied = prompt(recipe, doc, scope, instructions=instructions, template=template, context=context)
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
    index = doc.index()
    resolve_tables = bool(getattr(recipe.adapter, "RESOLVE_TABLE_ROWS", False))
    if found.bundles is None:
        return Extracted(recipe, call, answer, [_candidate(recipe.task, raw, name, index, supplied, resolve_tables=resolve_tables) for raw in found.items], scope=shown_scope)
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
    return Extracted(recipe, call, answer, items, bundles, scope=shown_scope)


def _norm_text(text: str | None) -> str:
    return " ".join((text or "").strip().lower().split())


def _dedup_key(item: TargetLlmItem) -> tuple[Any, ...]:
    refs = tuple(sorted(item.refs))
    if item.type in ("table", "figure"):
        typed = tuple(sorted(r for r in item.refs if ref_kind(r) == item.type))
        return (item.type, typed or refs)
    expected = _norm_text(item.expected) if isinstance(item.expected, str) else str(item.expected)
    return (item.type, _norm_text(item.description), _norm_text(item.unit), expected, item.comparator, refs)


def _is_cancel_error(exc: BaseException) -> bool:
    return isinstance(exc, ApiError) and exc.code == "llm_call_cancelled"


def _extract_chunked(recipe: Recipe, doc: Document, name: str, scopes: list[Scope], *, calls: Package | Path,
                     instructions: str = "", context: Mapping[str, str] | None = None, profile: str | None = None,
                     model: str | None = None, cancel: Event | None = None) -> Extracted:
    local_cancel = Event()
    combined = _CombinedCancel(cancel, local_cancel)
    results: list[Extracted | None] = [None] * len(scopes)
    errors: dict[int, BaseException] = {}

    def run_chunk(idx: int, chunk_scope: Scope) -> tuple[int, Extracted]:
        return idx, _extract_single(recipe, doc, name, calls=calls, scope=chunk_scope, instructions=instructions,
                                    template=None, context=context, profile=profile, model=model, cancel=combined)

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
    # Deduplicate only across different chunks; never collapse distinct items extracted within the same chunk.
    seen_chunk: dict[tuple[Any, ...], int] = {}
    merged: list[Candidate] = []
    kept_by_chunk: list[list[Candidate]] = [[] for _ in completed]
    for _, chunk_idx, c in valid:
        assert isinstance(c.item, TargetLlmItem)
        key = _dedup_key(c.item)
        first_chunk = seen_chunk.get(key)
        if first_chunk is not None and first_chunk != chunk_idx:
            continue
        seen_chunk.setdefault(key, chunk_idx)
        merged.append(c)
        kept_by_chunk[chunk_idx].append(c)
    for rej in rejected_by_chunk:
        merged.extend(rej)

    chunks = tuple(
        ChunkExtracted(
            scope=scopes[chunk_idx],
            call=res.call,
            candidates=kept_by_chunk[chunk_idx] + rejected_by_chunk[chunk_idx],
            bundles=res.bundles,
        )
        for chunk_idx, res in enumerate(completed)
    )
    answer = {"targets": [c.raw for c in merged]}
    return Extracted(recipe, completed[0].call, answer, merged, chunks=chunks)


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
