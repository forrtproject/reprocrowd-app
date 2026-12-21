"""Printed table numbers and the blinded layout for Computational mappings."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterator
from decimal import Decimal, InvalidOperation


_POWER = r"\s*[×x]\s*10\s*(?:\^\s*)?\{?"
_NUMBER = re.compile(r"(?:\d{1,3}(?:[, '’\u2009\u202f\u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?|(?:\.|(?<!\d),)\d+)"
                     rf"(?:[eE][+−-]?\d+|{_POWER}[+−⁺⁻-]?[\d⁰¹²³⁴⁵⁶⁷⁸⁹]+\}}?)?")
_IN_TEXT = re.compile(r"(?<![\w.])" + _NUMBER.pattern + r"(?![\d_]|\.\d)")
_PREFIX = re.compile(r"(?:[<>]=?|[=~≈≤≥])?[+−–—-]?$")
_ANNOTATION = re.compile(r"\b(?:p|F|t|z|SE|SD|CI|df|N|M|to)\b", re.I)
_LEVEL = re.compile(r"(?:condition|(?:age )?group|study|wave|factor(?: level)?|level|angle|dose|year|phase|model|"
                    r"(?:repeated )?item|trial|block|arm|visit|"
                    r"orientation|label|variable|category|cue|stimulus|subject|participant|id|degree|rotation|position)s?", re.I)
_NUMERIC_HEADER = re.compile(r"(?:angle|factor level|level|wave)s?", re.I)
_FINDING = re.compile(r"(?:finding|significance|decision|conclusion|result|interpretation)s?", re.I)
_COMPARISON = re.compile(r"[=<>≈~≤≥±]\s*[+−-]?\s*$")
_CONFIDENCE = re.compile(r"\s*%\s*(?:CI\b|confidence|credible|prediction interval)", re.I)
_CUES = re.compile(r"[*†‡⁎]+|(?:[~≈=<>≤≥±+−–—-]\s*)+(?=#)")


def _token(text: str) -> str:
    """Canonical spelling of one printed number, including a superscript power of ten."""
    s = unicodedata.normalize("NFKC", text).replace("−", "-")
    s = re.sub(_POWER, "e", s).rstrip("}")
    s = re.sub(r"[ '’]", "", s)
    if re.match(r"[1-9]\d{0,2}(?:,\d{3})+(?:[.eE]|$)", s):
        return s.replace(",", "")
    return s.replace(",", ".")


def numbers_in(text: str) -> Iterator[tuple[int, int, Decimal]]:
    """Computational prose uses the grid's number format, excluding digits inside identifiers."""
    for m in _IN_TEXT.finditer(text):
        try:
            yield m.start(), m.end(), Decimal(_token(m[0]))
        except InvalidOperation:
            continue


def combined_tokens(text: str) -> list[str]:
    """Signed tokens in a combined result. Keep operators, so a bound cannot serve as a measured value."""
    tokens = []
    start = 0
    for m in _IN_TEXT.finditer(text):
        gap = text[start:m.start()]
        if re.search(r"\w", _ANNOTATION.sub("", gap)):  # a label such as "Group 1 vs Group 2"
            return []
        prefix = _PREFIX.search("".join(gap.split()))[0]
        tokens.append(prefix + _token(m[0]))
        start = m.end()
    return tokens if len(tokens) > 1 and not re.search(r"\w", _ANNOTATION.sub("", text[start:])) else []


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
        if not all(re.match(r"\s*[^\W\d_]", s) or _CONFIDENCE.search(s) or s.strip() == "%" for s in names):
            # A bare integer in a data row stays masked. A blank corner followed by named rows can head a numeric axis.
            if headers or len(rows) == 1 or not all(s.strip().isdigit() for s in names):
                break
            if corner and not _NUMERIC_HEADER.fullmatch(corner):
                break
            if not corner and not any(r and re.match(r"\s*[^\W\d_]", r[0]) for r in rows[1:]):
                break
        headers += 1
    labels = {j for row in rows[:headers] for j, s in enumerate(row[1:-1], 1) if _LEVEL.fullmatch(s.strip())}
    # Side-by-side readings ("Method X T1", "Method X T2") have no leading factor.
    first = [row[0].strip() for row in rows[:headers] if len(row) > 1 and row[0].strip()]
    paired = any(row[0].strip() and re.sub(r"\d+", "#", row[0]) == re.sub(r"\d+", "#", row[1])
                 for row in rows[:headers] if len(row) > 1)
    # A first column is not necessarily a factor. Require evidence in the heading, even when
    # every value is a bare integer. Unclear headings (e.g. "Age") get neutral row markers.
    if first and not paired and all(_LEVEL.fullmatch(s) for s in first):
        labels.add(0)
    # A phase can span several rows, each named in the next column. Stop at the first observation.
    body = rows[headers:]
    for j in range(max(map(len, body), default=0) - 1):
        if any(j < len(row) and _FINDING.fullmatch(row[j].strip()) for row in rows[:headers]):
            break
        if j not in labels and any(j < len(row) and _NUMBER.search(row[j]) for row in body):
            break
        if j and j not in labels and all(len(row) > j and row[j].strip() for row in rows[:headers]) and not any(
                len(row) >= j and not row[j - 1].strip() for row in body):
            break  # an ordinary interior text column can report findings
        labels.add(j)
    return headers, labels


def _cells(rows: list[list[str]], headers: int, labels: set[int]) -> Iterator[tuple[int, int, str, bool]]:
    first_label = not any(_FINDING.fullmatch(r[0].strip()) for r in rows[:headers] if r)
    for i, row in enumerate(rows):
        section = sum(bool(s.strip()) for s in row) == 1
        for j, raw in enumerate(row):
            s = unicodedata.normalize("NFKC", raw).strip()
            named = (section or (j == 0 and first_label)) and re.match(r"[^\W\d_]", s)
            yield i, j, s, i < headers or j in labels or bool(named)


def _result(m: re.Match[str], distinctive: Collection[Decimal] = ()) -> bool:
    """An integer label alone is not evidence that the paper reports that number."""
    before, after = m.string[:m.start()], m.string[m.end():]
    if _COMPARISON.search(before) or before.strip() in ("+", "-", "−", "–", "—") or after.lstrip().startswith(("*", "†", "‡")):
        return True
    if _CONFIDENCE.match(after):
        return False
    return (not m[0].isdigit() or after.lstrip().startswith("%") or Decimal(m[0]) in distinctive)


def reported_cells(rows: list[list[str]]) -> Iterator[str]:
    """Collect answers before masking labels. A factor level must not put itself on the withheld list."""
    for _, _, text, label in _cells(rows, *_axes(rows)):
        yield from (_token(m[0]) for m in _NUMBER.finditer(text) if not label or _result(m))


def label_positions(rows: list[list[str]]) -> set[tuple[int, int]]:
    """Axes and sections without a reported value, using the same classification as the blinded grid."""
    return {(i, j) for i, j, text, label in _cells(rows, *_axes(rows))
            if label and (text.isdigit() or any(c.isalpha() for c in text)) and not combined_tokens(text)
            and not any(_result(m) for m in _NUMBER.finditer(text))}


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
