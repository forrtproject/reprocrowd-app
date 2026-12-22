"""Track A (``original_code``): what is needed to run the authors' own code unchanged and to look up the reported results
in its outputs.

- original_code.json: the source bundle, entrypoints, declarative extraction mappings and declared blockers
- repairs.json: proposed and approved patches to author code. Local only: it holds author source lines, so it is never a
  resource and never archived. REPRODUCTION-NOTES.txt discloses the approved patches without source lines
- attestations.json: a person's review of the overall verdict and individual figure comparisons
- verdict.json: the fail-closed verdict, written with the report
- DiscoveryReport: what a static scan of the inputs found (an API response; not stored)
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args

from pydantic import AliasChoices, ConfigDict, Discriminator, Field, RootModel, StrictBool, Tag, ValidationInfo, field_validator, model_validator

from ..numbers import parse_printed
from .common import Model
from .manifest import CONTROL_CHARS, unsafe_parts

SHA256 = r"^sha256:[0-9a-f]{64}$"

#: A claim's provenance: what was run to compute it, from the run and patch records of its entrypoint and everything upstream.
#: ``approved_change``: a person approved a repair that may change the output (replacing a package that no longer exists, say);
#: it records a change to the code, not an error by its authors. ``translated``: an approved translation (ported script).
#: ``translated_with_approved_change``: both, for the same value. Technical adaptations alone are ``technical_adaptation``.
ProvenanceClass = Literal["unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change",
                          "reconstructed"]
BlockerCode = Literal[
    "no_author_code", "unsupported_language", "missing_runtime", "missing_dependency", "missing_input", "private_data",
    "license_restricted", "entrypoint_failed", "inaccessible_output", "isolation_unavailable", "rds_requires_sandbox",
    "unverified_extraction", "not_computed_by_code",
]
RunnerKind = Literal["r_script", "r_markdown", "python_script", "stata_do", "quarto", "jupyter"]

#: The file types each runner can start.
RUNNER_SUFFIXES: dict[str, tuple[str, ...]] = {
    "r_script": (".r",), "r_markdown": (".rmd",), "python_script": (".py",), "stata_do": (".do",),
    "quarto": (".qmd", ".rmd", ".ipynb"), "jupyter": (".ipynb",),
}

_CONTROL = re.compile(f"[{CONTROL_CHARS}]")
_SHELL_META = re.compile(r"""[;&|<>$`"'\\(){}\[\]*?!~#^%]""")


def _stored(info: ValidationInfo) -> bool:
    """Reading a saved configuration (``context={"stored": True}``): checks added later apply when it is next saved."""
    return bool(info.context and info.context.get("stored"))


def safe_relative(value: str, *, allow_dot: bool = False) -> str:
    """A /-separated path that stays inside the folder it is relative to; normalized (no empty or ``.`` parts)."""
    parts = [p for p in value.split("/") if p not in ("", ".")]
    if value.startswith(("/", "~", "-")) or unsafe_parts(parts) or _CONTROL.search(value):
        raise ValueError(f"not a safe relative path: {value!r}")
    if not parts:
        if allow_dot:
            return "."
        raise ValueError("an empty path")
    return "/".join(parts)


# ---------- source bundle ----------


class SourceLicenseInfo(Model):
    declared_license: str | None = Field(default=None, description="licence the source states for the code/data, as found")
    redistribution_allowed: Literal["yes", "no", "restricted", "unknown"] = "unknown"
    license_source_file: str | None = Field(default=None, description="file or page the licence was read from")


class InputDisclosure(Model):
    kind: Literal["private_data", "redaction", "missing_input", "inaccessible_output", "shipped_intermediate"]
    path: str | None = Field(default=None, description="relative to the authors' bundle; never absolute")
    columns: list[str] = Field(default_factory=list)
    detail: str

    @field_validator("path")
    @classmethod
    def _path(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is None or _stored(info):  # checked when saved; a configuration saved before the check still opens
            return v
        out = safe_relative(v)
        # A URL is not a path in the bundle. Checked on the cleaned path as well, so "./~/x" can't become "~/x".
        if any(p != p.strip() or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", p) for p in (v, out)) or out != safe_relative(out):
            raise ValueError(f"not a path relative to the authors' bundle: {v!r}")
        return out


class SourceBundle(Model):
    """Where the authors' code and data came from. The two fingerprints are computed by the server on every save."""

    source_url: str | None = None
    repository: str | None = None
    record_id: str | None = None
    commit: str | None = None
    archive_name: str | None = None
    archive_sha256: str | None = None
    bundle_fingerprint: str | None = Field(default=None, description="hash over path and content of every used input")
    license_info: SourceLicenseInfo = Field(default_factory=SourceLicenseInfo)
    disclosures: list[InputDisclosure] = Field(default_factory=list)


# ---------- entrypoints ----------


PORTS = "ports/"


class EntrypointSpec(Model):
    """An author script or its translation under ports/. The server records manual review or unreviewed AI application
    and retains the decision only while the translation, original and rationale are unchanged."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["ported_from"], "properties": {"ported_from": {"type": "string"}}},
        "then": {"required": ["port_rationale"], "properties": {"port_rationale": {"type": "string", "pattern": r"\S"}}},
    })

    id: str = Field(pattern=r"^E\d{2,}$")
    path: str = Field(description="the script: package-relative path of a used input, or its path in the staged workspace; ported: a file under ports/")
    working_dir: str = Field(default=".", description="relative to the staged workspace")
    runner: RunnerKind
    args: list[str] = Field(default_factory=list, description="passed as separate arguments, never through a shell")
    depends_on: list[str] = Field(default_factory=list, description="entrypoints that must run first")
    produces_targets: list[str] = Field(default_factory=list)
    required: bool = True
    enabled: bool = True
    ported_from: str | None = Field(default=None, description="ported: package-relative path of the author script that was translated")
    port_rationale: str | None = Field(default=None, description="ported: why a translation is needed and what differs; required")
    port_approved_by: str | None = Field(default=None, description="Server-recorded reviewer or Applied by AI (unreviewed)")
    port_approved_at: datetime | None = Field(default=None, description="set by the server")
    port_sha256: str | None = Field(default=None, pattern=SHA256, description="set by the server: the translation as approved")
    port_source_sha256: str | None = Field(default=None, pattern=SHA256, description="set by the server: the original as approved")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return safe_relative(v)

    @field_validator("ported_from")
    @classmethod
    def _ported_from(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = safe_relative(v)
        if not v.startswith("inputs/"):
            raise ValueError(f"ported_from must be an author script under inputs/, not {v!r}")
        return v

    @field_validator("working_dir")
    @classmethod
    def _working_dir(cls, v: str) -> str:
        return safe_relative(v, allow_dot=True)

    @field_validator("args")
    @classmethod
    def _args(cls, v: list[str]) -> list[str]:
        for a in v:
            if _CONTROL.search(a) or _SHELL_META.search(a):
                raise ValueError(f"control characters and shell metacharacters are not allowed in args: {a!r}")
        return v

    @model_validator(mode="after")
    def _runner_matches_file(self, info: ValidationInfo):
        suffixes = RUNNER_SUFFIXES[self.runner]
        if not self.path.lower().endswith(suffixes):
            raise ValueError(f"{self.id}: runner {self.runner} starts {', '.join(suffixes)} files, not {self.path!r}")
        if self.args and self.runner in {"quarto", "jupyter"} and not _stored(info):  # the driver refuses them at run time too
            raise ValueError(f"{self.id}: {self.runner} renders with a fixed command and takes no args")
        return self

    @model_validator(mode="after")
    def _ports(self):
        if self.ported_from is None:
            if any(v is not None for v in (self.port_rationale, self.port_approved_by, self.port_approved_at, self.port_sha256, self.port_source_sha256)):
                raise ValueError(f"{self.id}: port_* fields need ported_from")
            return self
        if not self.path.startswith(PORTS):
            raise ValueError(f"{self.id}: a ported script must be under {PORTS}, not {self.path!r}")
        if not (self.port_rationale or "").strip():
            raise ValueError(f"{self.id}: a ported script needs a port_rationale")
        return self


# ---------- extraction ----------

ExtractionKind = Literal["csv_cell", "tsv_cell", "csv_table", "tsv_table", "json_pointer", "xlsx_cell", "xlsx_table", "html_table",
                         "log_regex", "rds_path", "figure_file", "table_cells", "categorical_predicate", "derived_value"]


class CellAddress(Model):
    row: Annotated[int, Field(strict=True, ge=0)] | str
    col: Annotated[int, Field(strict=True, ge=0)] | str


class ReversedContrast(Model):
    """The two labels establish opposite directions. Only signed statistics can change sign.
    For separate interval endpoints, select the code's upper bound for the paper's lower one and vice versa."""

    code_label: str = Field(pattern=r"\S", max_length=250)
    paper_wording: str = Field(pattern=r"\S", max_length=500)
    statistic: Literal["estimate", "t", "z", "lower", "upper"]

    @property
    def note(self) -> str:
        return f"The code prints this contrast the other way round ({self.code_label})."


class UndirectedDifference(Model):
    """The paper describes a difference without giving the subtraction order."""
    paper_wording: str = Field(pattern=r"\S", max_length=500)

    @property
    def note(self) -> str:
        return "The paper gives no direction for the difference. Compared magnitudes."


Direction = ReversedContrast | UndirectedDifference


def anchored_line_regex(pattern: str) -> str:
    """A regex that must match a whole log line: anchored at both ends, at most 4096 characters, and valid."""
    body = re.sub(r"^\(\?[aiLmsux]+\)", "", pattern, count=1)
    backslashes = len(body[:-1]) - len(body[:-1].rstrip("\\"))
    anchored_end = (body.endswith("$") and backslashes % 2 == 0) or (body.endswith(("Z", "z")) and backslashes % 2 == 1)
    if len(pattern) > 4096 or not body.startswith(("^", r"\A")) or not anchored_end:
        raise ValueError("a log regex must be anchored at both ends (^…$)")
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError(f"invalid log regex: {error}") from error
    return pattern


class LogAnchor(Model):
    """A line that comes before the value: unique in the log, or its ``occurrence``-th match."""

    pattern: str
    occurrence: Annotated[int, Field(strict=True, ge=1)] | None = Field(default=None, description="1-based; required if the anchor matches more than one line")

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return anchored_line_regex(value)


class LogRegexSelector(Model):
    """A value printed in a text log. Without ``after``, ``pattern`` must match exactly one line. With ``after``, the value is the
    first line after the anchor that matches ``pattern`` (within ``within_lines`` lines, if given)."""

    model_config = ConfigDict(populate_by_name=True)

    pattern: str = Field(validation_alias=AliasChoices("pattern", "regex"), description="whole-line regex with one capture group or a group named 'value'")
    after: LogAnchor | None = None
    within_lines: Annotated[int, Field(strict=True, ge=1)] | None = Field(default=None, description="with after: search only this many lines after the anchor")

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        anchored_line_regex(value)
        compiled = re.compile(value)
        if "value" not in compiled.groupindex and compiled.groups != 1:
            raise ValueError("a log regex must have one capture group or a group named 'value'")
        return value

    @model_validator(mode="after")
    def _scope(self):
        if self.within_lines is not None and self.after is None:
            raise ValueError("within_lines needs an after anchor")
        return self


class ConsoleSelection(LogRegexSelector):
    """A number printed to a console or log by the mapping's entrypoint, as an operand: a ``log_regex`` selection in
    ``artifact_relpath`` (default: the step's own stdout.log). Its rounding to the printed decimals, or a printed bound such as
    ``< 2.2e-16``, is carried into the decision."""

    artifact_relpath: str = Field(default="stdout.log", description="the log the entrypoint wrote, relative to its artifacts")

    @field_validator("artifact_relpath")
    @classmethod
    def _artifact(cls, v: str) -> str:
        return safe_relative(v)


class ConsoleOperand(Model):
    """A value printed to a console or log: ``{"console": {"pattern": …, "after": …}}``."""

    console: ConsoleSelection


class TableSource(CellAddress):
    artifact_relpath: str | None = Field(default=None, description="A table written by the same entrypoint. Defaults to the mapping’s file.")
    table_index: Annotated[int, Field(strict=True, ge=0)] | None = Field(default=None, description="Zero-based index of an HTML table.")

    @field_validator("artifact_relpath")
    @classmethod
    def _file(cls, v: str | None) -> str | None:
        return safe_relative(v) if v is not None else None


class TableCellAddress(TableSource):
    reversed_contrast: ReversedContrast | None = None
    parenthesized: StrictBool = False


class TableConsoleAddress(ConsoleOperand):
    reversed_contrast: ReversedContrast | None = None
    parenthesized: StrictBool = False


class TableCellParts(Model):
    """Source cells in the order of the numbers printed together in one manuscript cell."""
    parts: list[TableSource | ConsoleOperand] = Field(min_length=2)

    @field_validator("parts")
    @classmethod
    def _distinct_addresses(cls, parts: list[TableSource | ConsoleOperand]) -> list[TableSource | ConsoleOperand]:
        if len({p.model_dump_json() for p in parts}) != len(parts):
            raise ValueError("Each part must read a different source cell.")
        return parts


class DelimitedSelector(Model):
    format: Literal["csv", "tsv"] = "csv"
    header: StrictBool = True
    row_labels: StrictBool = True


class OmittedCell(Model):
    """A manuscript cell excluded from comparison with a reason. It must be a
    null slot of ``cells``, by its zero-based position in that grid."""

    row: Annotated[int, Field(strict=True, ge=0)]
    col: Annotated[int, Field(strict=True, ge=0)]
    reason: str = Field(min_length=1, pattern=r"\S", description="why this cell was left out")


class TableCellsSelector(DelimitedSelector):
    omit_header: StrictBool = False
    omit_row_labels: StrictBool = False
    model_header_columns: list[Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=list)
    cells: list[list[TableCellAddress | TableConsoleAddress | TableCellParts | None]] = Field(min_length=1)
    not_produced: list[OmittedCell] = Field(default_factory=list, description="manuscript cells the code doesn't produce, each a "
                                                "null slot of cells with a reason; they are left out of the count and disclosed")
    not_checked: list[OmittedCell] = Field(default_factory=list, description="cells with missing parts or ambiguous sources")

    @model_validator(mode="after")
    def _layout(self):
        if not any(cell is not None for row in self.cells for cell in row):
            raise ValueError("map at least one source cell")
        if self.model_header_columns and not self.omit_header:
            raise ValueError("model_header_columns requires omit_header")
        seen = set()
        for kind in ("not_produced", "not_checked"):
            for x in getattr(self, kind):
                if x.row >= len(self.cells) or x.col >= len(self.cells[x.row]):
                    raise ValueError(f"{kind} cell ({x.row}, {x.col}) is outside the cells grid")
                if self.cells[x.row][x.col] is not None:
                    raise ValueError(f"{kind} cell ({x.row}, {x.col}) is mapped to a source cell; only a null slot can be left out")
                if (x.row, x.col) in seen:
                    raise ValueError(f"{kind} cell ({x.row}, {x.col}) is listed twice")
                seen.add((x.row, x.col))
        return self

    def empty_slot(self, row: int, col: int) -> bool:
        """Only explicit nulls, never a parts mapping or a position outside the grid."""
        return 0 <= row < len(self.cells) and 0 <= col < len(self.cells[row]) and self.cells[row][col] is None

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return [source.console if isinstance(source, ConsoleOperand) else source for row in self.cells for cell in row if cell
                for source in (cell.parts if isinstance(cell, TableCellParts) else [cell])]

    def address(self, row: int, col: int) -> TableCellAddress | TableConsoleAddress | None:
        if 0 <= row < len(self.cells) and 0 <= col < len(self.cells[row]):
            slot = self.cells[row][col]
            if isinstance(slot, (TableCellAddress, TableConsoleAddress)):
                return slot
        return None

    def excluded(self) -> dict[tuple[int, int], tuple[str, str]]:
        """Printed position, including the header row and label column, to exclusion and reason."""
        r, c = int(self.omit_header), int(self.omit_row_labels)
        return {(x.row + r, x.col + c): (kind, x.reason) for kind in ("not_produced", "not_checked") for x in getattr(self, kind)}


def predicate_number(token: str) -> Decimal:
    text = token.strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]*)?)(?:[eE][+-]?[0-9]+)?", text):
        raise ValueError("a predicate operand must be a plain finite number")
    return parse_printed(text).value


class CombinationTerm(Model):
    """One operand of a linear combination: ``weight`` × a table cell or a console value, or × its absolute
    value."""

    cell: TableSource | None = None
    console: ConsoleSelection | None = None
    weight: str = Field(default="1", description="an exact decimal string, e.g. \"-1\" or \"2\"")
    abs: StrictBool = False

    @field_validator("weight")
    @classmethod
    def _weight(cls, value: str) -> str:
        predicate_number(value)
        return value

    @model_validator(mode="after")
    def _one_source(self):
        if (self.cell is None) == (self.console is None):
            raise ValueError("a term reads either a cell or a console value")
        return self


class LinearCombination(Model):
    """Σ weight × operand (or × |operand|) over table cells and console values, computed exactly; ``abs``
    takes the absolute value of the sum (|a − b|). Delimited cells count as written. HTML and console prints carry their precision, so the
    sum is the interval its operands allow."""

    terms: list[CombinationTerm] = Field(min_length=1, max_length=8)
    abs: StrictBool = False

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return [t.cell if t.cell is not None else t.console for t in self.terms]


Operand = TableSource | LinearCombination | ConsoleOperand


class PredicateCondition(Model):
    left: Operand
    op: Literal["<", "<=", "=", ">=", ">"]
    right: Operand | str = Field(description="another cell, a console value, a linear combination, or an exact decimal string")

    @field_validator("right")
    @classmethod
    def _valid_constant(cls, value: Operand | str) -> Operand | str:
        if isinstance(value, str):
            predicate_number(value)
        return value


class PredicateOutcome(Model):
    """One answer a predicate can establish: ``label`` when every condition holds."""

    label: str
    conditions: list[PredicateCondition] = Field(min_length=1, max_length=16)


class CategoricalPredicateSelector(DelimitedSelector):
    """Either two labels, ``when_true`` if every condition holds and ``when_false`` otherwise (only for a target with two answers,
    or one that lists none), or ``outcomes``: each answer the output can establish with its own conditions. The value is the label
    of the one outcome whose conditions all hold; if none or several do, the outcome is unresolved."""

    conditions: list[PredicateCondition] | None = Field(default=None, min_length=1, max_length=16)
    when_true: str | None = None
    when_false: str | None = None
    outcomes: list[PredicateOutcome] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def _labels(self):
        binary = (self.conditions, self.when_true, self.when_false)
        if self.outcomes is None:
            if any(x is None for x in binary):
                raise ValueError("a predicate needs either conditions, when_true and when_false, or outcomes")
        elif any(x is not None for x in binary):
            raise ValueError("a predicate with outcomes takes no conditions, when_true or when_false of its own")
        keys = [" ".join(label.lower().split()) for label in self.labels]
        if not all(keys) or len(set(keys)) != len(keys):
            raise ValueError("outcome labels must be nonempty and distinct")
        if self.outcomes is not None and sum(len(o.conditions) for o in self.outcomes) > 16:
            raise ValueError("a predicate holds at most 16 conditions in all")
        return self

    @property
    def labels(self) -> list[str]:
        return [o.label for o in self.outcomes] if self.outcomes is not None else [self.when_true or "", self.when_false or ""]

    @property
    def all_conditions(self) -> list[PredicateCondition]:
        return [c for o in self.outcomes for c in o.conditions] if self.outcomes is not None else list(self.conditions or [])

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return _condition_sources(self.all_conditions)


def _condition_sources(conditions: list[PredicateCondition]) -> list[TableSource | ConsoleSelection]:
    found = []
    for condition in conditions:
        for side in (condition.left, condition.right):
            if isinstance(side, TableSource):
                found.append(side)
            elif isinstance(side, ConsoleOperand):
                found.append(side.console)
            elif isinstance(side, LinearCombination):
                found.extend(side.sources())
    return found


class DerivedCombination(DelimitedSelector, LinearCombination):
    """A linear combination. Decimal cells in delimited files carry their displayed precision."""


class ExtremeSelector(DelimitedSelector):
    """The minimum or maximum of table cells and console values, including their rounding intervals."""

    aggregate: Literal["min", "max"]
    operands: list[TableSource | ConsoleOperand] = Field(min_length=1, max_length=32)

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return [x.console if isinstance(x, ConsoleOperand) else x for x in self.operands]


class CountSelector(DelimitedSelector):
    """The exact number of true conditions. Every condition must be decidable."""

    aggregate: Literal["count"]
    conditions: list[PredicateCondition] = Field(min_length=1, max_length=32)

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return _condition_sources(self.conditions)


def _derived_kind(value: Any) -> str:
    if isinstance(value, dict):
        if "aggregate" not in value:
            return "terms"
        aggregate = value["aggregate"]
    elif isinstance(value, (CountSelector, ExtremeSelector)):
        aggregate = value.aggregate
    else:
        return "terms"
    if aggregate in ("min", "max"):
        return "extreme"
    return "count" if aggregate == "count" else "invalid"


class DerivedValueSelector(RootModel):
    """A number computed from the authors' output."""

    root: Annotated[
        Annotated[DerivedCombination, Tag("terms")] | Annotated[ExtremeSelector, Tag("extreme")] | Annotated[CountSelector, Tag("count")],
        Discriminator(_derived_kind, custom_error_type="invalid_aggregate", custom_error_message="aggregate must be min, max or count"),
    ]

    def sources(self) -> list[TableSource | ConsoleSelection]:
        return self.root.sources()


COMPOUND_SELECTORS = {"table_cells": TableCellsSelector, "categorical_predicate": CategoricalPredicateSelector,
                      "derived_value": DerivedValueSelector}
COMPOUND_KINDS = frozenset(COMPOUND_SELECTORS)
SELECTOR_MODELS = {**COMPOUND_SELECTORS, "log_regex": LogRegexSelector}


def compound_selector(kind: str, selector: dict[str, Any]) -> TableCellsSelector | CategoricalPredicateSelector | DerivedValueSelector | None:
    model = COMPOUND_SELECTORS.get(kind)
    return model.model_validate(selector) if model else None


def console_selections(kind: str, selector: dict[str, Any]) -> list[ConsoleSelection]:
    """Every console value a compound mapping reads, in order."""
    layout = compound_selector(kind, selector)
    return [s for s in layout.sources() if isinstance(s, ConsoleSelection)] if layout else []


_NON_SCALAR_KINDS = ("csv_table", "tsv_table", "xlsx_table", "table_cells", "categorical_predicate", "figure_file")


class ExtractionMapping(Model):
    """How to extract a target from an entrypoint's output using selectors or a fixed predicate."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["specification_status"], "properties": {"specification_status": {"const": "different"}}},
        "then": {"required": ["specification_note"], "properties": {"specification_note": {"type": "string", "pattern": r"\S"}}},
    })

    target_id: str
    entrypoint: str
    artifact_relpath: str = Field(description="file the entrypoint writes, relative to the staged workspace")
    kind: ExtractionKind
    selector: dict[str, Any]
    reversed_contrast: ReversedContrast | None = None
    undirected_difference: UndirectedDifference | None = None
    unit: Literal["%", "proportion"] | None = None
    specification_status: Literal["same", "different"] = "same"
    specification_note: str | None = Field(default=None, description="required when the specification differs from the article's")
    uses_shipped_intermediate: bool = False
    author: Literal["human", "llm"] = "human"
    outputs_seen: bool = Field(default=False, description="the outputs or reported values were visible when the mapping was written")
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    target_freeze_sha256: str | None = Field(default=None, description="set by the server: the frozen targets the confirmation was given for")
    mapping_fingerprint: str | None = Field(default=None, description="set by the server: hash of everything a confirmation covers")

    @property
    def direction(self) -> Direction | None:
        return self.reversed_contrast or self.undirected_difference

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        mapping = handler.resolve_ref_schema(schema)
        mapping["allOf"] = [
            {"if": {"properties": {"kind": {"enum": list(_NON_SCALAR_KINDS)}}},
             "then": {"properties": {"reversed_contrast": {"type": "null"}, "undirected_difference": {"type": "null"}}}},
            {"if": {"required": ["reversed_contrast"], "properties": {"reversed_contrast": {"type": "object"}}},
             "then": {"properties": {"undirected_difference": {"type": "null"}}}},
            *({"if": {"properties": {"kind": {"const": kind}}},
               "then": {"properties": {"selector": handler(model.__pydantic_core_schema__)}}}
              for kind, model in COMPOUND_SELECTORS.items()),
        ]
        return schema

    @field_validator("artifact_relpath")
    @classmethod
    def _artifact(cls, v: str) -> str:
        return safe_relative(v)

    @field_validator("selector")
    @classmethod
    def _finite(cls, v: dict[str, Any]) -> dict[str, Any]:
        json.dumps(v, allow_nan=False)  # ValueError for NaN and infinities, which aren't JSON
        return v

    @model_validator(mode="after")
    def _selector_and_specification(self):
        if self.undirected_difference and (self.reversed_contrast or self.kind in _NON_SCALAR_KINDS):
            raise ValueError("undirected_difference requires a signed estimate without reversed_contrast")
        if self.reversed_contrast and self.kind in _NON_SCALAR_KINDS:
            raise ValueError("reversed_contrast belongs on a numeric mapping or individual table_cells addresses")
        if self.kind in SELECTOR_MODELS:
            SELECTOR_MODELS[self.kind].model_validate(self.selector)
        if self.specification_status == "different" and not (self.specification_note or "").strip():
            raise ValueError(f"{self.target_id}: a different specification needs a specification_note")
        return self


def operand_artifacts(mapping: ExtractionMapping) -> list[str]:
    """Extra files from the same script, in addition to the mapping's primary artifact."""
    layout = compound_selector(mapping.kind, mapping.selector)
    sources = layout.sources() if layout else []
    return sorted({s.artifact_relpath for s in sources if s.artifact_relpath and s.artifact_relpath != mapping.artifact_relpath})


def console_artifacts(mapping: ExtractionMapping) -> list[str]:
    """The logs a compound mapping's console operands read (none for an invalid selector, which the extraction reports)."""
    try:
        return sorted({x.artifact_relpath for x in console_selections(mapping.kind, mapping.selector)})
    except ValueError:
        return []


class Blocker(Model):
    """Why claims can't be checked. ``declared``: by a person; ``backend``: the server's own checks; ``assistant``: suggested by the
    coding assistant and not yet accepted by a person (in ``suggested_blockers``, where it can explain an unmapped result)."""

    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["code"], "properties": {"code": {"const": "not_computed_by_code"}}},
        "then": {"required": ["target_ids"], "properties": {"target_ids": {"minItems": 1}}},
    })

    code: BlockerCode
    detail: str
    entrypoint: str | None = None
    target_ids: list[str] = Field(default_factory=list)
    origin: Literal["backend", "declared", "assistant"] = "declared"
    accepted_by: str | None = Field(default=None, description="set by the server: the person who accepted the assistant's suggestion")
    accepted_at: datetime | None = Field(default=None, description="set by the server")

    @model_validator(mode="after")
    def _scoped(self):
        if self.code == "not_computed_by_code" and not self.target_ids:
            raise ValueError("a not_computed_by_code blocker must name its targets")
        return self


class PreparationStep(Model):
    """Backend records for a preparation script. Only inferred links and exclusions are reversible."""

    added_dependencies: list[str] = Field(default_factory=list, description="consumers the backend made dependent on this script")
    quarantined: list[str] = Field(default_factory=list, description="supplied copies the backend excluded")
    supplied_to: list[str] = Field(default_factory=list, description="consumers using supplied files because this script cannot run")
    failed_run: str | None = Field(default=None, description="earlier run where preparation failed, absent for missing inputs")


class OriginalCodeSpec(Model):
    """original_code.json"""

    schema_version: Literal["1.7"] = "1.7"
    author_root: str = Field(default="inputs", description="package folder that becomes the root of the staged workspace")
    staged_paths: dict[str, str] = Field(default_factory=dict, description="package-relative input path → path in the staged workspace, where the default is wrong")
    source_bundle: SourceBundle
    entrypoints: list[EntrypointSpec] = Field(default_factory=list)
    quarantine_preexisting: list[str] = Field(default_factory=list, description="package-relative paths of author outputs shipped with the code; never staged")
    preparation: dict[str, PreparationStep] = Field(default_factory=dict, description="server-managed preparation by entrypoint id")
    mappings: list[ExtractionMapping] = Field(default_factory=list)
    blockers: list[Blocker] = Field(default_factory=list, description="declared by a person: they stop the claims they cover at tier 2")
    suggested_blockers: list[Blocker] = Field(default_factory=list, description="suggested by the assistant, including blockers used for unmapped results")
    allow_localhost: bool = False

    @field_validator("author_root")
    @classmethod
    def _root(cls, v: str) -> str:
        v = safe_relative(v)
        if v != "inputs" and not v.startswith("inputs/"):
            raise ValueError("author_root must be inputs or a folder below it")
        return v

    @field_validator("staged_paths")
    @classmethod
    def _staged(cls, v: dict[str, str]) -> dict[str, str]:
        return {safe_relative(k): safe_relative(d) for k, d in v.items()}

    @field_validator("quarantine_preexisting")
    @classmethod
    def _quarantine(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(safe_relative(p) for p in v))

    @model_validator(mode="after")
    def _unique(self):
        for what, vals in (("entrypoint id", [e.id for e in self.entrypoints]), ("mapping for target", [x.target_id for x in self.mappings])):
            dup = sorted({v for v in vals if vals.count(v) > 1})
            if dup:
                raise ValueError(f"duplicate {what}: {', '.join(dup)}")
        return self


# ---------- repairs ----------

PatchCategory = Literal["path_portability", "encoding", "non_interactive", "output_dir_creation", "dependency_compat", "bugfix",
                        "seed_added", "estimator_change", "data_filter_change", "dependency_substitution"]
#: The only categories that may claim not to change the outputs.
MECHANICAL: frozenset[str] = frozenset({"path_portability", "encoding", "non_interactive", "output_dir_creation"})


class LineEdit(Model):
    """Replaces lines ``start_line``–``end_line`` (1-based, inclusive, of the unpatched file)."""

    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    expected_lines: list[str] = Field(description="the lines now there, without line ends")
    replacement_lines: list[str]

    @model_validator(mode="after")
    def _range(self):
        if self.end_line < self.start_line:
            raise ValueError("end_line is before start_line")
        if len(self.expected_lines) != self.end_line - self.start_line + 1:
            raise ValueError("expected_lines must hold exactly the lines start_line to end_line")
        for line in (*self.expected_lines, *self.replacement_lines):
            if "\n" in line or "\r" in line:
                raise ValueError("lines must not contain line breaks")
        return self


class RepairPatch(Model):
    id: str = Field(pattern=r"^P\d{2,}$")
    target_file: str = Field(description="package-relative path of the author's file; the file itself is never changed")
    file_sha256: str = Field(pattern=SHA256)
    bundle_fingerprint: str = Field(pattern=SHA256)
    working_dir: str = "."
    target_input_resource: str | None = Field(default=None, description="path_portability: name of the input the new path points to")
    target_input_sha256: str | None = Field(default=None, pattern=SHA256)
    edits: list[LineEdit] = Field(min_length=1)
    category: PatchCategory
    output_changing: bool
    resulting_sha256: str = Field(pattern=SHA256, description="the file with this patch alone")
    plan_fingerprint: str = Field(pattern=SHA256, description="hash of everything the approval covers")
    composed_plan_fingerprint: str | None = Field(default=None, pattern=SHA256, description="hash of all patches to the file together (the approved ones and this one)")
    rationale: str = Field(min_length=1)
    status: Literal["proposed", "approved", "rejected", "superseded"] = "proposed"
    attested_by: str | None = None
    attested_at: datetime | None = None
    created_at: datetime

    @field_validator("target_file")
    @classmethod
    def _target_file(cls, v: str) -> str:
        return safe_relative(v)

    @field_validator("working_dir")
    @classmethod
    def _working_dir(cls, v: str) -> str:
        return safe_relative(v, allow_dot=True)

    @model_validator(mode="after")
    def _honest_category(self):
        if not self.output_changing and self.category not in MECHANICAL:
            raise ValueError(f"a {self.category} patch must be marked output_changing")
        if self.status == "approved" and (not self.attested_by or not self.attested_by.strip() or self.attested_at is None):
            raise ValueError("an approved patch must have a non-empty attested_by and attested_at")
        return self


class RepairsFile(Model):
    """repairs.json (local; never archived)"""

    schema_version: Literal["1.0"] = "1.0"
    patches: list[RepairPatch] = Field(default_factory=list)
    last_patch: int = Field(default=0, ge=0, description="highest patch number ever issued")


# ---------- repairs/patch.json (archived) ----------

REPAIR_PATCH_POLICY = "reprocrowd-repair-patch/1"


class OriginalLocator(Model):
    """Where an original file can be obtained independently: the repository it was fetched from (``FetchedOrigin``)."""

    repo: str | None = None
    id: str | None = None
    url: str | None = None
    path: str | None = Field(default=None, description="the file's path in that repository or deposit")
    commit: str | None = None


class BundleLocator(Model):
    """The source deposit recorded in original_code.json (``source_bundle``), without its licence or fingerprints."""

    source_url: str | None = None
    repository: str | None = None
    record_id: str | None = None
    commit: str | None = None
    archive_name: str | None = None
    archive_sha256: str | None = None


class ByteEdit(Model):
    """Replace ``length`` bytes at ``offset`` of the original (0-based, in the original's bytes) with ``replacement``, written in
    the file's encoding. Edits are in order and don't overlap. Each repaired hunk is diffed against the original, so no deleted text
    and no text a repair left in place is quoted."""

    offset: int = Field(ge=0)
    length: int = Field(ge=0)
    replacement: str
    line: int = Field(ge=1, description="the line of the original the edit starts in (1-based; for readers)")


class PatchedFile(Model):
    path: str = Field(description="the original's path in the package (inputs/…)")
    staged_path: str = Field(description="where the repaired file was in the run's workspace")
    source: OriginalLocator | None = Field(default=None, description="where this file was fetched from, if it was")
    original_sha256: str = Field(pattern=SHA256)
    original_bytes: int = Field(ge=0)
    result_sha256: str = Field(pattern=SHA256, description="the file as staged, with every approved patch applied")
    result_bytes: int = Field(ge=0)
    encoding: Literal["utf-8", "latin-1"]
    patches: list[str] = Field(description="the patches of REPRODUCTION-NOTES.txt applied to this file")
    edits: list[ByteEdit] = Field(min_length=1)

    @field_validator("path", "staged_path")
    @classmethod
    def _paths(cls, v: str) -> str:
        return safe_relative(v)


class RepairPatchRecord(Model):
    """repairs/patch.json (archived): every change made to the authors' files before they ran, as a patch any reader can apply
    to the originals with repairs/apply_patch.py, whether or not the originals are in the ZIP."""

    schema_version: Literal["1.0"] = "1.0"
    policy: Literal["reprocrowd-repair-patch/1"] = REPAIR_PATCH_POLICY
    status: Literal["patched", "none"]
    statement: str
    run: str | None = Field(default=None, description="the run that executed these changes (its job id)")
    author_root: str = Field(description="the package folder whose contents make up the run's workspace")
    source_bundle: BundleLocator | None = Field(default=None, description="where the authors' deposit can be obtained, as recorded")
    instructions: list[str] = Field(default_factory=list)
    files: list[PatchedFile] = Field(default_factory=list)


# ---------- discovery ----------


class DiscoveryEdge(Model):
    source_file: str
    target_expr: str = Field(description="the path or expression as written")
    resolved_path: str | None
    kind: Literal["script", "data", "output"]
    confidence: Literal["resolved", "ambiguous", "unresolved"]
    candidates: list[str] = Field(default_factory=list)


class RuntimeProbe(Model):
    name: str = Field(description="Rscript, python3, pandoc, quarto, jupyter or stata")
    available: bool
    path: str | None = None


class DiscoveryHazard(Model):
    rule: str
    severity: Literal["warning", "info"] = "warning"
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    message: str
    suggestion: str | None = None


class DiscoveryReport(Model):
    """Result of a static scan of the used inputs. No author code is run."""

    author_root_candidates: list[str] = Field(default_factory=list, description="package folders, best first")
    executable_entrypoints: list[EntrypointSpec] = Field(default_factory=list, description="every runnable script; those another script calls are disabled")
    metadata_code_files: list[str] = Field(default_factory=list, description="dependency declarations, build files and support code")
    unsupported_language_files: list[str] = Field(default_factory=list)
    dependency_edges: list[DiscoveryEdge] = Field(default_factory=list)
    preexisting_outputs: list[str] = Field(default_factory=list, description="author outputs shipped with the code")
    detected_libraries: dict[str, list[str]] = Field(default_factory=lambda: {"r": [], "python": []})
    installed_libraries: dict[str, list[str]] = Field(default_factory=lambda: {"r": [], "python": []}, description="detected libraries that are installed")
    missing_libraries: dict[str, list[str]] = Field(default_factory=lambda: {"r": [], "python": []})
    runtimes: list[RuntimeProbe] = Field(default_factory=list)
    renv_lock_detected: bool = False
    hazards: list[DiscoveryHazard] = Field(default_factory=list)
    suggested_blockers: list[Blocker] = Field(default_factory=list)
    bundle_fingerprint: str


# ---------- attestations ----------


class FigureAttestation(Model):
    target_id: str
    attempt_job_id: str
    original_figure_sha256: str | None = None
    reproduced_figure_sha256: str
    verdict: Literal["match", "mismatch"]
    attested_by: str
    attested_at: datetime
    note: str = ""


class VerdictReview(Model):
    """A person's endorsement of one Computational assessment. Individual mappings keep their own provenance."""

    reviewed_by: str = Field(pattern=r"\S", max_length=200)
    reviewed_at: datetime
    verdict_sha256: str = Field(pattern=SHA256)


class AttestationsFile(Model):
    """attestations.json"""

    schema_version: Literal["1.1"] = "1.1"
    figures: list[FigureAttestation] = Field(default_factory=list)
    review: VerdictReview | None = None


# ---------- verdict ----------

VerdictPolicy = Literal["reprocrowd-verdict/4"]
ClaimStatus = Literal["verified", "verified_within_rounding", "different_specification", "unverifiable_blocked", "failed_verification"]
MatchBasis = Literal["exact", "rounded", "tie", "bound_satisfied", "categorical_exact", "categorical_predicate", "figure_attested"]
PackageStatus = Literal["reproduced_original", "reproduced_with_technical_adaptations", "reproduced_with_translation", "reproduced_with_approved_changes",
                        "reproduced_with_translation_and_approved_changes", "partial_reproduction", "blocked", "failed_reproduction",
                        "inconclusive", "stale_or_invalid"]


Judgement = Literal["Judged by AI", "Judged by a person"]


class ClaimVerdict(Model):
    judged_by: Judgement | None = Field(default=None, description="Who decided the mapping, blocker or figure. Absent when none decided the claim.")
    repeat_note: str | None = None
    target_id: str
    external_id: str | None = None
    type: Literal["number", "categorical", "table", "figure"]
    status: ClaimStatus
    reason: str
    match_basis: MatchBasis | None = Field(default=None, description="verified claims: how the value matches the printed one")
    bound_satisfied: bool = Field(default=False, description="the claim states a bound (p < .001), or a table contains one, and the value satisfies it")
    provenance: ProvenanceClass | None = Field(default=None, description="from the run and patch records of the entrypoint and everything upstream of it")
    entrypoint: str | None = None
    artifact_relpath: str | None = None
    artifact_sha256: str | None = None
    copied_from_workspace: bool = False
    blocker_code: str | None = Field(default=None, description="unverifiable claims: why, as a code")
    observed_raw: str | None = Field(default=None, description="value from the authors' output or a label computed by a reviewed predicate")
    deviation: float | None = Field(default=None, description="% deviation from the printed value, whatever the status")
    derivation: str | None = Field(default=None, description="derived_value claims: the arithmetic on the authors' output that gave the value")
    suggested_blocker: BlockerCode | None = Field(default=None, description="unverifiable claims: the code of an assistant's suggested blocker "
                                                  "that covers the claim but did not determine its status")
    figure_attestation: FigureAttestation | None = None


class VerdictBasis(Model):
    """What the verdict was computed from. A verdict whose basis no longer matches the package is out of date."""

    policy: VerdictPolicy = "reprocrowd-verdict/4"
    compare_policy: str = "reprocrowd-compare/4"
    results_schema_sha256: str | None = None
    target_set_sha256: str | None = None
    original_code_sha256: str | None = None
    attempt_job_id: str | None = None
    results_sha256: str | None = None
    attestations_sha256: str | None = None
    created_at: datetime


class PackageVerdict(Model):
    """verdict.json (written with the report; also GET …/verdict). Counts of claims verified by running the authors' own code; the
    exploratory comparison is kept apart from it, in comparison.json."""

    schema_version: Literal["2.2"] = "2.2"
    policy: VerdictPolicy = "reprocrowd-verdict/4"
    track: Literal["original_code"] = "original_code"
    judged_by: Judgement | None = None
    run_complete: bool = Field(description="The requested runs finished, even if individual scripts failed")
    required_scripts: int = Field(ge=0, description="Enabled required scripts")
    failed_required_scripts: int = Field(ge=0, description="Distinct required scripts that did not succeed in every run")
    ai_blockers: list[Blocker] = Field(default_factory=list, description="Suggestions that decided an unmapped claim")
    package_status: PackageStatus
    reason: str
    basis: VerdictBasis
    total_targets: int
    disabled_targets: list[str] = Field(default_factory=list, description="targets disabled when the targets were frozen; not in the total")
    counts: dict[ClaimStatus, Annotated[int, Field(ge=0)]] = Field(
        min_length=len(get_args(ClaimStatus)), description="number of targets per status, all five listed",
        json_schema_extra={"required": list(get_args(ClaimStatus))},
    )
    figures_pending_visual: int = 0
    provenance_counts: dict[str, int] = Field(default_factory=dict)
    blockers: list[Blocker] = Field(default_factory=list)
    suggested_blockers: list[Blocker] = Field(default_factory=list, description="Unreviewed suggestions, including any counted in ai_blockers")
    confined: bool | None = Field(default=None, description="every step of the run was confined by an OS sandbox; null: no run")
    claim_determinism_status: str | None = None
    claims: list[ClaimVerdict] = Field(default_factory=list)


class ParallelMappingProposal(Model):
    """One proposed Computational extraction mapping (without server-owned confirmation or hash fields)."""

    target_id: str = Field(description="Frozen target ID such as T001")
    entrypoint: str = Field(description="Enabled entrypoint ID such as E01 (exact key is 'entrypoint', never 'entrypoint_id')")
    artifact_relpath: str = Field(description="Produced file relative to the entrypoint artifact folder, or 'stdout.log'")
    kind: ExtractionKind = Field(description="Extraction kind (exact key is 'kind', never 'selector_type')")
    selector: dict[str, Any] = Field(description="Selector object matching the chosen kind")
    unit: Literal["%", "proportion"] | None = None
    reversed_contrast: ReversedContrast | None = None
    undirected_difference: bool | None = None
    specification_status: Literal["same", "different"] = "same"
    specification_note: str | None = None
    uses_shipped_intermediate: bool = False


class ParallelBlockerProposal(Model):
    """One proposed unaccepted blocker for targets the authors' code never computes."""

    code: BlockerCode = Field(description="Blocker code, typically 'not_computed_by_code'")
    detail: str = Field(description="Short explanation referencing the code or outputs")
    entrypoint: str | None = None
    target_ids: list[str] = Field(default_factory=list, description="Affected target IDs such as ['T005']")


class OriginalCodeMappingLlmOutput(Model):
    """Output format of a batched Computational target-mapping prompt."""

    mappings: list[ParallelMappingProposal] = Field(
        default_factory=list,
        description="Extraction mappings for targets in this batch (exact ExtractionMapping keys, without confirmation or hash fields)",
    )
    suggested_blockers: list[ParallelBlockerProposal] = Field(
        default_factory=list,
        description="Unaccepted blocker suggestions for targets in this batch that the authors' code does not compute (e.g. code 'not_computed_by_code')",
    )
