"""Extractions: full texts converted into the common document schema, by a format parser or by the
reconcile LLM call. Both paths end in build_document() + validation before anything is written."""
from __future__ import annotations

import contextvars
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field

from pydantic import ValidationError

from . import formats, llm
from . import jobs
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .formats.builder import build_document
from .fulltexts import get as get_fulltext
from . import history
from .package import Package, dump_json, slug
from .schemas import json_schema
from .schemas.document import Document, DocumentDraft, DocumentSource, ref_kind
from .schemas.manifest import RESOURCE_NAME, ExtractionMeta, Resource
from .schemas.common import now


FROZEN = (("results_schema.json", "results"), ("analysis_plan.json", "steps"))


def _cited(item: dict) -> set:
    refs = item.get("refs")
    return {r.get("extraction") for r in refs if isinstance(r, dict)} if isinstance(refs, list) else set()


def _frozen_cites(pkg: Package, rel: str, key: str) -> list[tuple[str, set]]:
    """Each frozen item with the extractions it cites: the targets or plan steps, and in results_schema.json the bundles, the
    left-out targets and the extraction runs its selection records (the report names them). Raises if the file can't be read."""
    data = pkg.read_json(rel)
    items = data[key]
    if not isinstance(items, list):
        raise TypeError(key)
    out = [(f"{rel}:{i.get('id')}", _cited(i)) for i in items if isinstance(i, dict)]
    bundles = data.get("bundles", [])
    if not isinstance(bundles, list):
        raise TypeError("bundles")
    out += [(f"{rel}:{b.get('id')}", _cited(b)) for b in bundles if isinstance(b, dict)]
    selection = data.get("selection") if rel == "results_schema.json" else None
    if selection is not None:
        left_out, runs = (selection.get("left_out", []), selection.get("extraction_runs", [])) if isinstance(selection, dict) else (None, None)
        if not isinstance(left_out, list) or not isinstance(runs, list):
            raise TypeError("selection")
        out += [(f"{rel}:selection:{i.get('id')}", _cited(i)) for i in left_out if isinstance(i, dict)]
        out += [(f"{rel}:selection:{r.get('run')}", {r.get("extraction")}) for r in runs if isinstance(r, dict)]
    return out


def users(pkg: Package, name: str) -> list[str]:
    """What cites passages of an extraction: curated targets and actions (left-out ones included), bundles, and the targets, left-out
    targets and extraction runs frozen in results_schema.json and the plan steps in analysis_plan.json, which can outlive a
    curated item. Also the main claims that a person added or corrected. Call under the package lock."""
    from . import main_claims  # avoid import cycle
    from .curation import CURATIONS, Curation  # avoid import cycle

    out = [i.id for kind in CURATIONS for i, _ in Curation(pkg, kind).effective(include_disabled=True)
           if any(ref.extraction == name for ref in i.refs)]
    # a model's item keeps the refs it was extracted with under a person's edit, and dropping the edit restores them
    out += [e.base.id for kind in CURATIONS for run in Curation(pkg, kind).load().llm_runs for e in run.entries
            if any(ref.extraction == name for ref in e.base.refs)]
    out += [b.id for b in Curation(pkg, "targets").load().bundles if any(ref.extraction == name for ref in b.refs)]
    out += main_claims.citing(pkg, name)
    for rel, key in FROZEN:
        if not pkg.path(rel).is_file():
            continue
        try:
            cites = _frozen_cites(pkg, rel, key)
        except (OSError, ValueError, KeyError, TypeError):
            out.append(f"{rel} (unreadable)")  # it may cite the extraction: refuse until it is fixed or frozen again
            continue
        out += [label for label, names in cites if name in names]
    return list(dict.fromkeys(out))


def replaced_after_freezing(pkg: Package) -> list[str]:
    """Cited extractions written after the targets or the plan that cite them were frozen: their passage ids may now point at
    other text. Packages from before extractions were protected (#172) can be in this state; they can't be shared."""
    m = pkg.load()
    order = {r.name: i for i, r in enumerate(m.resources)}  # Package.put moves a rewritten resource to the end
    out: list[str] = []
    for rel, key in FROZEN:
        frozen = next((r for r in m.resources if r.path == rel), None)
        if frozen is None or not pkg.path(rel).is_file():
            continue
        try:
            cited = set().union(*(names for _, names in _frozen_cites(pkg, rel, key)))
        except (OSError, ValueError, KeyError, TypeError):  # unreadable: package validation reports it when archiving
            continue
        out += [n for n in sorted(c for c in cited if isinstance(c, str))
                if (r := m.get(n)) is not None and r.reprocrowd.kind == "extraction"
                and (r.reprocrowd.added_at, order[r.name]) > (frozen.reprocrowd.added_at, order[frozen.name])]  # times have whole seconds
    return list(dict.fromkeys(out))


def refuse_replaced_extractions(pkg: Package) -> None:
    """Archiving and sharing refuse a package whose frozen citations may point at other text."""
    if moved := replaced_after_freezing(pkg):
        raise conflict("extraction_replaced", f"{', '.join(moved)} changed after the targets or the plan citing it were frozen, so "
                       "their citations may point at other text. Check the citations, then recreate the script (Track B) or the "
                       "package", {"extractions": moved})


def _store(pkg: Package, name: str, doc: Document, meta: ExtractionMeta, replace: bool) -> Resource:
    with pkg.edit() as m:
        jobs.ensure_idle(pkg)
        existing = m.get(name)
        if existing and not replace:
            raise conflict("extraction_exists", f"extraction {name} exists; replace it explicitly (PUT)")
        if existing and existing.reprocrowd.kind != "extraction":
            raise conflict("name_taken", f"{name} is not an extraction")
        # Refs are passage ids: replacing the text under them would move every citation to other words. Checked here, under
        # the same lock as the write, so a reference added while a reconcile call ran counts too. The same text is no change.
        same = existing is not None and (p := pkg.path(existing.path)).is_file() and p.read_bytes() == dump_json(doc)
        if same:
            return existing  # nothing changes, not even when it was written (see replaced_after_freezing)
        if existing and (used := users(pkg, name)):
            raise conflict("in_use", f"{name} is cited by {', '.join(used[:20])}; its text can't be replaced. Create a new extraction "
                           "instead, or remove the references first", {"used_by": used})
        rel = existing.path if existing else pkg.free_path(f"extractions/{name}.json")
        return pkg.write_json(m, name, rel, doc, schema="document", meta=meta)


_REUSE_PARSE: contextvars.ContextVar[dict[tuple[str, str], Document] | None] = contextvars.ContextVar("_REUSE_PARSE", default=None)


@contextmanager
def reuse_parsed(cache: dict[tuple[str, str], Document]):
    """Share parsed Documents by (fulltext sha256, format) across sibling packages within one paper operation."""
    token = _REUSE_PARSE.set(cache)
    try:
        yield cache
    finally:
        _REUSE_PARSE.reset(token)


def _check_name(name: str | None) -> None:
    if name is not None and not re.fullmatch(RESOURCE_NAME, name):
        raise invalid("request_invalid", f"invalid extraction resource name: {name!r}")


def parse(pkg: Package, fulltext: str, name: str | None = None, replace: bool = False) -> Resource:
    _check_name(name)
    with pkg.locked():
        jobs.ensure_idle(pkg)
        ft = get_fulltext(pkg, fulltext)
    fmt = formats.BY_NAME[ft.reprocrowd.flavor]
    if fmt.parse is None:
        raise invalid("not_parseable", f"{fmt.description} files can't be parsed into the document schema; use reconcile")
    cache = _REUSE_PARSE.get()
    key = (ft.hash, fmt.name)
    cached = cache.get(key) if cache is not None else None
    if cached is not None:
        doc = cached.model_copy(update={"source": cached.source.model_copy(update={"fulltexts": [ft.name]})})
    else:
        try:
            draft = fmt.parse(pkg.path(ft.path))
            doc = build_document(draft, DocumentSource(method="parse", format=fmt.name, fulltexts=[ft.name]))
        except ValidationError as e:
            raise invalid("parse_failed", f"{ft.name} did not convert into a valid document", {"errors": pydantic_errors(e)})
        except Exception as e:  # parser bug or unexpected structure: report, don't 500
            raise invalid("parse_failed", f"{ft.name} could not be parsed: {e}")
        if cache is not None:
            cache[key] = doc
    name = name or "ex-" + slug(ft.name.removeprefix("ft-"))
    meta = ExtractionMeta(added_at=now(), method="parse", fulltexts=[ft.name])
    return _store(pkg, name, doc, meta, replace)


RECONCILE_SCHEMA = "document-draft"


def reconcile_prompt(pkg: Package, sources: list[str], *, prompt: str | None, instructions: str) -> tuple[list[Resource], str]:
    """The full texts and the full prompt of a reconcile call; nothing is written."""
    if not sources:
        raise ApiError(400, "no_sources", "list at least one full text")
    fts = [get_fulltext(pkg, s) for s in sources]
    files = "\n".join(f"- {r.path} ({formats.BY_NAME[r.reprocrowd.flavor].description})" for r in fts)
    values = {
        "files": files,
        "schema": json.dumps(json_schema(RECONCILE_SCHEMA), indent=1),
        "instructions": f"\nAdditional instructions:\n{instructions.strip()}\n" if instructions.strip() else "",
    }
    return fts, llm.render(prompt if prompt is not None else llm.load_prompt("reconcile"), values, required=("files", "schema"))


def reconcile(pkg: Package, sources: list[str], *, prompt: str | None, instructions: str, profile: str | None,
              name: str | None = None, replace: bool = False, model: str | None = None) -> Resource:
    _check_name(name)
    fts, text = reconcile_prompt(pkg, sources, prompt=prompt, instructions=instructions)
    with pkg.locked():  # refuse before paying for the call; _store checks again under the lock of the write
        jobs.ensure_idle(pkg)
        if name is not None:
            existing = pkg.load().get(name)
            if existing and not replace:
                raise conflict("extraction_exists", f"extraction {name} exists; replace it explicitly (PUT)")
            if existing and existing.reprocrowd.kind != "extraction":
                raise conflict("name_taken", f"{name} is not an extraction")
            if existing and (used := users(pkg, name)):
                raise conflict("in_use", f"{name} is cited by {', '.join(used[:20])}; its text can't be replaced. Create a new "
                               "extraction instead, or remove the references first", {"used_by": used})
    call = llm.run(pkg, "reconcile", text, profile_name=profile, template="custom" if prompt is not None else "default",
                   instructions=instructions, read_files=True, schema=RECONCILE_SCHEMA, model=model)
    # From here on the call succeeded; anything wrong is the output's fault (llm_output_invalid).
    try:
        raw = llm.output_json(call)
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)])
    try:
        draft = DocumentDraft.model_validate(raw)
        doc = build_document(draft, DocumentSource(method="reconcile", fulltexts=[r.name for r in fts], llm_call=call.id))
    except ValidationError as e:
        raise llm.output_invalid(call, "schema", pydantic_errors(e))
    meta = ExtractionMeta(added_at=now(), method="reconcile", fulltexts=[r.name for r in fts], llm_call=call.id)
    with history.actor_context("model", llm_call_id=call.id):
        return _store(pkg, name or Package.free_name(pkg.load(), "ex-reconciled"), doc, meta, replace)


def get(pkg: Package, name: str) -> tuple[Resource, Document]:
    r = pkg.load().get(name)
    if r is None or r.reprocrowd.kind != "extraction":
        raise not_found("extraction", name)
    return r, Document.model_validate(pkg.read_json(r.path))


def item_text(item: object) -> str:
    """Text of an indexed item: a sentence's text, or a figure's or table's label and caption."""
    if item is None:
        return ""
    text = getattr(item, "text", None)
    return text if text is not None else f"{item.label}: " + " ".join(s.text for s in item.caption)


class Passages:
    """The sentences, figures and tables that refs point at. Each extraction is loaded and indexed at most once,
    so resolving a ref is a dict lookup."""

    def __init__(self, pkg: Package, docs: dict[str, Document | None] | None = None):
        self.pkg = pkg
        self._docs: dict[str, Document | None] = dict(docs or {})
        self._index: dict[str, dict[str, tuple[str, object]]] = {}
        self._previous: dict[str, dict[str, object]] = {}  # per extraction: a sentence's id -> the sentence before it

    def doc(self, name: str) -> Document | None:
        if name not in self._docs:
            r = self.pkg.load().get(name)
            self._docs[name] = get(self.pkg, name)[1] if r and r.reprocrowd.kind == "extraction" else None
        return self._docs[name]

    def index(self, name: str) -> dict[str, tuple[str, object]]:
        if name not in self._index:
            doc = self.doc(name)
            self._index[name] = doc.index() if doc else {}
        return self._index[name]

    def item(self, extraction: str, item_id: str) -> object | None:
        found = self.index(extraction).get(item_id)
        return found[1] if found else None

    def text(self, ref) -> str:
        """Text of a ref (anything with .extraction and .id); "" if it doesn't resolve."""
        return item_text(self.item(ref.extraction, ref.id))

    def previous_sentence(self, ref) -> str:
        """Document.index() inserts body sentences in reading order, then figures and tables with their captions."""
        if ref.extraction not in self._previous:
            before, previous = {}, None
            for item_id, (kind, item) in self.index(ref.extraction).items():
                if kind == "sentence" and previous is not None:
                    before[item_id] = previous
                previous = item if kind == "sentence" else None
            self._previous[ref.extraction] = before
        found = self._previous[ref.extraction].get(ref.id)
        return item_text(found) if found is not None else ""


def delete(pkg: Package, name: str) -> None:
    with pkg.edit() as m:
        jobs.ensure_idle(pkg)
        r = m.get(name)  # the manifest alone: a missing or broken file can still be removed
        if r is None or r.reprocrowd.kind != "extraction":
            raise not_found("extraction", name)
        if used := users(pkg, name):
            raise conflict("in_use", f"{name} is referenced by {', '.join(used[:20])}", {"used_by": used})
        pkg.remove(m, name)


# ---------- listings (outline view and prompt material) ----------


@dataclass
class Scope:
    """Which part of a document to show: whole sections and/or single items (sentence, figure, table ids)."""

    sections: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)

    def empty(self) -> bool:
        return not self.sections and not self.items


def check_scope(doc: Document, scope: Scope) -> None:
    secs = {s.id for s in doc.sections}
    index = doc.index()
    bad = [s for s in scope.sections if s not in secs] + [i for i in scope.items if i not in index]
    if bad:
        raise invalid("unknown_ids", f"not in the extraction: {', '.join(bad[:20])}", {"ids": bad})


_MENTION = {"figure": r"\bFig(?:ure|s?\.)?\s*(\d+)", "table": r"\bTab(?:le|\.)?\s*(\d+)"}

_LEADING_NUM_RE = re.compile(r"^\s*(?:(?:section|sec\.?)\s+)?(?:(?:\d+(?:\.\d+)*|[ivxlcdm]+)\s*[\.\):\-–—]\s*)+", re.I)
_BACKMATTER_ATOM = (
    r"(?:"
    r"references?|bibliography|works\s+cited|literature\s+cited|"
    r"acknowledg(?:e)?ments?|"
    r"funding(?:\s+(?:information|statement|sources?|details?|declarations?))?|financial\s+support|sources?\s+of\s+funding|"
    r"authors?['’]?\s+contributions?|contributions?|"
    r"(?:declarations?\s+of\s+)?(?:potential\s+)?(?:conflicts?\s+of\s+interest|competing\s+(?:financial\s+)?interests?)|"
    r"declarations?|disclosures?|"
    r"ethics(?:\s+(?:statement|approval|declarations?|and\s+consent))?|ethical\s+(?:approval|considerations?|statement|standards?)|"
    r"(?:informed\s+)?consent(?:\s+(?:to\s+participate|for\s+publication|statement))?|"
    r"(?:data|code|materials?|data\s+and\s+(?:code|materials?)|code\s+and\s+data)\s+availability(?:\s+statement)?|"
    r"availability\s+of\s+(?:data|code|materials?|data\s+and\s+(?:code|materials?))|"
    r"open\s+(?:practices?|research|science)(?:\s+statement)?"
    r")"
)
_BACKMATTER_HEADING_RE = re.compile(
    rf"^{_BACKMATTER_ATOM}(?:\s*(?:and|&|/|;|,)\s*{_BACKMATTER_ATOM})*$",
    re.I,
)


def is_backmatter(title: str) -> bool:
    """True only for standalone bibliography and administrative backmatter headings (never substantive headings such as
    'Results: Conflict resolution by condition' or 'Reference group comparisons')."""
    cleaned = _LEADING_NUM_RE.sub("", title or "").strip(" \t\r\n:.-–—")
    cleaned = " ".join(cleaned.split())
    return bool(cleaned and _BACKMATTER_HEADING_RE.fullmatch(cleaned))


def backmatter_sections(doc: Document, *, keep_sections: set[str] | None = None) -> set[str]:
    """Section IDs of ``doc`` that are standalone backmatter headings, excluding ``keep_sections``.
    Returns an empty set if skipping them would leave no sections in the document."""
    keep = keep_sections or set()
    candidates = {sec.id for sec in doc.sections if sec.id not in keep and is_backmatter(sec.title)}
    return candidates if len(candidates) < len(doc.sections) else set()


def effective_scope(doc: Document, scope: Scope, *, exclude_backmatter: bool = False,
                    supplied: set[str] | None = None, keep_sections: set[str] | None = None) -> Scope:
    """The scope actually shown to a model by ``listing_with_ids``: unchanged unless ``scope`` was empty and
    ``exclude_backmatter`` omitted at least one backmatter section, in which case the kept sections (plus any shown
    floats outside those sections, such as unassigned or cross-referenced floats) are listed explicitly so coverage
    records reflect what the model saw."""
    if not scope.empty() or not exclude_backmatter:
        return scope
    skip_secs = backmatter_sections(doc, keep_sections=keep_sections)
    if not skip_secs:
        return scope
    if supplied is None:
        _, supplied = listing_with_ids(doc, scope, exclude_backmatter=True, keep_sections=keep_sections)
    kept_secs = [s.id for s in doc.sections if s.id not in skip_secs]
    kept_set = set(kept_secs)
    extra_items = [f.id for f in [*doc.figures, *doc.tables] if f.id in supplied and f.section not in kept_set]
    return Scope(sections=kept_secs, items=extra_items)


def float_number(label: str) -> str | None:
    """"Fig 3" / "Figure 3." / "Table 2" → "3" / "2"."""
    m = re.search(r"(\d+)", label)
    return m.group(1) if m else None


def mentions(text: str, kind: str | None) -> list[str]:
    """Numbers of the figures (or tables) a text mentions."""
    return re.findall(_MENTION.get(kind or "", r"(?!x)x"), text, re.I)


def listing(doc: Document, scope: Scope | None = None, with_tables: bool = True, *,
            exclude_backmatter: bool = False, keep_sections: set[str] | None = None) -> str:
    """Readable text with every referenceable id in brackets."""
    return listing_with_ids(doc, scope, with_tables, exclude_backmatter=exclude_backmatter, keep_sections=keep_sections)[0]


def listing_with_ids(doc: Document, scope: Scope | None = None, with_tables: bool = True, *,
                     exclude_backmatter: bool = False, keep_sections: set[str] | None = None) -> tuple[str, set[str]]:
    """The listing and the ids it shows: the passages a model given this text can cite, including the figures and
    tables added because the scoped text mentions them, and their captions. When ``exclude_backmatter`` is True and
    ``scope`` is empty, standalone administrative/reference sections (except ``keep_sections``) are omitted if other
    sections remain; any figure or table mentioned by the kept text is still retained."""
    scope = scope or Scope()
    want_sec = set(scope.sections)
    want = set(scope.items)
    whole = scope.empty()
    skip_secs = backmatter_sections(doc, keep_sections=keep_sections) if (whole and exclude_backmatter) else set()

    def in_scope(item_id: str) -> bool:
        if whole:
            return not skip_secs or doc.section_of(item_id) not in skip_secs
        return item_id in want or doc.section_of(item_id) in want_sec

    # Figures and tables the kept text mentions ("Fig 3", "Table 2") are shown too, even if assigned to a skipped section.
    mentioned: set[str] = set()
    if not whole or skip_secs:
        text = " ".join(s.text for sec in doc.sections for p in sec.paragraphs for s in p.sentences if in_scope(s.id))
        for f in [*doc.figures, *doc.tables]:
            if (n := float_number(f.label)) and any(n == m for m in mentions(text, ref_kind(f.id))):
                mentioned.add(f.id)

    def shown(item_id: str) -> bool:
        return in_scope(item_id) or item_id.split(".")[0] in mentioned

    lines: list[str] = [f"# {doc.title}"] if doc.title else []
    ids: set[str] = set()
    for sec in doc.sections:
        if sec.id in skip_secs:
            continue
        sents = [s for p in sec.paragraphs for s in p.sentences if shown(s.id)]
        if not sents and not (whole or sec.id in want_sec):
            continue
        lines.append(f"\n{'#' * min(sec.level + 1, 6)} [{sec.id}] {sec.title}")
        for p in sec.paragraphs:
            ps = [s for s in p.sentences if shown(s.id)]
            if ps:
                lines.append("\n" + "\n".join(f"[{s.id}] {s.text}" for s in ps))
                ids.update(s.id for s in ps)
    floats = [f for f in [*doc.figures, *doc.tables]
              if (whole and (f.section not in skip_secs or f.id in mentioned)) or (not whole and (shown(f.id) or any(shown(c.id) for c in f.caption)))]
    if floats:
        lines.append("\n## Figures and tables")
    for f in floats:
        caption = " ".join(f"[{c.id}] {c.text}" for c in f.caption)
        lines.append(f"\n[{f.id}] {f.label}{f' (in {f.section})' if f.section else ''}: {caption}")
        ids.add(f.id)
        ids.update(c.id for c in f.caption)
        if with_tables and ref_kind(f.id) == "table":
            lines.extend("\t".join(row) for row in f.rows)
    return "\n".join(lines).strip("\n") + "\n", ids  # not strip(): a table's last row may end in empty cells
