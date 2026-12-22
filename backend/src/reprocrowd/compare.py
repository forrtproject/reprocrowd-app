"""Checking outputs/results.json and comparing reproduced values with the targets.

Rules (ported from the ReproCrowd Zotero plugin):
- numbers are rounded to the decimals reported in the paper (or a fixed number) before comparing; the
  comparator applies (< and > compare unrounded); a number one unit of its last decimal away is
  a rounding match, which counts as a match, and any other at most ``partial_units`` units of its last digit away is partial
  (one unit if a single significant digit is printed), except for bounds, which hold or don't;
- for a target in %, an output between -1 and 1 that doesn't declare its unit could be a proportion: not comparable;
- table targets are compared cell by cell (numeric cells as numbers, text cells as normalized text); a
  reproduced table may omit the header row and/or the label column, but omitted numbers are missing; a
  parenthesized number such as a standard error "(0.07)" is compared as a number when the reproduced cell is
  parenthesized too (a mapped Track A layout can also mark cells whose source gives the bare number);
- an approximate integer ending in zero ("~80") is read to the nearest 10;
- an output known only to its printed precision (``interval``: a console print, a derived value) matches if every value it may
  stand for does, and deviates if none does; otherwise an equality holding the paper's value agrees at the output's precision
  (``coarse_outcome``) and anything else is not comparable (the verdict's insufficient_precision);
- categorical targets match on normalized text; figure targets can only be compared visually.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal, InvalidOperation, localcontext

from .numbers import Difference, accepted_range, approximate_quantum, compare_num, decide_interval, difference, has_decimals, implies_bound, parse_printed, quantum, reproduced_decimal, rounded_both, share_within, unit_limits

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Sequence

from pydantic import ValidationError

from .errors import pydantic_errors
from .schemas.comparison import CURRENT_POLICY, MATCHING, Cell, Comparison, CompareRow, CompareSettings, NumericErrors, NumericPart, Status, TableCellCounts
from .table_layout import combined_tokens, label_positions
from .schemas.curation import Target
from .schemas.exports import OutputResult, ReproducedOutput
from .schemas.original_code import Direction, ReversedContrast, TableCellsSelector, UndirectedDifference


def parse_num(s: Any) -> float | None:
    """A number as printed in papers: unicode minus, thousands separators, %, leading < > = ~."""
    try:
        return float(parse_printed(s).value)
    except (ValueError, InvalidOperation):
        return None


def decimals_of(s: Any) -> int:
    try:
        return max(0, -quantum(s))
    except ValueError:
        return 0


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str("" if s is None else s).lower()).strip()


def _label_key(s: str) -> str:
    if re.fullmatch(r"[+−–—-]?\d+(?:[.,]\d+)?", s.strip()):
        return s.strip()
    return re.sub(r"[\s_\-‐‑‒–—―.,:’'\"()]+", "", s.casefold())


def _fmt(x: Any) -> str:
    if x is None:
        return "—"
    # Show the same decimal used for comparison. Eight significant digits
    # can make a result just below a strict bound look equal to the bound.
    if isinstance(x, float) and x.is_integer() and abs(x) < 2**53:
        return str(int(x))
    return str(x)


def _finite(x: float | None) -> float | None:
    return x if x is not None and math.isfinite(x) else None


def _allows_rounding(token: str, st: CompareSettings) -> bool:
    """Whether one unit off is a rounding match: the paper prints decimals, and one of them is compared."""
    return st.rounding_match and has_decimals(token) and st.rounding != 0


def _errors(diff: Difference, status: str, comparator: str) -> dict[str, float | int | None]:
    """The errors a row, cell or part records. An output that satisfies a bound has none."""
    if comparator in ("<", "<=", ">", ">=") and status == "match":
        return {}
    return {"absolute_error": _finite(float(diff.absolute)), "units_off": diff.units, "relative_error": _finite(diff.relative)}


def _worst_errors(numbers: Iterable[NumericErrors]) -> dict[str, float | int | None]:
    """Each error's largest value over the numbers of a table or a combined cell that differ, however different their scales."""
    off = [x for x in numbers if x.status in ("rounding_match", "partial", "deviation")]
    return {k: max((v for x in off if (v := getattr(x, k)) is not None), default=None) for k in NumericErrors.model_fields}


_P_VALUE = re.compile(r"(?<![\w.-])(?:p(?:[\s-]?values?)?|sig\.?)(?![\w-]|\s*[<>=≤≥])", re.I)
P_NOTE = "The reported p value is {} .05 and the reproduced one is {}."


def p_note(label: str, status: str, expected: Decimal, value: Decimal) -> str | None:
    """For a rounding match or partial p value on the other side of .05."""
    if status not in ("rounding_match", "partial") or not _P_VALUE.search(label) or not (0 <= expected <= 1) or (expected < Decimal("0.05")) == (value < Decimal("0.05")):
        return None
    return P_NOTE.format(*(("below", "not") if expected < Decimal("0.05") else ("not below", "below it")))


BOUND_NOTE = "The output gives a bound or approximation that cannot establish the reported result."
# Percentage-point differences scale like percentages: a proportion of 0.115 is 11.5 points.
_PERCENT = {"%", "percent", "per cent", "percentage", "percentage point", "percentage points", "percentage-point", "percentage-points",
            "pp", "p.p.", "% points", "percent points"}


SIGN_NOTE = "Only the sign differs. Check the contrast direction."


def reverse_number(out: OutputResult) -> OutputResult:
    """Compare in paper order while preserving the original extraction and its precision."""
    try:
        value = reproduced_decimal(out.value).copy_negate()
    except ValueError:
        return out  # a missing value or a printed bound is still not comparable
    interval = tuple(format(Decimal(x).copy_negate(), "f") for x in reversed(out.interval)) if out.interval else None
    return out.model_copy(update={"value": str(value), "interval": interval})


def comparison_number(t: Target, out: OutputResult, direction: Direction) -> OutputResult:
    if isinstance(direction, ReversedContrast):
        return reverse_number(out)
    # Magnitude comparison in the paper's coordinates. The original signed extraction remains the evidence.
    try:
        value = reproduced_decimal(out.value).copy_abs()
    except ValueError:
        return out
    interval = None
    if out.interval:  # output rounding uncertainty, distinct from separate confidence-limit targets
        lo, hi = map(Decimal, out.interval)
        left, right = sorted((lo.copy_abs(), hi.copy_abs()))
        interval = ("0" if lo <= 0 <= hi else format(left, "f"), format(right, "f"))
    magnitude = out.model_copy(update={"value": str(value), "interval": interval})
    return reverse_number(magnitude) if t.expected < 0 else magnitude


def _only_sign(paper: Decimal, value: Decimal, comparator: str, exponent: int) -> bool:
    return (comparator in ("=", "~") and (paper < 0 < value or value < 0 < paper)
            and compare_num(paper, value.copy_negate(), comparator, exponent, 0, 0)[0] == "match")


def align_table(exp: list[list[str]], rep: list[list[Any]], st: CompareSettings,
                layout: TableCellsSelector | None = None) -> tuple[tuple[list[list[Cell]], int, int], int, int]:
    """Use a mapped layout or choose the existing alignment with the most numeric matches, then the most matching text
    cells (labels): a table missing its last row and one missing its header can tie on numbers when values repeat."""
    if layout is not None:
        r, c = int(layout.omit_header), int(layout.omit_row_labels)
        result = _compare_cells(exp, rep, r, c, st, layout)
        return result, r, c
    rows = (1, 0) if len(rep) == len(exp) - 1 else (0,)
    cols = (1, 0) if rep and exp and len(rep[0]) == len(exp[0]) - 1 else (0,)
    return max(((_compare_cells(exp, rep, r, c, st), r, c) for r in rows for c in cols),
               key=lambda x: (x[0][1], _text_matches(x[0][0], x[1], x[2])))


def _text_matches(cells: list[list[Cell]], row_off: int, col_off: int) -> int:
    """Non-blank text cells the output reproduces; omitted header and label cells, taken as given, don't count."""
    return sum(c.printed is None and not c.parts and c.status == "match" and bool(_norm(c.expected))
               for i, row in enumerate(cells) if i >= row_off for j, c in enumerate(row) if j >= col_off)


def _compare_table(exp: list[list[str]], rep: list[list[Any]], st: CompareSettings,
                   layout: TableCellsSelector | None = None) -> tuple[list[list[Cell]], int, int]:
    result, _, _ = align_table(exp, rep, st, layout)
    return result


_APPROX_NOTE = "approximate value: compared to the nearest 10"


def _bracketed(text: str) -> bool:
    return len(text) > 2 and text.startswith("(") and text.endswith(")")


def unbracket(raw: Any) -> Any:
    """A reproduced cell printed in parentheses, "(0.07)", without them; anything else as it is."""
    return raw.strip()[1:-1] if isinstance(raw, str) and _bracketed(raw.strip()) else raw


def _bracketed_number(token: str) -> bool:
    """ "(0.07)" or "(-2.31)", a number in parentheses; never an integer label such as "(1)" or a pair such as "(1, 234)"."""
    if not _bracketed(token) or re.fullmatch(r"\(\s*[0-9]+\s*\)", token):
        return False
    try:
        parse_printed(token[1:-1])
    except (ValueError, InvalidOperation):
        return False
    return True


def _combined_cell(expected: str, actual: Any, st: CompareSettings) -> Cell | None:
    if not isinstance(actual, str) or not (left := combined_tokens(expected)):
        return None
    right = combined_tokens(actual)
    if len(left) != len(right):
        return None
    parts = []
    for token, output in zip(left, right):
        try:
            p = parse_printed(token)
            observed = parse_printed(output)
        except ValueError:
            return None
        exponent = approximate_quantum(p.token, p.comparator, p.quantum)
        precision = exponent if st.rounding == "reported" else -st.rounding
        errors = {}
        if observed.comparator not in (None, "="):
            status = "match" if implies_bound(p, observed) else "unparsable"
        else:
            status, diff = compare_num(p.value, observed.value, p.comparator or "=", precision, _allows_rounding(p.token, st), st.partial_units)
            errors = _errors(diff, status, p.comparator or "=")
        parts.append(NumericPart(printed=p.token, comparator=p.comparator, quantum=exponent, reproduced=output, status=status, **errors))
    statuses = {part.status for part in parts}
    status = next(s for s in ("unparsable", "deviation", "partial", "rounding_match", "match") if s in statuses)
    return Cell(expected=expected, reproduced=actual, status=status, parts=parts, **_worst_errors(parts))


def _compare_cells(exp: list[list[str]], rep: list[list[Any]], row_off: int, col_off: int,
                   st: CompareSettings, layout: TableCellsSelector | None = None) -> tuple[list[list[Cell]], int, int]:
    excluded = layout.excluded() if layout else {}
    labels = label_positions(exp)
    differing_labels = []
    matched = total = 0
    cells: list[list[Cell]] = []
    for i, row in enumerate(exp):
        out_row = []
        for j, e in enumerate(row):
            if excluded and (i, j) in excluded:
                kind, why = excluded[(i, j)]
                out_row.append(Cell(expected=e, reproduced="Not checked" if kind == "not_checked" else "—", status=kind, reason=why))
                continue
            given = i < row_off or j < col_off  # omitted header / label cells are taken as given, numbers are missing
            if (i, j) in labels:
                omitted = given or (layout and layout.empty_slot(i - row_off, j - col_off))
                r, c = i - row_off, j - col_off
                raw = e if omitted else rep[r][c] if r < len(rep) and c < len(rep[r]) else None
                status = "missing" if not _norm(raw) else "match" if _label_key(e) == _label_key(str(raw)) else "deviation"
                label = Cell(expected=e, reproduced=_fmt(raw), status=status)
                if status == "deviation":
                    differing_labels.append(label)
                out_row.append(label)
                continue
            token = e.strip()
            address = layout.address(i - row_off, j - col_off) if layout else None
            if layout and (given or (address and address.parenthesized)) and token.startswith("(") and token.endswith(")"):
                inner = token[1:-1]
                if not (i < row_off and j in layout.model_header_columns and re.fullmatch(r"[0-9]+", inner)):
                    token = inner
            rv = None if given else (rep[i - row_off][j - col_off] if i - row_off < len(rep) and j - col_off < len(rep[i - row_off]) else None)
            value_rv = rv
            if token != e.strip():  # unwrapped by the mapped layout: the output may print the parentheses too
                value_rv = unbracket(rv)
            elif _bracketed_number(token) and (given or (isinstance(rv, str) and _bracketed(rv.strip()))):
                # Both sides print the number in parentheses (a standard error, t or z value): compare the numbers. A
                # parenthesized number in an omitted row or column is a missing number. Integer labels such as "(1)"
                # stay text.
                token, value_rv = token[1:-1], unbracket(rv)
            try:
                printed = parse_printed(token)
            except (ValueError, InvalidOperation):
                printed = None
            if not printed and not given and not (address and address.reversed_contrast):
                if combined := _combined_cell(e, rv, st):
                    total += 1
                    matched += combined.status in MATCHING
                    out_row.append(combined)
                    continue
            if given:
                rv = e if printed is None else None
            reason = None
            errors = {}
            exponent = approximate_quantum(printed.token, printed.comparator, printed.quantum) if printed else None
            if printed is not None:
                total += 1
                try:
                    value = reproduced_decimal(value_rv)
                except ValueError:
                    try:
                        observed = parse_printed(value_rv)
                    except ValueError:
                        status: Status = "missing"
                    else:
                        status = "match" if not (address and address.reversed_contrast) and implies_bound(printed, observed) else "unparsable"
                else:
                    reversal = address.reversed_contrast if address else None
                    if reversal:
                        value = value.copy_negate()
                        reason = reversal.note
                    precision = exponent if st.rounding == "reported" else -st.rounding
                    comparator = printed.comparator or "="
                    status, diff = compare_num(printed.value, value, comparator, precision, _allows_rounding(printed.token, st), st.partial_units)
                    errors = _errors(diff, status, comparator)
                    if crossed := p_note(f"{row[0]} | {exp[0][j] if j < len(exp[0]) else ''}", status, printed.value, value):
                        reason = " ".join(filter(None, [reason, crossed]))
                    if not reversal and status not in MATCHING and _only_sign(printed.value, value, comparator, precision):
                        reason = SIGN_NOTE
                if status in MATCHING:
                    matched += 1
            else:
                status = ("match" if not _norm(e) or _norm(e) == _norm(rv) else
                          "missing" if rv is None or not _norm(rv) else "deviation")
                # The text fallback for incomplete or unreadable output must not shrink the numeric denominator.
                if status in ("missing", "deviation") and combined_tokens(e):
                    total += 1
            out_row.append(Cell(expected=e, reproduced=_fmt(rv), status=status, **errors,
                                 printed=printed.token if printed else None, comparator=printed.comparator if printed else None,
                                 quantum=exponent, reason=reason))
        cells.append(out_row)
    if matched and matched == total:
        for label in differing_labels:
            label.reason = LABEL_NOTE
    return cells, matched, total


def figure_problem(root: Path, file: str) -> str | None:
    """Why a reproduced figure file can't be shown, or None if it is a non-empty file inside the package folder."""
    if "\x00" in file:
        return "invalid figure path"
    rel = Path(file)
    base = root.resolve()
    if rel.is_absolute() or rel.drive or rel.anchor:
        return "figure path outside package"
    try:
        path = (base / rel).resolve()
    except (OSError, ValueError):
        return "invalid figure path"
    if not path.is_relative_to(base):
        return "figure path outside package"
    try:
        if not path.is_file():
            return "figure file not found"
        if path.stat().st_size == 0:
            return "figure file is empty"
    except (OSError, ValueError):
        return "figure file not found"
    return None


def target_exponent(t: Target) -> int:
    """The rounding exponent the paper printed a number target at (-2: two decimals); ``~80`` is read to the nearest 10."""
    printed = parse_printed(t.printed if t.printed is not None else repr(t.expected))
    if t.printed is not None:
        return approximate_quantum(printed.token, t.comparator, printed.quantum)
    return printed.quantum if t.decimals is None else -t.decimals


def _as_percent(x: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 200  # exact for any decimal: the default 28 digits would round a long value
        return x * 100


def _scalar_bound(t: Target, out: OutputResult) -> bool:
    if t.comparator not in {"<", "<=", ">", ">="}:
        return False
    try:
        observed = parse_printed(out.value)
    except ValueError:
        return False
    if (t.unit or "").strip().lower() in _PERCENT:
        if out.unit == "proportion":
            observed = replace(observed, value=_as_percent(observed.value))
        elif out.unit is None and 0 < observed.value.copy_abs() <= 1:
            return False  # A bound at this scale could be in proportions or percentage points.
    expected = parse_printed(t.printed if t.printed is not None else repr(t.expected), t.comparator)
    return implies_bound(expected, observed)


def unit_ambiguous(t: Target, out: OutputResult) -> bool:
    """A % target whose output doesn't say whether it is a percentage or a proportion, where the two readings differ: any value of
    magnitude up to 1, and a zero known only to a range (0.00 is ±0.005% as a percentage, ±0.5% as a proportion)."""
    if (t.unit or "").strip().lower() not in _PERCENT or out.unit is not None:
        return False
    try:
        value = reproduced_decimal(out.value)
    except ValueError:
        return False  # Only measured values can trigger a request to clarify a mapping.
    return 0 < value.copy_abs() <= 1 or (value == 0 and out.interval is not None and Decimal(out.interval[0]) != Decimal(out.interval[1]))


def output_interval(t: Target, out: OutputResult) -> tuple[Decimal, Decimal] | None:
    """The range a number output is known to lie in, on the target's scale; None for a value taken as written."""
    if out.interval is None:
        return None
    lo, hi = (Decimal(x) for x in out.interval)
    if (t.unit or "").strip().lower() in _PERCENT and out.unit == "proportion":
        lo, hi = _as_percent(lo), _as_percent(hi)
    return lo, hi


def coarse_outcome(t: Target, out: OutputResult, exponent: int) -> tuple[str, str] | None:
    """How a number output known only to an interval (a console print, a value derived from rounded values) compares at ``exponent``
    when its interval alone doesn't decide it; None if the output is taken as written or every value in its interval matches, or
    none does. Otherwise (kind, note), the one rule the comparison and the verdict share:

    - ``within_rounding``: an equality whose interval holds the paper's printed value agrees at the precision the output prints (a
      console's 0.26 with a printed 0.263). It matches, as ``verified_within_rounding``, never ``exact``.
    - ``deviation``: an equality whose interval only touches the values that round to the paper's, at a tie, differs at the
      output's precision (0.26 with a printed 0.27: only 0.265 could be either).
    - ``undecided``: anything else is not comparable (the comparison's ``unparsable``, the verdict's ``insufficient_precision``): a
      bound, and an equality whose interval misses the paper's value but shares a range with the values that round to it (a
      console's 0.265 with a printed 0.27; 2.62 to 2.74 with a printed 2.6), since some of the values it may stand for reproduce
      the paper's and some don't."""
    interval = output_interval(t, out)
    if interval is None:
        return None
    printed = parse_printed(t.printed if t.printed is not None else repr(t.expected))
    comparator = t.comparator or "="
    if decide_interval(printed.value, comparator, exponent, *interval) is not None:
        return None
    lo, hi = interval
    span, paper = f"{_fmt_decimal(lo)} to {_fmt_decimal(hi)}", printed.token
    if comparator in ("=", "~"):
        if lo <= printed.value <= hi:
            return "within_rounding", f"agrees at the precision the output prints: it may stand for any value from {span}, the paper's {paper} among them"
        low, high, _, _ = accepted_range(printed.value, comparator, exponent)
        if hi == low or lo == high:
            return "deviation", (f"differs at the precision the output prints: it may stand for any value from {span}, of which only the "
                                 f"tie {_fmt_decimal(hi if hi == low else lo)} could round to the paper's {paper}")
    some = "satisfy the bound" if comparator in ("<", "<=", ">", ">=") else "round to the paper's value"
    return ("undecided", f"The output is known only to lie between {_fmt_decimal(lo)} and {_fmt_decimal(hi)}; some of these values {some} "
            "and some don't: not comparable at the printed precision.")


def undecided(t: Target, out: OutputResult, exponent: int) -> str | None:
    """Why an output known only to an interval can't be compared at ``exponent`` (``coarse_outcome``'s ``undecided``); None if it can."""
    outcome = coarse_outcome(t, out, exponent)
    return outcome[1] if outcome and outcome[0] == "undecided" else None


def _fmt_decimal(x: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 200
        return format(x.normalize(), "f")


def prints_number(text: str) -> bool:
    """Whether a manuscript cell prints a number, as the cell comparison reads it ("0.52", "(0.07)", "< .001")."""
    token = str(text).strip()
    if _bracketed_number(token) or combined_tokens(token):
        return True
    try:
        parse_printed(token)
    except (ValueError, InvalidOperation):
        return False
    return True


def not_produced_numbers(cells: list[list[Cell]]) -> list[Cell]:
    candidates = [(i, j, c) for i, row in enumerate(cells) for j, c in enumerate(row)
                  if c.status == "not_produced" and prints_number(c.expected)]
    if not candidates:
        return []
    labels = label_positions([[c.expected for c in row] for row in cells])
    return [c for i, j, c in candidates if (i, j) not in labels]


def nothing_compared(cells: list[list[Cell]]) -> bool:
    """Matching labels alone cannot verify a table whose numbers were all left out."""
    flat = [c for row in cells for c in row]
    return (not any(c.printed is not None or c.parts for c in flat)
            and (any(c.status == "not_checked" for c in flat) or bool(not_produced_numbers(cells))))


def unchecked_text(cells: list[list[Cell]]) -> str:
    skipped = [c for row in cells for c in row if c.status == "not_checked"]
    if not skipped:
        return ""
    kind = "combined cell" if all(combined_tokens(c.expected) for c in skipped) else "cell"
    return f"{len(skipped)} {kind}{'' if len(skipped) == 1 else 's'} not checked"


def _differences(issues: list[tuple[int, int, Cell]], kind: str) -> str:
    if not issues:
        return ""
    i, j, first = issues[0]
    if len(issues) == 1:
        detail = "is missing" if first.status == "missing" else "differs"
        return f"1 {kind} cell {detail} (row {i}, column {j})"
    missing = sum(c.status == "missing" for _, _, c in issues)
    detail = "are missing" if missing == len(issues) else "differ" if not missing else "are missing or different"
    return f"{len(issues)} {kind} cells {detail} (first at row {i}, column {j})"


def cell_differences(cells: list[list[Cell]]) -> str:
    """Distinguish unmatched labels from combined results without comparable parts."""
    labels, combined = [], []
    for i, row in enumerate(cells, 1):
        for j, c in enumerate(row, 1):
            if not c.parts and c.printed is None and c.status in ("deviation", "missing"):
                destination = combined if combined_tokens(c.expected) else labels
                destination.append((i, j, c))
    return "; ".join(filter(None, (_differences(labels, "text"), _differences(combined, "combined"))))


def not_produced_text(absent: int, cells: int) -> str:
    """'2 of 30 cells not produced by the code'."""
    return f"{absent} of {cells} cell{'' if cells == 1 else 's'} not produced by the code"


def _absent_table(t: Target, base: dict, st: CompareSettings, table_layout: TableCellsSelector | None) -> CompareRow:
    """A table the output doesn't give: its numeric cells count as missing, as in an empty table, so leaving a table out can't
    raise the cell match rate. A combined result counts once. A separately printed standard error also counts once.
    Declared omissions stay out of the total even when the file is absent."""
    cells, _, _ = _compare_table(t.expected, [], st, table_layout)
    labels = label_positions(t.expected)
    total = sum((i, j) not in labels and c.status not in {"not_produced", "not_checked"} and prints_number(c.expected)
                for i, row in enumerate(cells) for j, c in enumerate(row))
    absent = len(not_produced_numbers(cells))
    text = f"Not in the output: 0/{total} numeric cells match" + (f"; {not_produced_text(absent, total + absent)}" if absent else "")
    unchecked = unchecked_text(cells)
    if unchecked:
        text += f"; {unchecked}"
    return CompareRow(**base, status="missing", reproduced_text=text, matched=0, total=total, cells=cells if unchecked else None,
                      not_produced=absent if table_layout is not None else None)


LABEL_NOTE = "The numeric results match, but a row or column label differs."


def table_notes(cells: list[list[Cell]] | None) -> list[str]:
    return list(dict.fromkeys(c.reason for row in cells or [] for c in row if c.reason and c.status not in {"not_produced", "not_checked"}))


def compare_target(t: Target, out: OutputResult | None, st: CompareSettings, root: Path | None = None,
                   *, table_layout: TableCellsSelector | None = None, direction: Direction | None = None) -> CompareRow:
    if t.type == "table":
        expected_text = f"{len(t.expected or [])} rows"
    elif t.type == "figure":
        expected_text = "(figure)"
    else:
        expected_text = f"{t.comparator + ' ' if t.comparator and t.comparator != '=' else ''}{t.printed or _fmt(t.expected)}{' ' + t.unit if t.unit else ''}"
    base = {"target": t.id, "type": t.type, "description": t.description, "expected_text": expected_text, "note": out.note if out else None, "refs": t.refs}
    if t.type == "figure":
        if not (out and out.file):
            return CompareRow(**base, status="missing", reproduced_text="—")
        problem = figure_problem(root, out.file) if root is not None else None
        if problem:
            base["note"] = f"{out.note}; {problem}" if out.note else problem
            return CompareRow(**base, status="missing", reproduced_text=out.file)
        return CompareRow(**base, status="figure", reproduced_text=out.file)
    if t.type == "table":
        if not any(cell.strip() for row in t.expected for cell in row):
            return CompareRow(**base, status="missing", reproduced_text="No reported cells to compare")
        if out is None or out.table is None:
            return _absent_table(t, base, st, table_layout)
        cells, matched, total = _compare_table(t.expected, out.table, st, table_layout)
        flat = [c.status for row in cells for c in row if c.reason != LABEL_NOTE]
        if st.rounding == "reported" and any(c.printed is not None and c.quantum != parse_printed(c.printed, c.comparator).quantum
                                             for row in cells for c in row):
            base["note"] = f"{base['note']}; {_APPROX_NOTE}" if base["note"] else _APPROX_NOTE
        # only cells that print a number, as only those count towards the total: a left-out label is neither
        absent = len(not_produced_numbers(cells))
        if nothing_compared(cells):
            status = "missing"
        elif "unparsable" in flat:
            status = "unparsable"
            base["note"] = f"{out.note} {BOUND_NOTE}" if out.note else BOUND_NOTE
        else:
            status = "deviation" if "missing" in flat else next((s for s in ("deviation", "partial", "rounding_match") if s in flat), "match")
        if notes := table_notes(cells):
            base["note"] = " ".join(filter(None, [base["note"], *notes]))
        text = f"{matched}/{total} numeric cells match" if total or absent else "No numeric cells compared"
        if differences := cell_differences(cells):
            text += f"; {differences}"
        if absent:
            text += f"; {not_produced_text(absent, total + absent)}"
        if unchecked := unchecked_text(cells):
            text += f"; {unchecked}"
        return CompareRow(**base, status=status, reproduced_text=text, cells=cells, matched=matched, total=total,
                          **_worst_errors(x for row in cells for c in row for x in (c.parts or [c])),
                          not_produced=absent if table_layout is not None else None)
    if out is None:
        return CompareRow(**base, status="missing", reproduced_text="—")
    if out.value is None:
        return CompareRow(**base, status="missing", reproduced_text="—")
    if t.type == "categorical":
        return CompareRow(**base, status="match" if _norm(out.value) == _norm(t.expected) else "deviation", reproduced_text=_fmt(out.value))
    raw = out
    if direction:
        out = comparison_number(t, raw, direction)
        base["note"] = " ".join(filter(None, [base["note"], direction.note]))
    observed_output = raw if isinstance(direction, UndirectedDifference) else out
    try:
        value = reproduced_decimal(out.value)
    except ValueError:
        if not direction and _scalar_bound(t, out):
            display = _fmt(out.value)
            if (t.unit or "").strip().lower() in _PERCENT and out.unit == "proportion":
                display += " (proportion)"
            return CompareRow(**base, status="match", reproduced_text=display)
        if parse_num(out.value) is not None:
            base["note"] = f"{out.note} {BOUND_NOTE}" if out.note else BOUND_NOTE
        return CompareRow(**base, status="unparsable", reproduced_text=_fmt(observed_output.value))
    if parse_num(t.expected) is None:
        return CompareRow(**base, status="unparsable", reproduced_text=_fmt(observed_output.value))
    printed = parse_printed(t.printed if t.printed is not None else repr(t.expected))
    exponent = target_exponent(t)
    if t.printed is not None and t.comparator == "~" and exponent != printed.quantum and st.rounding == "reported":
        base["note"] = f"{base['note']}; {_APPROX_NOTE}" if base["note"] else _APPROX_NOTE
    used_exponent = exponent if st.rounding == "reported" else -st.rounding
    precision = "printed" if t.printed is not None else "explicit" if t.decimals is not None else "inferred"
    percent = (t.unit or "").strip().lower() in _PERCENT
    if percent:
        if out.unit == "proportion":
            value = _as_percent(value)
        elif unit_ambiguous(t, out):
            problem = 'could be a percentage or a proportion; set "unit" in the output'
            base["note"] = f"{out.note}; {problem}" if out.note else problem
            return CompareRow(**base, status="unparsable", reproduced_text=_fmt(observed_output.value))
    comparator = t.comparator or "="
    rounding = _allows_rounding(printed.token if t.printed is not None or t.decimals is None else f"0.{'0' * t.decimals}", st)
    status, diff = compare_num(printed.value, value, comparator, used_exponent, rounding, st.partial_units)
    if (interval := output_interval(t, out)) is not None:
        # rounding first: every value the output may stand for matches, or it agrees at the precision the output prints
        outcome = coarse_outcome(t, out, used_exponent)
        if outcome and outcome[0] != "undecided":
            base["note"] = f"{base['note']}; {outcome[1]}" if base["note"] else outcome[1]
        if decide_interval(printed.value, comparator, used_exponent, *interval) or (outcome and outcome[0] == "within_rounding"):
            status = "match"
        else:  # then the last digit, for every value the output may stand for, never only the one it prints
            shares = [share_within(printed.value, comparator, used_exponent, limit, *interval)
                      for limit in unit_limits(printed.value, used_exponent, rounding, st.partial_units)]
            if "all" in shares:  # though some of the values may round to the paper's
                status = ("rounding_match", "partial")[shares.index("all")]
            elif outcome and outcome[0] == "undecided":
                base["note"] = f"{base['note']}; {outcome[1]}" if base["note"] else outcome[1]
                return CompareRow(**base, status="unparsable", reproduced_text=_fmt(observed_output.value), precision=precision, quantum=exponent)
            elif "some" in shares:
                problem = "Only some of the values the output may stand for are close enough to the paper's: not comparable at the printed precision."
                base["note"] = f"{base['note']}; {problem}" if base["note"] else problem
                return CompareRow(**base, status="unparsable", reproduced_text=_fmt(observed_output.value), precision=precision, quantum=exponent)
            else:
                status = "deviation"
    errors = _errors(diff, status, comparator)
    if status == "match" and diff.units and errors:
        errors["units_off"] = None  # agrees only at the coarser precision the output prints
    elif interval is not None and errors and status in ("rounding_match", "partial"):  # the furthest value decided this
        errors["units_off"] = max(difference(printed.value, x, used_exponent).units for x in (value, *interval))
    if crossed := p_note(t.description, status, printed.value, value):
        base["note"] = " ".join(filter(None, [base["note"], crossed]))
    if not direction and status not in MATCHING and _only_sign(printed.value, value, comparator, used_exponent):
        opposite = reverse_number(out)
        opposite_range = output_interval(t, opposite)
        if (not opposite_range or decide_interval(printed.value, comparator, used_exponent, *opposite_range)
                or ((outcome := coarse_outcome(t, opposite, used_exponent)) and outcome[0] == "within_rounding")):
            base["note"] = " ".join(filter(None, [base["note"], SIGN_NOTE]))
    # Magnitudes decide agreement only. Display the signed observation and its original uncertainty.
    if isinstance(direction, UndirectedDifference):
        out = observed_output
        value = value.copy_sign(reproduced_decimal(out.value))
    if t.comparator in ("<", ">"):
        # A rounded display can appear to violate a bound that the raw result satisfies.
        observed = f"{_fmt(out.value)} (unrounded)"
        if percent and out.unit == "proportion":
            observed = f"{value}% ({_fmt(out.value)} as a proportion)"
    else:
        down, up = rounded_both(value, used_exponent)
        rounded = f"{down:f}" if down == up else f"{down:f} or {up:f} (tie)"
        suffix = "" if st.rounding == "reported" else f"; rounded to {st.rounding} decimals (setting)"
        observed = f"{rounded}  ({_fmt(out.value)}){suffix}"
    if (interval := output_interval(t, out)) is not None:
        observed += f"; known to lie in [{_fmt_decimal(interval[0])}, {_fmt_decimal(interval[1])}]"
    return CompareRow(**base, status=status, **errors, reproduced_text=observed, precision=precision, quantum=exponent)



INTERVAL_NOTE = ("\"interval\" is set only by the app, for a value Track A reads from a console or derives from rounded values; "
                 "write the unrounded value without it. The value is compared as written")


def declared_intervals(raw: Any) -> list[str]:
    """Ids of the results in a raw outputs/results.json that declare an ``interval``."""
    rows = raw.get("results") if isinstance(raw, dict) else None
    return [str(r.get("id")) for r in rows if isinstance(r, dict) and r.get("interval") is not None] if isinstance(rows, list) else []


def _parse_output(raw: Any, targets: list[Target], plan=None, root: Path | None = None,
                  trusted_intervals: bool = False) -> tuple[list[str], list[str], ReproducedOutput | None]:
    """Errors: the file doesn't have the required format, or declares an ``interval`` it may not (``trusted_intervals`` is
    False: any file but the one Track A writes from its recorded extractions); warnings: targets not covered, unknown ids,
    figure files that aren't non-empty files in the package folder (checked only if ``root`` is given). An interval that
    isn't trusted is dropped, so the value is compared as written: a script can't widen its own precision."""
    errors: list[str] = []
    warnings: list[str] = []
    rows = raw.get("results") if isinstance(raw, dict) else None
    if not trusted_intervals and isinstance(rows, list):
        # dropped before validation, so a malformed interval can't discard the value it came with
        for i, r in enumerate(rows):
            if isinstance(r, dict) and r.get("interval") is not None:
                errors.append(f"results[{i}] ({r.get('id')}): {INTERVAL_NOTE}")
        raw = {**raw, "results": [{k: v for k, v in r.items() if k != "interval"} if isinstance(r, dict) else r for r in rows]}
    try:
        output = ReproducedOutput.model_validate(raw)
    except ValidationError as e:
        return errors + pydantic_errors(e), [], None
    by_id = {t.id: t for t in targets}
    seen: set[str] = set()
    for i, r in enumerate(output.results):
        at = f"results[{i}] ({r.id})"
        if r.id in seen:
            errors.append(f"{at}: duplicate id")
        seen.add(r.id)
        t = by_id.get(r.id)
        if plan is not None and r.step:
            steps = {s.id: s for s in plan.steps}
            if r.step not in steps or r.id not in steps[r.step].produces:
                warnings.append(f"{at}: step {r.step} does not produce {r.id} in the plan")
        if t is None:
            warnings.append(f"{at}: not a target")
        elif t.type == "number" and r.value is not None:
            try:
                reproduced_decimal(r.value)
            except ValueError:
                if _scalar_bound(t, r):
                    continue
                problem = "number target needs a numeric value" if parse_num(r.value) is None else BOUND_NOTE
                errors.append(f"{at}: {problem}")
        elif t.type == "table" and r.table is None and r.value is not None:
            errors.append(f"{at}: table target needs \"table\"")
        elif t.type == "figure" and r.value is not None and not r.file:
            errors.append(f"{at}: figure target needs \"file\"")
        elif t.type == "figure" and not r.file:
            warnings.append(f"{at}: figure target has no \"file\"")
        elif t.type == "figure" and r.file and root is not None and (problem := figure_problem(root, r.file)):
            warnings.append(f"{at}: {problem}: {r.file}")
    warnings += [f"{t.id}: precision inferred from an older numeric target; original trailing zeroes are unknown" for t in targets if t.type == "number" and t.printed is None and t.decimals is None]
    warnings += [f"{t}: missing from the output" for t in by_id if t not in seen]
    return errors, warnings, output


def check_output(raw: Any, targets: list[Target], plan=None, root: Path | None = None, *,
                 table_layouts: dict[str, TableCellsSelector] | None = None,
                 trusted_intervals: bool = False) -> tuple[list[str], list[str], ReproducedOutput | None]:
    """Run validation shares the comparison's handling of numeric cells, including mapped layouts. ``trusted_intervals``
    only for the results Track A writes from its recorded extractions, never for a recreation script's."""
    result, output = _evaluate(targets, raw, CompareSettings(), root, table_layouts, plan, trusted_intervals)
    return result.output_errors, result.output_warnings, output


def compare(targets: list[Target], raw_output: Any, st: CompareSettings, root: Path | None = None,
            *, table_layouts: dict[str, TableCellsSelector] | None = None, plan=None, trusted_intervals: bool = False,
            directions: dict[str, Direction] | None = None) -> Comparison:
    return _evaluate(targets, raw_output, st, root, table_layouts, plan, trusted_intervals, directions)[0]


def _evaluate(targets: list[Target], raw_output: Any, st: CompareSettings, root: Path | None,
              table_layouts: dict[str, TableCellsSelector] | None, plan,
              trusted_intervals: bool = False, directions: dict[str, Direction] | None = None) -> tuple[Comparison, ReproducedOutput | None]:
    errors, warnings, output = _parse_output(raw_output, targets, plan, root, trusted_intervals)
    results = output.results if output else []
    counts = Counter(r.id for r in results)
    outs = {r.id: r for r in results if counts[r.id] == 1}  # duplicates are an output error, not a choice
    layouts = table_layouts or {}
    rows = [compare_target(t, outs.get(t.id), st, root, table_layout=layouts.get(t.id), direction=(directions or {}).get(t.id)) for t in targets]
    summary: dict[str, int] = {}
    for r in rows:
        if r.type == "table" and r.status == "unparsable":
            errors.append(f"{r.target}: {BOUND_NOTE}")
        summary[r.status] = summary.get(r.status, 0) + 1
    return Comparison(policy=CURRENT_POLICY, rounding_mode="either_direction_at_ties", settings=st, summary=summary,
                      table_cells=table_cell_counts(rows), rows=rows, output_errors=errors, output_warnings=warnings), output


def table_cell_counts(rows: Sequence[CompareRow]) -> TableCellCounts | None:
    """Numeric cells over every table target, those missing from the output included; None without table targets."""
    tables = [r for r in rows if r.type == "table"]
    if not tables:
        return None
    compared = [r for r in tables if r.total is not None]
    return TableCellCounts(tables=len(compared), matched=sum(r.matched or 0 for r in compared), total=sum(r.total or 0 for r in compared),
                           not_produced=sum(r.not_produced or 0 for r in compared))
