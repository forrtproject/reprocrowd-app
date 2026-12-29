"""Blinding of the first Track B attempt (policy reprocrowd-blinding/1).

The coding agent of the first attempt may run and debug its code, but never sees the values it is meant to reproduce:

- It gets blinded copies in ``jobs/blind/``: the targets without expected values (tables keep their layout, header row and
  text labels), the analysis plan, and the article's text without the sections that report results and without the passages
  the targets cite. Expected values left elsewhere in that text are replaced by ``[withheld]``.
- The OS file mask (macOS sandbox-exec, Linux bubblewrap) hides the files that hold the expected values: targets,
  extractions, full texts, metadata, comparison, report, evidence and this record. Without a mask (Windows, or no working OS sandbox) the agent works
  in a staged copy that leaves them out (staging.py), but could still open the originals, so the attempt is never called
  blinded.
- The prompt and every readable text file are searched for the withheld values; the record lists what was found.

Values are matched as printed numbers (``.170`` = ``0.170``, sign ignored). Values with fewer than three significant digits,
and bounds such as ``< .001``, are too common to replace everywhere; they are withheld only with their passages, and the
record lists where they still occur.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Iterable

from . import recreation, table_layout
from .curation import Curation
from .errors import ApiError, conflict
from .extractions import Passages
from .numbers import parse_printed
from .package import Package, atomic_write, sha256_file
from .schemas.attempts import Blinding, FileDigest, Leak
from .schemas.curation import Ref, Target
from .schemas.manifest import Manifest

WITHHELD = "[withheld]"
BLIND_DIR = "jobs/blind"
FILES = {"targets": f"{BLIND_DIR}/targets.json", "plan": f"{BLIND_DIR}/analysis_plan.json", "paper": f"{BLIND_DIR}/paper.md"}
WITHHELD_FIELDS = ["expected", "printed", "comparator", "decimals", "refs (the passages that report the value)",
                   "table cell values (the layout, header row and text labels are kept)", "the order of categorical options (sorted)"]
#: Section titles that report results. The text of these sections never reaches the first attempt.
RESULTS_SECTION = re.compile(r"\b(abstract|results?|findings|discussion|conclusions?|summary|highlights)\b", re.I)
#: Top-level entries that hold expected values or the article, hidden from analysis runs and from the first attempt's agent.
SENSITIVE = ("results_schema.json", "targets.json", "actions.json", "analysis_plan.json", "attempts.json", "comparison.json",
             "report.html", "verdict.json", "provisional.json", "interpretation.json", "descriptive.json", "other_track.json", "licenses.json",
             "inputs.json", "datapackage.json", "README.md", "attestations.json", "original_code.json", "repairs.json", "same_results.json",
             "main_claims.json", "step_settings.json", "extraction_snapshot.json", "snapshots",
             "REPRODUCTION-NOTES.txt", "extractions", "fulltext", "fulltexts", "metadata", "figures", "evidence")
_SENSITIVE_KINDS = {"fulltext", "extraction", "figure", "curation", "export", "report", "metadata"}
#: A number as printed in running text: 512.40, .05, 1,234, 1.2e-3, 512.4ms. Not part of a version (4.2.1) or a word (T001).
#: A comma beside a number with a decimal point separates values even without a space ([2.31,0.5]), unless it groups
#: thousands (1,234.5). After another comma that is a row of columns, not thousands (T001,8,467.4). Between whole numbers
#: a comma is only read as thousands (512,530).
_NUMBER = re.compile(r"(?:(?<![\w.,])\d{1,3}(?:,\d{3})+\.\d+|(?<![\w.])\d*\.\d+)(?:[eE][−–—+-]?\d+)?(?![\d_]|\.\d)"
                     r"|(?<![\w.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:[eE][−–—+-]?\d+)?(?![\d_]|[.,]\d)")
_SCAN_LIMIT = 2_000_000

LIMITS = [
    "The coding agent's CLI keeps its network access and the model its prior knowledge: it could find published values elsewhere.",
    "The CLI's global instructions (CLAUDE.md, AGENTS.md) still apply and are not searched.",
    "Values are found as printed numbers: the same value written differently (a percentage as a proportion, another rounding) is not found.",
    ("Two values separated by a comma without a space can be missed if one is a whole number: 512,530 and 1,512.4 are each "
     "read as one number, and 0.5,1,234.5 ends in 234.5. Two decimals ([2.31,0.5]) are both found."),
    ("Values with fewer than three significant digits (trailing zeros not counted), and bounds, are withheld only with the "
     "passages that report them."),
    "Categorical answers are left out of the targets but not searched for in the remaining text.",
    "Study inputs are not searched: a data file can contain a reported value (a summary table, say).",
    "Section titles decide which sections report results; a results passage under another title is withheld only if a target cites it.",
]


@dataclass(frozen=True)
class Value:
    target: str
    printed: str
    value: Decimal
    distinctive: bool


def _decimal(token: str) -> Decimal | None:
    try:
        return abs(Decimal(re.sub(r"[−–—]", "-", token).replace(",", "")))
    except InvalidOperation:
        return None


def _distinctive(value: Decimal, comparator: str | None) -> bool:
    """Whether a value is specific enough to search for: at least three significant digits, or two with a decimal point.
    Trailing zeros don't count. They are formatting (1.00, 15.0, 0.050, 100), and the value is matched as a number, so a
    padded 1.00 would otherwise match every bare 1 (a list number, a step, a scale point)."""
    if comparator in ("<", "<=", ">", ">="):
        return False
    with localcontext() as ctx:
        ctx.prec = max(28, len(value.as_tuple().digits) + 2)
        n = abs(value).normalize()
    if not n:
        return False
    t = n.as_tuple()
    return len(t.digits) >= 3 or (int(t.exponent) < 0 and len(t.digits) >= 2)


def _number_value(raw: Any, target: str, comparator: str | None = None) -> Value | None:
    text = str(raw).strip().strip("()[]")
    try:
        p = parse_printed(text, comparator)
    except Exception:  # noqa: BLE001 - labels and text cells are not values
        return None
    return Value(target, p.token, abs(p.value), _distinctive(p.value, p.comparator))


def withheld_values(targets: Iterable[Target], *, mapping: bool = False) -> list[Value]:
    out: dict[tuple[str, Decimal], Value] = {}
    for t in targets:
        found: list[Value | None] = []
        if t.type == "number" and t.expected is not None:
            found.append(_number_value(t.printed or repr(t.expected), t.id, t.comparator))
        elif t.type == "table" and mapping:
            found.extend(_number_value(token, t.id) for token in table_layout.reported_cells(t.expected))
        elif t.type == "table" and isinstance(t.expected, list):
            for c in (c for row in t.expected for c in row if str(c).strip()):
                v = _number_value(c, t.id)
                # A compound cell ("512.4 (12.3)", "[0.12, 0.45]") is not one value: each number in it is.
                found.extend([v] if v is not None else [_number_value(m.group(), t.id) for m in _NUMBER.finditer(str(c))])
        for v in found:  # one entry per value; a distinctive printing (512.4) wins over a bound (< 512.4)
            if v is not None and ((v.target, v.value) not in out or v.distinctive and not out[(v.target, v.value)].distinctive):
                out[(v.target, v.value)] = v
    return list(out.values())


def numbers_in(text: str) -> Iterable[tuple[int, int, Decimal]]:
    for m in _NUMBER.finditer(text):
        d = _decimal(m.group())
        if d is not None:
            yield m.start(), m.end(), d


_IDENTIFIER = re.compile(r"\b(?:fig(?:ure)?|table|study|experiment|model|wave|time|group|condition|level|phase|arm|visit|panel)\.?\s*$", re.I)
_ANSWER = re.compile(r"(?:[=<>≤≥≈~]|\b(?:mean|median|estimate|effect|difference of|differ by|was|were|n|p|sd|se))\s*[+−-]?\s*$", re.I)


def mapping_text(text: str, values: Redactor) -> str:
    """Hide matching numbers in setup text while retaining references, calendar years and design levels."""
    out, last = [], 0
    for start, end, number in table_layout.numbers_in(text):
        before, token = text[:start], text[start:end]
        answer = _ANSWER.search(before) or not token.isdigit() or text[end:].lstrip().startswith("%")
        if not answer and (_IDENTIFIER.search(before) or re.fullmatch(r"(?:18|19|20)\d{2}", token)):
            continue
        if number in values.distinct or (answer and number in values.short):
            if sign := re.search(r"(?<!\w)[+−–—-]\s*$", before):
                start = sign.start()
            out.extend((text[last:start], WITHHELD))
            last = end
    return "".join(out) + text[last:]


class Redactor:
    def __init__(self, values: list[Value]):
        self.values = values
        self.distinct: dict[Decimal, list[Value]] = {}
        for v in values:  # targets can share a value: a leak names them all
            if v.distinctive:
                self.distinct.setdefault(v.value, []).append(v)
        self.short = {v.value: v for v in values if not v.distinctive}
        self.redacted: set[str] = set()
        self.short_seen: set[str] = set()

    def __call__(self, text: str) -> str:
        if not text:
            return text
        out, last = [], 0
        for start, end, d in numbers_in(text):
            if d in self.distinct:
                out += [text[last:start], WITHHELD]
                last = end
                self.redacted.update(v.printed for v in self.distinct[d])
            elif d in self.short:
                self.short_seen.add(self.short[d].printed)
        return "".join(out) + text[last:]

    def find(self, text: str) -> list[Value]:
        """Distinctive withheld values in a text (for the search)."""
        return [v for _, _, d in numbers_in(text) for v in self.distinct.get(d, [])]


def _key(ref: Ref) -> str:
    return f"{ref.extraction}#{ref.id}"


@dataclass
class BlindView:
    """Blinded material for the first attempt, computed from the package's current targets, plan and extractions."""

    pkg: Package
    targets: list[Target] = field(default_factory=list)
    redact: Redactor = field(init=False)
    cited: dict[str, list[str]] = field(default_factory=dict)  # passage key → target ids
    sections: list[str] = field(default_factory=list)
    _results: dict[str, set[str]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self):
        if not self.targets:
            self.targets = _targets(self.pkg)
        self.redact = Redactor(withheld_values(self.targets))
        self.passages = Passages(self.pkg)
        for t in self.targets:
            for r in t.refs:
                self.cited.setdefault(_key(r), []).append(t.id)

    def results_sections(self, extraction: str) -> set[str]:
        """Sections whose titles say they report results, with their subsections (Results › Study 1)."""
        if extraction not in self._results:
            doc, out, level = self.passages.doc(extraction), set(), None
            for sec in doc.sections if doc else []:
                if level is not None and sec.level <= level:
                    level = None
                if level is None and RESULTS_SECTION.search(sec.title or ""):
                    level = sec.level
                if level is not None:
                    out.add(sec.id)
            self._results[extraction] = out
        return self._results[extraction]

    def _withheld_section(self, extraction: str, item_id: str) -> bool:
        doc = self.passages.doc(extraction)
        if doc is None:
            return False
        sid = doc.section_of(item_id) if not item_id.startswith("sec") else item_id.split(".")[0]
        return sid in self.results_sections(extraction)

    def withheld(self, ref: Ref) -> str | None:
        """Why a passage is withheld, or None."""
        key = _key(ref)
        ids = self.cited.get(key) or self.cited.get(f"{ref.extraction}#{ref.id.split('.')[0]}")
        if not ids:  # a cited part of it, such as a sentence of a figure's or table's caption
            ids = sorted({t for k, v in self.cited.items() if k.startswith(key + ".") for t in v})
        if ids:
            return f"reports {', '.join(ids)}"
        if self._withheld_section(ref.extraction, ref.id):
            return "in a section that reports results"
        return None

    def passage(self, ref: Ref) -> str:
        """The text of a ref as the first attempt sees it (master-script source comments, plan)."""
        why = self.withheld(ref)
        return f"[withheld: {why}]" if why else self.redact(self.passages.text(ref))

    def extractions(self) -> list[str]:
        m = self.pkg.load()
        return [r.name for r in m.by_kind("extraction")]

    def paper(self) -> str:
        lines: list[str] = []
        for name in self.extractions():
            doc = self.passages.doc(name)
            if doc is None:
                continue
            lines += [f"# {self.redact(doc.title or '(untitled)')} ({name})", ""]
            for sec in doc.sections:
                lines.append(f"{'#' * min(sec.level + 1, 6)} {self.redact(sec.title or '(untitled section)')} [{sec.id}]")
                if sec.id in self.results_sections(name):
                    self.sections.append(f"{name}#{sec.id} {sec.title}")
                    lines += ["[withheld: this section reports results]", ""]
                    continue
                for p in sec.paragraphs:
                    lines.append(" ".join(f"[{s.id}] {self.passage(Ref(extraction=name, id=s.id))}" for s in p.sentences))
                    lines.append("")
            for item in [*doc.figures, *doc.tables]:
                ref = Ref(extraction=name, id=item.id)
                why = self.withheld(ref)
                lines.append(f"## {self.redact(item.label)} [{item.id}]")
                if why:
                    lines += [f"[withheld: {why}]", ""]
                    continue
                lines.append(" ".join(self.redact(s.text) for s in item.caption))
                for row in getattr(item, "rows", None) or []:
                    lines.append("| " + " | ".join(self.redact(c) for c in row) + " |")
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def withheld_passages(self) -> list[str]:
        return sorted(self.cited)

    def blind_targets(self) -> dict[str, Any]:
        out, seen = [], set()
        for t in _output_targets(self.pkg):  # what to compute; disabled targets are only withheld
            if t.id in seen:
                continue
            seen.add(t.id)
            item: dict[str, Any] = {"id": t.id, "type": t.type, "description": self.redact(t.description)}
            if t.unit:
                item["unit"] = t.unit
            if t.note:
                item["note"] = self.redact(t.note)
            if t.options:
                item["options"] = sorted(t.options, key=str.casefold)
            if t.type == "table" and isinstance(t.expected, list):
                item["table_layout"] = _layout(t.expected, self.redact)
            out.append(item)
        return {"note": ("The expected values are withheld: this is the first, blinded attempt. Tables give their layout: the "
                         "header row and text labels, null where a value goes."), "results": out}

    def blind_plan(self) -> dict[str, Any]:
        from .scripts import resolve_plan

        plan = resolve_plan(self.pkg)
        steps = []
        for s in plan.steps:
            d = s.model_dump(mode="json", exclude_none=True)
            d["summary"] = self.redact(s.summary)
            if s.note:
                d["note"] = self.redact(s.note)
            d["refs"] = [{"extraction": r.extraction, "id": r.id, **({"withheld": why} if (why := self.withheld(r)) else {})} for r in s.refs]
            steps.append(d)
        return {"steps": steps}


def _layout(rows: list[list[str]], redact) -> list[list[str | None]]:
    out: list[list[str | None]] = []
    for i, row in enumerate(rows):
        if i == 0:
            out.append([redact(c) for c in row])
            continue
        cells: list[str | None] = []
        for j, c in enumerate(row):
            text = str(c)
            is_label = j == 0 and text.strip() and _number_value(text, "") is None
            # Keep structural blanks distinct from null placeholders for values to compute.
            cells.append(redact(text) if is_label or not text.strip() else None)
        out.append(cells)
    return out


def _targets(pkg: Package) -> list[Target]:
    """Every target the agent could be asked about: the frozen ones and the current curation."""
    from .run import frozen_targets

    try:
        frozen = list(frozen_targets(pkg))
    except Exception:  # noqa: BLE001 - no frozen targets yet
        frozen = []
    current = [t for t, _ in Curation(pkg, "targets").effective(include_disabled=True)]
    ids = {t.id for t in frozen}
    # The frozen targets first (what the code is written against); a target edited since adds its current values too.
    return frozen + [t for t in current if t.id not in ids] + [t for t in current if t.id in ids and t not in frozen]


def _output_targets(pkg: Package) -> list[Target]:
    """What the agent is asked to compute: the frozen targets, or before they are frozen the enabled ones."""
    from .run import frozen_targets

    try:
        return list(frozen_targets(pkg))
    except Exception:  # noqa: BLE001 - no frozen targets yet
        return [t for t, _ in Curation(pkg, "targets").effective()]


def planner_saw_results(pkg: Package) -> bool:
    """A model extracted the plan from the article (results sections included); the plan steps may echo what it read."""
    try:
        return any(not r.disabled for r in Curation(pkg, "actions").load().llm_runs)
    except (OSError, ValueError, ApiError):
        return False


def sensitive_paths(pkg: Package, m: Manifest | None = None) -> list[Path]:
    """Top-level package entries that hold expected values or the article."""
    m = m or pkg.load()
    root = pkg.root.resolve()
    names = set(SENSITIVE)
    for r in m.resources:
        if r.reprocrowd.kind in _SENSITIVE_KINDS:
            names.add(r.path.split("/")[0])
    names.discard("inputs")
    names.discard("schemas")
    return [root / n for n in sorted(names) if (root / n).exists()]


def masked(boundary: recreation.Access, pkg: Package, allowed: list[Path] = ()) -> recreation.Access:
    """The boundary with the sensitive paths hidden too (and the blinded files readable)."""
    if boundary.backend not in ("macos_sandbox_exec", "linux_bwrap", "staged"):
        return boundary
    hidden = list(boundary.hidden)
    hidden += [p for p in sensitive_paths(pkg) if not any(p.is_relative_to(h) for h in hidden)]
    return recreation.Access(boundary.backend, [*boundary.allowed, *(p.resolve() for p in allowed)], hidden)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _prompt_as_generated(pkg: Package) -> bool:
    """AGENT_PROMPT.md is exactly what ReproCrowd would write for the first attempt now: its own wording plus the current
    inputs' paths and notes, which the prompt search covers. An edited or stale copy (notes changed since) is searched."""
    from .scripts import AGENT_PROMPT, agent_prompt, current_template

    p, tpl = pkg.path(AGENT_PROMPT), current_template(pkg)
    try:
        # read_text reads CRLF as LF; a note pasted on Windows can hold CRLF in the rendering.
        rendered = agent_prompt(pkg, tpl, blind=True).replace("\r\n", "\n").replace("\r", "\n") if tpl else ""
        return tpl is not None and p.is_file() and p.read_text(encoding="utf-8") == rendered
    except (OSError, UnicodeDecodeError):
        return False


def _readable(pkg: Package, hidden: list[Path]) -> tuple[list[Path], list[str]]:
    """Text files the agent can read (outside inputs/, outputs/ and hidden paths), and what isn't searched. ReproCrowd's
    own files hold no reported values and are not searched: its bundled schemas, and AGENT_PROMPT.md unless edited."""
    from .scripts import AGENT_PROMPT

    root = pkg.root.resolve()
    skip_dirs = {root / n for n in (".git", "inputs", "outputs", "jobs", "llm-calls", "archive", ".reprocrowd", "schemas")}
    skip_files: set[Path] = set()
    files: list[Path] = []
    not_scanned = ["schemas/ (ReproCrowd's bundled schemas)"]
    if _prompt_as_generated(pkg):
        skip_files.add(root / AGENT_PROMPT)
        not_scanned.append(f"{AGENT_PROMPT} (as generated; its input paths and notes are searched with the prompt)")
    for current, dirs, names in os.walk(root, followlinks=False):
        cur = Path(current)
        kept = []
        for d in sorted(dirs):
            dp = cur / d
            if dp.is_symlink() or dp in skip_dirs or any(dp.is_relative_to(h) for h in hidden):
                continue
            kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            p = cur / name
            if p.is_symlink() or not p.is_file() or p in skip_files or any(p.is_relative_to(h) for h in hidden):
                continue
            rel = p.relative_to(root).as_posix()
            if p.stat().st_size > _SCAN_LIMIT:
                not_scanned.append(rel)
                continue
            try:
                p.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                not_scanned.append(rel)
                continue
            files.append(p)
    files.sort()
    return files, not_scanned


def _texts(pkg: Package) -> tuple[BlindView, dict[str, str]]:
    view = BlindView(pkg)
    return view, {"targets": json.dumps(view.blind_targets(), indent=1, ensure_ascii=False) + "\n",
                  "plan": json.dumps(view.blind_plan(), indent=1, ensure_ascii=False) + "\n",
                  "paper": view.paper()}


def write_files(pkg: Package) -> None:
    """The blinded copies, for an external editor's agent pointed at AGENT_PROMPT.md (no search: such work is recorded as
    ``not_recorded``)."""
    for key, text in _texts(pkg)[1].items():
        pkg.path(FILES[key]).parent.mkdir(parents=True, exist_ok=True)
        atomic_write(pkg.path(FILES[key]), text.encode())


def prepare(pkg: Package, boundary: recreation.Access, prompt: str, *, blind: bool,
            written: str | None = None, extra: dict[str, str] | None = None) -> tuple[recreation.Access, Blinding]:
    """Write the blinded files, mask the boundary, search what the agent can read. Raises 409 ``blinding_leak`` if the prompt
    or a blinded file holds a withheld value (the person can remove it, or start without blinding). ``written``: the parts of
    the prompt that come from the package or the person (instructions, input paths and notes), which are searched instead of the whole
    prompt: ReproCrowd's own wording holds no reported values, and its numbers (a numbered list) would match short ones."""
    if not blind:
        return boundary, Blinding(status="not_blinded", file_mask=boundary.backend,
                                  summary="Started without blinding: the agent could read the expected values.",
                                  planner_saw_results=planner_saw_results(pkg))
    view, texts = _texts(pkg)
    texts = {FILES[k]: v for k, v in texts.items()}
    texts.update({path: view.redact(text) for path, text in (extra or {}).items()})
    searched = prompt if written is None else written
    leaks = [Leak(where="prompt", target=v.target, value=v.printed) for v in view.redact.find(searched)]
    for key, text in texts.items():
        leaks += [Leak(where=key, target=v.target, value=v.printed) for v in view.redact.find(text)]
    if leaks:
        raise conflict("blinding_leak", "The first attempt's agent would see an expected value. Remove it, or start without blinding.",
                       {"leaks": [l.model_dump() for l in leaks]})
    provided = []
    for key, text in texts.items():
        atomic_write(pkg.path(key), text.encode())
        provided.append(FileDigest(path=key, sha256=_digest(text)))
    allowed = [pkg.path(k) for k in texts]
    access = masked(boundary, pkg, allowed)
    mask = access.backend in ("macos_sandbox_exec", "linux_bwrap")
    staged = access.backend == "staged"  # a copy without the originals, but no OS mask
    hidden = access.hidden if mask or staged else []
    root = pkg.root.resolve()
    # Without a mask the original files are readable anyway: they are not searched (the attempt is "unverified").
    readable, not_scanned = _readable(pkg, hidden) if mask or staged else ([], ["the package's other files (no OS file mask)"])
    scanned = [FileDigest(path="prompt", sha256=_digest(prompt))]
    redactor = Redactor(view.redact.values)
    redactor(searched)
    for p in readable:
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8")
        scanned.append(FileDigest(path=rel, sha256=sha256_file(p)))
        if mask or staged:
            leaks += [Leak(where=rel, target=v.target, value=v.printed) for v in redactor.find(text)]
        redactor(text)
    for text in texts.values():
        redactor(text)
    wording = ["prompt: ReproCrowd's own wording (its instructions, input paths and notes are searched)"] if written is not None else []
    not_scanned = sorted({*not_scanned, *wording, "inputs/ (study inputs)", "outputs/ (the agent's own results)"})
    short = sorted(view.redact.short_seen | redactor.short_seen)
    if staged:
        status, summary = "unverified", (
            "No OS file mask on this system. The agent worked in a staged copy that held the blinded files and not the "
            "originals" + (", but a withheld value was found in what it held" if leaks else ", but some short values remain in "
                           "its text" if short else ", and no withheld value was found in it") + ". Without OS isolation it could still have opened the originals elsewhere on "
            "this computer, so the attempt is not called blinded.")
    elif not mask:
        status, summary = "unverified", ("No OS file mask on this system: the agent got the blinded files, but could have opened "
                                         "the targets, the extractions or the full texts. The attempt is not called blinded.")
    elif leaks or short:
        status = "partial"
        summary = ("The OS mask hid the expected values, but "
                   + ("a withheld value was found in what the agent could read" if leaks else "some short values remain in the text")
                   + ": see leaks and short_values_visible.")
    else:
        status, summary = "blinded", ("The OS mask hid the expected values and no withheld value was found in the prompt or the "
                                      "files the agent could read.")
    limits = list(LIMITS)
    if planner_saw_results(pkg):
        limits.append("A model extracted the analysis plan from the whole article, results included; the agent got its text after "
                      "redaction and the search.")
    if staged:
        limits.insert(0, "The staged copy left out results_schema.json, the extractions and the full texts, but without an OS "
                         "file mask the agent could still have opened the project's originals.")
    elif not mask:
        limits.insert(0, "Without an OS file mask the agent could open results_schema.json, the extractions and the full texts.")
    return access, Blinding(
        status=status, summary=summary, file_mask=boundary.backend,
        withheld_files=[p.relative_to(root).as_posix() for p in hidden if p.is_relative_to(root)] if mask or staged else [],
        withheld_fields=WITHHELD_FIELDS, withheld_sections=sorted(set(view.sections)), withheld_passages=view.withheld_passages(),
        redacted_values=sorted(view.redact.redacted), short_values_visible=short, provided=provided, scanned=scanned,
        not_scanned=not_scanned, leaks=leaks, planner_saw_results=planner_saw_results(pkg), limits=limits)
