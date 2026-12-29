"""Opt-in LLM-assisted interpretive reporting pass (interpretation.json).

Reads the paper extraction(s), deterministic comparison (comparison.json), Track A verdict (verdict.json),
execution evidence, logs, notes, and script/code metadata to produce a structured, citation-grounded
assessment of:
  1. Which claims are not reproducible, and why (genuine numerical discrepancy vs missing materials vs
     runtime/environment blocker vs specification/unit/label mismatch vs apparent paper reporting error).
  2. Which deviations actually matter for the paper's reported scientific conclusions vs minor rounding
     or benign implementation differences, including false assurances on numerically matching rows.

Never alters comparison.json or verdict.json. Stored separately in interpretation.json (resource
"interpretation", kind "report") and rendered in its own clearly labeled section of report.html.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, get_args

from pydantic import ValidationError

from . import attestations, evidence, interpretation_checks, jobs, lint, llm, original_code, paper_export, recreation, repairs, verdict, versions
from .curation import canonical_sha256
from .errors import ApiError, conflict, invalid, not_found, pydantic_errors
from .extractions import Passages
from .grounding import (
    atomic_package_update,
    context_digest,
    delete_opt_in,
    excerpt,
    format_extraction_outline,
    format_passage_line,
    is_verbatim,
    load_extractions,
    load_text_fulltexts,
    norm,
    truncate_head_tail,
)
from .package import Package
from .run import RESULTS, frozen_targets, load_plan
from .schemas import json_schema_text
from .schemas.common import LlmCall, now
from .schemas.comparison import MATCHING, Cell, Comparison, CompareRow, partial_rule, rounding_rule
from .schemas.curation import Ref
from .schemas.interpretation import (
    ADVISORY_NOTICE,
    CitedEvidence,
    ClaimAssessment,
    EvidenceExcerpt,
    FalseAssuranceFlag,
    Interpretation,
    InterpretationAudience,
    InterpretationBasis,
    InterpretationLlmOutput,
    InterpretationProvenance,
    PaperErrorCandidate,
    ScopeNote,
)
from .schemas.manifest import OtherMeta
from .schemas.original_code import PackageVerdict
from .schemas.tolerance_comparison import ToleranceCell, ToleranceComparison, ToleranceRow
from .scripts import current_template

FILE = "interpretation.json"
RESOURCE = "interpretation"
SCHEMA = "interpretation"
LLM_OUTPUT_SCHEMA = "interpretation-llm-output"
PROMPT_NAME = "interpretation"

# Context budgets (characters) to keep prompts bounded while guaranteeing full coverage of key evidence.
_PAPER_BUDGET = 60_000
_LOG_BUDGET = 12_000
_SCRIPT_BUDGET = 12_000
_TARGETS_BUDGET = 60_000
_PASSAGE_CAP = 1_500
_MAX_INPUT_LINES = 200
#: The whole context; each part has its own budget, so this only cuts in when they add up past it.
_CONTEXT_BUDGET = 200_000
_MAX_NON_MATCHING_CELLS = 25


def _error_text(x: CompareRow | Cell | ToleranceRow | ToleranceCell) -> str:
    """How far a value is off. A comparison recorded under a relative tolerance reads as it did then, so that its assessment stays current."""
    if isinstance(x, (ToleranceRow, ToleranceCell)):
        return f"dev={x.deviation:.2f}%" if x.deviation is not None else ""
    return ", ".join(filter(None, [f"units_off={x.units_off}" if x.units_off else "", f"rel_error={x.relative_error:.2f}%" if x.relative_error is not None else ""]))


# ---------- basis and staleness ----------


def _comparison_digest(cmp: Comparison | None) -> str | None:
    if cmp is None:
        return None
    # The file's version isn't part of what was compared: assessments saved before comparison.json had one stay current.
    return canonical_sha256(cmp.model_dump(mode="json", exclude={"basis", "schema_version"}))


def _verdict_digest(v: PackageVerdict | None) -> str | None:
    return canonical_sha256(v.model_dump(mode="json", exclude={"basis"})) if v is not None else None


def _recorded_inputs(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> tuple[Comparison | None, PackageVerdict | None]:
    m = pkg.load()
    if cmp is None and v is None and not m.get("report"):
        return None, None
    if cmp is None and pkg.path("comparison.json").is_file():
        try:
            cmp = versions.read("comparison", pkg.read_json("comparison.json"))
        except ValueError:
            cmp = None
    if v is None and m.reprocrowd.track == "original_code":
        try:
            v = verdict.recorded(pkg)
        except ValueError:
            v = None
    return cmp, v


def _context_of(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> str | None:
    """The context the model would be sent now; None if it can't be built (the basis then differs from any saved one)."""
    try:
        return build_context(pkg, cmp, v)[0]
    except interpretation_checks.ChecksBusy:
        raise
    except (ApiError, ValueError, OSError):
        return None


def basis(pkg: Package, cmp: Comparison | None = None, v: PackageVerdict | None = None, *, context: str | None = None,
          with_context: bool = True) -> InterpretationBasis:
    """The current basis of an interpretation of ``pkg``: the deterministic files, and the hash of the evidence the model is sent
    (``context``, built here if not given; left out with ``with_context=False``, the cheap part)."""
    m = pkg.load()
    if with_context and context is None:
        context = _context_of(pkg, cmp, v)
    if cmp is None and v is None:
        # A standalone Descriptive check is independent of execution, inputs to the run and frozen targets.
        return InterpretationBasis(policy="reprocrowd-interpretation/3", track=m.reprocrowd.track,
                                   context_sha256=context_digest(context) if context is not None else None, created_at=now())
    run = evidence.latest_run(pkg)
    return InterpretationBasis(
        policy="reprocrowd-interpretation/3",
        track=m.reprocrowd.track,
        results_schema_sha256=evidence.digest(pkg, "results_schema.json"),
        results_sha256=evidence.digest(pkg, RESULTS),
        comparison_content_sha256=_comparison_digest(cmp),
        verdict_content_sha256=_verdict_digest(v),
        original_code_sha256=evidence.digest(pkg, original_code.FILE) if m.reprocrowd.track == "original_code" else None,
        attestations_sha256=evidence.digest(pkg, attestations.FILE) if m.reprocrowd.track == "original_code" else None,
        run_job_id=run.id if run else None,
        compare_rounding=cmp.settings.rounding if cmp else None,
        compare_threshold=cmp.settings.threshold if isinstance(cmp, ToleranceComparison) else None,
        context_sha256=context_digest(context) if with_context and context is not None else None,
        created_at=now(),
    )


def same_basis(a: InterpretationBasis, b: InterpretationBasis, *, context: bool = True) -> bool:
    skip = {"created_at"} | (set() if context else {"context_sha256"})
    return a.model_dump(exclude=skip) == b.model_dump(exclude=skip)


def load(pkg: Package) -> Interpretation | None:
    """The stored interpretation.json; None if absent, ValueError if it can't be read."""
    p = pkg.path(FILE)
    if not p.is_file():
        return None
    return versions.read("interpretation", pkg.read_json(FILE))


def get(pkg: Package) -> Interpretation:
    """For the API: not_found if absent, interpretation_invalid (409) if it can't be read; removing it still works."""
    try:
        saved = load(pkg)
    except ValueError as e:
        raise conflict("interpretation_invalid", f"{FILE} can't be read ({str(e).splitlines()[0]}); regenerate it or remove it (DELETE …/interpretation)")
    if saved is None:
        raise not_found("interpretation", FILE)
    return saved


def staleness(pkg: Package, saved: Interpretation | None = None, *, cmp: Comparison | None = None,
              v: PackageVerdict | None = None) -> tuple[bool, str | None]:
    """(is_stale, reason). Returns (False, None) if no interpretation exists or it matches the current basis."""
    from . import ai_settings

    if saved is None:
        try:
            saved = load(pkg)
        except ValueError:
            return True, f"{FILE} is not readable"
    if saved is None:
        return False, None
    if cmp is None and v is None and not (saved.basis.comparison_content_sha256 or saved.basis.verdict_content_sha256):
        try:
            cmp, v = _available_results(pkg)
        except interpretation_checks.ChecksBusy:
            raise
        except ApiError as e:
            return True, e.message
    else:
        cmp, v = _recorded_inputs(pkg, cmp, v)
    current = basis(pkg, cmp=cmp, v=v, with_context=False)
    if same_basis(saved.basis, current, context=False):  # cheap part first; then the evidence that was sent
        if saved.basis.context_sha256 and saved.basis.context_sha256 == basis(pkg, cmp=cmp, v=v).context_sha256:
            why = ai_settings.outdated(pkg, ("interpretation",))
            return bool(why), f"the stored interpretation is out of date ({why})" if why else None
        return True, "the stored interpretation is out of date (the evidence it was based on changed: paper, workflow, Descriptive findings or linked results)"
    reasons: list[str] = []
    if saved.basis.policy != current.policy:
        reasons.append("the evidence checking policy changed")
    if saved.basis.run_job_id != current.run_job_id:
        reasons.append("a different run is now latest")
    if saved.basis.results_schema_sha256 != current.results_schema_sha256:
        reasons.append("targets changed")
    if saved.basis.results_sha256 != current.results_sha256:
        reasons.append("outputs/results.json changed")
    if saved.basis.comparison_content_sha256 != current.comparison_content_sha256:
        reasons.append("comparison results or settings changed")
    if saved.basis.verdict_content_sha256 != current.verdict_content_sha256:
        reasons.append("original-code verdict changed")
    if saved.basis.original_code_sha256 != current.original_code_sha256:
        reasons.append("original_code.json changed")
    if saved.basis.attestations_sha256 != current.attestations_sha256:
        reasons.append("the review record changed")
    detail = "; ".join(reasons) or "the report inputs changed"
    return True, f"the stored interpretation is out of date ({detail})"


def status(pkg: Package, saved: Interpretation) -> tuple[bool, str | None]:
    """Staleness, and also whether the deterministic report it sits in is still the package's (report.recorded): an assessment
    of a report that has to be regenerated isn't shown either."""
    stale, reason = staleness(pkg, saved)
    if stale or not (saved.basis.verdict_content_sha256 or saved.basis.comparison_content_sha256):
        return stale, reason
    try:
        if _available_results(pkg) == (None, None):
            return True, "the deterministic report is out of date"
    except interpretation_checks.ChecksBusy:
        raise
    except ApiError as e:
        return True, f"the deterministic report is out of date ({e.message})"
    return False, None


def require_publishable(pkg: Package, *, cmp: Comparison | None = None, v: PackageVerdict | None = None,
                        recorded_checked: bool = False) -> None:
    """Before an archive is handed out or uploaded: an assessment in the package must be readable and current (report_stale)."""
    if not pkg.path(FILE).is_file():
        return
    saved = get(pkg)
    if recorded_checked:
        stale, reason = staleness(pkg, saved, cmp=cmp, v=v)
    else:
        stale, reason = status(pkg, saved)
    if stale:
        raise conflict("report_stale", f"{reason}; regenerate (PUT …/interpretation) or remove (DELETE …/interpretation) the interpretive assessment, "
                       "then create the archive again")


def require_current_if_present(pkg: Package, *, cmp: Comparison | None = None, v: PackageVerdict | None = None) -> Interpretation | None:
    """Return the stored interpretation if present and current; raise report_stale if present and stale."""
    if not pkg.path(FILE).is_file():
        return None
    try:
        saved = load(pkg)
    except ValueError:
        raise conflict("report_stale", f"{FILE} is not readable; regenerate or remove the interpretation before archiving")
    stale, reason = staleness(pkg, saved, cmp=cmp, v=v)
    if stale:
        raise conflict("report_stale", f"{reason}; regenerate (PUT …/interpretation) or remove (DELETE …/interpretation) it before archiving")
    return saved


# ---------- preconditions ----------


def _available_results(pkg: Package) -> tuple[Comparison | None, PackageVerdict | None]:
    """Descriptive remains usable without an execution report, including after a shared extraction changes."""
    from . import papers

    with interpretation_checks.locked_checks(pkg):
        cmp, v, reason = papers.current_execution(pkg)
        if reason is None:
            return cmp, v
        if interpretation_checks.current_descriptive(pkg) is not None:
            return None, None
        if pkg.load().get("report") is not None:
            raise conflict("report_stale", reason)
        raise conflict("report_missing", "Create a report or complete the Descriptive check first.")


# ---------- context assembly ----------


def _numbered_log(pkg: Package, text: str, budget: int) -> str:
    lines = text.splitlines()
    if not lines:
        return "(empty)"
    numbered = [f"L{i + 1}: {verdict.public_text(pkg, line)}" for i, line in enumerate(lines)]
    joined = "\n".join(numbered)
    return truncate_head_tail(joined, budget, "log")


def _collect_paper_excerpts(pkg: Package, targets: list, priority_target_ids: set[str]) -> tuple[str, list[str]]:
    """Build bounded paper excerpts with [extraction:id] tags, guaranteeing all target-referenced passages.
    Falls back to readable text fulltexts (e.g. fulltext/paper.md) if no structured extractions exist."""
    m = pkg.load()
    if not m.by_kind("extraction"):
        fulltexts = load_text_fulltexts(pkg)
        if fulltexts:
            md_sources = [rel for rel, _ in fulltexts]
            md_chunks = [
                f"### Full text (`{rel}` — no structured passage IDs; cite via evidence source='paper')\n{txt}"
                for rel, txt in fulltexts
            ]
            return truncate_head_tail("\n\n".join(md_chunks), _PAPER_BUDGET, "paper text"), md_sources
        return "(no paper extractions or readable text fulltexts in package)", []

    docs, sources = load_extractions(pkg)
    if not docs:
        return "(extractions could not be read)", sources

    passages = Passages(pkg, docs)

    # 1. Always guarantee passages referenced by priority targets, then other targets.
    guaranteed: list[tuple[str, str]] = []
    seen_guaranteed: set[tuple[str, str]] = set()
    for group in (
        [t for t in targets if t.id in priority_target_ids],
        [t for t in targets if t.id not in priority_target_ids],
    ):
        for t in group:
            for ref in t.refs:
                key = (ref.extraction, ref.id)
                if key not in seen_guaranteed and passages.text(ref):
                    seen_guaranteed.add(key)
                    guaranteed.append(key)

    # 2. Build full outline across extractions, omitting unreferenced backmatter/bibliography sections.
    guaranteed_secs: dict[str, set[str]] = {}
    guaranteed_items: dict[str, set[str]] = {}
    for ex_name, pid in guaranteed:
        guaranteed_items.setdefault(ex_name, set()).add(pid)
        if (doc := docs.get(ex_name)) is not None and (sec_id := doc.section_of(pid)):
            guaranteed_secs.setdefault(ex_name, set()).add(sec_id)
    full_chunks = [
        "\n".join(format_extraction_outline(
            ex_name, doc, exclude_backmatter=True,
            keep_sections=guaranteed_secs.get(ex_name), keep_items=guaranteed_items.get(ex_name),
        ))
        for ex_name, doc in docs.items()
    ]

    full_text = "\n\n".join(full_chunks)
    if len(full_text) <= _PAPER_BUDGET:
        return full_text, sources

    # Over budget: put guaranteed target-referenced passages first, then fill remaining budget with outline.
    out_lines: list[str] = ["### Target-referenced passages (guaranteed)"]
    used, skipped = len(out_lines[0]), 0
    for ex_name, pid in guaranteed:
        txt = passages.text(Ref(extraction=ex_name, id=pid)) or ""
        line = truncate_head_tail(format_passage_line(ex_name, pid, txt), _PASSAGE_CAP, "passage")
        if used + len(line) + 1 > int(_PAPER_BUDGET * 0.55):
            skipped += 1
            continue
        out_lines.append(line)
        used += len(line) + 1
    if skipped:
        out_lines.append(f"[... {skipped} more target-referenced passages omitted (budget) ...]")
        used += 80

    remaining = _PAPER_BUDGET - used - 200
    if remaining > 500:
        out_lines.append("\n### Full document outline (excerpted to budget)")
        out_lines.append(truncate_head_tail(full_text, remaining, "paper outline"))
    return "\n".join(out_lines), sources


def _script_excerpt(pkg: Package, priority_target_ids: set[str]) -> tuple[str | None, list[str]]:
    """Bounded summary of the Track B master script focusing on comments, notes, and non-matching target blocks."""
    tpl = current_template(pkg)
    if tpl is None or not pkg.path(tpl.master).is_file():
        return None, []
    rel = tpl.master
    text = pkg.path(rel).read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if len(text) <= _SCRIPT_BUDGET:
        numbered = "\n".join(f"L{i + 1}: {line}" for i, line in enumerate(lines))
        return f"### Master script (`{rel}`, {len(lines)} lines)\n" + truncate_head_tail(numbered, _SCRIPT_BUDGET, "script"), [rel]

    # Select lines mentioning priority targets, notes/warnings/caveats, or statistical model calls.
    target_pat = re.compile(r"\b(" + "|".join(re.escape(tid) for tid in sorted(priority_target_ids)) + r")\b") if priority_target_ids else None
    keyword_pat = re.compile(r"(note\s*=|REML|ML\b|center|centr|swap|interchange|proportion|percent|unit|discrep|typo|missing|omitted|excl|filter|lmer|glm|lm\(|aov|t\.test|cor\.test|mediate|bootstrap)", re.I)
    keep_idx: set[int] = set(range(min(60, len(lines))))
    for i, line in enumerate(lines):
        if (target_pat and target_pat.search(line)) or keyword_pat.search(line):
            for j in range(max(0, i - 1), min(len(lines), i + 3)):
                keep_idx.add(j)

    selected: list[str] = []
    last = -2
    total_chars = 0
    for i in sorted(keep_idx):
        if i > last + 1 and last >= 0:
            selected.append("...")
        entry = f"L{i + 1}: {lines[i]}"
        if total_chars + len(entry) + 1 > _SCRIPT_BUDGET:
            selected.append(f"[... truncated at {_SCRIPT_BUDGET} chars of {len(lines)} lines ...]")
            break
        selected.append(entry)
        total_chars += len(entry) + 1
        last = i
    return f"### Master script excerpts (`{rel}`, {len(lines)} lines total)\n" + "\n".join(selected), [rel]


# Target ID, owning source, start and end within the rendered rows.
_Field = tuple[str, str, int, int]


def _clip_fields(fields: list[_Field], spans: list[tuple[int, int, int]], offset: int = 0) -> list[_Field]:
    """Carry source ownership through a prompt cut. Never recover text from the omitted middle."""
    return [(tid, owner, new + max(start + offset, lo) - lo, new + min(end + offset, hi) - lo)
            for tid, owner, start, end in fields for lo, hi, new in spans
            if start + offset < hi and end + offset > lo]


def _format_target_rows(targets: list, cmp: Comparison | None, v: PackageVerdict | None, *,
                        linked: bool = False) -> tuple[str, list[_Field]]:
    """Format each target’s comparison and Computational outcome. The summary gives package attribution."""
    cmp_by_id = {r.target: r for r in cmp.rows} if cmp else {}
    claim_by_id = {c.target_id: c for c in v.claims} if v else {}
    chunks: list[str] = []
    fields: list[_Field] = []
    pos = 0

    def append(tid: str, owner: str, value: str, separator: str) -> None:
        nonlocal pos
        if chunks:
            chunks.append(separator)
            pos += len(separator)
        chunks.append(value)
        fields.append((tid, owner, pos, pos + len(value)))
        pos += len(value)

    for t in targets:
        r = cmp_by_id.get(t.id)
        c = claim_by_id.get(t.id)
        parts: list[tuple[str, str]] = [("target", f"- **{t.id}** [{t.type}]")]
        if c:
            v_str = f"verdict={c.status}"
            if c.match_basis:
                v_str += f" ({c.match_basis})"
            if c.blocker_code:
                v_str += f" blocker={c.blocker_code}"
            if c.provenance:
                v_str += f" prov={c.provenance}"
            parts.append(("verdict", v_str))
            if r and t.type == "number" and c.observed_raw is not None and not c.derivation:
                # The comparison may have converted units or reversed the contrast.
                parts.append(("verdict", f"observed_raw={c.observed_raw!r}"))
        if r:
            parts += [("comparison", f"cmp={r.status}"), ("comparison", f"expected={r.expected_text!r}"), ("comparison", f"reproduced={r.reproduced_text!r}")]
            if error := _error_text(r):
                parts.append(("comparison", error))
        else:
            exp_desc = f"{t.comparator or ''} {t.printed or t.expected}{(' ' + t.unit) if t.unit else ''}".strip() if t.type != "table" else "table"
            parts.append(("target", f"expected={exp_desc!r}"))
            if c and c.observed_raw is not None:
                parts.append(("verdict", f"observed={c.observed_raw!r}"))
            if c and c.deviation is not None:
                parts.append(("verdict", f"dev={c.deviation:.2f}%"))
        if t.unit:
            parts.append(("target", f"unit={t.unit!r}"))
        if t.refs:
            parts.append(("target", "refs=[" + ", ".join(f"{ref.extraction}:{ref.id}" for ref in t.refs) + "]"))
        label = "intended_target" if linked else "desc"
        parts.append(("target", f"{label}={t.description!r}"))
        if r and r.note:
            parts.append(("comparison", f"result_note={r.note!r}"))
        elif t.note:
            parts.append(("target", f"target_note={t.note!r}"))
        if c and c.reason:
            parts.append(("verdict", f"verdict_reason={c.reason!r}"))
        if c and c.figure_attestation:
            att = c.figure_attestation
            parts.append(("verdict", f"figure_attestation={att.verdict!r} (by {att.attested_by}: {att.note!r})"))
        # A linked target has a single citation source. For a local target show
        # each artifact on its own line under the shared target description.
        separate = c is not None and r is not None and not linked
        if separate:
            parts.sort(key=lambda part: ("target", "verdict", "comparison").index(part[0]))
        for i, (owner, value) in enumerate(parts):
            if separate and i and owner != parts[i - 1][0]:
                append(t.id, owner, f"    [source={owner}] {value}", "\n")
            else:
                append(t.id, owner, value, " | " if i else "\n")

        # Include non-matching table cells so the LLM sees exactly what differed inside tables.
        if r and r.cells:
            diffs = []
            headers = [cell.expected for cell in r.cells[0]] if r.cells else []
            for ri, row in enumerate(r.cells):
                row_lbl = row[0].expected if row else str(ri)
                for ci, cell in enumerate(row):
                    if cell.status not in MATCHING:
                        col_lbl = headers[ci] if ci < len(headers) else str(ci)
                        dev_s = f", {error}" if (error := _error_text(cell)) else ""
                        note = f" cell_note={cell.reason!r}" if cell.reason else ""
                        diffs.append(f"    cell({row_lbl!r}, {col_lbl!r}): exp={cell.expected!r} vs rep={cell.reproduced!r} [{cell.status}{dev_s}]{note}")
            if diffs:
                for diff in diffs[:_MAX_NON_MATCHING_CELLS]:
                    append(t.id, "comparison", diff, "\n")
                if len(diffs) > _MAX_NON_MATCHING_CELLS:
                    append(t.id, "comparison", f"    ... ({len(diffs) - _MAX_NON_MATCHING_CELLS} more non-matching table cells)", "\n")
    return "".join(chunks) or "(no frozen targets)", fields


def build_context(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None, *,
                  checks: interpretation_checks.AdditionalChecks | None = None) -> tuple[str, list[str], dict[str, str]]:
    """Combine only current checks. Reserve space for complete, individually citable rows from the other checks."""
    if checks is None:
        checks = interpretation_checks.collect(pkg)
    extra = checks.text()
    if cmp is None and v is None:
        if "descriptive" not in checks.parts:
            raise conflict("report_stale", "the Descriptive check is no longer current")
        paper, sources = _collect_paper_excerpts(pkg, [], set())
        text = "### Paper excerpts\n" + paper
        parts = {"paper": paper} if sources else {}
    else:
        text, sources, parts = _execution_context(pkg, cmp, v, _CONTEXT_BUDGET - len(extra))
    return text + extra, sources + checks.sources, parts | checks.parts


def _execution_context(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None,
                       budget: int) -> tuple[str, list[str], dict[str, str]]:
    """The grounded prompt context for both tracks: (text, package files it draws on, the text sent per evidence source, so that a
    citation is checked against the source it names; a source that wasn't sent has no entry)."""
    m = pkg.load()
    track = m.reprocrowd.track
    sources: list[str] = ["results_schema.json"]
    if cmp is not None and pkg.path("comparison.json").is_file():
        sources.append("comparison.json")
    if v is not None and pkg.path(verdict.FILE).is_file():
        sources.append(verdict.FILE)

    targets = frozen_targets(pkg)
    sections: list[str] = []
    blocks: list[tuple[str, int, int]] = []
    offset = 0

    def section(heading: str, *groups: tuple[str, str]) -> None:
        """Record positions as we append. Identical lines in another source cannot stand in for omitted evidence."""
        nonlocal offset
        lines = [heading] if heading else []
        for source, block in groups:
            if not block:
                continue
            start = offset + sum(len(line) + 1 for line in lines)
            if source:
                blocks.append((source, start, start + len(block)))
            lines.append(block)
        sections.append("\n".join(lines))
        offset += len(sections[-1]) + 2

    # 1. Package metadata & inputs
    from .report import _report_title

    work = pkg.read_json("metadata/openalex.json") if m.get("metadata-openalex") else {}
    idents = ", ".join(f"{k}:{val}" for k, val in m.reprocrowd.identifiers.items()) or "none"
    inputs = [r for r in m.by_kind("input") if track == "original_code" or recreation.selected(pkg, r)]
    inp_lines = [
        f"- `{r.path}` (role={r.reprocrowd.role}, used={'yes' if r.reprocrowd.used else 'no'}"
        + (f", note={r.reprocrowd.note!r}" if r.reprocrowd.note else "") + ")"
        for r in inputs[:_MAX_INPUT_LINES]
    ]
    if len(inputs) > _MAX_INPUT_LINES:
        inp_lines.append(f"- ... ({len(inputs) - _MAX_INPUT_LINES} more input files)")
    meta_lines = [f"- Title: {_report_title(m, work if isinstance(work, dict) else {}, {}, pkg)}", f"- Identifiers: {idents}",
                  f"- Track: {track or 'unspecified (older package)'}"]
    section("### Package metadata", ("evidence", "\n".join(meta_lines)), ("", "### Input files"),
            ("evidence", "\n".join(inp_lines)) if inp_lines else ("", "(none)"))

    # 2. Deterministic summaries
    det_lines: list[str] = []
    cmp_lines: list[str] = []
    if v is not None:
        det_lines.append(f"- Computational verdict status: {verdict.headline(v)} — {v.reason}")
        det_lines.append(f"- Verdict policy: `{v.policy}`, total frozen targets: {v.total_targets}, claim counts: {json.dumps(v.counts)}")
    if v is not None:
        if v.disabled_targets:
            det_lines.append(f"- Disabled targets (excluded from denominator): {', '.join(v.disabled_targets)}")
        if v.provenance_counts:
            det_lines.append(f"- Provenance counts: {json.dumps(v.provenance_counts)}")
        det_lines.append(f"- Confinement: {v.confined}, determinism: {v.claim_determinism_status}")
        if v.blockers:
            det_lines.append("- Blockers:")
            for b in v.blockers:
                det_lines.append(f"  - `{b.code}` ({b.origin}, entrypoint={b.entrypoint or '—'}, targets={b.target_ids}): {b.detail}")
    if cmp is not None:
        limit = (f"threshold={cmp.settings.threshold}%" if isinstance(cmp, ToleranceComparison)
                 else f"rounding_match={rounding_rule(cmp.settings)}, partial={partial_rule(cmp.settings)}")
        cmp_lines.append(
            f"- Comparison ({cmp.policy}, rounding={cmp.settings.rounding}, {limit}): "
            f"summary={json.dumps(cmp.summary)}"
        )
        if cmp.output_errors:
            cmp_lines.append(f"- Output format errors: {cmp.output_errors}")
        if cmp.output_warnings:
            cmp_lines.append(f"- Output coverage warnings: {cmp.output_warnings}")
    section("### Deterministic summary", ("verdict", "\n".join(det_lines)), ("comparison", "\n".join(cmp_lines)))

    # 3. Execution evidence & Track A/B metadata
    ev_lines: list[str] = []
    if pkg.path("evidence/execution.json").is_file():
        sources.append("evidence/execution.json")
        ev = pkg.read_json("evidence/execution.json")
        ev_lines.append(f"- Run: {json.dumps(ev.get('run'))}")
        ev_lines.append(f"- Stale files: {ev.get('stale')}, added since run: {ev.get('added_since_run')}, results_match_run: {ev.get('results_match_run')}")
        if ev.get("determinism"):
            ev_lines.append(f"- Determinism: {json.dumps(ev['determinism'])}")
        if ev.get("claim_determinism"):
            ev_lines.append(f"- Claim determinism: {json.dumps(ev['claim_determinism'])}")
        if ev.get("isolation"):
            ev_lines.append(f"- Isolation: {json.dumps(ev['isolation'])}")
        for ep in ev.get("entrypoints") or []:
            ev_lines.append(f"- Entrypoint run {ep.get('id')} (`{ep.get('path')}`): {ep.get('status')}, exit={ep.get('exit_code')}"
                            + (f", blocker={ep.get('blocker_code')}" if ep.get("blocker_code") else "")
                            + (f", provenance={ep.get('provenance')}" if ep.get("provenance") else "")
                            + (f", error={verdict.public_text(pkg, str(ep['error']))[:500]!r}" if ep.get("error") else ""))
        if ev.get("environment_snapshot"):
            env_snap = ev["environment_snapshot"]
            ev_lines.append(
                f"- Environment: platform={env_snap.get('platform')}, R={env_snap.get('r_version')}, "
                f"Python={env_snap.get('python_version')}, renv_lock_detected={env_snap.get('renv_lock_detected')}"
                + (f" ({env_snap.get('renv_note')})" if env_snap.get("renv_note") else "")
            )
    code_checks = lint.check_package(pkg)
    if code_checks.findings:
        ev_lines.append("- Static code checks:")
        for f in code_checks.findings[:20]:
            loc = f"{f.file}:{f.line}" if f.file and f.line else (f.file or "")
            ev_lines.append(f"  - [{f.rule}] ({loc}): {f.message}")

    spec_lines: list[str] = []
    notes_lines: list[str] = []
    plan_lines: list[str] = []
    if track == "original_code":
        spec = original_code.load_spec(pkg)
        if spec is not None:
            sources.append(original_code.FILE)
            lic = spec.source_bundle.license_info
            spec_lines.append(f"- Source bundle license: {lic.declared_license or 'not stated'}, redistribution={lic.redistribution_allowed}")
            for d in spec.source_bundle.disclosures:
                spec_lines.append(f"- Disclosure ({d.kind}, path={d.path}, cols={d.columns}): {d.detail}")
            if spec.quarantine_preexisting:
                spec_lines.append(f"- Quarantined pre-existing outputs: {spec.quarantine_preexisting}")
            for ep in spec.entrypoints:
                ep_s = f"- Entrypoint {ep.id}: `{ep.path}` ({ep.runner}, enabled={ep.enabled})"
                if ep.ported_from:
                    ep_s += f" PORTED from `{ep.ported_from}` (approved_by={ep.port_approved_by}, rationale={ep.port_rationale!r})"
                spec_lines.append(ep_s)
            diff_maps = [mp for mp in spec.mappings if mp.specification_status == "different" or mp.uses_shipped_intermediate]
            if diff_maps:
                spec_lines.append("- Extraction mappings with specification differences or shipped intermediates. "
                                  "A shipped intermediate alone describes the starting data and does not change the verdict.")
                for mp in diff_maps:
                    spec_lines.append(
                        f"  - {mp.target_id} ({mp.entrypoint}:{mp.artifact_relpath}): "
                        f"spec={mp.specification_status} ({mp.specification_note or '—'}), shipped_intermediate={mp.uses_shipped_intermediate}"
                    )
        notes_path = pkg.path(repairs.NOTES)
        if notes_path.is_file():
            sources.append(repairs.NOTES)
            notes_lines = truncate_head_tail(notes_path.read_text(encoding="utf-8", errors="replace"), 4000, repairs.NOTES).splitlines()
    else:
        plan = load_plan(pkg)
        if plan and plan.steps:
            sources.append("analysis_plan.json")
            plan_lines = [
                f"- {s.id} [{s.kind}]: {s.summary} (inputs={s.inputs}, produces={s.produces})"
                + (f" note={s.note!r}" if s.note else "")
                for s in plan.steps[:60]
            ]
    workflow = [("evidence", "\n".join(ev_lines)), ("original_code", "\n".join(spec_lines))]
    if notes_lines:
        workflow += [("", f"### Approved repairs and ported scripts (`{repairs.NOTES}`)"), ("reproduction_notes", "\n".join(notes_lines))]
    if plan_lines:
        workflow += [("", "### Analysis plan"), ("evidence", "\n".join(plan_lines))]
    if not any(block for _, block in workflow):
        workflow.append(("", "(none)"))
    section("### Execution evidence & workflow context", *workflow)

    # Identify priority targets (non-matching, failed, blocked, different-spec, or carrying notes)
    priority_ids: set[str] = set()
    if cmp:
        for r in cmp.rows:
            if r.status not in MATCHING or r.note:
                priority_ids.add(r.target)
    if v:
        for c in v.claims:
            if c.status not in ("verified", "verified_within_rounding"):
                priority_ids.add(c.target_id)

    # 4. Target-by-target comparison / verdict table
    raw_rows, fields = _format_target_rows(targets, cmp, v)
    rows, row_spans = excerpt(raw_rows, _TARGETS_BUDGET, "target rows")
    heading = "### Targets, comparison, and verdict details\n"
    row_offset = offset + len(heading)
    section(heading + rows)
    fields = _clip_fields(fields, row_spans)

    # 5. Track B: the generated master script. Track A sends nothing the archive wouldn't publish: not the authors' outputs
    #    (jobs/…/artifacts, which can hold participant-level data) and not the run log (it can echo their source and data);
    #    their values reach the model through the extracted target values and the archived execution evidence above.
    if track != "original_code":
        script_text, script_sources = _script_excerpt(pkg, priority_ids)
        if script_text:
            section("", ("script", script_text))
            sources.extend(script_sources)

    # 6. Execution log: only the archived one (Track B; evidence.write keeps Track A's out of the package)
    if m.get("evidence-log") and pkg.path("evidence/run.log").is_file():
        sources.append("evidence/run.log")
        raw_log = pkg.path("evidence/run.log").read_text(encoding="utf-8", errors="replace")
        log_text = _numbered_log(pkg, raw_log, _LOG_BUDGET)
        section("### Execution log (`evidence/run.log`)", ("run_log", log_text))

    # 7. Paper excerpts
    paper_text, paper_sources = _collect_paper_excerpts(pkg, targets, priority_ids)
    sources.extend(paper_sources)
    # Keep the absence notice in the context without offering it as a paper to cite.
    section("### Paper excerpts (cite using `[extraction:passage_id]`)", ("paper" if paper_sources else "", paper_text))

    unique_sources = list(dict.fromkeys(sources))
    full = "\n\n".join(sections)
    text, spans = excerpt(full, budget, "context")
    parts: dict[str, str] = {}

    def register(src: str, fragment: str) -> None:
        # Whitespace alone would make disconnected passages appear contiguous.
        if fragment.strip():
            parts[src] = parts[src] + "\n[…]\n" + fragment if src in parts else fragment

    for src, start, end in blocks:
        for lo, hi, _ in spans:
            left, right = max(start, lo), min(end, hi)
            if left >= right:
                continue
            if left > start and full[left - 1] != "\n":
                # A cut line may have lost its locator.
                left = full.find("\n", left, right)
            if 0 <= left < right:
                register(src, full[left:right])
    # A surviving tail without its ID cannot be attributed to a target. Keep
    # source-specific fields separate even when both sources share one row.
    anchored: set[str] = set()
    rows_by_source = {src: [] for src, obj in (("comparison", cmp), ("verdict", v)) if obj is not None}
    last_end: dict[str, int] = {}
    for tid, owner, start, end in _clip_fields(fields, spans, row_offset):
        field = text[start:end]
        header = owner == "target" and field.startswith(f"- **{tid}**")
        if header:
            anchored.add(tid)
        if tid in anchored:
            for src, sent in rows_by_source.items():
                if owner in ("target", src):
                    if src in last_end:
                        gap = text[last_end[src]:start]
                        if gap not in (" | ", "\n"):
                            gap = "\n[…]\n" if header else " […] "
                        sent.append(gap)
                    sent.append(field)
                    last_end[src] = end
    for src, sent in rows_by_source.items():
        register(src, "".join(sent))
    return text, unique_sources, parts


# ---------- prompt rendering & preview ----------


def _render(context_text: str, citation_sources: Iterable[str], *, audience: InterpretationAudience | None = None,
            instructions: str = "", prompt: str | None = None) -> str:
    extra = f"\nAdditional instructions from the user:\n{instructions.strip()}\n" if instructions.strip() else ""
    values = {"instructions": extra, "schema": json_schema_text(LLM_OUTPUT_SCHEMA), "context": context_text,
              "citation_sources": ", ".join(sorted(citation_sources))}
    if prompt is None:
        if audience is None:
            audience = "readers"
        if audience not in get_args(InterpretationAudience):
            raise invalid("request_invalid", f"Unknown interpretation audience {audience!r}")
        prompt = llm.load_prompt(PROMPT_NAME)
        values["audience"] = llm.load_prompt(f"{PROMPT_NAME}_{audience}").strip()
    elif audience is not None:
        raise invalid("request_invalid", "Choose an interpretation audience or provide a custom prompt, not both.")
    return llm.render(prompt, values, required=("schema", "context"))


def render_prompt(pkg: Package, *, audience: InterpretationAudience | None = None, instructions: str = "", prompt: str | None = None) -> tuple[str, list[str]]:
    """Build the full interpretive prompt and the list of package-relative sources consulted."""
    with interpretation_checks.locked_checks(pkg):
        cmp, v = _available_results(pkg)
        context_text, sources, parts = build_context(pkg, cmp, v)
    return _render(context_text, parts, audience=audience, instructions=instructions, prompt=prompt), sources


def preview(pkg: Package, *, audience: InterpretationAudience | None = None, instructions: str = "", prompt: str | None = None,
            profile: str | None = None, model: str | None = None) -> tuple[str, list[str], str, Any, list[str], str | None]:
    """Build the prompt and resolved LLM command without running anything."""
    text, sources = render_prompt(pkg, audience=audience, instructions=instructions, prompt=prompt)
    name, prof, argv, structured = llm.command(profile, read_files=False, schema=LLM_OUTPUT_SCHEMA, model=model)
    return text, sources, name, prof, argv, structured


# ---------- the saved prompt of an assessment ----------

_CALL_ID = re.compile(r"interpretation-[\w-]+")


def prompt_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_path(saved: Interpretation) -> str:
    """Package-relative path of the prompt that produced ``saved`` (local only: llm-calls/ is never archived)."""
    return f"llm-calls/{saved.provenance.llm_call_id}/prompt.txt"


def saved_prompt(pkg: Package, saved: Interpretation) -> tuple[LlmCall | None, str | None]:
    """(the call that produced ``saved``, None) while llm-calls/<id>/ still holds its prompt unchanged, else (None, why not).
    Never falls back to another call or to a prompt built from today's settings."""
    pv = saved.provenance
    if not _CALL_ID.fullmatch(pv.llm_call_id):
        return None, "the assessment names no saved interpretation call"
    folder = pkg.path(f"llm-calls/{pv.llm_call_id}")
    try:
        call = versions.read("llm-call", json.loads((folder / "call.json").read_bytes()))
        text = (folder / "prompt.txt").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, f"the prompt saved with this assessment is no longer in llm-calls/{pv.llm_call_id}/"
    except (OSError, ValueError):
        return None, f"the prompt saved with this assessment (llm-calls/{pv.llm_call_id}/) can't be read"
    def lines(t: str) -> str:  # prompt.txt is written and read in text mode, which translates line endings
        return t.replace("\r\n", "\n").replace("\r", "\n")

    same = (call.id == pv.llm_call_id and call.task == "interpretation" and lines(call.prompt) == lines(text) and call.template == pv.template
            and call.instructions == pv.instructions and (pv.prompt_sha256 is None or prompt_digest(call.prompt) == pv.prompt_sha256))
    if not same:
        return None, f"the prompt in llm-calls/{pv.llm_call_id}/ no longer matches this assessment"
    return call, None


def require_saved_prompt(pkg: Package) -> tuple[Interpretation, LlmCall]:
    """For the API: the saved assessment and the call that produced it; interpretation_prompt_unavailable (409) otherwise."""
    saved = get(pkg)
    call, why = saved_prompt(pkg, saved)
    if call is None:
        raise conflict("interpretation_prompt_unavailable", f"{why[0].upper()}{why[1:]}; regenerate the assessment to save a new prompt with it",
                       {"call": saved.provenance.llm_call_id})
    return saved, call


# ---------- reference validation & deterministic enrichment ----------


def _validate_references(pkg: Package, out: InterpretationLlmOutput, valid_targets: set[str], sent_paper: str = "") -> list[str]:
    """Every cited target_id is frozen, and every paper_ref names a passage of the package that was among the excerpts sent."""
    passages = Passages(pkg)
    errors: list[str] = []

    def check_targets(path: str, ids: list[str]) -> None:
        for tid in ids:
            if tid not in valid_targets:
                errors.append(f"{path}: unknown target_id {tid!r}")

    def check_refs(path: str, refs: list[Ref]) -> None:
        for ref in refs:
            if passages.doc(ref.extraction) is None:
                errors.append(f"{path}: unknown extraction {ref.extraction!r}")
            elif ref.id not in passages.index(ref.extraction):
                errors.append(f"{path}: passage {ref.id!r} not found in {ref.extraction!r}")
            elif f"[{ref.extraction}:{ref.id}]" not in sent_paper:
                errors.append(f"{path}: passage {ref.extraction}:{ref.id} wasn't among the paper excerpts that were sent")

    for i, item in enumerate(out.claim_assessments):
        check_targets(f"claim_assessments[{i}].target_ids", item.target_ids)
        check_refs(f"claim_assessments[{i}].paper_refs", item.paper_refs)
    for i, item in enumerate(out.false_assurance_flags):
        check_targets(f"false_assurance_flags[{i}].target_ids", item.target_ids)
        check_refs(f"false_assurance_flags[{i}].paper_refs", item.paper_refs)
    for i, item in enumerate(out.paper_error_candidates):
        check_targets(f"paper_error_candidates[{i}].target_ids", item.target_ids)
        check_refs(f"paper_error_candidates[{i}].paper_refs", item.paper_refs)
    for i, item in enumerate(out.scope_and_limitations):
        check_targets(f"scope_and_limitations[{i}].target_ids", item.target_ids)
        check_refs(f"scope_and_limitations[{i}].paper_refs", item.paper_refs)
    return errors


def _deterministic_status_map(cmp: Comparison | None, v: PackageVerdict | None) -> dict[str, str]:
    cmp_status = {r.target: r.status for r in cmp.rows} if cmp else {}
    if v is not None:
        out: dict[str, str] = {}
        for c in v.claims:
            extra = f" (comparison: {cmp_status[c.target_id]})" if c.target_id in cmp_status else ""
            out[c.target_id] = f"{c.status}{extra}"
        return out
    return cmp_status


_TARGET_ID = re.compile(r"\bT\d{2,}\b")
_LINE_NO = re.compile(r"\bL(\d+)\b")


def _cited_text(e: EvidenceExcerpt, parts: dict[str, str]) -> str:
    return parts.get(e.source, "")


_MAX_CITED_LINES = 200


def _cited_lines(nums: list[int]) -> set[int] | None:
    """L12 → {12}; L12-L16 → 12…16; three or more numbers → those lines. None if that is more than _MAX_CITED_LINES lines (counted
    before any is listed: a locator like L1-L999999999999 is refused, not expanded)."""
    count = max(nums) - min(nums) + 1 if len(nums) <= 2 else len(set(nums))
    if count > _MAX_CITED_LINES:
        return None
    return set(range(min(nums), max(nums) + 1)) if len(nums) <= 2 else set(nums)


_PASSAGE_LOCATOR = re.compile(r"[\w.-]+:[\w.-]+")


def _evidence_errors(path: str, items: list[EvidenceExcerpt], parts: dict[str, str], valid_targets: set[str]) -> list[str]:
    """Locators that name something the model wasn't sent, in the source they cite: a target that isn't frozen, a script or log
    line that isn't in that script or log, a paper passage that isn't among the excerpts."""
    errors = []
    for i, e in enumerate(items):
        where, cited = f"{path}[{i}]", _cited_text(e, parts)
        if not cited.strip():
            errors.append(f"{where}.source: nothing of {e.source!r} was sent")
            continue
        if e.source in ("descriptive", "linked_check"):
            if not _cited_entry(e, cited):
                errors.append(f"{where}.locator: {e.locator!r} was not sent for {e.source}")
            continue
        if e.source in ("comparison", "verdict") and "/" in e.locator:
            errors.append(f"{where}.locator: a linked target requires source linked_check")
        for tid in _TARGET_ID.findall(e.locator):
            if tid not in valid_targets:
                errors.append(f"{where}.locator: unknown target {tid!r}")
        if e.source in ("run_log", "script") and (nums := [int(n) for n in _LINE_NO.findall(e.locator)]):
            wanted = _cited_lines(nums)
            if wanted is None:
                errors.append(f"{where}.locator: cites more than {_MAX_CITED_LINES} lines")
            elif missing := [n for n in sorted(wanted) if f"L{n}: " not in cited]:
                errors.append(f"{where}.locator: line{'s' if len(missing) > 1 else ''} {', '.join(f'L{n}' for n in missing[:5])} "
                              f"isn't in the {e.source.replace('_', ' ')} that was sent")
        if e.source == "paper":
            for ref in _PASSAGE_LOCATOR.findall(e.locator):
                if f"[{ref}]" not in cited:
                    errors.append(f"{where}.locator: passage {ref!r} isn't among the paper excerpts that were sent")
    return errors


def _cited_entry(e: EvidenceExcerpt, cited: str) -> str:
    """The part of the cited source the locator points at: its numbered lines (L12, L12-L16), its targets' rows (with their cells), or
    its passages. A row-, line- or passage-based source whose locator names none of them points at nothing (so no quote is verbatim);
    other sources (execution evidence, notes, original_code.json) are checked as a whole."""
    lines = cited.splitlines()
    if e.source in ("descriptive", "linked_check"):
        return next((line for line in lines if line.partition("] ")[0] == f"[{e.locator}"), "")

    def selected(indices: Iterable[int]) -> str:
        # Adjacent lines can be quoted continuously. Skipping another line,
        # including an omission marker, must leave a gap in the citation.
        out = []
        previous = -1
        for index in indices:
            if out and index != previous + 1:
                out.append("[…]")
            out.append(lines[index])
            previous = index
        return "\n".join(out)

    if e.source in ("run_log", "script") and (nums := [int(n) for n in _LINE_NO.findall(e.locator)]):
        wanted = {f"L{n}: " for n in _cited_lines(nums) or ()}
        return selected(i for i, line in enumerate(lines) if line.split(": ", 1)[0] + ": " in wanted)
    if e.source == "paper" and (refs := _PASSAGE_LOCATOR.findall(e.locator)):
        return selected(i for i, line in enumerate(lines) if any(line.startswith(f"[{ref}]") for ref in refs))
    if e.source in ("comparison", "verdict") and (tids := set(_TARGET_ID.findall(e.locator))):
        indices, keep = [], False
        for i, line in enumerate(lines):
            if line.startswith("- **"):
                keep = line[4:].split("**", 1)[0] in tids
            if keep:
                indices.append(i)
        return selected(indices)
    if e.source in ("run_log", "script", "comparison", "verdict", "paper"):
        return ""
    return cited


# Values use Python's repr. A space within a value, e.g. the one before the
# unrounded number in reproduced='-2 (-2.4)', is not a safe place to end it.
_OPEN_VALUE = re.compile(
    r"""(?:^|\b(?:expected|reproduced|observed|observed_raw|exp|rep)=)(?:'(?:[^'\\]|\\.)*|"(?:[^"\\]|\\.)*)$"""
)


def _result_quote(quote: str, row: str) -> bool:
    return (is_verbatim(quote, row, whole_tokens=True)
            and not any(_OPEN_VALUE.search(fragment.strip()) for fragment in norm(quote).split("...")))


def _split_local_quote(e: EvidenceExcerpt, parts: dict[str, str]) -> list[EvidenceExcerpt]:
    """Recover two citations when a model joins fields from both files for one target.

    Both excerpts must verify independently and unambiguously. Never relabel a
    wrong-source quote or discard an unmatched fragment to make the rest pass.
    """
    if e.source not in ("verdict", "comparison") or not _TARGET_ID.fullmatch(e.locator):
        return []
    if not parts.get("verdict") or not parts.get("comparison"):
        return []
    rows = {src: _cited_entry(e, parts[src]) for src in ("verdict", "comparison")}
    for boundary in re.finditer(r"\||…|\.\.\.|\n| +(?=\[source=)", e.quote):
        left, right = e.quote[:boundary.start()].strip(), e.quote[boundary.end():].strip()
        for first, second in (("verdict", "comparison"), ("comparison", "verdict")):
            if (_result_quote(left, rows[first]) and _result_quote(right, rows[second])
                    and not _result_quote(left, rows[second]) and not _result_quote(right, rows[first])):
                return [EvidenceExcerpt(source=first, locator=e.locator, quote=left),
                        EvidenceExcerpt(source=second, locator=e.locator, quote=right)]
    return []


def _cite(pkg: Package, items: list[EvidenceExcerpt], parts: dict[str, str]) -> list[CitedEvidence]:
    """Path-sanitized citations, each marked verbatim if every part of its quote (parts joined by '…') is in the entry its locator
    names within the cited source."""
    out = []
    for e in items:
        entry = _cited_entry(e, _cited_text(e, parts))
        verbatim = _result_quote(e.quote, entry) if e.source in ("verdict", "comparison", "linked_check") else is_verbatim(e.quote, entry)
        if not verbatim and e.source in ("script", "run_log"):
            # The prompt adds line numbers. A continuous quote can omit them, but
            # must still respect the cited range and any gaps left by _cited_entry.
            verbatim = is_verbatim(e.quote, re.sub(r"^L\d+: ", "", entry, flags=re.MULTILINE))
        split = _split_local_quote(e, parts) if not verbatim else []
        for item in split or [e]:
            out.append(CitedEvidence(source=item.source, locator=verdict.public_text(pkg, item.locator)[:200],
                                     quote=verdict.public_text(pkg, item.quote), verbatim=verbatim or bool(split)))
    return out


def _dedup(seq: list[str]) -> list[str]:
    return list(dict.fromkeys(seq))


# ---------- generate / delete ----------


def generate(pkg: Package, *, audience: InterpretationAudience | None = None, instructions: str = "", prompt: str | None = None,
             profile: str | None = None, model: str | None = None) -> tuple[Interpretation, bool]:
    """Run the opt-in interpretive LLM pass, check its grounding, save interpretation.json and refresh report.html.
    (interpretation, created): created if there was none before. The context is built once: the prompt, the checks of the
    citations and the basis all use that snapshot, and the commit re-checks the basis (context included) under the lock."""
    from . import report

    with interpretation_checks.locked_checks(pkg):
        jobs.ensure_idle(pkg)
        cmp, v = _available_results(pkg)
        has_report = cmp is not None or v is not None
        if has_report:
            paper_export.require_frozen_workflow_text(pkg, include_report_fields=True)
        before = revision(pkg)
        checks = interpretation_checks.collect(pkg)
        valid_targets = {t.id for t in frozen_targets(pkg)} if has_report else set()
        valid_targets.update(checks.statuses)
        context_text, sources, parts = build_context(pkg, cmp, v, checks=checks)
        current_basis = basis(pkg, cmp=cmp, v=v, context=context_text)
    prompt_text = _render(context_text, parts, audience=audience, instructions=instructions, prompt=prompt)
    # The CLI starts in an empty folder, not the package: the package's files aren't its default working directory.
    # That is an exclusion, not confinement: a CLI that can read files may still open absolute paths.
    with tempfile.TemporaryDirectory(prefix="reprocrowd-interpretation-") as cwd:
        call = llm.run(pkg, "interpretation", prompt_text, profile_name=profile, template="custom" if prompt is not None else "default",
                       instructions=instructions, read_files=False, schema=LLM_OUTPUT_SCHEMA, model=model, cwd=Path(cwd))
    try:
        raw = llm.output_json(call)
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)])
    try:
        parsed = InterpretationLlmOutput.model_validate(raw)
    except ValidationError as e:
        raise llm.output_invalid(call, "schema", pydantic_errors(e))

    ref_errors = _validate_references(pkg, parsed, valid_targets, parts.get("paper", ""))
    methods_only = not has_report and "linked_check" not in parts
    if (parsed.overall_assessment == "methods_only") != methods_only:
        ref_errors.append("Use methods_only exactly when Descriptive is the only check.")
    if methods_only:
        notes = parsed.scope_and_limitations
        if not any(e.source == "descriptive" for note in notes for e in note.evidence):
            ref_errors.append("Give a methods-only scope note with evidence from the Descriptive check.")
        if any(note.impact != "undetermined" for note in notes):
            ref_errors.append("A Descriptive check alone leaves the impact on the results undetermined.")
    for name in ("claim_assessments", "false_assurance_flags", "paper_error_candidates", "scope_and_limitations"):
        for i, item in enumerate(getattr(parsed, name)):
            ref_errors += _evidence_errors(f"{name}[{i}].evidence", item.evidence, parts, valid_targets)
            if name == "scope_and_limitations" and not item.target_ids:
                # A note about an untested claim can cite a row to explain what was tested instead.
                continue
            for e in item.evidence:
                # Models often cite a linked row without also listing it. The locator already names the target exactly.
                if e.source == "linked_check" and e.locator in checks.statuses and e.locator not in item.target_ids:
                    item.target_ids.append(e.locator)
    if ref_errors:
        raise llm.output_invalid(call, "references", ref_errors)

    status_map = _deterministic_status_map(cmp, v) | checks.statuses

    def stored(cls, item, statuses: bool = True):
        tids = _dedup(item.target_ids)
        extra = {"deterministic_statuses": {t: status_map[t] for t in tids if t in status_map}} if statuses else {}
        return cls(**item.model_dump(exclude={"target_ids", "evidence"}), target_ids=tids, evidence=_cite(pkg, item.evidence, parts), **extra)

    interp = Interpretation(
        advisory_notice=ADVISORY_NOTICE,
        policy=current_basis.policy,
        basis=current_basis,
        provenance=InterpretationProvenance(
            llm_call_id=call.id, profile=call.profile, model=call.model, model_used=call.model_used, effort=call.effort, vetting=call.vetting, template=call.template,
            instructions=instructions, prompt_sha256=prompt_digest(call.prompt), generated_at=now(), duration_ms=call.duration_ms,
            sources_consulted=sources,
        ),
        overall_assessment=parsed.overall_assessment,
        executive_summary=parsed.executive_summary,
        claim_assessments=[stored(ClaimAssessment, x) for x in parsed.claim_assessments],
        false_assurance_flags=[stored(FalseAssuranceFlag, x) for x in parsed.false_assurance_flags],
        paper_error_candidates=[stored(PaperErrorCandidate, x) for x in parsed.paper_error_candidates],
        scope_and_limitations=[stored(ScopeNote, x, statuses=False) for x in parsed.scope_and_limitations],
    )

    # Hold both snapshots stable from the last basis check through the local commit.
    with interpretation_checks.locked_checks(pkg, saving=True):
        jobs.ensure_idle(pkg)
        if revision(pkg) != before:
            raise conflict("interpretation_changed", "the interpretive assessment was removed or replaced while this one was being generated; nothing was saved")
        live_cmp, live_v = _available_results(pkg)
        if not same_basis(current_basis, basis(pkg, cmp=live_cmp, v=live_v)):
            raise conflict("report_stale", "the package, results, or report changed while the interpretation was running; regenerate the report and try again")
        created = pkg.load().get(RESOURCE) is None
        # With no local execution report, keep this solely in the assessment view.
        schema_copy = f"schemas/{SCHEMA}.schema.json"  # write_json refreshes the package's copy of the schema
        with atomic_package_update(pkg, [FILE, schema_copy] + ([report.REPORT] if has_report else [])):
            with pkg.edit() as m:  # first the assessment, so that the report's file summary shows it with its hash
                pkg.write_json(m, RESOURCE, FILE, interp, schema=SCHEMA, meta=OtherMeta(kind="report", added_at=now()))
            html = report.render_html(pkg, assessment=interp) if has_report else None
            with pkg.edit() as m:
                if html is not None:
                    report._put_report(pkg, m, html)
                m.reprocrowd.interpretation_revision += 1
    return interp, created


def revision(pkg: Package) -> int:
    """How many times an assessment was saved or removed in this package (in the manifest, saved with those changes): a generation
    compares it, so that a removal or a replacement in between is noticed even when interpretation.json is absent before and after."""
    return pkg.load().reprocrowd.interpretation_revision


def digest(pkg: Package) -> str | None:
    """sha256 of interpretation.json as it is; None if there is none."""
    p = pkg.path(FILE)
    return "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def delete(pkg: Package) -> None:
    """Remove interpretation.json (opt back out). report.html loses the section first, by text, so that it goes even when the
    deterministic report is out of date and can't be re-rendered; then it is re-rendered if it can be. Deterministic files stay."""
    delete_opt_in(
        pkg,
        resource=RESOURCE,
        file=FILE,
        block="interpretation",
        revision_attr="interpretation_revision",
        withdrawn_reason="The interpretive assessment was removed.",
    )
