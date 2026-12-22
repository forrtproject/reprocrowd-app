"""Which way of linking the numbers that report the same result, in a paper's text and tables, is precise enough to use?

One command runs everything, from the papers and the answer key to the results table (benchmarks/AGENTS.md):

    uv run --project backend python benchmarks/2026-12-22-same-result-links.py \
        --live --max-calls 20 --answer-key <key.json> --out <folder>

Without --live it makes no model calls: it scores the methods in code and the finished calls in --out, and says which calls
are missing. The answer key names each paper's document (the app's extraction format, beside the key), the numbers in its text
and the groups of numbers that report the same result:

    {"papers": {"<name>": {"doi": ..., "document": "<file>.json",
        "targets": [{"id": "T001", "ref": "sec1.p1.s1", "printed": "6.9", "comparator": null, "description": ...}],
        "groups": [["T001", "tab1[2,3]", "tab6[2,8]#1"]], "ambiguous": [["T002", "tab1[1,1]"]]}}}

``tab6[2,8]#1`` is the second number in the cell at row 2, column 8 (all counted from 0). Pairs in an "ambiguous" set are left
out of the scores, whichever way a method decides them.

Rules fixed before the first live call: a method is usable for linking without a person's check if its precision over all
pairs is at least 0.95 (mean over its runs); among those, the one with the highest recall is best.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from reprocrowd import childenv, llm, providers, usage
from reprocrowd.errors import ApiError
from reprocrowd.extractions import item_text
from reprocrowd.numbers import Printed, parse_printed, rounded_both
from reprocrowd.schemas.document import Document

ROOT = Path(__file__).resolve().parent.parent
BAR = 0.95
TYPES = ("text–text", "text–table", "table–table")

# ---------- numbers and where they are ----------

NUMBER = re.compile(r"(?<![\w.,])(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?(?![\d_]|[.,]\d)")
CELL_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?|\.\d+)(?:[eE][-+]?\d+)?")
#: Words that annotate a value instead of naming something.
ANNOTATION = re.compile(r"\b(?:p|F|t|z|SE|SD|CI|C\.I|df|N|M|to|NS|ref)\b\.?", re.I)
CONFIDENCE = re.compile(r"\d+\s*%\s*(?:CI\b|C\.I|confidence|credible|prediction interval)", re.I)
CATEGORY = re.compile(r"[<>≤≥]\s*\d+|\d+\s*[–-]\s*\d+")
BOUND = re.compile(r"[<>≤≥]\s*=?\s*$")
SIGN = re.compile(r"(?:^|(?<=[\s(\[,;–]))[−–-]\s*$")


@dataclass
class Slot:
    """One printed number of the text or of a table cell."""

    key: str
    printed: str
    comparator: str | None = None
    percent: bool = False
    description: str = ""
    ref: str = ""
    table: str | None = None
    row: int = 0
    col: int = 0
    part: int = 0
    parts: int = 1
    where: tuple[int, int] | None = None  # in its sentence or cell, sign and bound included

    @property
    def value(self) -> Printed:
        return parse_printed(self.printed, self.comparator)


def _is_label(text: str) -> bool:
    """A cell with words (a name, a heading), as opposed to numbers with their annotation."""
    if CONFIDENCE.search(text):
        return True
    return bool(re.search(r"[^\W\d_]", ANNOTATION.sub("", re.sub(r"(?<=\d)[eE](?=[-+]?\d)", "", text))))


def value_cells(rows: list[list[str]]) -> dict[tuple[int, int], str]:
    """The cells that hold values. Row labels can be numbers themselves (0–3, 1990) and can stand in the second column, under a
    label that spans the group: the first filled cell of a row is a label if any row has words in that place, and so is a range or
    bound of whole numbers there after such a spanning label."""
    first = {i: next((j for j, c in enumerate(row) if c.strip()), None) for i, row in enumerate(rows)}
    label_columns = {0} | {j for i, j in first.items() if i and j is not None and _is_label(rows[i][j])}
    return {(i, j): c for i, row in enumerate(rows) for j, c in enumerate(row)
            if i and not (j in label_columns and (j == first[i] or CATEGORY.fullmatch(c.strip())))
            and CELL_NUMBER.search(c) and not _is_label(c)}


def header_rows(rows: list[list[str]], values: dict[tuple[int, int], str]) -> int:
    return min((i for i, _ in values), default=len(rows))


def shifted(rows: list[list[str]], values: dict[tuple[int, int], str]) -> bool:
    """Whether a column's heading may stand above another column: rows of values wider than the heading, or percentages under a
    heading that doesn't name them while another one does."""
    n = header_rows(rows, values)
    width = max((len(r) for r in rows[:n]), default=0)
    if any(len(rows[i]) > width for i, _ in values):
        return True
    heads = {j: " ".join(r[j] for r in rows[:n] if j < len(r)) for j in range(width)}
    named = {j for j, h in heads.items() if re.search(r"%|percent|proportion|prevalence", h, re.I)}
    percent = {j for (_, j), c in values.items() if re.search(r"\d\s*%", c)}
    return bool(named and percent - named and named - percent)


def table_slots(table) -> list[Slot]:
    out = []
    for (i, j), text in value_cells(table.rows).items():
        found = list(CELL_NUMBER.finditer(text))
        for k, m in enumerate(found):
            start, token = m.start(), m[0]
            if re.fullmatch(r"\d+,\d{1,2}|\d+,\d{4,}", token):
                token = token.replace(",", ".")  # a decimal comma
            bound = BOUND.search(text[:start])
            comparator = None
            if bound:
                comparator = re.sub(r"\s", "", bound[0]).replace("≤", "<=").replace("≥", ">=")
                start = bound.start()
            elif (sign := SIGN.search(text[:start])) and not (k and sign[0].strip() == "–"):
                start, token = sign.start(), "-" + token
            out.append(Slot(f"{table.id}[{i},{j}]" + (f"#{k}" if len(found) > 1 else ""), token, comparator,
                            text[m.end():].lstrip().startswith("%"), ref=table.id, table=table.id, row=i, col=j, part=k,
                            parts=len(found), where=(start, m.end())))
    return out


ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen "
        "nineteen").split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()


def in_words(n: Decimal) -> str | None:
    if n != int(n) or n > 99:
        return None
    n = int(n)
    return ONES[n] if n < 20 else TENS[n // 10 - 2] + (f"[ -]{ONES[n % 10]}" if n % 10 else "")


def text_slots(targets: list[dict], texts: dict[str, str]) -> list[Slot]:
    """The numbers in the text, each found in its sentence. The k-th target with the same digits is the k-th time they occur."""
    out, taken = [], defaultdict(set)
    for t in targets:
        slot = Slot(t["id"], t["printed"], t.get("comparator"), description=t["description"], ref=t["ref"])
        text = texts[t["ref"]]
        wanted = abs(parse_printed(t["printed"]).value)
        free = [m for m in NUMBER.finditer(text) if m.start() not in taken[t["ref"]] and Decimal(m[0].replace(",", "")) == wanted]
        # Printed alike before merely equal: the 2.0 of "IVM-2: 1.1% (0.6 to 2.0)" isn't its 2.
        free.sort(key=lambda m: m[0].replace(",", "") != t["printed"].lstrip("+-").replace(",", ""))
        if free:
            m = free[0]
            taken[t["ref"]].add(m.start())
            before = BOUND.search(text[:m.start()]) or SIGN.search(text[:m.start()])
            slot.where = (before.start() if before else m.start(), m.end())
            slot.percent = text[m.end():].lstrip().startswith("%")
        else:
            words = in_words(wanted)
            if words and (m := re.search(rf"\b{words}\b", text, re.I)):
                slot.where = m.span()
        out.append(slot)
    return out


@dataclass
class Paper:
    name: str
    doc: Document
    slots: list[Slot]
    groups: list[list[str]]
    ambiguous: list[list[str]]
    texts: dict[str, str]
    order: list[str]
    sections: dict[str, str]
    number: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        self.by_key = {s.key: s for s in self.slots}
        self.number = {s.key: n for n, s in enumerate(self.slots, 1)}
        members = [m for g in [*self.groups, *self.ambiguous] for m in g]
        if unknown := [m for m in members if m not in self.by_key]:
            raise SystemExit(f"{self.name}: the answer key names numbers that don't exist: {unknown}")
        flat = [m for g in self.groups for m in g]
        if twice := [m for m, n in Counter(flat).items() if n > 1]:
            raise SystemExit(f"{self.name}: in more than one group: {twice}")
        self.truth = {p for g in self.groups for p in pairs(g)}
        self.unscored = {p for g in self.ambiguous for p in pairs(g)} - self.truth

    def type_of(self, pair) -> str:
        n = sum(self.by_key[k].table is not None for k in pair)
        return TYPES[n]


def pairs(members) -> set[tuple[str, str]]:
    return {tuple(sorted(p)) for p in combinations(set(members), 2)}


def load(key_path: Path) -> list[Paper]:
    key = json.loads(key_path.read_text(encoding="utf-8"))
    out = []
    for name, p in key["papers"].items():
        doc = Document.model_validate_json((key_path.parent / p["document"]).read_text(encoding="utf-8"))
        index = doc.index()
        texts = {i: item_text(item) for i, (kind, item) in index.items() if kind == "sentence"}
        heads, titles = {}, {}
        for s in doc.sections:
            heads[s.level] = s.title
            titles[s.id] = " › ".join(heads[n] for n in sorted(heads) if n <= s.level and heads[n])
        slots = text_slots(p["targets"], texts) + [s for t in doc.tables for s in table_slots(t)]
        lost = [s.key for s in slots if s.where is None]
        if lost:
            raise SystemExit(f"{name}: these numbers aren't printed in the sentences they cite: {lost}")
        out.append(Paper(name, doc, slots, p["groups"], p.get("ambiguous", []), texts, list(texts), titles))
    return out


# ---------- the value step ----------


def agreement(a: Slot, b: Slot) -> str:
    """same: printed alike. rounding: both can hold, one is printed less precisely (rounded, or as a bound). conflict: they can't."""
    x, y = a.value, b.value
    cx, cy = (None if v.comparator in ("=", "~") else v.comparator for v in (x, y))
    if x.value == y.value and cx == cy:
        return "same"
    if cx is None and cy is None:
        coarse = max(x.quantum, y.quantum)
        return "rounding" if set(rounded_both(x.value, coarse)) & set(rounded_both(y.value, coarse)) else "conflict"
    low = lambda v, c: v.value if c in (None, ">", ">=") else Decimal("-Infinity")  # noqa: E731
    high = lambda v, c: v.value if c in (None, "<", "<=") else Decimal("Infinity")  # noqa: E731
    lo, hi = max(low(x, cx), low(y, cy)), min(high(x, cx), high(y, cy))
    touching = lo == hi and (cx in ("<", ">") or cy in ("<", ">"))
    return "conflict" if lo > hi or touching else "rounding"


# ---------- methods in code ----------


def by_exact_value(paper: Paper) -> set:
    return {p for p in pairs(paper.by_key) if agreement(paper.by_key[p[0]], paper.by_key[p[1]]) == "same"}


def by_rounded_value(paper: Paper) -> set:
    return {p for p in pairs(paper.by_key) if agreement(paper.by_key[p[0]], paper.by_key[p[1]]) != "conflict"}


KINDS = [("p", r"\bp[- ]?values?\b|\bp\b(?=\s*[<=])"), ("lower", r"\blower\b"), ("upper", r"\bupper\b"),
         ("sd", r"\bsd\b|\bstd\b|standard deviation"), ("df", r"degrees of freedom|\bdf\b"), ("statistic", r"\bstatistic\b"),
         ("percent", r"%|percent|prevalence|proportion|coverage"), ("coefficient", r"coefficient"), ("difference", r"difference|reduction"),
         ("mean", r"\bmean\b"), ("median", r"\bmedian\b"), ("count", r"\bnumber of\b|\bn\b|\bfreq")]
STOP = set("the of in at and or for with to a an by between from on per vs versus number percentage percent prevalence mean median value "
           "values p ci 95 lower upper bound n sd std standard deviation table year years mm total all group groups".split())


def _words(text: str) -> set[str]:
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w
            for w in re.findall(r"[a-z]+|\d+", text.lower()) if w not in STOP and (len(w) > 1 or w.isdigit())}


def _descriptors(paper: Paper) -> dict[str, tuple[str, set[str]]]:
    """Per number: what kind of number it is, and the words that say of what. Read from the description, or for a table from
    the caption, the headings above (unless they may be shifted) and the row's label."""
    out = {}
    tables = {t.id: t for t in paper.doc.tables}
    layout = {t.id: value_cells(t.rows) for t in paper.doc.tables}
    for s in paper.slots:
        if s.table is None:
            text = s.description
            kind = next((k for k, rx in KINDS if re.search(rx, text, re.I)), "percent" if s.percent else "other")
        else:
            rows, values = tables[s.table].rows, layout[s.table]
            n, bad = header_rows(rows, values), shifted(rows, values)
            above = []
            for r in rows[:n]:  # a heading spans the empty ones after it
                filled = [j for j, c in enumerate(r) if c.strip() and j <= s.col]
                above.append(r[filled[-1]] if filled and not bad else "")
            row = next((c for c in rows[s.row] if c.strip()), "")
            group = next((next(c for c in rows[i] if c.strip()) for i in range(s.row - 1, n - 1, -1)
                          if any(c.strip() for c in rows[i]) and not any((i, j) in values for j in range(len(rows[i])))), "")
            text = " ".join([*(c.text for c in tables[s.table].caption), *above, group, row])
            heading = above[-1] if above else ""
            if heading and not _words(heading):  # "%" or "95% CI" belongs to the named column before it
                last = rows[n - 1]
                above.append(next((last[j] for j in range(min(s.col, len(last) - 1), 0, -1) if _words(last[j])), ""))
                text = f"{text} {above[-1]}"
            interval = s.parts >= 2 and s.part >= s.parts - 2 and re.search(r"\bC\.?I\b", heading, re.I)
            kind = (("lower", "upper")[s.part - (s.parts - 2)] if interval else "percent" if s.percent or "%" in heading else
                    next((k for k, rx in KINDS if re.search(rx, heading, re.I)), "count" if s.printed.isdigit() else "other"))
        out[s.key] = kind, _words(text)
    return out


def by_descriptors(paper: Paper) -> set:
    """Same kind of number, and each is the other's best match by the words they share, weighted by how rare those are: the part of
    the description's words that a table's number has, or of the words of either for two numbers of the same sort."""
    d = _descriptors(paper)
    seen = Counter(w for _, words in d.values() for w in words)
    weight = {w: math.log((1 + len(d)) / n) for w, n in seen.items()}
    place = {s.key: s.table or "text" for s in paper.slots}

    def score(a, b):
        (ka, wa), (kb, wb) = d[a], d[b]
        mixed = (place[a] == "text") != (place[b] == "text")
        of = (wa if place[a] == "text" else wb) if mixed else wa | wb
        whole = sum(weight[w] for w in of)
        return sum(weight[w] for w in wa & wb) / whole if ka == kb and whole else 0.0

    best: dict[tuple[str, str], tuple[float, list[str]]] = {}
    for a, b in pairs(d):
        if (v := score(a, b)) < 0.6:
            continue
        for x, y in ((a, b), (b, a)):  # the best match in each other place: the text, or one table
            top, names = best.get((x, place[y]), (0.0, []))
            if v > top:
                best[x, place[y]] = v, [y]
            elif v == top:
                names.append(y)
    unique = {(x, names[0]) for (x, _), (_, names) in best.items() if len(names) == 1}
    return {tuple(sorted(p)) for p in unique if p[::-1] in unique}


# ---------- the model ----------

PROMPT = """You are given the numbers that a scientific paper reports in its text and in its tables. {hidden}

Find the numbers that report **the same result** in different places, so that a reproduction of the paper has to compute it only once.

Two numbers report the same result only if they are the same quantity: the same kind of number (mean, percentage, count, coefficient, lower or upper bound of an interval, test statistic, p-value …) of the same variable, for the same group or sample, at the same time, in the same comparison, and from the same analysis or model with the same adjustment. One computation on the same data would give both.

These are not the same result:
- a count and its percentage, an estimate and a bound of its interval or its p-value
- a group's mean and a difference between groups
- an unadjusted and an adjusted estimate
- the same measure for another group, time, category or outcome, or by another method of measurement

Rules:
- Go by what the paper says each number is, not by what it probably meant. If a sentence lists results in an order ("respectively"), use that order.{judge}
- A table's headings can stand above the wrong column when it was read from the PDF or the XML; such tables are marked. Then work out from the row labels, the form of the numbers and the caption what each column holds.
- The same result can appear more than twice, and also twice within one table (such as the size of the same sample in two rows).
- Use "same" only when the paper leaves no reasonable doubt. A wrong link hides a result from the reproduction, a missing one only costs some extra work. Use "unsure" for numbers that may be the same result.
- Each number is in at most one "same" group.

## The text

{text}

## What each number in the text is

{numbers}

## The tables

{tables}

## Your answer

Only a JSON object in this form, with the groups of two or more numbers that report the same result, by their numbers in ⟦ ⟧:

{{"groups": [{{"quantity": "mean response time, congruent trials", "members": [212, 387], "certainty": "same"}}, {{"quantity": "…", "members": [203, 341], "certainty": "unsure"}}]}}
"""
HIDDEN = ("Each of them is replaced by a marker such as ⟦12⟧: its value is hidden on purpose, because the paper may print one result "
          "with different rounding or with an error. Other numbers equal to a hidden one are shown as #.")
SHOWN = "Each of them is marked with a number of its own and its printed value, such as ⟦12: 4.5⟧."
JUDGE_HIDDEN = " Decide by meaning alone; the values are compared afterwards."
JUDGE_SHOWN = (" Decide by meaning: the paper may print one result with different rounding or with an error, and different results "
               "can have the same value.")


class Group(BaseModel):
    model_config = ConfigDict(extra="ignore")
    quantity: str = ""
    members: list[int]
    certainty: Literal["same", "unsure"]


class Answer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    groups: list[Group]


def _mark(text: str, slots: list[Slot], paper: Paper, masked: bool, hide: set[Decimal]) -> str:
    """The text with a marker for each number, and other numbers equal to a hidden one hidden too (years aside)."""
    out, last = [], 0

    def rest(part: str) -> str:
        if not masked:
            return part
        return NUMBER.sub(lambda m: "#" if Decimal(m[0].replace(",", "")) in hide else m[0], part)

    for s in sorted((s for s in slots if s.where), key=lambda s: s.where):
        start, end = s.where
        shown = "" if masked else f": {text[start:end].strip()}"
        out += [rest(text[last:start]), f"⟦{paper.number[s.key]}{shown}⟧"]
        last = end
        if masked and (cue := re.match(r"\s*[*†‡⁎]+", text[last:])):  # stars tell how small a p-value is
            last += cue.end()
    return "".join(out) + rest(text[last:])


def prompt(paper: Paper, masked: bool) -> str:
    # Short whole numbers are everywhere (12 months, stage 3, Table 2) and say what a result is about, so only decimals and
    # numbers from 100 are hidden where they aren't a result themselves, and years aren't.
    hide = {abs(v) for s in paper.slots if (v := s.value.value) != int(v) or abs(v) >= 100} - {Decimal(y) for y in range(1900, 2100)}
    cited = defaultdict(list)
    for s in paper.slots:
        if s.table is None:
            cited[s.ref].append(s)
    lines, section, before = [], None, None
    for ref in paper.order:
        if ref in cited:
            head = paper.doc.section_of(ref)
            if head != section:
                lines.append(f"\n### {paper.sections.get(head, '')}")
                section = head
            if before not in cited and before and before.rsplit(".", 1)[0] == ref.rsplit(".", 1)[0]:
                lines.append(_mark(paper.texts[before], [], paper, masked, hide))
            legend = "" if ref.startswith("sec") else f"({ref.split('.')[0]}) "
            lines.append(legend + _mark(paper.texts[ref], cited[ref], paper, masked, hide))
        before = ref
    numbers = [f"⟦{paper.number[s.key]}⟧ " + _mark(s.description, [], paper, masked, hide) for s in paper.slots if s.table is None]
    tables = []
    for t in paper.doc.tables:
        values = value_cells(t.rows)
        slots = defaultdict(list)
        for s in paper.slots:
            if s.table == t.id:
                slots[s.row, s.col].append(s)
        title = f"### {t.label}: " + " ".join(_mark(c.text, [], paper, masked, hide) for c in t.caption)
        if shifted(t.rows, values):
            title += "\n(The headings of this table may stand above the wrong column.)"
        body = [" | ".join(_mark(c, slots[i, j], paper, masked, hide if (i, j) in values else set()) for j, c in enumerate(row))
                for i, row in enumerate(t.rows)]
        tables.append("\n".join([title, "", *body]))
    return PROMPT.format(hidden=HIDDEN if masked else SHOWN, judge=JUDGE_HIDDEN if masked else JUDGE_SHOWN, text="\n".join(lines).strip(),
                         numbers="\n".join(numbers), tables="\n\n".join(tables))


def links(paper: Paper, answer: Answer) -> tuple[set, set]:
    """The pairs the model is sure of and those it isn't. A number in two "same" groups contradicts the answer's own rule, so those
    groups count as unsure."""
    key = {n: k for k, n in paper.number.items()}
    groups = [([key[m] for m in dict.fromkeys(g.members) if m in key], g.certainty) for g in answer.groups]
    times = Counter(m for g, c in groups if c == "same" for m in g)
    sure, unsure = set(), set()
    for g, c in groups:
        (sure if c == "same" and all(times[m] == 1 for m in g) else unsure).update(pairs(g))
    return sure, unsure - sure


# ---------- running and scoring ----------


@dataclass
class Run:
    """One method on one paper: the pairs it links, those it flags as uncertain, and what a model call cost."""

    linked: set
    unsure: set = field(default_factory=set)
    tokens: int = 0
    seconds: float = 0.0


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Calls:
    """The model calls, each kept in ``out``. A finished one is used again only for the same prompt, model, effort, CLI version and code."""

    def __init__(self, args, settings: dict):
        self.args, self.settings, self.out = args, settings, args.out
        self.missing: list[str] = []
        self.failed: list[str] = []

    def attempts(self) -> int:
        return len(list((self.out / "llm-calls").glob("*/prompt.txt")))

    def get(self, paper: Paper, masked: bool, repeat: int) -> tuple[Answer, int, float] | None:
        name = f"{paper.name}-{'hidden' if masked else 'shown'}-{repeat}"
        text = prompt(paper, masked)
        identity = {**self.settings, "prompt_sha256": sha256(text.encode())}
        path = self.out / "answers" / f"{name}.json"
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["identity"] == identity:
                if saved["error"]:
                    self.failed.append(f"{name}: {saved['error']}")
                    return None
                return Answer.model_validate(saved["answer"]), saved["tokens"], saved["seconds"]
        if not self.args.live or self.attempts() >= self.args.max_calls or self.args.only and paper.name not in self.args.only:
            self.missing.append(name)
            return None
        answer, error, tokens, seconds, model_used = None, None, 0, 0.0, None
        try:
            call = llm.run_outside(self.out, "interpretation", text, profile_name=self.args.profile, instructions="", template="custom",
                                   model=self.args.model)
            seconds, model_used = call.duration_ms / 1000, call.model_used
            tokens = sum(t.total_tokens for t in usage.codex_turns(call.output.splitlines()))
            answer = Answer.model_validate(llm.output_json(call))
        except (ApiError, ValidationError, ValueError) as e:  # a failed call is a result, and isn't repeated
            error = f"{type(e).__name__}: {e}"[:500]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"identity": identity, "error": error, "model_used": model_used, "tokens": tokens, "seconds": seconds,
                                    "answer": answer.model_dump() if answer else None}, indent=1), encoding="utf-8")
        print(f"{name}: {error or 'done'} ({seconds:.0f} s, {tokens} tokens)", flush=True)
        if error:
            self.failed.append(f"{name}: {error}")
            return None
        return answer, tokens, seconds


def counts(paper: Paper, linked: set) -> dict[str, tuple[int, int, int]]:
    """Per kind of pair: right links, links, pairs in the answer key."""
    scored = linked - paper.unscored
    out = {t: (sum(paper.type_of(p) == t for p in scored & paper.truth), sum(paper.type_of(p) == t for p in scored),
               sum(paper.type_of(p) == t for p in paper.truth)) for t in TYPES}
    out["all"] = tuple(map(sum, zip(*out.values())))
    return out


def share(a: int, b: int) -> str:
    return f"{a / b:.2f} ({a}/{b})" if b else "– (0/0)"


def spread(values: list[tuple[int, int]]) -> str:
    """The mean over runs with its range; a single run with its numbers."""
    if len(values) == 1:
        return share(*values[0])
    ratios = [a / b for a, b in values if b]
    if not ratios:
        return "–"
    return f"{mean(ratios):.2f} [{min(ratios):.2f}–{max(ratios):.2f}]"


def score(papers: list[Paper], methods: dict[str, list[dict[str, Run]]]) -> str:
    """``methods``: per method its runs, each a Run per paper. Only runs with every paper count."""
    lines = ["| Method | Runs | " + " | ".join(f"{t}: precision, recall" for t in [*TYPES, "all"]) + " | Conflicts found | Uncertain pairs (right) | Tokens per paper | Seconds per paper |",
             "| --- | --- | " + " | ".join("---" for _ in range(8)) + " |"]
    conflicts = {p.name: {q for q in p.truth if agreement(p.by_key[q[0]], p.by_key[q[1]]) == "conflict"} for p in papers}
    total = sum(map(len, conflicts.values()))
    for name, runs in methods.items():
        runs = [r for r in runs if len(r) == len(papers)]
        if not runs:
            lines.append(f"| {name} | 0 |" + " – |" * 8)
            continue
        cells = []
        for t in [*TYPES, "all"]:
            sums = [tuple(map(sum, zip(*(counts(p, r[p.name].linked)[t] for p in papers)))) for r in runs]
            cells.append(f"{spread([(a, b) for a, b, _ in sums])}, {spread([(a, c) for a, _, c in sums])}")
        found = [sum(len(conflicts[p.name] & r[p.name].linked) for p in papers) for r in runs]
        unsure = [(sum(len(r[p.name].unsure & p.truth) for p in papers), sum(len(r[p.name].unsure - p.unscored) for p in papers)) for r in runs]
        cost = [r[p.name] for r in runs for p in papers]
        cells += [f"{mean(found):.1f} of {total}", f"{mean(b for _, b in unsure):.1f} ({mean(a for a, _ in unsure):.1f})",
                  f"{mean(c.tokens for c in cost):.0f}", f"{mean(c.seconds for c in cost):.0f}"]
        lines.append(f"| {name} | {len(runs)} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def by_paper(papers: list[Paper], methods: dict[str, list[dict[str, Run]]]) -> str:
    lines = ["| Method | " + " | ".join(f"{p.name}: precision, recall" for p in papers) + " |", "| --- |" + " --- |" * len(papers)]
    for name, runs in methods.items():
        cells = []
        for p in papers:
            c = [counts(p, r[p.name].linked)["all"] for r in runs if p.name in r]
            cells.append(f"{spread([(a, b) for a, b, _ in c])}, {spread([(a, t) for a, _, t in c])}" if c else "–")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def verdict(papers: list[Paper], methods: dict[str, list[dict[str, Run]]]) -> str:
    passing = []
    for name, runs in methods.items():
        sums = [tuple(map(sum, zip(*(counts(p, r[p.name].linked)["all"] for p in papers)))) for r in runs if len(r) == len(papers)]
        if sums and all(b for _, b, _ in sums) and mean(a / b for a, b, _ in sums) >= BAR:
            passing.append((mean(a / c for a, _, c in sums), name))
    if not passing:
        return f"No method reaches a precision of {BAR}."
    return f"Precision of at least {BAR}: " + "; ".join(f"{n} (recall {r:.2f})" for r, n in sorted(passing, reverse=True)) + "."


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--answer-key", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True, help="a folder outside Git, or under test-output/")
    ap.add_argument("--live", action="store_true", help="make the missing model calls (needs --max-calls)")
    ap.add_argument("--max-calls", type=int, help="most calls in all, those of earlier attempts in --out included")
    ap.add_argument("--only", nargs="*", help="make calls for these papers only")
    ap.add_argument("--profile", default="codex")
    ap.add_argument("--model")
    ap.add_argument("--repeats", type=int, default=3, help="runs per paper with hidden values")
    ap.add_argument("--shown-repeats", type=int, default=2, help="runs per paper with the values shown")
    ap.add_argument("--show-prompts", action="store_true", help="write the prompts to --out and stop")
    args = ap.parse_args()
    args.out = args.out.resolve()
    if args.out.is_relative_to(ROOT) and subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(args.out)]).returncode:
        raise SystemExit("--out is inside the repository and not ignored by Git")
    papers = load(args.answer_key)
    if args.show_prompts:
        args.out.mkdir(parents=True, exist_ok=True)
        for p in papers:
            for masked in (True, False):
                (args.out / f"prompt-{p.name}-{'hidden' if masked else 'shown'}.txt").write_text(prompt(p, masked), encoding="utf-8")
        return
    os.environ["REPROCROWD_CONFIG"] = str(ROOT / "backend/src/reprocrowd/default-config.toml")  # not the settings of whoever runs it
    name, profile, argv, _ = llm.command(args.profile, model=args.model)
    if childenv.cli_name(argv) != "codex":
        raise SystemExit("this script reads token use and billing for the Codex CLI only")
    if args.live:
        if args.max_calls is None:
            raise SystemExit("--live needs --max-calls")
        if git("status", "--porcelain"):
            raise SystemExit("commit your changes first: a live run records the commit it ran from")
        if found := [v for v in ("OPENAI_API_KEY", "CODEX_API_KEY") if v in os.environ]:
            raise SystemExit(f"{', '.join(found)} would bill an API account instead of the subscription")
    cli = subprocess.run([*llm.resolve_argv([argv[0]]), "--version"], capture_output=True, text=True).stdout.strip()
    settings = {"profile": name, "model": args.model or profile.model, "effort": profile.effort, "cli": cli,
                "backend_tree": git("rev-parse", "HEAD:backend"), "script_blob": sha256(Path(__file__).read_bytes()),
                "answer_key_sha256": sha256(args.answer_key.read_bytes()),
                "documents_sha256": {p.name: sha256((args.answer_key.parent / d["document"]).read_bytes())
                                     for p, d in zip(papers, json.loads(args.answer_key.read_text())["papers"].values())}}
    calls = Calls(args, settings)

    def model_runs(masked: bool, repeats: int) -> list[dict[str, Run]]:
        runs = []
        for k in range(1, repeats + 1):
            run = {}
            for p in papers:
                if got := calls.get(p, masked, k):
                    run[p.name] = Run(*links(p, got[0]), got[1], got[2])
            runs.append(run)
        return runs

    hidden = model_runs(True, args.repeats)
    agreed = []  # both of two runs must be sure; what only one links is uncertain
    for a, b in combinations(hidden, 2):
        agreed.append({n: Run(a[n].linked & b[n].linked, (a[n].linked | b[n].linked | a[n].unsure | b[n].unsure) - (a[n].linked & b[n].linked),
                              a[n].tokens + b[n].tokens, a[n].seconds + b[n].seconds) for n in a.keys() & b.keys()})
    methods = {"Exact value": [{p.name: Run(by_exact_value(p)) for p in papers}],
               "Rounded value": [{p.name: Run(by_rounded_value(p)) for p in papers}],
               "Descriptors, in code": [{p.name: Run(by_descriptors(p)) for p in papers}],
               "Model, values hidden": hidden, "Model, values hidden, two runs agree": agreed,
               "Model, values shown": model_runs(False, args.shown_repeats)}
    sizes = ["| Paper | Numbers in the text | Numbers in tables | Groups | " + " | ".join(f"{t} pairs" for t in TYPES) + " | Conflicting pairs | Pairs left out |",
             "| --- |" + " --- |" * 8]
    for p in papers:
        c = counts(p, set())
        sizes.append(f"| {p.name} | {sum(s.table is None for s in p.slots)} | {sum(s.table is not None for s in p.slots)} | {len(p.groups)} | "
                     + " | ".join(str(c[t][2]) for t in TYPES)
                     + f" | {sum(agreement(p.by_key[a], p.by_key[b]) == 'conflict' for a, b in p.truth)} | {len(p.unscored)} |")
    conflicts = [f"- {p.name}: {a} {p.by_key[a].printed} and {b} {p.by_key[b].printed}; linked in "
                 + f"{sum((a, b) in r[p.name].linked for r in hidden if p.name in r)} of {sum(p.name in r for r in hidden)} runs with hidden values"
                 for p in papers for a, b in sorted(p.truth) if agreement(p.by_key[a], p.by_key[b]) == "conflict"]
    report = "\n\n".join([
        "Answer key:\n\n" + "\n".join(sizes), "Pooled over the papers:\n\n" + score(papers, methods), "By paper:\n\n" + by_paper(papers, methods),
        verdict(papers, methods), "Conflicting pairs in the answer key:\n\n" + "\n".join(conflicts),
        "Failed calls: " + ("; ".join(calls.failed) or "none"), "Calls not made: " + (", ".join(calls.missing) or "none"),
        f"Calls made, failed ones included: {calls.attempts()}"]) + "\n"
    args.out.mkdir(parents=True, exist_ok=True)
    wrong = {n: [{p.name: {"wrong": sorted(r[p.name].linked - p.truth - p.unscored), "missed": sorted(p.truth - r[p.name].linked)}
                  for p in papers if p.name in r} for r in runs] for n, runs in methods.items()}
    (args.out / "errors.json").write_text(json.dumps(wrong, indent=1), encoding="utf-8")
    (args.out / "versions.json").write_text(json.dumps({**settings, "app_commit": git("rev-parse", "HEAD")}, indent=1), encoding="utf-8")
    (args.out / "results.md").write_text(report, encoding="utf-8")
    print("\n" + report)


if __name__ == "__main__":
    main()
