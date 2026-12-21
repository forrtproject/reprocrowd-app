"""Structure of a printed table, without the answers, for Computational mappings."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterator
from decimal import Decimal


_NUMBER = re.compile(r"(?:\d{1,3}(?:[, '’]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?|[.,]\d+)"
                     r"(?:[eE][+−-]?\d+|\s*[×x]\s*10\s*\^?\s*\{?[+−-]?\d+\}?)?")
_LEVEL = re.compile(r"(?:condition|(?:age )?group|study|wave|factor(?: level)?|level|angle|dose|year|phase|model|item|arm|visit|"
                    r"orientation|label|variable|category|stimulus|subject|participant|id|degree|rotation|position)s?(?:\s*\([^)]*\))?", re.I)
_NUMERIC_HEADER = re.compile(r"(?:angle|factor level|level|wave)s?", re.I)
_COMPARISON = re.compile(r"[=<>≈~≤≥±]\s*[+−-]?\s*$")
_CONFIDENCE = re.compile(r"\s*%\s*(?:CI\b|confidence|credible|prediction interval)", re.I)
_CUES = re.compile(r"[*†‡⁎]+|(?:[~≈=<>≤≥±+−–—-]\s*)+(?=#)")


def compound(text: str) -> bool:
    """Multiple printed numbers, not a significance annotation or a single scientific notation token."""
    return len(_NUMBER.findall(unicodedata.normalize("NFKC", text))) > 1


def _axes(rows: list[list[str]]) -> tuple[int, set[int]]:
    """Leading lines of names can be stacked. A line of observations can also be the first row."""
    headers = 0
    for row in rows:
        names = [s for s in row[1:] if s.strip()]
        if not names:
            break
        corner = row[0].strip()
        if _NUMBER.match(corner) and not _CONFIDENCE.search(corner):
            break
        # A header such as "Method X T1" starts with text, unlike "3.4 (p < .05)".
        if not all(re.match(r"\s*[^\W\d_]", s) or _CONFIDENCE.search(s) for s in names):
            # A bare integer in a data row stays masked. A blank corner followed by named rows can head a numeric axis.
            if headers or len(rows) == 1 or not all(s.strip().isdigit() for s in names):
                break
            if corner and not _NUMERIC_HEADER.fullmatch(corner):
                break
            if not corner and not any(r and re.match(r"\s*[^\W\d_]", r[0]) for r in rows[1:]):
                break
        headers += 1
    # Do not assume the first column holds labels. A table can start with two measurements side by side.
    labels = {j for row in rows[:headers] for j, s in enumerate(row[:-1])
              if _LEVEL.fullmatch(s.strip()) or (j == 0 and s.strip().casefold() in {"", "time"})}
    return headers, labels


def _cells(rows: list[list[str]], headers: int, labels: set[int]) -> Iterator[tuple[int, int, str, bool]]:
    for i, row in enumerate(rows):
        section = sum(bool(s.strip()) for s in row) == 1
        for j, raw in enumerate(row):
            s = unicodedata.normalize("NFKC", raw).strip()
            named = (j == 0 or section) and re.match(r"[^\W\d_]", s)
            yield i, j, s, i < headers or j in labels or bool(named)


def _result(m: re.Match[str], distinctive: Collection[Decimal] = ()) -> bool:
    """An integer label alone is not evidence that the paper reports that number."""
    before, after = m.string[:m.start()], m.string[m.end():]
    if _COMPARISON.search(before) or after.lstrip().startswith(("*", "†", "‡")):
        return True
    if _CONFIDENCE.match(after):
        return False
    return (not m[0].isdigit() or after.lstrip().startswith("%") or Decimal(m[0]) in distinctive)


def reported_cells(rows: list[list[str]]) -> Iterator[str]:
    """Collect answers before masking labels. A factor level must not put itself on the withheld list."""
    for _, _, text, label in _cells(rows, *_axes(rows)):
        if label:
            yield from (m[0] for m in _NUMBER.finditer(text) if _result(m))
        elif text:
            yield text


def _mark_duplicates(grid: list[list[str | None]], headers: int, labels: set[int]) -> None:
    """Use only the blinded axes to break ties. Markers reveal nothing about equality of the answers."""
    def mark(lines, axes, name, offset=0):
        keys = [tuple(s for k, s in enumerate(line) if k in axes) or tuple(line) for line in lines]
        counts = Counter(keys)
        for i, (line, key) in enumerate(zip(lines, keys)):
            if counts[key] < 2:
                continue
            slots = [j for j, s in enumerate(line) if s]
            if slots:
                j = next((k for k in slots if k in axes), slots[0])
                line[j] += f" [{name} {i + 1 + offset}]"

    mark(grid[:headers], (), "row")
    mark(grid[headers:], labels, "row", headers)
    columns = [[row[j] if j < len(row) else None for row in grid] for j in range(max(map(len, grid), default=0))]
    mark(columns, range(headers), "column")
    for i, row in enumerate(grid):
        row[:] = [columns[j][i] for j in range(len(row))]


def blinded_grid(rows: list[list[str]], distinctive: Collection[Decimal] = ()) -> list[list[str | None]]:
    """Retain the printed axes and each value's non-numeric form, without the answers."""
    headers, labels = _axes(rows)
    grid: list[list[str | None]] = [[] for _ in rows]
    for i, _, text, label in _cells(rows, headers, labels):
        if not text:
            grid[i].append(None)
            continue
        form = _NUMBER.sub(lambda m: m[0] if label and not _result(m, distinctive) else "#", text)
        form = _CUES.sub("", form)
        if not label:
            form = re.sub(r"\b(?!(?:p|F|t|z|SE|CI)\b)[^\W\d_]+\b", "", form, flags=re.I)
        grid[i].append(" ".join(form.split()) or "#")
    _mark_duplicates(grid, headers, labels)
    return grid


def shape(rows: list[list]) -> str:
    widths = {len(row) for row in rows}
    columns = str(max(widths, default=0)) if len(widths) <= 1 else f"{min(widths)}–{max(widths)}"
    return f"{len(rows)} row{'' if len(rows) == 1 else 's'} × {columns} column{'' if columns == '1' else 's'}"
