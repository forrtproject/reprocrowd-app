"""Targets and actions, and the generic structure that keeps LLM extractions apart from user changes.

A curated file (targets.json, actions.json) holds
- ``manual``: items added by hand (edited in place, deletable), and
- ``llm_runs``: one entry per LLM call with the call's metadata and its extractions. Each extraction keeps
  the LLM's version (``base``); user changes go into ``edit`` and ``disabled``, so they can be restored.
- ``last_item`` / ``last_run``: the highest item and run numbers ever issued, so the ids of deleted items and runs
  are never handed out again (stopgap until ids are content-based, see issue #65).

targets.json also holds ``bundles`` (with ``last_bundle``): the findings that related targets belong to (issue #288).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Annotated, Any, Generic, Literal, TypeVar

from ..cycles import find_cycle
from ..numbers import normalize_number

from pydantic import ConfigDict, Field, StrictInt, StringConstraints, field_validator, model_validator

from .common import LlmCall, Model
from .document import ref_kind

# ---------- references into extractions ----------


class Ref(Model):
    """Points at one sentence, figure or table of an extraction."""

    extraction: str = Field(description="resource name of the extraction, e.g. ex-grobid")
    id: str = Field(description="sentence (sec3.p2.s1, fig1.s1), figure (fig1) or table (tab1) id in that extraction")

    @field_validator("id")
    @classmethod
    def _kind(cls, v: str) -> str:
        if ref_kind(v) is None:
            raise ValueError(f"{v!r} is not a sentence, figure or table id")
        return v


class Referenced(Model):
    """Something that must say where in the paper it comes from, or explicitly that it doesn't."""

    refs: list[Ref] = Field(default_factory=list)
    unreferenced: bool = Field(default=False, description="set to allow an empty refs list; then note is required")
    note: str | None = None

    @model_validator(mode="after")
    def _refs_or_note(self):
        if self.unreferenced:
            if self.refs:
                raise ValueError("unreferenced items must not have refs")
            if not (self.note or "").strip():
                raise ValueError("unreferenced items need a note explaining where they come from")
        elif not self.refs:
            raise ValueError("refs is empty; reference the text, or set unreferenced with a note")
        return self


# ---------- targets ----------

# A JSON boolean must not turn into 0 or 1, including in the first pass over LLM output.
#: NaN and infinities are refused: they are not JSON, and no comparison can match them.
TargetValue = Annotated[float, Field(strict=True, allow_inf_nan=False)] | StrictInt | str | list[list[str]] | None
TargetType = Literal["number", "categorical", "table", "figure"]
Comparator = Literal["=", "<", "<=", ">", ">=", "~"]
#: The answers a categorical claim chooses among: short, mutually exclusive, the paper's own among them.
Options = Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]], Field(min_length=2, max_length=8)]


def answer_key(text: str) -> str:
    """How categorical answers are compared: ignoring case and runs of whitespace, as the comparison does."""
    return " ".join(str(text).lower().split())


BUNDLE_ID = r"^B\d{3,}$"


class TargetFields(Referenced):
    """A reported result the reproduction must recompute (target without id)."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"properties": {"type": {"const": "number"}}},
        "else": {"properties": {k: {"type": "null"} for k in ("printed", "comparator", "decimals", "role")}},
        "dependentSchemas": {"role": {"anyOf": [{"properties": {"role": {"type": "null"}}},
                                                {"properties": {"bundle": {"type": "string"}}, "required": ["bundle"]}]}},
    })

    type: TargetType
    printed: str | None = Field(default=None, pattern=r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$",
                                description="exact numeric token, without unit or comparator; preserves printed precision")

    @model_validator(mode="before")
    @classmethod
    def _normalize_number(cls, data):
        return normalize_number(data) if isinstance(data, dict) else data

    description: str = Field(min_length=1, description="self-contained: variable, model/test, subgroup")
    expected: TargetValue = Field(default=None, description="number for number, string for categorical, rows of cell strings for table, null for figure")
    comparator: Comparator | None = Field(default=None, description='for numbers: how the paper states it ("p < .001" -> "<"); null means "="')
    decimals: int | None = Field(default=None, ge=0, description="decimals as printed")
    unit: str | None = None
    external_id: str | None = Field(default=None, min_length=1, description="id of this result in the source it was imported from (namespace:id)")
    options: Options | None = Field(default=None, description=(
        "categorical only: every answer the claim chooses among (2–8 short, mutually exclusive strings), the paper's own (expected) "
        "among them. Track A's assistant sees them, sorted, instead of the answer, and labels its findings with them"))

    bundle: str | None = Field(default=None, pattern=BUNDLE_ID, description="the bundle it belongs to; null: it stands on its own")
    role: str | None = Field(default=None, min_length=1, description=(
        "numbers in a bundle only: what the number is in the finding, e.g. point, interval_lower, interval_upper, se, sd, statistic, df, "
        "p_value (free text: no fixed list yet)"))

    @field_validator("options", mode="before")
    @classmethod
    def _no_empty_options(cls, v):
        return None if v == [] else v

    @model_validator(mode="after")
    def _expected_matches_type(self):
        e, t = self.expected, self.type
        if t == "number" and (not isinstance(e, (int, float)) or isinstance(e, bool)):
            raise ValueError("a number target needs a numeric expected value")
        if t == "categorical" and not isinstance(e, str):
            raise ValueError("a categorical target needs a string expected value")
        if t == "table" and not (isinstance(e, list) and all(isinstance(r, list) for r in e)):
            raise ValueError("a table target needs expected as a list of rows")
        if t == "figure" and e is not None:
            raise ValueError("a figure target has no expected value")
        if t != "number" and (self.comparator or self.decimals is not None):
            raise ValueError("comparator and decimals only apply to number targets")
        if self.role is not None and (t != "number" or self.bundle is None):
            raise ValueError("role only applies to number targets in a bundle")
        if self.options is not None:
            keys = [answer_key(o) for o in self.options]
            if t != "categorical":
                raise ValueError("options only apply to categorical targets")
            if len(set(keys)) != len(keys):
                raise ValueError("options must differ (ignoring case and spacing)")
            if answer_key(e) not in keys:
                raise ValueError("expected must be one of the options")
        return self


class Target(TargetFields):
    id: str = Field(pattern=r"^T\d{3,}$")


class TargetBundle(Model):
    """A finding that several targets report parts of, such as an estimate with its interval and test. Bundles can be nested: a
    comparison above its group summaries, a model above its coefficients. ``kind`` and ``measure`` are free text: there is no
    fixed list yet."""

    id: str = Field(pattern=BUNDLE_ID)
    parent: str | None = Field(default=None, pattern=BUNDLE_ID, description="the enclosing bundle; null at the top level")
    kind: str | None = Field(default=None, min_length=1, description="the kind of finding, e.g. descriptive, comparison, association, model, coefficient")
    description: str = Field(min_length=1, description="what is estimated or tested")
    measure: str | None = Field(default=None, min_length=1, description="what the estimate is, e.g. mean, mean difference, odds ratio, regression coefficient")
    method: str | None = Field(default=None, min_length=1, description="the test or estimator, if the paper states it")
    refs: list[Ref] = Field(default_factory=list)
    run: str | None = Field(default=None, pattern=r"^run\d+$", description="the LLM run that created it, which may have been deleted since; null: made by hand")


def with_ancestors(bundles: Iterable[TargetBundle], ids: Iterable[str]) -> list[TargetBundle]:
    """The bundles with these ids and every bundle that encloses one, in their order."""
    bundles = list(bundles)
    parent = {b.id: b.parent for b in bundles}
    keep: set[str] = set()
    for i in ids:
        at: str | None = i
        while at is not None and at not in keep:
            keep.add(at)
            at = parent.get(at)
    return [b for b in bundles if b.id in keep]


def bundle_errors(bundles: Sequence[TargetBundle], targets: Iterable[Target] = ()) -> list[str]:
    """What doesn't fit together among bundles, and between them and the targets in them. Refs need the package (curation.py)."""
    ids = [b.id for b in bundles]
    known = set(ids)
    errors = [f"{i}: more than one bundle has this id" for i in sorted(known) if ids.count(i) > 1]
    errors += [f"{b.id}: parent: no bundle {b.parent!r}" for b in bundles if b.parent is not None and b.parent not in known]
    if cycle := find_cycle({b.id: [b.parent] if b.parent else [] for b in bundles}):
        errors.append(f"bundles: cycle {' → '.join(cycle)}")
    return errors + [f"{t.id}: bundle: no bundle {t.bundle!r}" for t in targets if t.bundle is not None and t.bundle not in known]


# ---------- actions (the former analysis-plan steps) ----------


class ActionFields(Referenced):
    """One methods unit of the analysis described in the paper (action without id): what it does, the passages it implements,
    the inputs it reads and the targets it computes. The order of the steps and what each one uses from another are the
    workflow code's (_targets.R, Snakefile), not the action's."""

    kind: Literal["transform", "analysis"]
    summary: str = Field(min_length=1, description="imperative description, specific enough to code")
    inputs: list[str] = Field(default_factory=list, description="input resource names (in-…) used directly")
    produces: list[str] = Field(default_factory=list, description="ids of targets this action computes")


class Action(ActionFields):
    id: str = Field(pattern=r"^A\d{2,}$")


# ---------- generic curated collection ----------

T = TypeVar("T", Target, Action)


class LlmEntry(Model, Generic[T]):
    base: T = Field(description="the item as extracted from the LLM output (never changed)")
    edit: dict[str, Any] | None = Field(default=None, description="user changes: fields of the item that override base")
    disabled: bool = False
    disabled_reason: str | None = Field(default=None, max_length=500, description="why the entry was left out (optional; cleared when it is used again)")


class Rejected(Model):
    item: Any = Field(description="the LLM's item as returned")
    errors: list[str]


class LlmRun(Model, Generic[T]):
    id: str = Field(pattern=r"^run\d+$")
    disabled: bool = Field(default=False, description="true: none of the run's entries are effective")
    disabled_reason: str | None = Field(default=None, max_length=500, description="why the whole run was left out (optional; cleared when it is used again)")
    request: dict[str, Any] = Field(description="what was asked: extraction, scope and shown (what the prompt showed of the document: passages, the ids that could be cited; sha256 and characters of that text; table_cells, false when tables had their caption only; selected_by, whole_document, request, or in the automated workflow selection (a model chose, see the selection key: its call and what it left out why), fallback (that failed, so everything was shown) or follow_up (what had been left out but prints numbers); chunk, its number and of how many, when the text was read in chunks)")
    call: LlmCall
    entries: list[LlmEntry[T]]
    rejected: list[Rejected] = Field(default_factory=list, description="items of the output that failed validation")


class TargetsFile(Model):
    """targets.json"""

    schema_version: Literal["1.3"] = "1.3"
    kind: Literal["targets"] = "targets"
    manual: list[Target] = Field(default_factory=list)
    llm_runs: list[LlmRun[Target]] = Field(default_factory=list)
    last_item: int = Field(0, ge=0, description="highest item number ever issued; ids of deleted items are not reused")
    last_run: int = Field(0, ge=0, description="highest run number ever issued; numbers of deleted runs are not reused")
    bundles: list[TargetBundle] = Field(default_factory=list, description="the findings that targets belong to")
    last_bundle: int = Field(0, ge=0, description="highest bundle number ever issued; ids of deleted bundles are not reused")

    @model_validator(mode="after")
    def _unique_ids(self):
        seen: set[str] = set()
        for item in self.manual:
            if item.id in seen:
                raise ValueError(f"duplicate target id: {item.id}")
            seen.add(item.id)
        for run in self.llm_runs:
            for entry in run.entries:
                if entry.base.id in seen:
                    raise ValueError(f"duplicate target id: {entry.base.id}")
                if isinstance(entry.edit, dict) and entry.edit.get("id") not in (None, entry.base.id):
                    raise ValueError(f"target edit id {entry.edit.get('id')} does not match base id {entry.base.id}")
                seen.add(entry.base.id)
        return self


class ActionsFile(Model):
    """actions.json"""

    schema_version: Literal["1.4"] = "1.4"
    kind: Literal["actions"] = "actions"
    manual: list[Action] = Field(default_factory=list)
    llm_runs: list[LlmRun[Action]] = Field(default_factory=list)
    last_item: int = Field(0, ge=0, description="highest item number ever issued; ids of deleted items are not reused")
    last_run: int = Field(0, ge=0, description="highest run number ever issued; numbers of deleted runs are not reused")

    @model_validator(mode="after")
    def _unique_ids(self):
        seen: set[str] = set()
        for item in self.manual:
            if item.id in seen:
                raise ValueError(f"duplicate action id: {item.id}")
            seen.add(item.id)
        for run in self.llm_runs:
            for entry in run.entries:
                if entry.base.id in seen:
                    raise ValueError(f"duplicate action id: {entry.base.id}")
                if isinstance(entry.edit, dict) and entry.edit.get("id") not in (None, entry.base.id):
                    raise ValueError(f"action edit id {entry.edit.get('id')} does not match base id {entry.base.id}")
                seen.add(entry.base.id)
        return self


# ---------- what the LLM is asked to return ----------


class _LlmItem(Model):
    model_config = ConfigDict(extra="ignore")  # tolerate extra keys from the model


class TargetLlmItem(_LlmItem):
    type: TargetType
    description: str
    expected: TargetValue = None
    comparator: Comparator | None = None
    decimals: int | None = None
    unit: str | None = None
    external_id: str | None = Field(default=None, min_length=1, description="leave null unless the document itself labels its results with ids")
    options: list[str] | None = Field(default=None, description="categorical only: every answer the claim chooses among, the expected one verbatim among them")
    refs: list[str] = Field(min_length=1, description="ids in brackets the result comes from")


class TargetLlmOutput(_LlmItem):
    """Output format of the target-extraction prompt."""

    targets: list[TargetLlmItem]


# The nested answer format (recipe targets/coastal-island): findings as bundles holding their numbers, tables and figures apart.

BundleKind = Literal["descriptive", "frequency", "comparison", "association", "model", "coefficient", "other"]
NumberRole = Literal["point", "interval_lower", "interval_upper", "se", "sd", "min", "max", "n", "count", "percent", "statistic", "df",
                     "p_value", "other"]


class BundleLlmItem(_LlmItem):
    """A finding in a nested answer, without what is in it."""

    key: str = Field(min_length=1, description="B1, B2, … in order; used by parent and by the bundle of tables and figures")
    parent: str | None = Field(default=None, description="key of the enclosing bundle; null at the top level")
    kind: BundleKind
    description: str = Field(min_length=1, description="what is estimated or tested, of which variable, in which group, sample or model")
    measure: str | None = Field(default=None, description="what the point value is: mean, proportion, mean difference, odds ratio, regression coefficient, …")
    method: str | None = Field(default=None, description="the test or estimator if the paper states it, e.g. paired t-test; otherwise null")
    refs: list[str] = Field(min_length=1, description="ids in brackets the finding comes from")


class NumberLlmItem(_LlmItem):
    role: NumberRole
    label: str | None = Field(default=None, description="only if needed: the statistic (t, F, chi2, z), the interval (95% CI, IQR), or what tells "
                                                        "it apart from the bundle's other numbers with the same role")
    expected: TargetValue = None
    comparator: Comparator | None = None
    decimals: int | None = None
    unit: str | None = None
    refs: list[str] = Field(default_factory=list, description="ids in brackets, only if other than the bundle's")


class FindingLlmItem(_LlmItem):
    expected: str
    options: list[str] | None = Field(default=None, description="every answer the claim chooses among, the expected one verbatim among them")
    refs: list[str] = Field(default_factory=list, description="ids in brackets, only if other than the bundle's")


class NestedBundleLlmItem(BundleLlmItem):
    numbers: list[NumberLlmItem] = Field(default_factory=list, description="the printed numbers of this finding; empty for a bundle that only groups others")
    findings: list[FindingLlmItem] = Field(default_factory=list, description="checkable qualitative findings about it")


class TableLlmItem(_LlmItem):
    description: str
    expected: list[list[str]] = Field(description="the rows of cell strings as printed, header row(s) included")
    refs: list[str] = Field(min_length=1)
    bundle: str | None = Field(default=None, description="key of the finding it belongs to; null if it stands on its own")


class FigureLlmItem(_LlmItem):
    description: str
    refs: list[str] = Field(min_length=1)
    bundle: str | None = Field(default=None, description="key of the finding it belongs to; null if it stands on its own")


class TargetNestedLlmOutput(_LlmItem):
    """Output format of the nested target-extraction prompt."""

    bundles: list[NestedBundleLlmItem]
    tables: list[TableLlmItem] = Field(default_factory=list)
    figures: list[FigureLlmItem] = Field(default_factory=list)


# The nested answer format without table rows (recipe targets/inland-slate-thistle).

class TableRefLlmItem(_LlmItem):
    description: str
    refs: list[str] = Field(min_length=1, description="the id of the table, whose rows are filled in from the document")
    bundle: str | None = Field(default=None, description="key of the finding it belongs to; null if it stands on its own")


class TargetNestedCompactLlmOutput(_LlmItem):
    """Output format of the nested target-extraction prompt that leaves table rows out."""

    bundles: list[NestedBundleLlmItem]
    tables: list[TableRefLlmItem] = Field(default_factory=list)
    figures: list[FigureLlmItem] = Field(default_factory=list)


class BundledTargetLlmItem(TargetLlmItem):
    """A target read from a nested answer: an item of the flat format, and where it sits. Not a format a model is asked for."""

    bundle: str | None = Field(default=None, description="key of its bundle in the answer")
    role: NumberRole | None = None

    @model_validator(mode="after")
    def _number_has_role(self):
        if self.type == "number" and self.bundle is not None and self.role is None:
            raise ValueError("a number in a bundle needs a role")
        return self


class ActionLlmItem(_LlmItem):
    key: str = Field(description="A1, A2, … in order; used by depends_on")
    kind: Literal["transform", "analysis"]
    summary: str
    refs: list[str] = Field(min_length=1)
    inputs: list[str] = Field(default_factory=list, description="input names (in-…) used directly")
    depends_on: list[str] = Field(default_factory=list, description="keys of earlier actions")
    produces: list[str] = Field(default_factory=list, description="target ids computed by this action")


class ActionLlmOutput(_LlmItem):
    """Output format of the action-extraction prompt."""

    actions: list[ActionLlmItem]


# Also the shape every action recipe's items are read as (recipes.extract.ITEMS): extra keys are ignored, so the key and depends_on
# of an older recipe's answer are dropped. Its docstring and descriptions are part of the prompt.
class ActionFlatLlmItem(_LlmItem):
    """One methods unit: what it does, the passages it implements, what it reads and which targets it computes. The order of the
    steps and what each one uses from another are left to the analysis workflow code."""

    kind: Literal["transform", "analysis"]
    summary: str
    refs: list[str] = Field(min_length=1)
    inputs: list[str] = Field(default_factory=list, description="input names (in-…) used directly")
    produces: list[str] = Field(default_factory=list, description="target ids computed by this action")


class ActionFlatLlmOutput(_LlmItem):
    """Output format of the flat action-extraction prompt."""

    actions: list[ActionFlatLlmItem]


class LeftOutPassage(_LlmItem):
    id: str = Field(description="a section (sec2: with everything in it, its subsections too), a paragraph (sec2.p3), a figure (fig1) or a table (tab1)")
    reason: str = Field(description="why this extraction doesn't need it, in a few words")


class PassageSelectionLlmOutput(_LlmItem):
    """Output format of the prompt that selects what each extraction reads."""

    targets: list[LeftOutPassage] = Field(description="what the extraction of targets (reported results) doesn't need")
    actions: list[LeftOutPassage] = Field(description="what the extraction of actions (analysis steps) doesn't need")
