"""The numbers that a package's targets report, each with its place in the text or in a table, and the paper's words around them with
every value hidden (same_results.py asks a model which of them report the same result).

A table's headings are kept as printed. When a table was read from a PDF or XML with spanning cells, a heading can end up above
another column (``shifted``), so whoever reads the table is told not to rely on them.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .extractions import Passages
from .numbers import Printed, parse_printed
from .package import Package
from .schemas.curation import Ref, Target
from .schemas.document import ref_kind
from .schemas.same_results import ResultRef

NUMBER = re.compile(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?(?![\d_]|[.,]\d)")
CELL_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?|\.\d+)(?:[eE][-+]?\d+)?")
#: Words that annotate a value instead of naming something.
_ANNOTATION = re.compile(r"\b(?:p|F|t|z|SE|SD|CI|C\.I|df|N|M|to|NS|ref)\b\.?", re.I)
_CONFIDENCE = re.compile(r"\d+\s*%\s*(?:CI\b|C\.I|(?:confidence|credible|prediction)(?:\s+(?:interval|limits?|bounds?))?\b)", re.I)
_CATEGORY = re.compile(r"[<>≤≥]\s*\d+|\d+\s*[–-]\s*\d+")
_BOUND = re.compile(r"[<>≤≥]\s*=?\s*$")
_SIGN = re.compile(r"(?:^|(?<=[\s(\[,;–]))[−–-]\s*$")
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
         "nineteen").split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()

Rows = list[list[str]]


@dataclass
class Slot:
    """One printed number."""

    ref: ResultRef
    printed: str
    comparator: str | None = None
    #: Where it stands, sign and bound included: in a cell, or in each sentence that its target cites.
    where: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def value(self) -> Printed:
        return parse_printed(self.printed, self.comparator)


# ---------- tables ----------


def _is_label(text: str) -> bool:
    """A cell with words (a name, a heading), as opposed to numbers with their annotation."""
    if _CONFIDENCE.search(text):  # a heading, unless values stand beside it: 4.5 (95% CI 1.2 to 7.8)
        text = _CONFIDENCE.sub("", text)
        return not CELL_NUMBER.search(text) or _is_label(text)
    return bool(re.search(r"[^\W\d_]", _ANNOTATION.sub("", re.sub(r"(?<=\d)[eE](?=[-+]?\d)", "", text))))


def value_cells(rows: Rows) -> dict[tuple[int, int], str]:
    """The cells that hold values. Row labels can be numbers themselves (0–3, 1990) and can stand in the second column, under a
    label that spans the group: the first filled cell of a row is a label if any row has words in that place, and so is a range or
    bound of whole numbers there after such a spanning label."""
    first = {i: next((j for j, c in enumerate(row) if c.strip()), None) for i, row in enumerate(rows)}
    label_columns = {0} | {j for i, j in first.items() if i and j is not None and _is_label(rows[i][j])}
    return {(i, j): c for i, row in enumerate(rows) for j, c in enumerate(row)
            if i and not (j in label_columns and (j == first[i] or _CATEGORY.fullmatch(c.strip())))
            and CELL_NUMBER.search(c) and not _is_label(c)}


def shifted(rows: Rows) -> bool:
    """Whether a heading may stand above the wrong column: a row of values wider than the heading rows, or percentages under a
    heading that doesn't name them while another one does."""
    values = value_cells(rows)
    n = min((i for i, _ in values), default=len(rows))
    width = max((len(r) for r in rows[:n]), default=0)
    if any(len(rows[i]) > width for i, _ in values):
        return True
    heads = {j: " ".join(r[j] for r in rows[:n] if j < len(r)) for j in range(width)}
    named = {j for j, h in heads.items() if re.search(r"%|percent|proportion|prevalence", h, re.I)}
    percent = {j for (_, j), c in values.items() if re.search(r"\d\s*%", c)}
    return bool(named and percent - named and named - percent)


def table_slots(target: Target) -> list[Slot]:
    out = []
    for (i, j), text in value_cells(target.expected).items():
        levels = {m.start() for m in _CONFIDENCE.finditer(text)}  # the 95 of 95% CI
        for k, m in enumerate(m for m in CELL_NUMBER.finditer(text) if m.start() not in levels):
            start, token, comparator = m.start(), m[0], None
            if re.fullmatch(r"\d+,\d{1,2}|\d+,\d{4,}", token):
                token = token.replace(",", ".")  # a decimal comma
            if sign := _sign(text[:start]):
                start, token = sign.start(), "-" + token
            if bound := _BOUND.search(text[:start]):
                comparator, start = _comparator(bound[0]), bound.start()
            try:
                parse_printed(token, comparator)
            except ValueError:
                continue
            out.append(Slot(ResultRef(target=target.id, row=i, col=j, part=k), token, comparator, {"": (start, m.end())}))
    return out


def _is_range(before: str, dash: str) -> bool:
    """Whether a dash after another number separates the two: 1.2 - 3.4 and 1.2 –3.4, but not 4.5 -0.2."""
    return bool(re.search(r"\d\s*%?\s*$", before)) and (dash != dash.rstrip() or dash.strip() == "–")


def _sign(before: str) -> re.Match[str] | None:
    """The minus sign at the end of the text before a number."""
    sign = _SIGN.search(before)
    return sign if sign and not _is_range(before[:sign.start()], sign[0]) else None


def _comparator(text: str) -> str:
    return re.sub(r"\s", "", text).replace("≤", "<=").replace("≥", ">=")


# ---------- text ----------


def _in_words(n: Decimal) -> str | None:
    if n != int(n) or n > 99:
        return None
    n = int(n)
    return _ONES[n] if n < 20 else _TENS[n // 10 - 2] + (f"[ -]{_ONES[n % 10]}" if n % 10 else "")


def _find(text: str, target: Target, taken: set[int]) -> tuple[int, int] | None:
    """Where a sentence prints a target's value. Several targets with the same value take its occurrences in order."""
    printed = target.printed or repr(target.expected)
    wanted = abs(parse_printed(printed).value)
    free = [m for m in NUMBER.finditer(text) if m.start() not in taken and Decimal(m[0].replace(",", "")) == wanted]
    # With its own sign first (-0.2 or 0.2), then printed alike before merely equal: the 2.0 of "IVM-2: 1.1% (0.6 to 2.0)" isn't its 2.
    negative = parse_printed(printed).value < 0
    free.sort(key=lambda m: (bool(_sign(text[:m.start()])) != negative, m[0].replace(",", "") != printed.lstrip("+-−–").replace(",", "")))
    if free:
        m = free[0]
        taken.add(m.start())
        start = m.start()
        for before in (_sign, _BOUND.search):  # "< -0.2"
            if found := before(text[:start]):
                start = found.start()
        return start, m.end()
    words = _in_words(wanted)
    if words and (m := next((m for m in re.finditer(rf"\b{words}\b", text, re.I) if m.start() not in taken), None)):
        taken.add(m.start())
        return m.span()
    return None


# ---------- what the model reads ----------


class Reading:
    """The numbers of these targets, numbered in one sequence, and the text and tables they stand in."""

    def __init__(self, pkg: Package, targets: Iterable[Target]):
        self.passages = Passages(pkg)
        self.targets = list(targets)
        self.by_sentence: dict[tuple[str, str], list[Slot]] = defaultdict(list)
        self.by_cell: dict[tuple[str, int, int], list[Slot]] = defaultdict(list)
        self.slots: list[Slot] = []
        taken: dict[tuple[str, str], set[int]] = defaultdict(set)
        for t in self.targets:
            if t.type != "number":
                continue
            slot = Slot(ResultRef(target=t.id), t.printed or repr(t.expected), t.comparator)
            for r in t.refs:
                text = self.passages.text(r) if ref_kind(r.id) == "sentence" else ""
                if text and (at := _find(text, t, taken[r.extraction, r.id])):
                    slot.where[f"{r.extraction}#{r.id}"] = at
                if text:
                    self.by_sentence[r.extraction, r.id].append(slot)
            self.slots.append(slot)
        for t in self.targets:
            if t.type == "table":
                for slot in table_slots(t):
                    self.by_cell[t.id, slot.ref.row, slot.ref.col].append(slot)
                    self.slots.append(slot)
        self.number = {s.ref.key: n for n, s in enumerate(self.slots, 1)}
        # Short whole numbers are everywhere (12 months, stage 3, Table 2) and say what a result is about, so only decimals and
        # numbers from 100 are hidden where they aren't a result themselves, and years aren't.
        values = [s.value.value for s in self.slots]
        self._hide = {abs(v) for v in values if v != int(v) or abs(v) >= 100} - {Decimal(y) for y in range(1900, 2100)}

    def _hidden(self, text: str, slots: Iterable[Slot] = (), place: str = "") -> str:
        """The text with a marker for each of these numbers; other numbers equal to a hidden value become #. A sentence that prints a
        small number twice, alike, may have the marker at the wrong one, so the other one is hidden there too."""
        slots = [s for s in slots if place in s.where]
        alike = {s.printed.lstrip("+-−–") for s in slots if place}  # 2.0 isn't the 2 of "Table 2"

        def rest(part: str) -> str:
            return NUMBER.sub(lambda m: "#" if m[0] in alike or _decimal(m[0]) in self._hide else m[0], part)

        out, last = [], 0
        for s in sorted(slots, key=lambda s: s.where[place]):
            start, end = s.where[place]
            if start < last:
                continue
            out += [rest(text[last:start]), f"⟦{self.number[s.ref.key]}⟧"]
            last = end
            if cue := re.match(r"\s*[*†‡⁎]+", text[last:]):  # stars tell how small a p-value is
                last += cue.end()
        return "".join(out) + rest(text[last:])

    def text(self) -> str:
        lines = []
        for name in dict.fromkeys(extraction for extraction, _ in self.by_sentence):
            doc = self.passages.doc(name)
            assert doc is not None  # its sentences were found
            heads: dict[int, str] = {}
            titles = {}
            for s in doc.sections:
                heads = {level: title for level, title in heads.items() if level < s.level} | {s.level: s.title}
                titles[s.id] = " › ".join(heads[k] for k in sorted(heads) if heads[k])
            section = before = None
            for i, (kind, _) in self.passages.index(name).items():
                if kind != "sentence":
                    continue
                if (name, i) in self.by_sentence:
                    if (head := doc.section_of(i)) != section:
                        lines.append(f"\n### {titles.get(head, '')}")
                        section = head
                    if before and (name, before) not in self.by_sentence and before.rsplit(".", 1)[0] == i.rsplit(".", 1)[0]:
                        lines.append(self._hidden(self.passages.text(Ref(extraction=name, id=before))))
                    legend = "" if i.startswith("sec") else f"({i.split('.')[0]}) "
                    lines.append(legend + self._hidden(self.passages.text(Ref(extraction=name, id=i)), self.by_sentence[name, i], f"{name}#{i}"))
                before = i
        return "\n".join(lines).strip() or "(no numbers in the text)"

    def descriptions(self) -> str:
        found = [f"⟦{self.number[t.id]}⟧ {self._hidden(t.description)}" for t in self.targets if t.type == "number"]
        return "\n".join(found) or "(none)"

    def tables(self) -> str:
        out = []
        for t in self.targets:
            if t.type != "table" or not any(k[0] == t.id for k in self.by_cell):
                continue
            title = next((self.passages.text(r) for r in t.refs if ref_kind(r.id) == "table"), "") or t.description
            lines = [f"### {self._hidden(title)}"]
            if shifted(t.expected):
                lines.append("(The headings of this table may stand above the wrong column.)")
            rows = [" | ".join(self._hidden(c, self.by_cell[t.id, i, j]) if (t.id, i, j) in self.by_cell else c for j, c in enumerate(row))
                    for i, row in enumerate(t.expected)]
            out.append("\n".join([*lines, "", *rows]))
        return "\n\n".join(out) or "(no tables)"


def _decimal(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", ""))
    except InvalidOperation:
        return None
