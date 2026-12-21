"""Structure of a printed table, without the answers, for Computational mappings."""
from __future__ import annotations

import re
import unicodedata


_NUMBER = re.compile(r"(?:\d{1,3}(?:[, '’]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?|[.,]\d+)"
                     r"(?:[eE][+−-]?\d+|\s*[×x]\s*10\s*\^?\s*\{?[+−-]?\d+\}?)?")
_AXIS_NAME = re.compile(r"(?:(?:model|study|group|wave|time|condition|phase|step|panel|item|arm)\s*\d+|T\d+|(?:90|95|99)%\s*CI)", re.I)
_CUES = re.compile(r"[*†‡⁎]+|[~≈=<>≤≥±+−–—-]+\s*(?=#)")


def compound(text: str) -> bool:
    """Multiple printed numbers, not a significance annotation or a single scientific notation token."""
    return len(_NUMBER.findall(unicodedata.normalize("NFKC", text))) > 1


def blinded_grid(rows: list[list[str]]) -> list[list[str | None]]:
    """Mask every number, even in headers and labels, except for whole axis names."""
    def mask(s: str, label: bool) -> str | None:
        if not s:
            return None
        if label and _AXIS_NAME.fullmatch(s):
            return s
        form = _CUES.sub("", _NUMBER.sub("#", s))
        if not label:  # withhold text answers too, retaining statistical notation
            form = re.sub(r"\b(?!(?:p|F|t|z|SE|CI)\b)[^\W\d_]+\b", "", form, flags=re.I)
        return " ".join(form.split()) or "#"

    grid = []
    header = True
    for i, raw in enumerate(rows):
        row = [unicodedata.normalize("NFKC", s).strip() for s in raw]
        # A second line of column names or a section title can sit below the first row.
        header = i == 0 or (header and not any(_NUMBER.search(s) and not _AXIS_NAME.fullmatch(s) for s in row[1:]))
        section = sum(bool(s) for s in row) == 1
        grid.append([mask(s, header or section or j == 0) for j, s in enumerate(row)])
    return grid


def shape(rows: list[list]) -> str:
    widths = {len(row) for row in rows}
    columns = str(max(widths, default=0)) if len(widths) <= 1 else f"{min(widths)}–{max(widths)}"
    return f"{len(rows)} row{'' if len(rows) == 1 else 's'} × {columns} column{'' if columns == '1' else 's'}"
