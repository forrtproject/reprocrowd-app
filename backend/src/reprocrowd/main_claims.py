"""A paper's main claims, as quotes, and the estimates that directly support each.

A model picks the sentences and the estimates by their labels; the words of a quote are always read from the paper. That a claim has no
direct estimate is an answer too, and so is an estimate that the paper reports but that isn't a target.

This is a starting point: what counts as a main claim is still being discussed. It is advisory: no comparison, verdict, badge or
attestation reads it, and as claims state results, nothing here reaches the blinded coding agent (blinding.SENSITIVE; no plan or coding
prompt reads the file). A person can add, correct and remove claims; these decisions are kept apart from the model's and survive a new
search.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from threading import Event

from pydantic import Field, ValidationError

from . import llm, paper_export, recipes, same_results, versions
from .curation import Curation, canonical_sha256
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .extractions import Passages, backmatter_sections, item_text
from . import history
from .package import Package, atomic_write, dump_json
from .printed_results import value_cells
from .schemas.common import Model, now
from .schemas.curation import Ref, Target
from .schemas.document import Document, Table, ref_kind
from .schemas.main_claims import ClaimContent, ClaimQuote, EstimateRef, MainClaimsFile, MainClaimsLlmOutput, MainClaimsRun, PersonClaim, RemovedClaim

log = logging.getLogger("reprocrowd.main_claims")

FILE = "main_claims.json"
#: The most claims a search names. A person can add more.
MAX_CLAIMS = 5
_KEY = re.compile(r"\s*(T\d{3,})(?:\s*\[\s*(\d+)\s*,\s*(\d+)\s*\](?:#\d+)?)?\s*")


class ClaimPassage(Model):
    extraction: str
    id: str
    text: str
    place: str = Field(description="the section, table or figure it is in")


class ClaimEstimate(Model):
    key: str = Field(description="T001, or for a table cell T006[3,1]")
    target: str
    row: int | None = None
    col: int | None = None
    printed: str = Field(description="as the paper prints it; empty for a figure or a whole table")
    description: str
    place: str
    through: str | None = Field(default=None, description="the claim names another number, with this key, that is linked as the same result; the link can be wrong")


class MainClaim(Model):
    id: str
    quotes: list[ClaimPassage]
    direct: list[ClaimEstimate] = Field(description="the estimates that the claim asserts, those linked as the same result included (through)")
    context: list[ClaimEstimate] = Field(description="related results that the claim doesn't assert")
    not_extracted: list[ClaimPassage] = Field(description="where the paper reports a direct estimate that isn't a target")
    by_person: bool = Field(description="a person added or corrected it")
    corrected: bool = Field(description="there is a claim of the model's to go back to")


class RemovedMainClaim(Model):
    id: str
    quotes: list[ClaimPassage]


class ClaimsSearch(Model):
    call: str
    model: str
    recipe: str
    found_at: str


class MainClaims(Model):
    """The claims as they hold for the current text and targets."""

    claims: list[MainClaim] = Field(description="most important first; claims that a person added come last")
    removed: list[RemovedMainClaim] = Field(description="what a person said isn't a main claim")
    search: ClaimsSearch | None = Field(description="the last search; null: none yet")
    stale: bool = Field(description="search again: targets or quoted sentences changed or are gone since, or the recipe is another one")
    changed_targets: list[str] = Field(description="targets that are new or changed since the last search; the model's links to them aren't used")


# ---------- what the model reads ----------


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _section_titles(doc: Document) -> dict[str, str]:
    heads: dict[int, str] = {}
    out = {}
    for s in doc.sections:
        heads = {level: title for level, title in heads.items() if level < s.level} | {s.level: s.title}
        out[s.id] = " › ".join(heads[k] for k in sorted(heads) if heads[k])
    return out


def _printed(t: Target) -> str:
    if t.type in ("table", "figure"):
        return ""
    return str(t.expected) if t.type == "categorical" else ("" if t.comparator in (None, "=") else t.comparator) + (t.printed or repr(t.expected))


class Material:
    """The paper and its targets as the prompt shows them, with the labels that the answer uses."""

    def __init__(self, docs: Mapping[str, Document], targets: Sequence[Target]):
        self.docs, self.targets = docs, list(targets)
        self.refs: dict[str, Ref] = {}
        self.label: dict[tuple[str, str], str] = {}
        self.cells = {t.id: value_cells(t.expected) for t in self.targets if t.type == "table"}
        shown = {(r.extraction, r.id) for t in self.targets if t.type == "table" for r in t.refs}
        lines: list[str] = []
        for name, doc in docs.items():
            left_out, titles = backmatter_sections(doc), _section_titles(doc)
            for s in doc.sections:
                if s.id in left_out or not s.paragraphs:
                    continue
                lines.append(f"\n### {titles[s.id]}")
                lines += [f"{self._add(name, x.id)}: {x.text}" for p in s.paragraphs for x in p.sentences]
            for item in [*doc.figures, *doc.tables]:
                lines.append(f"\n{self._add(name, item.id)}: {item_text(item)}")
                if isinstance(item, Table) and (name, item.id) not in shown:
                    lines += [" | ".join(row) for row in item.rows]
        self.text = "\n".join(lines).strip()

    def _add(self, extraction: str, item: str) -> str:
        label = f"S{len(self.refs) + 1}"
        self.refs[label] = Ref(extraction=extraction, id=item)
        self.label[extraction, item] = label
        return label

    def _places(self, t: Target) -> str:
        return ", ".join(self.label[r.extraction, r.id] for r in t.refs if (r.extraction, r.id) in self.label)

    def estimates(self) -> str:
        lines = []
        for t in self.targets:
            if t.type != "table":
                value = "(figure)" if t.type == "figure" else _printed(t) + (f" {t.unit}" if t.unit else "")
                lines.append(f"{t.id}: {value} | {t.description} | {self._places(t) or 'no place given'}")
        return "\n".join(lines) or "(none)"

    def tables(self) -> str:
        out = []
        for t in self.targets:
            if t.type == "table":
                rows = [" | ".join(f"{t.id}[{i},{j}] {c}" if (i, j) in self.cells[t.id] else c for j, c in enumerate(row)) for i, row in enumerate(t.expected)]
                out.append("\n".join([f"### {t.id}: {t.description} ({self._places(t) or 'no place given'})", *rows]))
        return "\n\n".join(out) or "(none)"

    def prompt(self, template: str) -> str:
        return llm.render(template, {"text": self.text, "estimates": self.estimates(), "tables": self.tables(), "limit": str(MAX_CLAIMS)},
                          required=("text", "estimates", "tables"))

    def claims(self, answer: MainClaimsLlmOutput) -> list[ClaimContent]:
        """The answer's claims with the labels that exist. A claim without a sentence is dropped. A whole table can't be what a claim
        asserts, so it counts as context."""
        out = []
        for item in answer.claims:
            quotes = [r for r in self._passages(item.quotes) if ref_kind(r.id) == "sentence"]
            if not quotes:
                continue
            direct = self._estimates(item.direct)
            tables = [e for e in direct if e.row is None and e.target in self.cells]
            direct = [e for e in direct if e not in tables]
            out.append(ClaimContent(
                quotes=[ClaimQuote(extraction=r.extraction, id=r.id, sha256=_sha256(item_text(self.docs[r.extraction].index()[r.id][1]))) for r in quotes],
                direct=direct, context=[e for e in _unique([*tables, *self._estimates(item.context)]) if e not in direct],
                not_extracted=self._passages(item.not_extracted)))
        return out[:MAX_CLAIMS]

    def _passages(self, labels: Iterable[str]) -> list[Ref]:
        return [self.refs[k] for k in dict.fromkeys(x.strip().strip("[]") for x in labels) if k in self.refs]

    def _estimates(self, keys: Iterable[str]) -> list[EstimateRef]:
        known = {t.id for t in self.targets}
        return _unique(e for k in keys if (e := parse_key(k)) is not None and e.target in known
                       and (e.row is None or (e.row, e.col) in self.cells.get(e.target, ())))


def _unique(estimates: Iterable[EstimateRef]) -> list[EstimateRef]:
    """Without repeats, in order."""
    return list({e.key: e for e in estimates}.values())


def parse_key(key: str) -> EstimateRef | None:
    m = _KEY.fullmatch(key)
    return EstimateRef(target=m[1], row=int(m[2]) if m[2] else None, col=int(m[3]) if m[3] else None) if m else None


# ---------- the file ----------


def _load(pkg: Package) -> MainClaimsFile:
    if versions.regular_stat(pkg.root.resolve(), pkg.path(FILE)) is None:
        return MainClaimsFile()
    try:
        return MainClaimsFile.model_validate(pkg.read_json(FILE))
    except (OSError, ValueError) as e:
        raise conflict("package_invalid", f"{FILE} can't be read; correct or remove it") from e


def citing(pkg: Package, extraction: str) -> list[str]:
    """The claims of a person's that quote this extraction. The model's can be found again."""
    try:
        return [f"main claim {p.id}" for p in _load(pkg).person if any(q.extraction == extraction for q in p.quotes)]
    except ApiError:
        return [f"{FILE} (unreadable)"]


def _save(pkg: Package, f: MainClaimsFile) -> None:
    from . import shared_extraction  # avoid import cycles

    shared_extraction.refuse_own(pkg)
    atomic_write(pkg.path(FILE), dump_json(f))
    history.local_saved(pkg, FILE)


def _targets(pkg: Package) -> list[Target]:
    return [t for t, _ in Curation(pkg, "targets").effective()]


def _digest(t: Target) -> str:
    return canonical_sha256(t.model_dump(mode="json", include={"type", "description", "refs", "unit", "expected", "printed", "comparator"}))


# ---------- which claims hold ----------


def _similarity(a: ClaimContent, b: ClaimContent) -> tuple[float, float]:
    """How alike two claims are: by their sentences, then by their direct estimates. (0, …): not the same claim."""
    def share(x: set, y: set) -> float:
        return len(x & y) / len(x | y) if x | y else 1.0
    return (share({(q.extraction, q.id) for q in a.quotes}, {(q.extraction, q.id) for q in b.quotes}),
            share({e.key for e in a.direct}, {e.key for e in b.direct}))


def claim_id(c: ClaimContent) -> str:
    return "F" + canonical_sha256(c.model_dump(mode="json")).removeprefix("sha256:")[:10]


def _found(f: MainClaimsFile) -> tuple[list[tuple[str, ClaimContent]], dict[str, int]]:
    """The model's claims that a person hasn't corrected or removed, and the place in the model's order of those they corrected.
    Each decision stands for one claim, the most similar one with a sentence in common, because one sentence can state several."""
    if f.run is None:
        return [], {}
    left = {i: c for i, c in enumerate(f.run.claims)}
    decided: list[tuple[str, ClaimContent]] = [(p.id, p.replaces or p) for p in f.person if p.replaces or p.beside != f.run.call]
    decided += [(r.id, r) for r in f.removed]
    place = {}
    scored = sorted(((_similarity(c, decision), -i, who) for who, decision in decided for i, c in left.items()), reverse=True)
    for (quotes, _), minus, who in scored:
        if quotes and -minus in left and who not in place:
            del left[-minus]
            place[who] = -minus
    return [(claim_id(c), c) for c in left.values()], place


def _current(content: ClaimContent, passages: Passages, targets: dict[str, Target], usable: set[str]) -> ClaimContent | None:
    """The claim without the sentences whose text changed and the estimates that are gone; None if no sentence is left."""
    quotes = [q for q in content.quotes if (text := passages.text(q)) and _sha256(text) == q.sha256]
    if not quotes:
        return None

    def there(e: EstimateRef) -> bool:
        t = targets.get(e.target)
        return t is not None and e.target in usable and (e.row is None or (t.type == "table" and (e.row, e.col) in value_cells(t.expected)))

    return ClaimContent(quotes=quotes, direct=[e for e in content.direct if there(e)], context=[e for e in content.context if there(e)],
                        not_extracted=[r for r in content.not_extracted if passages.text(r)])


def load(pkg: Package) -> MainClaims:
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
        return _view(pkg, f, targets)


def _view(pkg: Package, f: MainClaimsFile, targets: list[Target]) -> MainClaims:
    if f == MainClaimsFile():
        return MainClaims(claims=[], removed=[], search=None, stale=False, changed_targets=[])
    passages, by_id = Passages(pkg), {t.id: t for t in targets}
    unchanged = {t.id for t in targets if f.run is not None and f.run.seen.get(t.id) == _digest(t)}
    show = _Shown(passages, by_id, _same(pkg) if f.run or f.person else {})
    found, place = _found(f)
    order = {claim_id(c): i for i, c in enumerate(f.run.claims)} if f.run else {}
    claims: list[tuple[int, MainClaim]] = []
    lost = False
    for i, c in found:
        if now_ := _current(c, passages, by_id, unchanged):
            claims.append((order[i], show.claim(i, now_, by_person=False)))
        lost |= now_ is None or len(now_.quotes) < len(c.quotes) or any(e.target not in by_id for e in [*c.direct, *c.context])
    for n, p in enumerate(f.person):
        if now_ := _current(p, passages, by_id, set(by_id)):
            claims.append((place.get(p.id, len(order) + n), show.claim(p.id, now_, by_person=True, corrected=p.replaces is not None)))
    changed = [t.id for t in targets if t.id not in unchanged] if f.run else []
    outdated = f.run is not None and f.run.recipe.digest != recipes.default("main-claims").digest()
    return MainClaims(
        claims=[c for _, c in sorted(claims, key=lambda x: x[0])],
        removed=[RemovedMainClaim(id=r.id, quotes=show.passages(q)) for r in f.removed if (q := [q for q in r.quotes if _sha256(passages.text(q)) == q.sha256])],
        search=f.run and ClaimsSearch(call=f.run.call, model=f.run.model_used or f.run.model, recipe=f.run.recipe.name, found_at=f.run.found_at.isoformat()),
        stale=bool(changed) or outdated or lost, changed_targets=changed)


def _same(pkg: Package) -> dict[str, list[EstimateRef]]:
    """Estimate -> the others that are linked with it as the same result."""
    out: dict[str, list[EstimateRef]] = {}
    for group in same_results.computed_once(pkg):
        members = _unique(EstimateRef(target=r.target, row=r.row, col=r.col) for r in group)
        for m in members:
            out[m.key] = _unique([*out.get(m.key, []), *(x for x in members if x != m)])
    return out


class _Shown:
    def __init__(self, passages: Passages, targets: dict[str, Target], same: dict[str, list[EstimateRef]]):
        self._passages, self.targets, self.same = passages, targets, same

    def _place(self, r: Ref) -> str:
        doc = self._passages.doc(r.extraction)
        assert doc is not None  # its text was found
        head = r.id.split(".")[0]
        return next((x.label for x in [*doc.figures, *doc.tables] if x.id == head), None) or _section_titles(doc).get(head, "")

    def passages(self, refs: Iterable[Ref]) -> list[ClaimPassage]:
        return [ClaimPassage(extraction=r.extraction, id=r.id, text=self._passages.text(r), place=self._place(r)) for r in refs]

    def _estimate(self, e: EstimateRef, through: str | None = None) -> ClaimEstimate:
        t = self.targets[e.target]
        where = next((self._place(r) for r in t.refs if self._passages.text(r)), "")
        words, printed = t.description, _printed(t)
        if e.row is not None and e.col is not None:
            rows, values = t.expected, value_cells(t.expected)
            printed = rows[e.row][e.col].strip()
            words = " · ".join(c.strip() for j, c in enumerate(rows[e.row][:e.col]) if re.search(r"\w", c) and (e.row, j) not in values) or t.description
        return ClaimEstimate(key=e.key, target=e.target, row=e.row, col=e.col, printed=printed, description=words, place=where, through=through)

    def claim(self, id: str, c: ClaimContent, *, by_person: bool, corrected: bool = False) -> MainClaim:
        named = {e.key for e in c.direct}
        linked = {x.key: (x, e.key) for e in reversed(c.direct) for x in self.same.get(e.key, []) if x.key not in named and x.target in self.targets}
        return MainClaim(id=id, quotes=self.passages(c.quotes), by_person=by_person, corrected=corrected,
                         direct=[self._estimate(e) for e in c.direct] + [self._estimate(x, through) for x, through in linked.values()],
                         context=[self._estimate(e) for e in c.context if e.key not in named | linked.keys()],
                         not_extracted=self.passages(c.not_extracted))


def for_report(pkg: Package, targets: Sequence[Target]) -> tuple[MainClaims | None, set[str]]:
    """The claims, and which of these (frozen) targets are still as the claims know them; None if there are no claims or they can't be
    read, which is no reason to go without a report."""
    try:
        with pkg.locked():
            f, current = _load(pkg), _targets(pkg)
            view = _view(pkg, f, current)
    except (ApiError, OSError, ValueError) as e:
        log.warning("%s: the report leaves out the main claims (%s)", pkg.id, e)
        return None, set()
    by_id = {t.id: t for t in current}
    return (view if view.claims else None), {t.id for t in targets if t.id in by_id and _digest(by_id[t.id]) == _digest(t)}


# ---------- searching ----------


def _documents(pkg: Package, targets: Sequence[Target]) -> dict[str, Document]:
    """The texts that the targets were taken from."""
    passages = Passages(pkg)
    names = dict.fromkeys(r.extraction for t in targets for r in t.refs)
    return {n: doc for n in names if (doc := passages.doc(n)) is not None}


def find(pkg: Package, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None) -> MainClaims:
    """Ask a model for the paper's main claims and the current targets behind them, and keep its answer in place of the last one."""
    return keep(pkg, search(pkg, profile=profile, model=model, cancel=cancel), cancel=cancel)


def search(pkg: Package, *, profile: str | None = None, model: str | None = None, cancel: Event | None = None) -> MainClaimsRun:
    """The model's answer, not saved yet: what it says about results must not appear in the package while a blinded agent works there."""
    recipe = recipes.default("main-claims")
    from . import shared_extraction  # avoid import cycles

    shared_extraction.refuse_own(pkg)
    with pkg.locked():
        _load(pkg)  # an unreadable file is refused before the call, not after it
        targets = _targets(pkg)
        if not (docs := _documents(pkg, targets)):
            raise conflict("no_cited_targets", "Extract or add targets first: claims are linked to them.")
        paper_export.require_target_text(pkg, targets)
        material = Material(docs, targets)
    # Recorded as a call for targets, whose recipe says what it was: a task of its own would make every existing package read-only.
    call = llm.run(pkg, "targets", material.prompt(recipe.prompt), profile_name=profile, instructions="", recipe=recipe.use(), schema=recipe.schema,
                   model=model, cancel=cancel, no_tools=True)
    try:
        answer = MainClaimsLlmOutput.model_validate({"claims": recipe.adapter(llm.output_json(call)).items})
    except ValidationError as e:
        raise llm.output_invalid(call, "schema", pydantic_errors(e)) from e
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)]) from e
    assert call.recipe is not None
    return MainClaimsRun(call=call.id, recipe=call.recipe, model=call.model, model_used=call.model_used, found_at=now(),
                         seen={t.id: _digest(t) for t in targets}, claims=material.claims(answer))


def keep(pkg: Package, run: MainClaimsRun, *, cancel: Event | None = None) -> MainClaims:
    """Save a search's answer in place of the last one."""
    with pkg.locked():
        if cancel is not None and cancel.is_set():
            raise conflict("llm_call_cancelled", "The LLM call was cancelled.", {"call": run.call})
        with history.actor_context("model", llm_call_id=run.call):
            _save(pkg, _load(pkg).model_copy(update={"run": run}))
    return load(pkg)


# ---------- a person's decisions ----------


def _content(pkg: Package, targets: list[Target], quotes: Sequence[Ref], direct: Sequence[str], context: Sequence[str], not_extracted: Sequence[Ref]) -> dict:
    passages, by_id = Passages(pkg), {t.id: t for t in targets}
    if not quotes:
        raise invalid("request_invalid", "A claim needs at least one sentence of the paper.")
    if wrong := [r.id for r in quotes if ref_kind(r.id) != "sentence"]:
        raise invalid("request_invalid", f"Quote sentences, not {', '.join(wrong)}.")
    if missing := [f"{r.extraction}#{r.id}" for r in [*quotes, *not_extracted] if not passages.text(r)]:
        raise not_found("passage", ", ".join(missing))

    def estimates(keys: Sequence[str]) -> list[EstimateRef]:
        out = []
        for k in keys:
            e = parse_key(k)
            t = by_id.get(e.target) if e else None
            if e is None or t is None or (e.row is not None and (t.type != "table" or (e.row, e.col) not in value_cells(t.expected))):
                raise not_found("estimate", k)
            out.append(e)
        return _unique(out)

    named = estimates(direct)
    if tables := [e.key for e in named if e.row is None and by_id[e.target].type == "table"]:
        raise invalid("request_invalid", f"Name the cell of the table that supports the claim, such as {tables[0]}[1,2].")
    unique = {(r.extraction, r.id): r for r in quotes}.values()
    return {"quotes": [ClaimQuote(extraction=r.extraction, id=r.id, sha256=_sha256(passages.text(r))) for r in unique], "direct": named,
            "context": [e for e in estimates(context) if e not in named], "not_extracted": list({(r.extraction, r.id): r for r in not_extracted}.values())}


def _next(prefix: str, ids: Iterable[str]) -> str:
    return f"{prefix}{max((int(i[1:]) for i in ids), default=0) + 1}"


def add(pkg: Package, quotes: Sequence[Ref], direct: Sequence[str] = (), context: Sequence[str] = (), not_extracted: Sequence[Ref] = ()) -> MainClaims:
    """Add a claim by hand. Estimates are named by key: T001, or T006[3,1] for a table cell."""
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
        claim = PersonClaim(id=_next("P", (p.id for p in f.person)), beside=f.run and f.run.call, **_content(pkg, targets, quotes, direct, context, not_extracted))
        f = f.model_copy(update={"person": [*f.person, claim]})
        _save(pkg, f)
        return _view(pkg, f, targets)


def correct(pkg: Package, id: str, quotes: Sequence[Ref], direct: Sequence[str] = (), context: Sequence[str] = (), not_extracted: Sequence[Ref] = ()) -> MainClaims:
    """Replace a claim's sentences and links. The model's version is kept to go back to."""
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
        content = _content(pkg, targets, quotes, direct, context, not_extracted)
        person = list(f.person)
        if (n := next((n for n, p in enumerate(person) if p.id == id), None)) is not None:
            person[n] = person[n].model_copy(update=content)
        else:
            person.append(PersonClaim(id=_next("P", (p.id for p in person)), replaces=_model_claim(f, id), **content))
        f = f.model_copy(update={"person": person})
        _save(pkg, f)
        return _view(pkg, f, targets)


def _model_claim(f: MainClaimsFile, id: str) -> ClaimContent:
    found = dict(_found(f)[0])
    if id not in found:
        raise not_found("claim", id)
    return found[id]


def remove(pkg: Package, id: str) -> MainClaims:
    """Say that this isn't a main claim. One that was added by hand is deleted; one of the model's can be restored."""
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
        mine = next((p for p in f.person if p.id == id), None)
        theirs = mine.replaces if mine else _model_claim(f, id)
        removed = list(f.removed)
        if theirs is not None:
            removed.append(RemovedClaim(id=_next("R", (r.id for r in removed)), **{k: getattr(theirs, k) for k in ClaimContent.model_fields}))
        f = f.model_copy(update={"person": [p for p in f.person if p.id != id], "removed": removed})
        _save(pkg, f)
        return _view(pkg, f, targets)


def restore(pkg: Package, id: str) -> MainClaims:
    """Undo a correction or a removal: what the last search found counts again."""
    with pkg.locked():
        f, targets = _load(pkg), _targets(pkg)
        if not any(p.id == id and p.replaces for p in f.person) and not any(r.id == id for r in f.removed):
            raise not_found("corrected or removed claim", id)
        f = f.model_copy(update={"person": [p for p in f.person if p.id != id], "removed": [r for r in f.removed if r.id != id]})
        _save(pkg, f)
        return _view(pkg, f, targets)
