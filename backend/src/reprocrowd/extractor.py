"""Evaluate declarative selectors against one verified, bounded artifact."""
from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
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
from decimal import Decimal
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any

from lxml import etree, html
from pydantic import ValidationError

from . import sandbox
from .drivers import driver_path
from .schemas.curation import Target
from .schemas.original_code import CategoricalPredicateSelector, CellAddress, ExtractionMapping, TableCellsSelector, predicate_number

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


def compatible(target: Target, mapping: ExtractionMapping) -> bool:
    """Can this selector produce the frozen target's shape? Actual values still need a run."""
    kind = mapping.kind
    if kind == "figure_file":
        return target.type == "figure"
    if kind == "categorical_predicate":
        return target.type == "categorical"
    if kind == "table_cells":
        if target.type != "table":
            return False
        selector = TableCellsSelector.model_validate(mapping.selector)
        expected = [row[int(selector.omit_row_labels):] for row in target.expected[int(selector.omit_header):]]
        return any(cell.strip() for row in expected for cell in row) and list(map(len, selector.cells)) == list(map(len, expected))
    if kind in {"csv_table", "tsv_table", "xlsx_table"}:
        return target.type == "table"
    if kind == "html_table":
        try:
            if not _html_cell(mapping.selector):
                return target.type == "table"
        except _ExtractionError:
            return False
    # An RDS path can resolve to a scalar or a table. JSON pointers only publish scalar values.
    return target.type in {"number", "categorical"} or (kind == "rds_path" and target.type == "table")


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


def _cell_token(grid: list[list[str | None]], row: Any, col: Any, keys: tuple[list, list], header: bool) -> str:
    r = _index(row, keys[0], axis="row", skip_label=header)
    c = _index(col, keys[1], axis="column")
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


def _compound_table(data: bytes, selector: TableCellsSelector | CategoricalPredicateSelector) -> dict[str, Any]:
    grid = _delimited(data, selector.format)
    keys = _table_keys(grid, selector.header, selector.row_labels)

    def read(cell: CellAddress) -> str:
        return _cell_token(grid, cell.row, cell.col, keys, selector.header)

    if isinstance(selector, TableCellsSelector):
        return {"table": [[_number(read(cell)) if cell is not None else None for cell in row] for row in selector.cells]}

    operands: list[tuple[str, str]] = []
    matches: list[bool] = []
    for condition in selector.conditions:
        left = read(condition.left)
        right = read(condition.right) if isinstance(condition.right, CellAddress) else condition.right
        try:
            matches.append(_PREDICATE_OPS[condition.op](predicate_number(left), predicate_number(right)))
        except ValueError as error:
            raise _ExtractionError("invalid_predicate_operand", str(error)) from error
        operands.append((left, right))
    return {"value": selector.when_true if all(matches) else selector.when_false, "operand_values": operands}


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


def _pointer(data: bytes, pointer: Any) -> dict[str, Any]:
    if not isinstance(pointer, str) or pointer and not pointer.startswith("/"):
        raise _ExtractionError("invalid_selector", "JSON Pointer must be empty or begin with '/'.")
    node = json.loads(data, object_pairs_hook=_json_object, parse_float=_json_decimal, parse_constant=_json_float)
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


def _xlsx_result(data: bytes, selector: Mapping, *, cell: bool) -> dict[str, Any]:
    cells = _xlsx(data, selector)
    if cell and "cell" in selector:
        if _selector_axis(selector, "row") is not _MISSING or _selector_axis(selector, "col") is not _MISSING:
            raise _ExtractionError("invalid_selector", "Specify a cell address or a row and column.")
        token = cells.get(_coordinates(selector["cell"]))
        if token is None:
            raise _ExtractionError("missing_match", "The selected XLSX cell has no cached value.")
        return {"value": _number(token), "raw_token": token}
    if not cells:
        raise _ExtractionError("missing_match", "The XLSX worksheet has no cells.")
    height = max(r for r, _ in cells) + 1
    width = max(c for _, c in cells) + 1
    if height * width > _MAX_CELLS:
        raise _ExtractionError("artifact_too_large", "The expanded XLSX table exceeds the cell limit.")
    grid = [[None] * width for _ in range(height)]
    for (r, c), value in cells.items():
        grid[r][c] = value
    return _table_result(grid, selector, cell=cell)


def _html_grid(data: bytes, selector: Mapping) -> list[list[str | None]]:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        source = data  # Let libxml use the document's declared encoding.
    page = html.fromstring(source, parser=html.HTMLParser(no_network=True))
    tables = list(page.iter("table"))
    caption = selector.get("caption_substring", selector.get("caption_contains", selector.get("caption")))
    index = selector.get("table_index")
    if caption is not None:
        if index is not None or not isinstance(caption, str) or not caption:
            raise _ExtractionError("invalid_selector", "Select an HTML table by index or a non-empty caption substring.")
        tables = [table for table in tables if any(caption in node.text_content() for node in table.findall("caption"))]
        if len(tables) > 1:
            raise _ExtractionError("ambiguous_match", "More than one HTML table matches the caption.")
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


def _regex_worker(pattern: str, log: str) -> dict:
    body = re.sub(r"^\(\?[aiLmsux]+\)", "", pattern, count=1)
    backslashes = len(body[:-1]) - len(body[:-1].rstrip("\\"))
    anchored_end = (body.endswith("$") and backslashes % 2 == 0) or (body.endswith(("Z", "z")) and backslashes % 2 == 1)
    if len(pattern) > 4096 or not body.startswith(("^", r"\A")) or not anchored_end:
        raise _ExtractionError("invalid_selector", "Log regex must be anchored at both ends.")
    compiled = re.compile(pattern)
    group = "value" if "value" in compiled.groupindex else 1
    if group == 1 and compiled.groups != 1:
        raise _ExtractionError("invalid_selector", "Log regex must have one capture group or a group named 'value'.")
    token = _MISSING
    for line in log.splitlines():
        match = compiled.fullmatch(line)
        if match:
            if token is not _MISSING:
                raise _ExtractionError("ambiguous_match", "The log regex matched more than one line.")
            token = match[group]
    if token is _MISSING or token is None:
        raise _ExtractionError("missing_match", "The log regex did not capture a value.")
    return {"value": _number(token), "raw_token": token}


def _log(data: bytes, pattern: Any, run_process: Callable | None) -> dict[str, Any]:
    if not isinstance(pattern, str):
        raise _ExtractionError("invalid_selector", "Provide a log regex pattern.")
    # Run user-provided regex out of process: Python's regex engine has no deadline.
    try:
        runner = run_process or (lambda argv, **kwargs: subprocess.run(argv, capture_output=True, **kwargs))
        result = runner(
            [sys.executable, "-I", "-m", "reprocrowd.extractor", "--regex"],
            input=json.dumps([pattern, data.decode("utf-8-sig")]).encode(), timeout=5, check=True,
        )
    except subprocess.TimeoutExpired as error:
        raise _ExtractionError("extraction_timeout", "The log regex exceeded its execution deadline.") from error
    payload = json.loads(result.stdout)
    if "error_code" in payload:
        raise _ExtractionError(payload["error_code"], payload["error_detail"])
    return payload


@lru_cache(maxsize=4)
def _r_runtime(program: tuple[str, ...]) -> tuple[Path, tuple[Path, ...]]:
    # This command discovers the installed runtime and libraries. It never opens the artifact.
    from . import childenv

    result = subprocess.run(
        [*program, "--vanilla", "-e", 'cat(c(R.home(), .libPaths()), sep = "\\n")'],
        cwd=Path(program[0]).resolve().parent, env=childenv.for_script(), text=True, capture_output=True,
        check=True, timeout=10,
    )
    paths = [Path(path).resolve(strict=True) for path in result.stdout.splitlines()]
    if not paths or not all(path.is_dir() for path in paths):
        raise _ExtractionError("invalid_artifact", "R runtime library paths could not be located.")
    return paths[0], tuple(paths[1:])


def _rds(data: bytes, steps: Any, run_process: Callable | None, read_deny: Sequence[Path]) -> dict[str, Any]:
    from .run import find_program

    if not sandbox.probe_sandbox().available:
        raise _ExtractionError("rds_requires_sandbox", "RDS extraction requires a verified OS sandbox.")
    if not isinstance(steps, list):
        raise _ExtractionError("invalid_selector", "RDS extraction requires a list of path steps.")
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
        spec.write_text(json.dumps(steps), encoding="utf-8")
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
        env = {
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
                with subprocess.Popen(
                    argv, cwd=scratch, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                ) as process:
                    try:
                        status = process.wait(timeout=30)
                    finally:
                        sandbox.kill_process_tree(process)
        except subprocess.TimeoutExpired as error:
            raise _ExtractionError("extraction_timeout", "The RDS driver exceeded its execution deadline.") from error
        if status != 0:
            raise _ExtractionError("invalid_artifact", f"The confined RDS driver exited with status {status}.")
        _, output_data = _artifact(root, output.name, MAX_ARTIFACT_BYTES)
        result = json.loads(output_data, parse_float=_json_float, parse_constant=_json_float)
        if "error_code" in result:
            raise _ExtractionError(result["error_code"], result["error_detail"])
        return result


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
    confined: bool = True,
    run_process: Callable | None = None,
    read_deny: Sequence[Path] = (),
) -> ExtractionOutcome:
    """Evaluate one mapping or Pydantic mapping model against the artifact directory.

    The mapping declares artifact_relpath, kind and a selector object. Table
    indices are zero-based physical positions, including any label row and column.
    RDS steps follow R's one-based indexing. Log regexes match whole lines.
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
        path, data = _artifact(Path(artifacts_dir), relative, max_file_size)
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise _ExtractionError("artifact_hash_mismatch", "The artifact differs from its verified inventory hash.")

        if kind in {"csv_cell", "csv_table", "tsv_cell", "tsv_table"}:
            result = _table_result(_delimited(data, kind), selector, cell=kind.endswith("_cell"))
        elif kind in {"table_cells", "categorical_predicate"}:
            selector_model = TableCellsSelector if kind == "table_cells" else CategoricalPredicateSelector
            try:
                validated = selector_model.model_validate(selector)
            except ValidationError as error:
                raise _ExtractionError("invalid_selector", str(error)) from error
            result = _compound_table(data, validated)
        elif kind == "json_pointer":
            result = _pointer(data, selector.get("pointer"))
        elif kind in {"xlsx_cell", "xlsx_table"}:
            result = _xlsx_result(data, selector, cell=kind.endswith("_cell"))
        elif kind == "html_table":
            result = _table_result(_html_grid(data, selector), selector, cell=_html_cell(selector))
        elif kind == "log_regex":
            result = _log(data, selector.get("pattern", selector.get("regex")), run_process)
        elif kind == "rds_path":
            result = _rds(data, selector.get("path", selector.get("steps")), run_process, read_deny)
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


if __name__ == "__main__" and sys.argv[1:] == ["--regex"]:
    try:
        result = _regex_worker(*json.load(sys.stdin))
    except _ExtractionError as error:
        result = {"error_code": error.code, "error_detail": str(error)}
    except re.error as error:
        result = {"error_code": "invalid_selector", "error_detail": str(error)}
    json.dump(result, sys.stdout)
