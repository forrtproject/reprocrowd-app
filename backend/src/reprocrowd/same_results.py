"""Which printed numbers report the same result (issue #289): 8.9 in the text and 8.95 in Table 2 for one mean change.

A model links them by what they mean. It reads the text and tables with every value hidden (printed_results.py), so two results that
happen to print alike aren't linked for that, and one that the paper prints in two ways still is. Only then does the code
compare the values. A conflict between them is something to tell the user about the paper, never a reason to unlink.

Linking deletes nothing: each number keeps its own comparison, and no comparison or verdict reads the links. The analysis plan and
the coding agent are told which numbers to compute once (``computed_once``: ids and cells only, never a value or a conflict). A
person can link, separate and undo; their decisions are kept apart from the model's and survive a new search.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from decimal import Decimal
from itertools import combinations, product
from threading import Event
from typing import Literal

from pydantic import Field, ValidationError

from . import llm, paper_export, recipes, versions
from .curation import Curation, active_bundles, canonical_sha256
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .extractions import Passages
from .numbers import approximate_quantum, rounded_both
from . import history
from .package import Package, atomic_write, dump_json
from .printed_results import Reading, Slot, shifted, table_slots, value_cells
from .schemas.common import Model, now
from .schemas.curation import Target
from .schemas.same_results import FoundGroup, ResultRef, SameResultsFile, SameResultsLlmOutput, SameResultsRun

log = logging.getLogger("reprocrowd.same_results")

FILE = "same_results.json"
SCHEMA = "same-results"
#: A person's groups are kept as pairs, so a group can't be of any size.
MAX_GROUP = 40

Agreement = Literal["same", "rounded", "conflict"]
Action = Literal["same", "different", "undo"]


class LinkedNumber(Model):
    target: str
    row: int | None = None
    col: int | None = None
    part: int = 0
    key: str = Field(description="T001, or for a table cell T006[3,1], with #1 for the second number in it")
    printed: str
    comparator: str | None = None
    description: str = Field(description="a target's description, or a cell's row label and heading (no heading if they may be shifted)")
    place: str = Field(description="where the paper prints it")


class LinkedGroup(Model):
    members: list[LinkedNumber]
    quantity: str | None = Field(default=None, description="the model's words for the result; null for a group only a person made")
    by_person: bool = Field(description="a person decided on some or all of it")
    agreement: Agreement = Field(description="same: printed alike; rounded: the same number printed less precisely, or as a bound (not a comparison's rounding match, which is one unit off); conflict: they can't both be right")
    conflicts: list[tuple[str, str]] = Field(default_factory=list, description="the pairs of members, by key, that contradict each other")


class SearchInfo(Model):
    call: str
    model: str
    recipe: str
    found_at: str


class SameResults(Model):
    """The links as they hold for the current targets."""

    linked: list[LinkedGroup] = Field(description="computed once, for all their members")
    unsure: list[LinkedGroup] = Field(description="possibly the same result; not linked unless a person says so")
    separated: list[tuple[str, str]] = Field(description="pairs that a person said are different results, by key")
    search: SearchInfo | None = Field(description="the last search; null: none yet")
    stale: bool = Field(description="search again: targets are new or changed since the last search, or the recipe is another one")
    changed_targets: list[str] = Field(description="the new and changed targets, whose links from the last search aren't used")
    numbers: int = Field(description="how many printed numbers the targets have")


# ---------- the file ----------


def _load(pkg: Package) -> SameResultsFile:
    if versions.regular_stat(pkg.root.resolve(), pkg.path(FILE)) is None:
        return SameResultsFile()
    try:
        return SameResultsFile.model_validate(pkg.read_json(FILE))
    except (OSError, ValueError) as e:
        raise conflict("package_invalid", f"{FILE} can't be read; correct or remove it") from e


def _save(pkg: Package, f: SameResultsFile) -> None:
    from . import shared_extraction  # avoid import cycles

    shared_extraction.refuse_own(pkg)
    atomic_write(pkg.path(FILE), dump_json(f))
    history.local_saved(pkg, FILE)


def _targets(pkg: Package) -> list[Target]:
    return [t for t, _ in Curation(pkg, "targets").effective() if t.type in ("number", "table")]


def _digest(t: Target) -> str:
    """What the model is asked about a target: everything but its values."""
    data = t.model_dump(mode="json", include={"type", "description", "refs", "unit"})
    if t.type == "table":
        rows = [list(row) for row in t.expected]
        for s in reversed(table_slots(t)):  # from the end of each cell, so that the places before stay right
            assert s.ref.row is not None and s.ref.col is not None
            (start, end), cell = s.where[""], rows[s.ref.row][s.ref.col]
            rows[s.ref.row][s.ref.col] = f"{cell[:start]}#{cell[end:]}"
        data["rows"] = rows
    return canonical_sha256(data)


def _slots(targets: Iterable[Target]) -> dict[str, Slot]:
    out = {}
    for t in targets:
        for s in table_slots(t) if t.type == "table" else [Slot(ResultRef(target=t.id), t.printed or repr(t.expected), t.comparator)]:
            out[s.ref.key] = s
    return out


# ---------- values ----------


def agreement(a: Slot, b: Slot) -> Agreement:
    """Whether two printings of one result can both be right: rounded to the precision of the coarser one, or as bounds."""
    x, y = a.value, b.value
    cx, cy = (None if v.comparator in ("=", "~") else v.comparator for v in (x, y))
    if x.value == y.value and cx == cy:
        return "same"
    if cx is None and cy is None:
        qx = approximate_quantum(x.token, x.comparator, x.quantum)
        qy = approximate_quantum(y.token, y.comparator, y.quantum)
        coarse = max(qx, qy)
        return "rounded" if set(rounded_both(x.value, coarse)) & set(rounded_both(y.value, coarse)) else "conflict"
    if cx is None or cy is None:  # a bound and a value, which may be rounded
        value, bound, how = (x, y.value, cy) if cx is None else (y, x.value, cx)
        assert how is not None
        vq = approximate_quantum(value.token, value.comparator, value.quantum)
        half = Decimal(1).scaleb(vq) / 2
        holds = value.value - half < bound if how[0] == "<" else value.value + half > bound
    else:
        if cx[0] == cy[0]:
            holds = True
        else:
            upper, lower = (x.value, y.value) if cx[0] == "<" else (y.value, x.value)
            holds = lower < upper or (lower == upper and cx.endswith("=") and cy.endswith("="))
    return "rounded" if holds else "conflict"


# ---------- which numbers belong together ----------

Pair = tuple[str, str]


def _pair(a: str, b: str) -> Pair:
    return (a, b) if a < b else (b, a)


def _pairs(found: Iterable[tuple[ResultRef, ResultRef]]) -> set[Pair]:
    return {_pair(a.key, b.key) for a, b in found}


class _Clusters:
    """Groups of numbers, joined unless a person separated two of their members."""

    def __init__(self, separated: set[Pair]):
        self.separated = separated
        self.of: dict[str, set[str]] = {}

    def group(self, key: str) -> set[str]:
        return self.of.setdefault(key, {key})

    def join(self, a: str, b: str) -> bool:
        one, other = self.group(a), self.group(b)
        if one is other:
            return True
        if any(_pair(x, y) in self.separated for x in one for y in other):
            return False
        one |= other
        for k in other:
            self.of[k] = one
        return True


def _current(f: SameResultsFile, digests: dict[str, str], slots: dict[str, Slot]) -> list[FoundGroup]:
    """The model's groups, without the numbers that are gone or whose target changed since it was asked."""
    if f.run is None:
        return []
    out = []
    for g in f.run.groups:
        members = [m for m in g.members if m.key in slots and f.run.seen.get(m.target) == digests[m.target]]
        if len(members) > 1:
            out.append(g.model_copy(update={"members": members}))
    return out


def _linked(f: SameResultsFile, found: Sequence[FoundGroup], slots: dict[str, Slot]) -> _Clusters:
    clusters = _Clusters(_pairs(f.different))
    for a, b in f.same:  # a person's decisions first
        if a.key in slots and b.key in slots:
            clusters.join(a.key, b.key)
    for g in found:
        if g.certainty == "same":
            keys = [m.key for m in g.members]
            for n, k in enumerate(keys):  # one that was taken out of the group can still go with others that were
                next((True for earlier in keys[:n] if clusters.join(earlier, k)), None)
    return clusters


def _read(pkg: Package) -> tuple[SameResultsFile, list[Target], dict[str, Slot], dict[str, str]]:
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
    return f, targets, _slots(targets), {t.id: _digest(t) for t in targets}


def load(pkg: Package) -> SameResults:
    return _view(pkg, *_read(pkg))


def _view(pkg: Package, f: SameResultsFile, targets: list[Target], slots: dict[str, Slot], digests: dict[str, str]) -> SameResults:
    found = _current(f, digests, slots)
    clusters = _linked(f, found, slots)
    order = {k: n for n, k in enumerate(slots)}
    label = _labels(pkg, targets)
    decided = {k for a, b in _pairs(f.same) for k in (a, b)}

    def group(keys: Iterable[str], quantity: str | None) -> LinkedGroup:
        keys = sorted(keys, key=order.__getitem__)
        how = {(a, b): agreement(slots[a], slots[b]) for a, b in combinations(keys, 2)}
        members = [LinkedNumber(**slots[k].ref.model_dump(), key=k, printed=slots[k].printed, comparator=slots[k].comparator,
                                **label(slots[k].ref)) for k in keys]
        return LinkedGroup(members=members, quantity=quantity, by_person=not decided.isdisjoint(keys),
                           agreement=next((a for a in ("conflict", "rounded") if a in how.values()), "same"),
                           conflicts=[p for p, a in how.items() if a == "conflict"])

    words = {m.key: g.quantity for g in reversed(found) if g.certainty == "same" for m in g.members}
    linked = []
    for keys in {id(c): c for c in clusters.of.values() if len(c) > 1}.values():
        linked.append(group(keys, next((words[k] for k in sorted(keys, key=order.__getitem__) if k in words), None)))
    unsure = []
    for g in found:
        if g.certainty != "unsure":
            continue
        keys = [m.key for m in g.members]
        open_ = {k for a, b in combinations(keys, 2) for k in (a, b)
                 if clusters.group(a) is not clusters.group(b)
                 and not any(_pair(x, y) in clusters.separated for x in clusters.group(a) for y in clusters.group(b))}
        if open_:
            unsure.append(group(open_, g.quantity))
    first = lambda g: order[g.members[0].key]  # noqa: E731
    changed = [t.id for t in targets if f.run is not None and f.run.seen.get(t.id) != digests[t.id]]
    outdated = f.run is not None and f.run.recipe.digest != recipes.default("same-results").digest()
    return SameResults(linked=sorted(linked, key=first), unsure=sorted(unsure, key=first),
                       separated=sorted(p for p in _pairs(f.different) if set(p) <= slots.keys()),
                       search=f.run and SearchInfo(call=f.run.call, model=f.run.model_used or f.run.model, recipe=f.run.recipe.name,
                                                   found_at=f.run.found_at.isoformat()),
                       stale=bool(changed) or outdated, changed_targets=changed, numbers=len(slots))


def _labels(pkg: Package, targets: list[Target]):
    """Words for a number and its place."""
    by_id, passages = {t.id: t for t in targets}, Passages(pkg)
    straight = {t.id: not shifted(t.expected) for t in targets if t.type == "table"}

    def where(t: Target) -> str:
        for r in t.refs:
            if (doc := passages.doc(r.extraction)) is None:
                continue
            head = r.id.split(".")[0]
            if title := next((x.label for x in [*doc.figures, *doc.tables] if x.id == head), None) or next((s.title for s in doc.sections if s.id == head), None):
                return title
        return "Table" if t.type == "table" else "Text"

    def label(ref: ResultRef) -> dict[str, str]:
        t = by_id[ref.target]
        if ref.row is None:
            return {"description": t.description, "place": where(t)}
        assert ref.col is not None
        rows, values = t.expected, value_cells(t.expected)
        words = [c.strip() for j, c in enumerate(rows[ref.row][:ref.col]) if re.search(r"\w", c) and (ref.row, j) not in values]
        if straight[t.id]:
            top = min(i for i, _ in values)
            words += [h for r in rows[:top] if ref.col < len(r) and (h := r[ref.col].strip())][-1:]
        return {"description": " · ".join(words) or f"row {ref.row + 1}, column {ref.col + 1}", "place": where(t)}

    return label


# ---------- searching ----------


def find(pkg: Package, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None,
         workflow_preflight: bool = False) -> SameResults:
    """Ask a model which of the current targets' numbers report the same result, and keep its answer in place of the last one."""
    recipe = recipes.default("same-results")
    from . import shared_extraction  # avoid import cycles

    shared_extraction.refuse_own(pkg)
    with pkg.locked():
        _load(pkg)  # an unreadable file is refused before the call, not after it
        targets = _targets(pkg)
        if workflow_preflight:
            checked = [t for t, _ in Curation(pkg, "targets").effective()]
            paper_export.require_workflow_text(pkg, targets=checked, bundles=active_bundles(pkg, checked))
        else:
            paper_export.require_target_text(pkg, targets)
        reading = Reading(pkg, targets)
        digests = {t.id: _digest(t) for t in targets}
        if len(reading.slots) < 2:
            raise conflict("nothing_to_link", "There are fewer than two printed numbers among the targets.")
        prompt = llm.render(recipe.prompt, {"text": reading.text(), "numbers": reading.descriptions(), "tables": reading.tables()},
                            required=("text", "numbers", "tables"))
    # Recorded as a call for targets, whose recipe says what it was: a task of its own would make every existing package read-only.
    # No tools: the values it isn't shown are in the package's files.
    call = llm.run(pkg, "targets", prompt, profile_name=profile, instructions="", recipe=recipe.use(), schema=recipe.schema, model=model,
                   cancel=cancel, no_tools=True)
    try:
        answer = SameResultsLlmOutput.model_validate({"groups": recipe.adapter(llm.output_json(call)).items})
    except ValidationError as e:
        raise llm.output_invalid(call, "schema", pydantic_errors(e)) from e
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)]) from e
    assert call.recipe is not None
    run = SameResultsRun(call=call.id, recipe=call.recipe, model=call.model, model_used=call.model_used, found_at=now(), seen=digests,
                         groups=_groups(answer, [s.ref for s in reading.slots]))
    with pkg.locked():
        if cancel is not None and cancel.is_set():
            raise conflict("llm_call_cancelled", "The LLM call was cancelled.", {"call": call.id})
        with history.actor_context("model", llm_call_id=run.call):
            _save(pkg, _load(pkg).model_copy(update={"run": run}))
    return load(pkg)


def _groups(answer: SameResultsLlmOutput, refs: list[ResultRef]) -> list[FoundGroup]:
    """The answer's groups with the numbers they name. A number in two "same" groups contradicts the prompt's rule, so none of those
    groups is sure."""
    found = [(g, [n for n in dict.fromkeys(g.members) if 1 <= n <= len(refs)]) for g in answer.groups]
    times = Counter(n for g, members in found if g.certainty == "same" for n in members)
    return [FoundGroup(quantity=g.quantity, members=[refs[n - 1] for n in members],
                       certainty="same" if g.certainty == "same" and all(times[n] == 1 for n in members) else "unsure")
            for g, members in found if len(members) > 1]


# ---------- a person's decisions ----------


def decide(pkg: Package, action: Action, members: Sequence[str], others: Sequence[str] = ()) -> SameResults:
    """Numbers are named by their keys (T001, T006[3,1]). same: all of ``members`` report one result. different: none of ``members`` reports the same result as any of ``others``
    (without ``others``: as each other). undo: forget what was decided between them, so that the last search counts again."""
    members, others = list(dict.fromkeys(members)), list(dict.fromkeys(others))
    if action not in ("same", "different", "undo"):
        raise invalid("request_invalid", "Choose same, different or undo.")
    if set(members) & set(others):
        raise invalid("request_invalid", "A number can't be on both sides.")
    if len(members) + len(others) < 2 or len(members) + len(others) > MAX_GROUP:
        raise invalid("request_invalid", f"Name 2 to {MAX_GROUP} numbers.")
    if others and action == "same":
        raise invalid("request_invalid", "Name all numbers that report the same result as members.")
    with pkg.locked():
        f, targets, slots, digests = _read(pkg)
        if missing := [k for k in [*members, *others] if k not in slots]:
            raise not_found("printed number", ", ".join(missing))
        pairs = [(slots[a].ref, slots[b].ref) for a, b in (product(members, others) if others else combinations(members, 2))]
        touched = _pairs(pairs)
        same = [p for p in f.same if _pair(p[0].key, p[1].key) not in touched]
        different = [p for p in f.different if _pair(p[0].key, p[1].key) not in touched]
        if action == "same":
            same += pairs
        elif action == "different":
            different += pairs
        # Numbers linked through a third one can't be different results.
        joined = _Clusters(set())
        for a, b in same:
            if a.key in slots and b.key in slots:
                joined.join(a.key, b.key)
        if clash := [(a.key, b.key) for a, b in different if a.key in slots and b.key in slots and joined.group(a.key) is joined.group(b.key)]:
            raise conflict("links_contradict", "; ".join(f"{a} and {b} are linked through another number and also separated" for a, b in clash)
                           + ". Separate or link that number too.", {"pairs": clash})
        f = f.model_copy(update={"same": same, "different": different})
        _save(pkg, f)
    return _view(pkg, f, targets, slots, digests)


# ---------- what planning and coding use ----------


def _linked_now(pkg: Package, targets: Sequence[Target] | None = None) -> list[list[Slot]]:
    """The linked numbers, in the order of the targets; none if they can't be read. ``targets``: see ``computed_once``."""
    try:
        f, current, slots, digests = _read(pkg)
    except (ApiError, OSError, ValueError) as e:
        log.warning("%s: the links between results are not used (%s)", pkg.id, e)
        return []
    if targets is not None:
        unchanged = {t.id for t in targets} & {t.id for t in current if t in targets}
        slots = {k: s for k, s in slots.items() if s.ref.target in unchanged}
    order = {k: n for n, k in enumerate(slots)}
    clusters = _linked(f, _current(f, digests, slots), slots)
    groups = {id(c): sorted(c, key=order.__getitem__) for c in clusters.of.values() if len(c) > 1}
    return [[slots[k] for k in keys] for keys in sorted(groups.values(), key=lambda keys: order[keys[0]])]


def computed_once(pkg: Package, targets: Sequence[Target] | None = None) -> list[list[ResultRef]]:
    """The groups of numbers that one computation gives. Only which numbers: neither the values nor whether they agree, and in the order
    of the targets, so nothing tells a blinded agent which printing the paper is right about. ``targets``: the frozen ones; a number of
    a target that has changed since, or isn't one of them, is left out."""
    return [[s.ref for s in group] for group in _linked_now(pkg, targets)]


def for_report(pkg: Package, targets: Sequence[Target]) -> tuple[int, list[list[Slot]]]:
    """How many results the paper reports in several places, and those whose printings can't all be right. For after the comparison
    was revealed only: it has the values."""
    groups = _linked_now(pkg, targets)
    return len(groups), [g for g in groups if any(agreement(a, b) == "conflict" for a, b in combinations(g, 2))]


def number_groups(pkg: Package) -> dict[str, list[str]]:
    """Number target -> the number targets that one computation gives, itself included, for targets linked to another one."""
    groups = [[m.target for m in g if m.row is None] for g in computed_once(pkg)]
    return {t: ids for ids in groups if len(ids) > 1 for t in ids}
