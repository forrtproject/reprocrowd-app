"""Evaluate declarative selectors against one verified, bounded artifact."""
from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import logging
import math
import operator
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
from html import unescape
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from lxml import etree, html
from pydantic import ValidationError

from . import _rds_worker, sandbox, table_layout
from .drivers import driver_path
from .errors import ApiError
from .schemas.curation import Target
from .numbers import Printed, parse_printed, printed_interval
from .schemas.original_code import (CategoricalPredicateSelector, CellAddress, CombinationTerm, ConsoleOperand, ConsoleSelection,
                                    CountSelector, DerivedCombination, DerivedValueSelector, ExtractionMapping, ExtremeSelector,
                                    LinearCombination, LogRegexSelector, TableCellParts, TableCellsSelector, TableSource,
                                    COMPOUND_SELECTORS, anchored_line_regex, predicate_number)

if TYPE_CHECKING:
    from .extractions import Passages

log = logging.getLogger(__name__)
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_MAX_CELLS = 1_000_000
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_GROUPED_NUMBER = re.compile(r"[+-]?[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?")
_MISSING = object()

Cell = str | float | int | None


@dataclass(frozen=True)
class ExtractionOutcome:
    ok: bool
    value: Any = None
    table: list[list[Cell]] | None = None
    figure_path: Path | None = None
    figure_suffix: str | None = None
    raw_token: str | None = None
    operand_values: list[tuple[str, str]] | None = None
    #: other artifacts of the step read by the selector: relative path → sha256 hex
    operand_artifacts: dict[str, str] | None = None
    #: [low, high] as decimal strings: the value is known only to its printed precision (a console print or a derived value)
    interval: list[str] | None = None
    artifact_sha256: str | None = None
    error_code: str | None = None
    error_detail: str | None = None


class _ExtractionError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def _bounded_read(path: Path, limit: int, *, fd: int | None = None) -> bytes:
    info = path.stat() if fd is None else os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise _ExtractionError("invalid_artifact", "The artifact must be a regular file.")
    if info.st_size > limit:
        raise _ExtractionError("artifact_too_large", f"The artifact exceeds {limit} bytes.")
    with path.open("rb") if fd is None else os.fdopen(fd, "rb", closefd=False) as stream:
        read = stream.read(limit + 1)
    if len(read) > limit:
        raise _ExtractionError("artifact_too_large", f"The artifact exceeds {limit} bytes.")
    return read


def _artifact(root: Path, relative: str, limit: int) -> tuple[Path, bytes]:
    path = Path(relative)
    win = PureWindowsPath(relative)
    if (path.is_absolute() or win.anchor or not path.parts or ".." in path.parts or
            ".." in win.parts or ":" in relative or "\\" in relative):
        raise _ExtractionError("invalid_artifact_path", "Artifact paths must be relative to the artifacts directory.")
    if root.is_symlink() or root.is_junction():
        raise _ExtractionError("invalid_artifact_path", "The artifacts directory cannot be a symlink or junction.")
    root = root.resolve(strict=True)
    full_path = root / path
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        # Open each component relative to its verified parent. This also avoids
        # following a replacement symlink after checking the name.
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = os.open(root, directory_flags)
            stack.callback(os.close, parent)
            for part in path.parts[:-1]:
                parent = os.open(part, directory_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            return full_path, _bounded_read(full_path, limit, fd=fd)
    component = root
    for part in path.parts:
        component /= part
        if component.is_symlink() or component.is_junction():
            raise _ExtractionError("invalid_artifact_path", "Artifact paths cannot traverse symlinks or junctions.")
    if not full_path.resolve(strict=True).is_relative_to(root):
        raise _ExtractionError("invalid_artifact_path", "The artifact escapes the artifacts directory.")
    return full_path, _bounded_read(full_path, limit)


def _mapping(data: Any) -> Mapping[str, Any]:
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json", exclude_none=True)
    if not isinstance(data, Mapping):
        raise _ExtractionError("invalid_selector", "An extraction mapping must be an object.")
    return data


def _selector_axis(selector: Mapping, axis: str) -> Any:
    names = (axis, f"{axis}_index", f"{axis}_key", f"{axis}_label")
    if axis == "col":
        names += ("column", "column_index", "column_key", "column_label", "column_header")
    choices = [selector[name] for name in names if name in selector]
    if len(choices) > 1:
        raise _ExtractionError("invalid_selector", f"Specify only one {axis} selector.")
    return choices[0] if choices else _MISSING


def _html_cell(selector: Mapping) -> bool:
    """A single axis selects a table slice. Only two singular axes select a cell."""
    row = _selector_axis(selector, "row")
    col = _selector_axis(selector, "col")
    return row is not _MISSING and col is not _MISSING


_UNSIGNED_STATISTIC = r"(?:f stat(?:istic)?|p value|standard error|std err(?:or)?)"


def _unsigned(*labels: object) -> bool:
    """A signed declaration cannot override a known F statistic, p-value or standard error."""
    for label in labels:
        if isinstance(label, Mapping):
            label = label.get("key", label.get("label"))
        if not isinstance(label, str):
            continue
        words = re.sub(r"[\W_]+", " ", label.casefold()).strip()
        if (words in {"p", "f", "se", "s e", "stderr", "pvalue", "statistic f", "test statistic f"}
                or re.search(rf"\b{_UNSIGNED_STATISTIC}$", words)
                or re.match(rf"{_UNSIGNED_STATISTIC}\b", words)
                or re.search(r"(?:[,;:]\s*|\()(?:F|p|SE)\)?\s*$", label, re.I)):
            return True
    return False


def _unsigned_selector(mapping: ExtractionMapping, check: Callable[..., bool] = _unsigned) -> bool:
    selector = mapping.selector
    if mapping.kind == "json_pointer":
        pointer = selector.get("pointer")
        return isinstance(pointer, str) and check(*pointer.split("/"))
    if mapping.kind == "rds_path":
        steps = selector.get("path", selector.get("steps"))
        return isinstance(steps, list) and any(check(step, step.get("row"), step.get("col"))
                                               for step in steps if isinstance(step, Mapping))
    return check(_selector_axis(selector, "col"), _selector_axis(selector, "row"))


def absolute_column(mapping: ExtractionMapping) -> bool:
    """A magnitude already selected from the output needs no sign transformation."""
    if mapping.kind not in {"csv_cell", "tsv_cell", "xlsx_cell", "html_table"}:
        return False
    try:
        col = _selector_axis(mapping.selector, "col")
    except _ExtractionError:
        return False
    if isinstance(col, Mapping):
        col = col.get("key", col.get("label"))
    return isinstance(col, str) and bool(re.match(r"^(?:abs|absolute)[_ .-]", col.strip(), re.I))


_UNDIRECTED = re.compile(r"\b(?:differ(?:s|ed)? by|(?:difference|gap) (?:of|between|in|was|is)|absolute difference)\b", re.I)
_CLAUSE = re.compile(r";|,\s+|\b(?:whereas|while|but|yet)\b", re.I)
_AND = re.compile(r"\band\b", re.I)
_LIST_GAP = re.compile(r"\s*(?:%|(?:percentage )?points?)?\s*(?:,|,?\s*\band\b)\s*", re.I)
_P_NOTE = re.compile(r"\(\s*(?:(?:both|all)\s+)?ps?\s*[<=>≤≥]+\s*\d*\.?\d+\s*\)", re.I)
_DIRECTION = re.compile(r"\b(?:high(?:er|est)|low(?:er|est)|greater|less|more|fewer|larger|smaller|better|worse|minus|"
                        r"above|below|positive|negative|increase\w*|decrease\w*|exceed\w*|declin\w*|reduc\w*|rise|fell|"
                        r"chang(?:e[ds]?|ing)|from|(?:pre|before|baseline|start|initial|time \w+|T\d+) to|"
                        r"subtract\w*|relative to|versus|vs|gain\w*|loss\w*|drop\w*|rose|fall\w*)\b|[<>≤≥−]|\w\s+[-–]\s+\w|\b\w[-–]\w\b"
                        r"|(?<!\w)[+–—-]\s*\.?\d", re.I)
_NOT_ESTIMATE = re.compile(r"\b(?:p|F|t|z|SE|SD|df|CI|interval|bound\w*|upper|lower|low|high|LL|UL|lcl|ucl|lwr|upr|limit\w*|statistic|"
                           r"ratio|variance|standard (?:error|deviation)|std err|percentile|quantile)\b", re.I)


def _not_estimate(*labels: object) -> bool:
    names = (label.get("key", label.get("label")) if isinstance(label, Mapping) else label for label in labels)
    return _unsigned(*labels) or any(_NOT_ESTIMATE.search(name.replace("_", " ")) for name in names if isinstance(name, str))


def _cited_text(target: Target, passages: Passages) -> str:
    """Read refs in order. A journal footer and running title can interrupt a list at a page break."""
    parts = []
    for ref in target.refs:
        part = " ".join(passages.text(ref).split())
        title = re.match(r"^(?:[^\d]{1,100}?\s+)?(?=and\s+\.?\d)", part, re.I)
        # A bare "and <number>" can join explicit refs, but can't justify reading an uncited sentence.
        if title and (parts or title[0]):
            previous = parts[-1] if parts else " ".join(passages.previous_sentence(ref).split())
            footer = re.search(r"(?<=\d)\s+([^\d]{1,100}\(.{1,15}?\).{0,100}?)\b10\.\d{4,9}/\S+\s*\|\s*\d+$", previous)
            if footer and not _DIRECTION.search(footer[1] + " " + title[0]):
                if parts:
                    parts.pop()
                part = previous[:footer.start()] + " " + part[title.end():]
        parts.append(part)
    return " ".join(parts).strip()


def unclear_sign(target: Target, mapping: ExtractionMapping, passages: Passages) -> bool:
    """A sign-only mismatch can be unresolved, never verified, on this evidence."""
    if mapping.direction or not target.printed or target.printed.startswith(("+", "-")):
        return False
    try:
        if _unsigned(target.role, target.description, target.unit) or _unsigned_selector(mapping):
            return False
        text = _P_NOTE.sub("", _cited_text(target, passages)).strip()
    except (ApiError, OSError, ValueError):
        return False
    return bool(text) and not _DIRECTION.search(text)


def _value_clauses(text: str, value: Decimal) -> list[str]:
    """Locate the claim by its printed number alone, without consulting the code's output.

    Split only between numbers. Keep qualifiers like 'A was higher, corresponding to a difference of ...'.
    """
    clauses = []
    start = end = 0
    found = False
    directional = _DIRECTION.search(text)
    for left, right, number in table_layout.numbers_in(text):
        if end and _LIST_GAP.fullmatch(text, end, left):
            # A bare coordinated number shares both the cue and any directional qualification.
            if directional and (found or number == value):
                return [text]
        elif end and (boundary := _CLAUSE.search(text, end, left) or _AND.search(text, end, left)):
            if found:
                clauses.append(text[start:boundary.start()])
            start, found = boundary.end(), False
        found |= number == value
        end = right
    if found:
        clauses.append(text[start:])
    return clauses


def undirected_wording(target: Target, mapping: ExtractionMapping, passages: Passages | None) -> str | None:
    """Return only a fixed, number-free cue. Neither the passage nor a reason based on its contents goes to the agent."""
    if (target.type != "number" or target.comparator not in (None, "=", "~") or mapping.reversed_contrast
            or (target.role or "point").casefold() not in {"point", "estimate", "difference", "mean_difference", "coefficient"}
            or _not_estimate(target.description, target.unit)):
        return None
    try:
        if _unsigned_selector(mapping, _not_estimate):
            return None
        text = _cited_text(target, passages) if passages else ""
    except (ApiError, OSError, ValueError):
        return None
    if text:
        value = Decimal(target.printed or str(target.expected)).copy_abs()
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", _P_NOTE.sub("", text))
        clauses = [clause for sentence in sentences for clause in _value_clauses(sentence, value)]
    else:
        # A parenthetical list of the two groups in a description does not specify a subtraction order.
        clauses = [re.sub(r"\([^()]*\)", lambda m: re.sub(r"\b(?:vs|versus)\b", "", m[0], flags=re.I), target.description)]
    wording = None
    for clause in clauses:
        clause = " ".join(clause.split())
        cue = _UNDIRECTED.search(clause)
        if not cue or _DIRECTION.search(clause) or _not_estimate(clause):
            return None  # including conflicting uses of the same printed number
        if cue[0].casefold().endswith(" in") and not re.search(r"\b(?:between|among|of)\b", clause[cue.end():], re.I):
            return None
        wording = cue[0]
    return wording


def compatible(target: Target, mapping: ExtractionMapping, passages: Passages | None = None) -> bool:
    return mapping_problem(target, mapping, passages) is None


#: Mapping fields a selector never reads. Inside the selector they would be ignored without a word.
_MAPPING_FIELDS = ("reversed_contrast", "undirected_difference", "unit", "specification_status", "specification_note",
                   "uses_shipped_intermediate")


def mapping_problem(target: Target, mapping: ExtractionMapping, passages: Passages | None = None) -> str | None:
    """Admission and run diagnostics can reach the assistant. Report structure, never the printed answers."""
    kind = mapping.kind
    if misplaced := [k for k in _MAPPING_FIELDS if k in mapping.selector]:
        return f"{', '.join(misplaced)} belong{'s' if len(misplaced) == 1 else ''} on the mapping, next to its selector, not inside it."
    mismatch = f"A {target.type} target cannot use {kind}." + (" Use figure_file." if target.type == "figure" else "")
    try:
        if direction := mapping.undirected_difference:
            wording = undirected_wording(target, mapping, passages)
            if not wording or wording.casefold() != direction.paper_wording.casefold():
                return "The wording and labels must establish a difference without direction for a signed point estimate."
        if rev := mapping.reversed_contrast:
            if (target.type != "number" or _unsigned(target.role, getattr(target, "description", ""), rev.code_label, rev.paper_wording)
                    or _unsigned_selector(mapping)):
                return "Reverse only signed estimates, t, z or interval limits with compatible labels."
        if kind == "html_table" and not _html_cell(mapping.selector):
            return None if target.type == "table" else mismatch
    except _ExtractionError:
        return f"Invalid row or column selection for {kind}."
    if kind == "table_cells":
        if target.type != "table":
            return mismatch
        selector = TableCellsSelector.model_validate(mapping.selector)
        expected = [row[int(selector.omit_row_labels):] for row in target.expected[int(selector.omit_header):]]
        if list(map(len, selector.cells)) != list(map(len, expected)):
            first = next((f" Grid row {i} needs {len(e)} slots, received {len(c)}."
                          for i, (e, c) in enumerate(zip(expected, selector.cells), 1) if len(e) != len(c)), "")
            return (f"Expected {table_layout.shape(expected)} after header and row label omissions. "
                    f"The cells grid has {table_layout.shape(selector.cells)}.{first} Include blank slots.")
        if not any(cell.strip() for row in expected for cell in row):
            return "The selected grid is blank. Check omit_header and omit_row_labels."
        for x in selector.not_produced:
            if not expected[x.row][x.col].strip():
                return f"Blank slot ({x.row}, {x.col}) cannot be listed in not_produced."
        for x in selector.not_checked:
            if not any(table_layout.numbers_in(expected[x.row][x.col])):
                return f"Only printed numeric results with missing parts or ambiguous sources can be not_checked. Check slot ({x.row}, {x.col})."
        for i, row in enumerate(selector.cells, int(selector.omit_header)):
            for j, address in enumerate(row, int(selector.omit_row_labels)):
                if isinstance(address, TableCellParts):
                    count = len(table_layout.combined_tokens(target.expected[i][j]))
                    if len(address.parts) != count:
                        return (f"Paper row {i + 1}, column {j + 1} needs {count} parts, received {len(address.parts)}."
                                if count else f"Paper row {i + 1}, column {j + 1} is not a combined numeric cell. Use a single address.")
                    continue
                if address and (rev := address.reversed_contrast):
                    header = target.expected[0][j] if i and j < len(target.expected[0]) else None
                    label = target.expected[i][0] if j else None
                    axes = (address.col, address.row) if isinstance(address, CellAddress) else ()
                    if _unsigned(*axes, header, label, rev.code_label, rev.paper_wording):
                        return f"Cannot reverse an unsigned statistic at paper row {i + 1}, column {j + 1}."
        return None
    required = {"figure_file": "figure", "categorical_predicate": "categorical", "derived_value": "number",
                "csv_table": "table", "tsv_table": "table", "xlsx_table": "table"}.get(kind)
    if required:
        return None if target.type == required else mismatch
    # An RDS path can resolve to a scalar or a table. JSON pointers only publish scalar values.
    if target.type in {"number", "categorical"} or (kind == "rds_path" and target.type == "table"):
        return None
    return mismatch


def _index(selection: Any, keys: Sequence, *, axis: str, skip_label: bool = False) -> int:
    if isinstance(selection, Mapping) and len(selection) == 1:
        name, selection = next(iter(selection.items()))
        if ((name == "index" and type(selection) is not int) or
                (name in {"key", "label"} and not isinstance(selection, str)) or
                name not in {"index", "key", "label"}):
            raise _ExtractionError("invalid_selector", f"Invalid {axis} selector.")
    if type(selection) is int and selection >= 0:
        if selection < len(keys):
            return selection
        raise _ExtractionError("missing_match", f"The {axis} index is out of bounds.")
    if not isinstance(selection, str):
        raise _ExtractionError("invalid_selector", f"Select a {axis} by exact label or non-negative index.")
    matches = [i for i, key in enumerate(keys) if key == selection and (i != 0 or not skip_label)]
    if not matches:
        raise _ExtractionError("missing_match", f"The {axis} label {selection!r} was not found.")
    if len(matches) > 1:
        raise _ExtractionError("ambiguous_match", f"The {axis} label {selection!r} is duplicated.")
    return matches[0]


def _number(token: str) -> Cell:
    value = token.strip()
    if _GROUPED_NUMBER.fullmatch(value):
        value = value.replace(",", "")
    if not _NUMBER.fullmatch(value):
        return token
    if "." not in value and "e" not in value.lower() and len(value) < 400:
        return int(value)
    parsed = float(value)
    # The comparison layer reads the decimal spelling. A float can create a false tie or cross a strict bound.
    return parsed if math.isfinite(parsed) and Decimal(repr(parsed)) == Decimal(value) else token


def _table_keys(grid: list[list[str | None]], header: bool, row_labels: bool) -> tuple[list, list]:
    if not grid or not grid[0]:
        raise _ExtractionError("missing_match", "The artifact contains no table cells.")
    row_keys = [row[0] if row and row_labels else None for row in grid]
    width = max(map(len, grid))
    if len(grid) * width > _MAX_CELLS:
        raise _ExtractionError("artifact_too_large", "The table exceeds the cell limit.")
    col_keys = [(grid[0][i] if header and i < len(grid[0]) else None) for i in range(width)]
    return row_keys, col_keys


def _cell_token(grid: list[list[str | None]], row: Any, col: Any, keys: tuple[list, list], header: bool,
                seen: set[tuple[int, int]] | None = None) -> str:
    r = _index(row, keys[0], axis="row", skip_label=header)
    c = _index(col, keys[1], axis="column")
    if seen is not None:
        # A label and an index can address the same cell despite passing static validation.
        if (r, c) in seen:
            raise _ExtractionError("invalid_selector", "Each part must read a different source cell.")
        seen.add((r, c))
    token = grid[r][c] if c < len(grid[r]) else None
    if token is None:
        raise _ExtractionError("missing_match", "The selected table cell has no cached value.")
    return token


def _table_result(grid: list[list[str | None]], selector: Mapping, *, cell: bool) -> dict[str, Any]:
    header = selector.get("header", True)
    row_labels = selector.get("row_labels", True)
    if type(header) is not bool or type(row_labels) is not bool:
        raise _ExtractionError("invalid_selector", "header and row_labels must be booleans.")
    row_keys, col_keys = _table_keys(grid, header, row_labels)
    row, col = _selector_axis(selector, "row"), _selector_axis(selector, "col")

    def get(row_index: int, col_index: int) -> str | None:
        return grid[row_index][col_index] if col_index < len(grid[row_index]) else None

    if cell:
        token = _cell_token(grid, row, col, (row_keys, col_keys), header)
        return {"value": _number(token), "raw_token": token}

    def indices(single: Any, plural: Any, keys: list, axis: str, leading: bool) -> list[int]:
        if plural is None and single is _MISSING:
            return list(range(len(keys)))
        if plural is not None and (single is not _MISSING or not isinstance(plural, list) or not plural):
            raise _ExtractionError("invalid_selector", f"Provide one {axis} selector or a non-empty list.")
        entries = [single] if plural is None else plural
        selected = [_index(key, keys, axis=axis, skip_label=axis == "row" and header) for key in entries]
        if len(set(selected)) != len(selected):
            raise _ExtractionError("invalid_selector", f"The {axis} slice selects the same index twice.")
        if leading:
            return [0, *(i for i in selected if i != 0)]
        return selected

    rows = indices(row, selector.get("rows"), row_keys, "row", header)
    cols = indices(col, selector.get("cols", selector.get("columns")), col_keys, "column", row_labels)
    table: list[list[Cell]] = []
    for r in rows:
        result = []
        for c in cols:
            token = get(r, c)
            if token is None or (header and r == 0) or (row_labels and c == 0):
                result.append(token)
            else:
                result.append(_number(token) if token != "" else None)
        table.append(result)
    return {"table": table}


def _delimited(data: bytes, kind: str) -> list[list[str | None]]:
    text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", newline="")
    rows: list[list[str | None]] = []
    count = 0
    for row in csv.reader(text, delimiter="\t" if kind.startswith("tsv") else ",", strict=True):
        count += len(row) + 1
        if count > _MAX_CELLS:
            raise _ExtractionError("artifact_too_large", "The table exceeds the cell limit.")
        rows.append(row)
    return rows


_PREDICATE_OPS = {"<": operator.lt, "<=": operator.le, "=": operator.eq, ">=": operator.ge, ">": operator.gt}


def _measured(token: str) -> Printed | None:
    """A token read as a measured number, as the comparison reads it ("0.26", "−0.26", "1,250.50", "0.26*", "9.7%", "= 0.26");
    None for a bound, an approximation or text."""
    try:
        printed = parse_printed(token)
    except ValueError:
        return None
    return printed if printed.comparator in (None, "=") else None


def _rounded(printed: Printed) -> tuple[Decimal, Decimal]:
    return printed_interval(printed.value, printed.quantum)


_INF = Decimal("Infinity")


@dataclass(frozen=True)
class _Operand:
    """What an operand is known to be: the closed interval [lo, hi] (lo may be -∞, hi +∞). A delimited cell in a predicate is exact. An HTML or console print
    stands for every value that rounds to it, or that satisfies the bound it prints."""

    lo: Decimal
    hi: Decimal
    text: str
    value: Decimal | None = None  # the printed number (None: a bound)
    lo_open: bool = False  # a strict bound ("> 0.05") excludes its endpoint; a combination keeps none (fail-closed)
    hi_open: bool = False

    @property
    def exact(self) -> bool:
        return self.lo == self.hi


def _printed_operand(token: str, where: str) -> _Operand:
    """An HTML or console print, read as the comparison reads it: every value that rounds to it, or that satisfies the bound it prints."""
    text = token.strip()
    try:
        printed = parse_printed(text)
    except ValueError as error:
        raise _ExtractionError("invalid_predicate_operand", f"A printed operand in {where} is not a number: {error}") from error
    if printed.comparator in {"<", "<="}:
        return _Operand(-_INF, printed.value, f"{text} ({where})", hi_open=printed.comparator == "<")
    if printed.comparator in {">", ">="}:
        return _Operand(printed.value, _INF, f"{text} ({where})", lo_open=printed.comparator == ">")
    if printed.comparator not in (None, "="):
        raise _ExtractionError("invalid_predicate_operand", "A printed operand must be a number or a printed bound (< x, > x).")
    return _Operand(*_rounded(printed), f"{text} ({where})", printed.value)


def _scale(weight: Decimal, lo: Decimal, hi: Decimal) -> tuple[Decimal, Decimal]:
    if weight == 0:
        return Decimal(0), Decimal(0)
    return (weight * lo, weight * hi) if weight > 0 else (weight * hi, weight * lo)


def _abs(lo: Decimal, hi: Decimal) -> tuple[Decimal, Decimal]:
    if lo >= 0:
        return lo, hi
    if hi <= 0:
        return -hi, -lo
    return Decimal(0), max(-lo, hi)


def _digits(*xs: Decimal) -> int:
    """A context precision under which sums and products of ``xs`` are exact (at least 200)."""
    return max(200, sum(len(x.as_tuple().digits) + abs(x.adjusted()) + 2 for x in xs if x.is_finite()) * 2)


def _combine(read: Callable[[CombinationTerm], _Operand], terms: Sequence[CombinationTerm], absolute: bool = False) -> _Operand:
    """Σ weight × operand, exactly: the interval it may lie in (a weight scales an operand's rounding too), the sum of the
    printed numbers, and the expression with every operand."""
    lo = hi = total = Decimal(0)
    parts = []
    read_terms = [(term, read(term), predicate_number(term.weight)) for term in terms]
    with localcontext() as ctx:
        ctx.prec = _digits(*(x for _, o, w in read_terms for x in (o.lo, o.hi, w)))
        for term, o, weight in read_terms:
            a, b = _abs(o.lo, o.hi) if term.abs else (o.lo, o.hi)
            a, b = _scale(weight, a, b)
            lo, hi = lo + a, hi + b
            total = None if total is None or o.value is None else total + weight * (abs(o.value) if term.abs else o.value)
            parts.append(f"{term.weight}×{f'|{o.text}|' if term.abs else o.text}")
        if absolute:
            lo, hi = _abs(lo, hi)
            total = None if total is None else abs(total)
    expression = " + ".join(parts)
    return _Operand(lo, hi, f"|{expression}|" if absolute else expression, total)


def _extreme(aggregate: str, operands: list[_Operand]) -> _Operand:
    # Both functions are monotone in every input. Different operands can determine the two endpoints.
    pick = min if aggregate == "min" else max
    values = [o.value for o in operands if o.value is not None]
    value = pick(values) if len(values) == len(operands) else None
    return _Operand(pick(o.lo for o in operands), pick(o.hi for o in operands),
                    f"{aggregate}({', '.join(o.text for o in operands)})", value)


def _plain(value: Decimal) -> str:
    return format(value, "f")


def _interval(lo: Decimal, hi: Decimal) -> list[str]:
    with localcontext() as ctx:
        ctx.prec = _digits(lo, hi)
        return [_plain(lo.normalize()), _plain(hi.normalize())]


def _decide(op: str, left: _Operand, right: _Operand) -> bool | None:
    """The condition's truth for every value the operands may stand for, or None when the printed precision can't decide it."""
    with localcontext() as ctx:
        ctx.prec = _digits(left.lo, left.hi, right.lo, right.hi)
        low, high = left.lo - right.hi, left.hi - right.lo  # the difference left − right
    low_open, high_open = left.lo_open or right.hi_open, left.hi_open or right.lo_open  # an open end excludes that value
    below = high < 0 or (high == 0 and high_open)  # every difference is negative
    above = low > 0 or (low == 0 and low_open)  # every difference is positive
    if op == "=":
        return True if left.exact and right.exact and left.lo == right.lo else False if below or above else None
    holds = {"<": below, "<=": high <= 0, ">": above, ">=": low >= 0}[op]
    fails = {"<": low >= 0, "<=": above, ">": high <= 0, ">=": below}[op]
    return True if holds else False if fails else None


def _show(o: _Operand) -> str:
    if o.exact:
        return _plain(o.lo)
    return f"[{_plain(o.lo.normalize()) if o.lo.is_finite() else '-∞'}, {_plain(o.hi.normalize()) if o.hi.is_finite() else '∞'}]"


def _compound_table(data: bytes, selector: TableCellsSelector | CategoricalPredicateSelector | DerivedValueSelector,
                    console: Callable[[ConsoleSelection], str] | None = None, *, primary: str = "",
                    read_artifact: Callable[[str], bytes] | None = None,
                    root: Path | None = None, cache: ExtractionCache | None = None) -> dict[str, Any]:
    """Each table is identified by its file and, for HTML, its zero-based index."""
    if isinstance(selector, DerivedValueSelector):
        selector = selector.root
    parsed = {}

    def source(cell: TableSource) -> tuple[str, int | None]:
        path = cell.artifact_relpath or primary
        index = cell.table_index
        return path, 0 if index is None and _is_html(path) else index

    def read(cell: TableSource | ConsoleOperand, seen: dict | None = None) -> str:
        if isinstance(cell, ConsoleOperand):
            if console is None:
                raise _ExtractionError("invalid_selector", "A console source needs the step's logs.")
            return console(cell.console)
        key = source(cell)
        path, index = key
        if key not in parsed:
            if path != primary and not read_artifact:
                raise _ExtractionError("artifact_missing", "No source for the additional table.")
            content = data if path == primary else read_artifact(path)
            fmt = selector.format
            if path != primary and Path(path).suffix.lower() in {".tsv", ".csv"}:
                fmt = Path(path).suffix.lower()[1:]
            if index is not None:
                grid = cache.get_html_grid(root, path, content, {"table_index": index}) if cache and root else _html_grid(content, {"table_index": index})
            else:
                grid = cache.get_delimited(root, path, content, fmt) if cache and root else _delimited(content, fmt)
            parsed[key] = grid, (cache.get_table_keys(root, path, fmt if index is None else f"html:{index}", grid, selector.header, selector.row_labels)
                                 if cache and root else _table_keys(grid, selector.header, selector.row_labels))
        grid, keys = parsed[key]
        return _cell_token(grid, cell.row, cell.col, keys, selector.header, seen.setdefault(key, set()) if seen is not None else None)

    if isinstance(selector, TableCellsSelector):
        def result(cell: TableSource | ConsoleOperand | TableCellParts | None) -> Cell:
            if not isinstance(cell, TableCellParts):
                return _number(read(cell)) if cell is not None else None
            # Keep full decimal precision and unambiguous boundaries in the ordinary string output cell.
            tokens = []
            seen = {}
            for index, part in enumerate(cell.parts, 1):
                token = read(part, seen).strip()
                if token.startswith("(") and token.endswith(")"):
                    token = token[1:-1]
                try:
                    number = parse_printed(token)
                except ValueError as exc:
                    raise _ExtractionError("invalid_extracted_value", f"Part {index} must supply one numeric value.") from exc
                tokens.append((number.comparator or "") + number.token)
            return ", ".join(tokens)

        return {"table": [[result(cell) for cell in row] for row in selector.cells]}

    def cell_operand(cell: TableSource) -> _Operand:
        token = read(cell).strip()
        path, index = source(cell)
        if index is not None:
            return _printed_operand(token, f"{path}, table_index={index}")
        text = token if path == primary else f"{token} ({path})"
        try:
            x = predicate_number(token)
        except ValueError as error:
            raise _ExtractionError("invalid_predicate_operand", str(error)) from error
        if isinstance(selector, DerivedCombination) and re.search(r"[.eE]", token):
            # Only the original derived sum rounds delimited decimal cells. Aggregates and predicates take them as written.
            return _Operand(*_rounded(parse_printed(token)), text, x)
        return _Operand(x, x, text, x)

    def console_operand(selection: ConsoleSelection) -> _Operand:
        if console is None:
            raise _ExtractionError("invalid_selector", "Console operands need the step's logs.")
        return _printed_operand(console(selection), selection.artifact_relpath)

    def term_operand(term: CombinationTerm) -> _Operand:
        return cell_operand(term.cell) if term.cell is not None else console_operand(term.console)

    def operand(side: TableSource | LinearCombination | ConsoleOperand | str) -> _Operand:
        if isinstance(side, LinearCombination):
            o = _combine(term_operand, side.terms, side.abs)
            return _Operand(o.lo, o.hi, f"{o.text} = {_show(o)}")
        if isinstance(side, ConsoleOperand):
            return console_operand(side.console)
        if isinstance(side, TableSource):
            return cell_operand(side)
        x = predicate_number(side)
        return _Operand(x, x, side, x)

    if isinstance(selector, (DerivedCombination, ExtremeSelector)):
        if isinstance(selector, DerivedCombination):
            o = _combine(term_operand, selector.terms, selector.abs)
        else:
            o = _extreme(selector.aggregate, [operand(side) for side in selector.operands])
        if o.value is None:
            raise _ExtractionError("invalid_predicate_operand", "A derived value needs plain numbers, not printed bounds.")
        if not math.isfinite(float(o.value)) or (o.value != 0 and float(o.value) == 0):
            raise _ExtractionError("invalid_predicate_operand", "The derived value is too large or too small to record.")
        return {"value": _number(_plain(o.value)), "raw_token": _plain(o.value), "interval": None if o.exact else _interval(o.lo, o.hi),
                "operand_values": [(_plain(o.value), o.text)]}

    operands: list[tuple[str, str]] = []
    matches: list[bool | None] = []
    conditions = selector.conditions if isinstance(selector, CountSelector) else selector.all_conditions
    for condition in conditions:
        left, right = operand(condition.left), operand(condition.right)
        matches.append(_decide(condition.op, left, right))
        operands.append((left.text, right.text))
    undecided = ", ".join(str(i + 1) for i, m in enumerate(matches) if m is None)
    if isinstance(selector, CountSelector) or selector.outcomes is None:
        if undecided:
            raise _ExtractionError("insufficient_precision", f"The printed precision of an operand can't decide condition {undecided}.")
        if isinstance(selector, CountSelector):
            count = matches.count(True)
            expression = ", ".join(f"{left} {condition.op} {right}" for condition, (left, right) in zip(conditions, operands))
            return {"value": count, "raw_token": str(count), "operand_values": [(str(count), f"count({expression})")]}
        return {"value": selector.when_true if all(matches) else selector.when_false, "operand_values": operands}
    # each outcome must be established by its own conditions: a label is given only when exactly one outcome holds. An outcome
    # fails if any of its conditions fails, so an undecided condition matters only in an outcome that no condition rules out
    held, open_, blamed, start = [], [], [], 0
    for outcome in selector.outcomes:
        own = matches[start:start + len(outcome.conditions)]
        if all(m is True for m in own):
            held.append(outcome.label)
        elif False not in own:
            open_.append(outcome.label)
            blamed += [str(start + i + 1) for i, m in enumerate(own) if m is None]
        start += len(outcome.conditions)
    shown = "; ".join(f"{left} vs {right}" for left, right in operands)
    if len(held) > 1:
        raise _ExtractionError("unresolved_outcome", f"The conditions of {' and '.join(repr(x) for x in held)} all hold, so the "
                               f"mapping can't tell those answers apart. Operands: {shown}.")
    if open_:  # several holding is unresolved whatever the open ones give; otherwise one might still hold
        raise _ExtractionError("insufficient_precision", f"The printed precision of an operand can't decide condition {', '.join(blamed)}, "
                               f"so it can't tell whether {', '.join(repr(x) for x in open_)} holds.")
    if not held:
        raise _ExtractionError("unresolved_outcome", "No outcome's conditions all hold, so the output establishes none of the mapped "
                               f"answers ({', '.join(repr(o.label) for o in selector.outcomes)}). Operands: {shown}.")
    return {"value": held[0], "operand_values": operands}


def _json_object(pairs: list[tuple]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _ExtractionError("ambiguous_match", f"JSON object key {key!r} is duplicated.")
        obj[key] = value
    return obj


def _json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise _ExtractionError("invalid_artifact", "JSON contains a non-finite numeric value.")
    return value


def _json_decimal(raw: str) -> float | str:
    value = _json_float(raw)
    return value if Decimal(repr(value)) == Decimal(raw) else raw


def _pointer(data: bytes, pointer: Any, *, root: Path | None = None, relative: str = "",
             cache: ExtractionCache | None = None) -> dict[str, Any]:
    if not isinstance(pointer, str) or pointer and not pointer.startswith("/"):
        raise _ExtractionError("invalid_selector", "JSON Pointer must be empty or begin with '/'.")
    node = (cache.get_json(root, relative, data) if cache and root
            else json.loads(data, object_pairs_hook=_json_object, parse_float=_json_decimal, parse_constant=_json_float))
    tokens = pointer[1:].split("/") if pointer else []
    for token in tokens:
        if re.search(r"~(?![01])", token):
            raise _ExtractionError("invalid_selector", "JSON Pointer contains an invalid '~' escape.")
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]*", token) and len(token) <= len(str(len(node))):
            index = int(token)
            if index >= len(node):
                raise _ExtractionError("missing_match", f"JSON array index {token!r} is out of bounds.")
            node = node[index]
        else:
            raise _ExtractionError("missing_match", f"JSON Pointer token {token!r} was not found.")
    return {"value": node}


_XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_CELL_ADDRESS = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")


def _xml(data: bytes) -> etree._Element:
    return etree.fromstring(data, parser=etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))


def _rich_text(node: etree._Element) -> str:
    q = _XLSX_NS
    return "".join(part.text or "" for part in [*node.findall(q + "t"), *node.findall(f"{q}r/{q}t")])


def _coordinates(address: Any) -> tuple[int, int]:
    match = _CELL_ADDRESS.fullmatch(address.upper()) if isinstance(address, str) else None
    if not match:
        raise _ExtractionError("invalid_selector", f"Invalid spreadsheet cell address {address!r}.")
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - ord("A") + 1
    row = int(match[2])
    if row > 1_048_576 or column > 16_384:
        raise _ExtractionError("invalid_selector", f"Spreadsheet address {address!r} is out of bounds.")
    return row - 1, column - 1


def _xlsx(data: bytes, selector: Mapping) -> dict[tuple[int, int], str | None]:
    q = _XLSX_NS
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        infos = book.infolist()
        names = {info.filename for info in infos}
        if len(names) != len(infos):
            raise _ExtractionError("ambiguous_match", "The XLSX contains duplicate ZIP entries.")
        if sum(info.file_size for info in infos) > 4 * MAX_ARTIFACT_BYTES:
            raise _ExtractionError("artifact_too_large", "The expanded XLSX exceeds the size limit.")

        def read(name: str) -> etree._Element:
            info = book.getinfo(name)
            if info.file_size > MAX_ARTIFACT_BYTES:
                raise _ExtractionError("artifact_too_large", f"The expanded XLSX part {name!r} exceeds the size limit.")
            return _xml(book.read(info))

        sheets = read("xl/workbook.xml").findall(f"{q}sheets/{q}sheet")
        sheet = _index(selector.get("sheet", selector.get("sheet_name", selector.get("sheet_index", 0))),
                       [node.get("name") for node in sheets], axis="sheet")
        rid = sheets[sheet].get(_REL_NS + "id")
        rels = [node for node in read("xl/_rels/workbook.xml.rels")
                if node.get("Id") == rid and (node.get("Type") or "").endswith("/worksheet")]
        if len(rels) != 1 or rels[0].get("TargetMode") == "External":
            raise _ExtractionError("invalid_artifact", "The XLSX worksheet relationship is missing or invalid.")
        target = rels[0].get("Target", "")
        member = posixpath.normpath(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
        if not member.startswith("xl/"):
            raise _ExtractionError("invalid_artifact", "The XLSX worksheet target is outside the workbook.")
        shared = ([_rich_text(node) for node in read("xl/sharedStrings.xml").findall(q + "si")]
                  if "xl/sharedStrings.xml" in names else [])
        cells = {}
        for node in read(member).iterfind(f"{q}sheetData/{q}row/{q}c"):
            coordinate = _coordinates(node.get("r"))
            if coordinate in cells:
                raise _ExtractionError("ambiguous_match", "The XLSX contains a duplicate cell address.")
            kind = node.get("t")
            value = node.findtext(q + "v")
            if kind == "s" and value is not None:
                if not value.isascii() or not value.isdecimal() or len(value) > len(str(len(shared))):
                    raise _ExtractionError("invalid_artifact", "The XLSX shared string index is invalid.")
                index = int(value)
                if index >= len(shared):
                    raise _ExtractionError("invalid_artifact", "The XLSX shared string index is out of bounds.")
                value = shared[index]
            elif kind == "inlineStr":
                inline = node.find(q + "is")
                value = _rich_text(inline) if inline is not None else None
            elif kind == "b" and value in {"0", "1"}:
                value = "TRUE" if value == "1" else "FALSE"
            elif kind == "e":
                value = None
            cells[coordinate] = value
            if len(cells) > _MAX_CELLS:
                raise _ExtractionError("artifact_too_large", "The XLSX exceeds the cell limit.")
    return cells


def _xlsx_result(data: bytes, selector: Mapping, *, cell: bool, root: Path | None = None, relative: str = "",
                 cache: ExtractionCache | None = None) -> dict[str, Any]:
    cells, cached_grid = cache.get_xlsx(root, relative, data, selector) if cache and root else (_xlsx(data, selector), None)
    if cell and "cell" in selector:
        if _selector_axis(selector, "row") is not _MISSING or _selector_axis(selector, "col") is not _MISSING:
            raise _ExtractionError("invalid_selector", "Specify a cell address or a row and column.")
        token = cells.get(_coordinates(selector["cell"]))
        if token is None:
            raise _ExtractionError("missing_match", "The selected XLSX cell has no cached value.")
        return {"value": _number(token), "raw_token": token}
    if not cells:
        raise _ExtractionError("missing_match", "The XLSX worksheet has no cells.")
    if cached_grid is not None:
        grid = cached_grid
    else:
        height = max(r for r, _ in cells) + 1
        width = max(c for _, c in cells) + 1
        if height * width > _MAX_CELLS:
            raise _ExtractionError("artifact_too_large", "The expanded XLSX table exceeds the cell limit.")
        grid = [[None] * width for _ in range(height)]
        for (r, c), value in cells.items():
            grid[r][c] = value
        if cache and root:
            cache.set_xlsx_grid(root, relative, selector, grid)
    return _table_result(grid, selector, cell=cell)


def _html_parse(data: bytes) -> Any:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        source = data  # Let libxml use the document's declared encoding.
    return html.fromstring(source, parser=html.HTMLParser(no_network=True))


def _html_grid(data: bytes, selector: Mapping, *, page: Any = None) -> list[list[str | None]]:
    if page is None:
        page = _html_parse(data)
    tables = list(page.iter("table"))
    caption = selector.get("caption_substring", selector.get("caption_contains", selector.get("caption")))
    index = selector.get("table_index")
    if caption is not None:
        if index is not None or not isinstance(caption, str) or not caption:
            raise _ExtractionError("invalid_selector", "Select an HTML table by index or a non-empty caption substring.")
        tables = [table for table in tables if any(caption in node.text_content() for node in table.findall("caption"))]
        if len(tables) > 1:
            raise _ExtractionError("ambiguous_match", "More than one HTML table matches the caption.")
    if type(index) is int and not 0 <= index < len(tables):
        raise _ExtractionError("missing_match", f"HTML table_index {index} is out of bounds. Found {len(tables)} tables (zero-based).")
    table_index = _index(0 if index is None else index, [None] * len(tables), axis="table")
    table = tables[table_index]
    rows = table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")
    grid: list[dict[int, str | None]] = [{} for _ in rows]
    count = len(rows)
    if count > _MAX_CELLS:
        raise _ExtractionError("artifact_too_large", "The HTML table exceeds the cell limit.")
    for r, row in enumerate(rows):
        col = 0
        for cell in row.xpath("./th | ./td"):
            span = [cell.get(attr, "1") for attr in ("rowspan", "colspan")]
            if any(not re.fullmatch(r"[1-9][0-9]{0,5}", s) for s in span) or cell.find(".//table") is not None:
                raise _ExtractionError("invalid_artifact", "The HTML table contains an unsupported cell span or nested table.")
            height, width = map(int, span)
            count += height * width
            if count > _MAX_CELLS:
                raise _ExtractionError("artifact_too_large", "The HTML table exceeds the cell limit.")
            while col in grid[r]:
                col += 1
            if r + height > len(grid):
                raise _ExtractionError("invalid_artifact", "An HTML cell span extends outside the table.")
            for dest in grid[r:r + height]:
                for c in range(col, col + width):
                    if c in dest:
                        raise _ExtractionError("ambiguous_match", "HTML table cell spans overlap.")
                    dest[c] = None
            grid[r][col] = cell.text_content().strip()
            col += width
    widths = [max(row, default=-1) + 1 for row in grid]
    if len(grid) * max(widths, default=0) > _MAX_CELLS:
        raise _ExtractionError("artifact_too_large", "The HTML table exceeds the cell limit.")
    return [[row.get(c) for c in range(width)] for row, width in zip(grid, widths)]


def _printed_result(token: str) -> dict:
    result = {"value": _number(token), "raw_token": token}
    if (printed := _measured(token)) is not None:  # a printed number stands for every value that rounds to it
        result["interval"] = _interval(*_rounded(printed))
    return result


def _regex_spec_key(spec_dict: dict[str, Any]) -> str:
    return json.dumps(spec_dict, sort_keys=True)


#: A runaway pattern never finishes, so the deadline need not be tight. It also covers starting Python and importing
#: this module, which a busy computer can slow by several seconds: 5 s failed whole batches of ordinary patterns.
REGEX_DEADLINE_S = 30


def _run_regex_batch(specs: list[dict[str, Any]], log_text: str, run_process: Callable | None) -> list[dict[str, Any]]:
    """Run one or more regex specs against ONE log file in a minimal stdlib-only child process under one deadline."""
    if not specs:
        return []
    runner = run_process or (lambda argv, **kwargs: sandbox.run(argv, capture_output=True, **kwargs))
    argv = [sys.executable, "-I", "-m", "reprocrowd._regex_worker"]
    payload = json.dumps({"specs": specs, "log": log_text}).encode("utf-8")
    try:
        result = runner(argv, input=payload, timeout=REGEX_DEADLINE_S, check=True)
    except subprocess.TimeoutExpired as error:
        raise _ExtractionError("extraction_timeout", "The log regex exceeded its execution deadline.") from error
    except subprocess.CalledProcessError as error:
        raise _ExtractionError("invalid_artifact", f"The log regex worker exited with status {error.returncode}.") from error
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as error:
        raise _ExtractionError("invalid_artifact", "The log regex worker returned invalid JSON.") from error
    if (not isinstance(data, dict) or not isinstance(data.get("results"), list)
            or len(data["results"]) != len(specs) or not all(isinstance(item, dict) for item in data["results"])):
        raise _ExtractionError("invalid_artifact", "The log regex worker returned an unexpected response.")
    return data["results"]


def _is_html(path: str) -> bool:
    return Path(path).suffix.lower() in {".htm", ".html"}


def _log(data: bytes, selector: Mapping, run_process: Callable | None, relative: str, *,
         root: Path | None = None, cache: ExtractionCache | None = None) -> dict[str, Any]:
    try:
        spec = LogRegexSelector.model_validate(dict(selector))
    except ValidationError as error:
        raise _ExtractionError("invalid_selector", "; ".join(e["msg"] for e in error.errors())) from error
    spec_dict = spec.model_dump(mode="json", exclude_none=True)
    spec_key = _regex_spec_key(spec_dict)
    cache_key = (root, relative, spec_key) if cache and root else None
    if cache_key is not None and cache_key in cache.regex_results:
        payload = cache.regex_results[cache_key]
    else:
        payload = _run_regex_batch([spec_dict], data.decode("utf-8-sig"), run_process)[0]
        if cache_key is not None:
            cache.regex_results[cache_key] = payload
    if "error_code" in payload:
        raise _ExtractionError(str(payload["error_code"]), str(payload.get("error_detail", "")))
    if not isinstance(payload.get("raw_token"), str):
        raise _ExtractionError("invalid_artifact", "The log regex worker returned an unexpected response.")
    # Match the actual source line, then decode only the captured text.
    token = unescape(payload["raw_token"]) if _is_html(relative) else payload["raw_token"]
    return _printed_result(token)


def _console_values(selections: Sequence[ConsoleSelection], read: Callable[[str], bytes], run_process: Callable | None, *,
                    root: Path | None = None, cache: ExtractionCache | None = None) -> dict[str, str]:
    """The printed token of every console selection (by its key), one child process per log, all under one deadline each."""
    by_log: dict[str, list[ConsoleSelection]] = {}
    for selection in selections:
        by_log.setdefault(selection.artifact_relpath, []).append(selection)
    tokens: dict[str, str] = {}
    for relative, group in by_log.items():
        # Always read (and verify/record in operand_artifacts) even on regex cache hit.
        content = read(relative)
        unique = list({_console_key(x): x for x in group}.values())
        spec_dicts = [x.model_dump(mode="json", exclude={"artifact_relpath"}, exclude_none=True) for x in unique]
        spec_keys = [_regex_spec_key(d) for d in spec_dicts]
        missing_idx = [i for i, sk in enumerate(spec_keys)
                       if not (cache and root and (root, relative, sk) in cache.regex_results)]
        fetched: dict[int, dict[str, Any]] = {}
        if missing_idx:
            batch = [spec_dicts[i] for i in missing_idx]
            results = _run_regex_batch(batch, content.decode("utf-8-sig"), run_process)
            for i, res in zip(missing_idx, results, strict=True):
                fetched[i] = res
                if cache and root:
                    cache.regex_results[(root, relative, spec_keys[i])] = res
        for i, selection in enumerate(unique):
            res = fetched[i] if i in fetched else cache.regex_results[(root, relative, spec_keys[i])]
            if "error_code" in res:
                raise _ExtractionError(str(res["error_code"]), f"{relative}: {res.get('error_detail', '')}")
            if not isinstance(res.get("raw_token"), str):
                raise _ExtractionError("invalid_artifact", f"{relative}: The log regex worker returned an unexpected response.")
            tokens[_console_key(selection)] = unescape(res["raw_token"]) if _is_html(relative) else res["raw_token"]
    return tokens


def _console_key(selection: ConsoleSelection) -> str:
    return json.dumps(selection.model_dump(mode="json"), sort_keys=True)


@lru_cache(maxsize=4)
def _r_runtime(program: tuple[str, ...]) -> tuple[Path, tuple[Path, ...]]:
    # This command discovers the installed runtime and libraries. It never opens the artifact.
    from . import childenv

    result = sandbox.run(
        [*program, "--vanilla", "-e", 'cat(c(R.home(), .libPaths()), sep = "\\n")'],
        cwd=Path(program[0]).resolve().parent, env=childenv.for_script(), text=True, capture_output=True,
        check=True, timeout=10,
    )
    paths = [Path(path).resolve(strict=True) for path in result.stdout.splitlines()]
    if not paths or not all(path.is_dir() for path in paths):
        raise _ExtractionError("invalid_artifact", "R runtime library paths could not be located.")
    return paths[0], tuple(paths[1:])


def _rds_exec(data: bytes, spec_payload: Any, run_process: Callable | None, read_deny: Sequence[Path]) -> dict[str, Any]:
    from .run import find_program

    if not sandbox.probe_sandbox().available:
        raise _ExtractionError("rds_requires_sandbox", "RDS extraction requires a verified OS sandbox.")
    program = find_program("Rscript")
    if not program:
        raise _ExtractionError("missing_runtime", "Rscript is required for RDS extraction.")
    program = [str(Path(program[0]).resolve(strict=True)), *program[1:]]
    r_home, lib_paths = _r_runtime(tuple(program))
    with tempfile.TemporaryDirectory(prefix="reprocrowd-rds-") as directory:
        root = Path(directory).resolve()
        # R needs an empty writable TMPDIR to create its session directory. The
        # separate, precreated JSON file is the sole writable evidence path.
        scratch = root / "runtime"
        scratch.mkdir()
        rds, spec, output = root / "input.rds", root / "selector.json", root / "result.json"
        rds.write_bytes(data)
        spec.write_text(json.dumps(spec_payload), encoding="utf-8")
        output.touch()
        driver = driver_path("extract_rds.R")
        allow = [rds, spec, driver, Path(program[0]), r_home, *lib_paths]
        if sys.platform == "darwin":
            allow.extend(Path(path) for path in (
                "/System", "/usr/bin", "/usr/lib", "/bin", "/dev", "/private/etc/localtime", "/private/var/db/timezone",
            ))
        try:
            argv, isolation = sandbox.wrap_command(
                [*program, "--vanilla", str(driver), str(rds), str(spec), str(output)],
                scratch=scratch, read_allow=allow, read_deny=list(read_deny), restrict_reads=True, output_file=output,
            )
        except sandbox.IsolationUnavailableError as error:
            raise _ExtractionError("rds_requires_sandbox", str(error)) from error
        if not isolation["confined"]:
            raise _ExtractionError("rds_requires_sandbox", "RDS extraction requires a verified OS sandbox.")
        argv = _rds_worker.limit_command(argv)
        env = {
            "R_MAX_VSIZE": str(_rds_worker.VECTOR_BYTES),
            # Keep BLAS thread pools from reserving most of the address space at startup.
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "BLIS_NUM_THREADS": "1",
            "PATH": "/usr/bin:/bin",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "R_LIBS": os.pathsep.join(map(str, lib_paths)),
            "LC_ALL": "C",
        }
        try:
            if run_process is not None:
                status = run_process(argv, cwd=scratch, env=env, timeout=30).returncode
            else:
                with sandbox.popen(argv, cwd=scratch, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
                    try:
                        status = process.wait(timeout=30)
                    finally:
                        sandbox.kill_process_tree(process)
        except subprocess.TimeoutExpired as error:
            raise _ExtractionError("extraction_timeout", "The RDS driver exceeded its execution deadline.") from error
        if status != 0:
            raise _ExtractionError("invalid_artifact", f"The confined RDS driver exited with status {status}.")
        _, output_data = _artifact(root, output.name, MAX_ARTIFACT_BYTES)
        return json.loads(output_data, parse_float=_json_float, parse_constant=_json_float)


def _rds(data: bytes, steps: Any, run_process: Callable | None, read_deny: Sequence[Path], *,
         root: Path | None = None, relative: str = "", cache: ExtractionCache | None = None) -> dict[str, Any]:
    if not isinstance(steps, list):
        raise _ExtractionError("invalid_selector", "RDS extraction requires a list of path steps.")
    steps_key = json.dumps(steps, sort_keys=True)
    cache_key = (root, relative, steps_key) if cache and root else None
    if cache_key is not None and cache_key in cache.rds_results:
        result = cache.rds_results[cache_key]
    else:
        result = _rds_exec(data, steps, run_process, read_deny)
        if cache_key is not None:
            cache.rds_results[cache_key] = result
    if "error_code" in result:
        raise _ExtractionError(result["error_code"], result["error_detail"])
    return result


def _rds_batch(data: bytes, steps_list: Sequence[list[Any]], run_process: Callable | None,
               read_deny: Sequence[Path]) -> list[dict[str, Any]]:
    """Evaluate multiple RDS paths against ONE .rds file in a single sandboxed Rscript invocation."""
    if not steps_list:
        return []
    result = _rds_exec(data, {"batch": list(steps_list)}, run_process, read_deny)
    if "error_code" in result:
        return [result for _ in steps_list]
    return result["results"]


class ExtractionCache:
    """In-memory cache scoped to one repeat's extraction pass.

    Caches verified artifact bytes/hashes, parsed CSV/TSV/XLSX/HTML/JSON structures, and pre-batched
    regex / RDS evaluations so many mappings targeting the same file read, parse, or spawn once.
    """

    def __init__(self) -> None:
        self.artifacts: dict[tuple[Path, str, int], tuple[Path, bytes, str]] = {}
        self.delimited: dict[tuple[Path, str, str], list[list[str | None]]] = {}
        self.table_keys: dict[tuple[Path, str, str, bool, bool], tuple[list, list]] = {}
        self.xlsx: dict[tuple[Path, str, str], tuple[dict[tuple[int, int], str | None], list[list[str | None]] | None]] = {}
        self.html_docs: dict[tuple[Path, str], Any] = {}
        self.html_grids: dict[tuple[Path, str, str], list[list[str | None]]] = {}
        self.json_docs: dict[tuple[Path, str], Any] = {}
        self.regex_results: dict[tuple[Path, str, str], dict[str, Any]] = {}
        self.rds_results: dict[tuple[Path, str, str], dict[str, Any]] = {}

    def read_artifact(self, root: Path, relative: str, limit: int) -> tuple[Path, bytes, str]:
        key = (root, relative, limit)
        if key not in self.artifacts:
            path, data = _artifact(root, relative, limit)
            self.artifacts[key] = (path, data, hashlib.sha256(data).hexdigest())
        return self.artifacts[key]

    def get_delimited(self, root: Path, relative: str, data: bytes, fmt: str) -> list[list[str | None]]:
        norm_fmt = "tsv" if fmt.startswith("tsv") else "csv"
        key = (root, relative, norm_fmt)
        if key not in self.delimited:
            self.delimited[key] = _delimited(data, norm_fmt)
        return self.delimited[key]

    def get_table_keys(self, root: Path, relative: str, fmt: str, grid: list[list[str | None]],
                       header: bool, row_labels: bool) -> tuple[list, list]:
        key = (root, relative, fmt, header, row_labels)
        if key not in self.table_keys:
            self.table_keys[key] = _table_keys(grid, header, row_labels)
        return self.table_keys[key]

    @staticmethod
    def _sheet_key(selector: Mapping) -> str | None:
        raw = selector.get("sheet", selector.get("sheet_name", selector.get("sheet_index", 0)))
        try:
            return json.dumps(raw, sort_keys=True)
        except TypeError:
            return None

    def get_xlsx(self, root: Path, relative: str, data: bytes,
                 selector: Mapping) -> tuple[dict[tuple[int, int], str | None], list[list[str | None]] | None]:
        sk = self._sheet_key(selector)
        if sk is None:
            return _xlsx(data, selector), None
        key = (root, relative, sk)
        if key not in self.xlsx:
            self.xlsx[key] = (_xlsx(data, selector), None)
        return self.xlsx[key]

    def set_xlsx_grid(self, root: Path, relative: str, selector: Mapping, grid: list[list[str | None]]) -> None:
        sk = self._sheet_key(selector)
        if sk is not None and (key := (root, relative, sk)) in self.xlsx:
            self.xlsx[key] = (self.xlsx[key][0], grid)

    def get_html_grid(self, root: Path, relative: str, data: bytes, selector: Mapping) -> list[list[str | None]]:
        doc_key = (root, relative)
        if doc_key not in self.html_docs:
            self.html_docs[doc_key] = _html_parse(data)
        caption = selector.get("caption_substring", selector.get("caption_contains", selector.get("caption")))
        index = selector.get("table_index")
        try:
            sel_key = json.dumps({"table_index": index, "caption": caption}, sort_keys=True)
        except TypeError:
            return _html_grid(data, selector, page=self.html_docs[doc_key])
        grid_key = (root, relative, sel_key)
        if grid_key not in self.html_grids:
            self.html_grids[grid_key] = _html_grid(data, selector, page=self.html_docs[doc_key])
        return self.html_grids[grid_key]

    def get_json(self, root: Path, relative: str, data: bytes) -> Any:
        key = (root, relative)
        if key not in self.json_docs:
            self.json_docs[key] = json.loads(data, object_pairs_hook=_json_object, parse_float=_json_decimal, parse_constant=_json_float)
        return self.json_docs[key]

    def prefetch_regexes(
        self, root: Path, relative: str, specs: Sequence[dict[str, Any]], *,
        expected_sha256: str | None = None, max_file_size: int = MAX_ARTIFACT_BYTES,
        run_process: Callable | None = None,
    ) -> None:
        """Evaluate all regex specs for one log file in a single stdlib worker subprocess."""
        unique: dict[str, dict[str, Any]] = {}
        for spec_dict in specs:
            sk = _regex_spec_key(spec_dict)
            if (root, relative, sk) not in self.regex_results:
                unique[sk] = spec_dict
        if not unique:
            return
        try:
            _, data, digest = self.read_artifact(root, relative, max_file_size)
            if expected_sha256 is not None and digest != expected_sha256:
                return  # individual extract() will report artifact_hash_mismatch
            log_text = data.decode("utf-8-sig")
        except (_ExtractionError, OSError, UnicodeDecodeError):
            return  # individual extract() will report the exact artifact error
        keys = list(unique)
        try:
            results = _run_regex_batch([unique[k] for k in keys], log_text, run_process)
        except sandbox.ProcessTreeTerminationError:
            raise
        except (_ExtractionError, subprocess.TimeoutExpired, subprocess.CalledProcessError,
                OSError, ValueError, RuntimeError) as error:
            log.warning("Regex prefetch failed for %s; falling back to per-mapping extraction: %s", relative, error)
            return
        for sk, res in zip(keys, results, strict=True):
            self.regex_results[(root, relative, sk)] = res

    def prefetch_rds(
        self, root: Path, relative: str, steps_list: Sequence[list[Any]], *,
        expected_sha256: str | None = None, max_file_size: int = MAX_ARTIFACT_BYTES,
        run_process: Callable | None = None, read_deny: Sequence[Path] = (),
    ) -> None:
        """Evaluate all RDS path specs for one .rds file in a single sandboxed Rscript subprocess."""
        unique: dict[str, list[Any]] = {}
        for steps in steps_list:
            try:
                sk = json.dumps(steps, sort_keys=True)
            except TypeError:
                continue
            if (root, relative, sk) not in self.rds_results:
                unique[sk] = steps
        if not unique:
            return
        try:
            _, data, digest = self.read_artifact(root, relative, max_file_size)
            if expected_sha256 is not None and digest != expected_sha256:
                return
            keys = list(unique)
            results = _rds_batch(data, [unique[k] for k in keys], run_process, read_deny)
        except sandbox.ProcessTreeTerminationError:
            raise
        except (_ExtractionError, OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            log.warning("RDS prefetch failed for %s; falling back to per-mapping extraction: %s", relative, error)
            return  # individual extract() will report the exact error
        for sk, res in zip(keys, results, strict=True):
            self.rds_results[(root, relative, sk)] = res


def pdf_repeat_digest(artifacts: Path, run: int, entry: dict) -> bytes | None:
    """Ignore only literal dates in a plain PDF document information dictionary.

    Never rewrite a PDF or search page content for matching strings. Unfamiliar layouts
    (including compressed objects) fall back to the existing byte-for-byte comparison.
    """
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        rel = f"run{run}/{entry['entrypoint']}/{entry['artifact_relpath']}"
        _, data = _artifact(artifacts, rel, MAX_ARTIFACT_BYTES)
        if not data.startswith(b"%PDF-") or "sha256:" + hashlib.sha256(data).hexdigest() != entry["figure_sha256"]:
            return None
        reader = PdfReader(io.BytesIO(data), strict=True)
        ref = reader.trailer.raw_get("/Info")
        offset = reader.xref[ref.generation][ref.idnum]
        info = data[offset:offset + 65536]
        header = re.match(rb"%d\s+%d\s+obj\s*<<" % (ref.idnum, ref.generation), info)
        if not header:
            return None
        pos = header.end()
        masked = bytearray(info)
        field = re.compile(rb"\s*/(\w+)\s*\(((?:\\.|[^\\()])*)\)")
        while item := field.match(info, pos):
            pos = item.end()
            if item[1] in (b"CreationDate", b"ModDate"):
                date = re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), item[2])
                if re.fullmatch(rb"D:\d{14}(?:Z|[+-]\d\d'?\d\d'?)?", date):
                    masked[item.start(2):item.end(2)] = b"0" * len(item[2])
        if not re.match(rb"\s*>>\s*endobj\b", info[pos:]) or masked == info:
            return None
        digest = hashlib.sha256(data[:offset])
        digest.update(masked)
        digest.update(data[offset + len(info):])
        return digest.digest()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, PdfReadError):
        return None


def _figure(data: bytes) -> str:
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or (
        len(data) >= 16 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    ):
        from PIL import Image

        try:
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
                image.verify()
                return {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[image.format]
        except (OSError, SyntaxError, Image.DecompressionBombError) as error:
            raise _ExtractionError("invalid_figure", "The raster image header or contents are invalid.") from error
    if re.match(rb"%PDF-[12]\.[0-9](?:\r|\n)", data) and b"%%EOF" in data[-1024:]:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            if len(PdfReader(io.BytesIO(data), strict=True).pages):
                return ".pdf"
        except PdfReadError:
            pass
    if data.lstrip().startswith((b"<", b"\xef\xbb\xbf")):
        root = _xml(data)
        if root.tag in {"svg", "{http://www.w3.org/2000/svg}svg"}:
            return ".svg"
    raise _ExtractionError("invalid_figure", "The artifact is not a supported PNG, JPEG, SVG, PDF, or WebP figure.")


def extract(
    mapping: Any,
    artifacts_dir: Path,
    *,
    max_file_size: int = MAX_ARTIFACT_BYTES,
    expected_sha256: str | None = None,
    artifact_hashes: Mapping[str, str] | None = None,
    confined: bool = True,
    run_process: Callable | None = None,
    read_deny: Sequence[Path] = (),
    cache: ExtractionCache | None = None,
) -> ExtractionOutcome:
    """Evaluate one mapping or Pydantic mapping model against the artifact directory.

    The mapping declares artifact_relpath, kind and a selector object. Table
    indices are zero-based physical positions, including any label row and column.
    RDS steps follow R's one-based indexing. Log regexes match whole lines. Compound mappings can read other tables
    and logs from the same step. ``artifact_hashes`` maps each relative path to its verified sha256 hex digest.
    """
    digest = None
    try:
        mapping = _mapping(mapping)
        selector = _mapping(mapping.get("selector", mapping))
        kind = mapping.get("kind", selector.get("kind", selector.get("type")))
        if kind == "rds_path" and not confined:
            raise _ExtractionError("rds_requires_sandbox", "RDS extraction requires a verified OS sandbox.")
        relative = mapping.get("artifact_relpath", mapping.get("artifact_path", mapping.get("artifact")))
        if not isinstance(relative, str) or not relative:
            raise _ExtractionError("invalid_artifact_path", "Provide the artifact's relative path.")
        root = Path(artifacts_dir)
        if cache is not None:
            path, data, digest = cache.read_artifact(root, relative, max_file_size)
        else:
            path, data = _artifact(root, relative, max_file_size)
            digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise _ExtractionError("artifact_hash_mismatch", "The artifact differs from its verified inventory hash.")

        if kind in {"csv_cell", "csv_table", "tsv_cell", "tsv_table"}:
            grid = cache.get_delimited(root, relative, data, kind) if cache is not None else _delimited(data, kind)
            result = _table_result(grid, selector, cell=kind.endswith("_cell"))
        elif kind in COMPOUND_SELECTORS:
            try:
                validated = COMPOUND_SELECTORS[kind].model_validate(selector)
                selections = [s for s in validated.sources() if isinstance(s, ConsoleSelection)]
            except ValidationError as error:
                raise _ExtractionError("invalid_selector", str(error)) from error
            logs = {s.artifact_relpath for s in selections}
            others: dict[str, str] = {}

            def read_artifact(name: str) -> bytes:
                if name == relative:
                    return data
                expected = None if artifact_hashes is None else artifact_hashes.get(name)
                what = "log" if name in logs else "table"
                if artifact_hashes is not None and expected is None:
                    raise _ExtractionError("artifact_missing", f"No fresh {what} {name!r} was copied for this step.")
                if cache is not None:
                    _, content, other_digest = cache.read_artifact(root, name, max_file_size)
                else:
                    _, content = _artifact(root, name, max_file_size)
                    other_digest = hashlib.sha256(content).hexdigest()
                others[name] = other_digest
                if expected is not None and others[name] != expected:
                    raise _ExtractionError("artifact_hash_mismatch", f"The {what} {name!r} differs from its verified inventory hash.")
                return content

            tokens = _console_values(selections, read_artifact, run_process, root=root, cache=cache) if selections else {}
            result = _compound_table(data, validated, lambda x: tokens[_console_key(x)], primary=relative, read_artifact=read_artifact,
                                     root=root, cache=cache)
            if others:
                result["operand_artifacts"] = others
        elif kind == "json_pointer":
            result = _pointer(data, selector.get("pointer"), root=root, relative=relative, cache=cache)
        elif kind in {"xlsx_cell", "xlsx_table"}:
            result = _xlsx_result(data, selector, cell=kind.endswith("_cell"), root=root, relative=relative, cache=cache)
        elif kind == "html_table":
            grid = cache.get_html_grid(root, relative, data, selector) if cache is not None else _html_grid(data, selector)
            result = _table_result(grid, selector, cell=_html_cell(selector))
        elif kind == "log_regex":
            result = _log(data, selector, run_process, relative, root=root, cache=cache)
        elif kind == "rds_path":
            result = _rds(data, selector.get("path", selector.get("steps")), run_process, read_deny,
                          root=root, relative=relative, cache=cache)
        elif kind == "figure_file":
            result = {"figure_path": path, "figure_suffix": _figure(data)}
        else:
            raise _ExtractionError("invalid_selector", f"Unsupported extraction kind {kind!r}.")
        return ExtractionOutcome(True, artifact_sha256=digest, **result)
    except _ExtractionError as error:
        return ExtractionOutcome(False, artifact_sha256=digest, error_code=error.code, error_detail=str(error))
    except FileNotFoundError as error:
        return ExtractionOutcome(False, artifact_sha256=digest, error_code="artifact_missing", error_detail=str(error))
    except OSError as error:
        code = "invalid_artifact_path" if error.errno in {errno.ELOOP, errno.ENOTDIR} else "invalid_artifact"
        return ExtractionOutcome(False, artifact_sha256=digest, error_code=code, error_detail=str(error))
    except sandbox.ProcessTreeTerminationError:
        raise
    except (ValueError, TypeError, KeyError, RuntimeError, OverflowError, csv.Error, etree.LxmlError,
            zipfile.BadZipFile, subprocess.SubprocessError) as error:
        return ExtractionOutcome(False, artifact_sha256=digest, error_code="invalid_artifact", error_detail=str(error))
