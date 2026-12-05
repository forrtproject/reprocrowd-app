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
import unicodedata
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import attestations, evidence, jobs, lint, llm, original_code, repairs, verdict
from .curation import canonical_sha256
from .errors import ApiError, conflict, not_found, pydantic_errors
from .extractions import Passages
from .extractions import get as get_extraction
from .package import MANIFEST, Package, atomic_write
from .run import RESULTS, frozen_targets, load_plan
from .schemas import json_schema_text
from .schemas.common import now
from .schemas.comparison import Comparison
from .schemas.curation import Ref
from .schemas.interpretation import (
    ADVISORY_NOTICE,
    CitedEvidence,
    ClaimAssessment,
    EvidenceExcerpt,
    FalseAssuranceFlag,
    Interpretation,
    InterpretationBasis,
    InterpretationLlmOutput,
    InterpretationProvenance,
    PaperErrorCandidate,
    ScopeNote,
)
from .schemas.manifest import Manifest, OtherMeta
from .schemas.original_code import PackageVerdict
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


# ---------- basis and staleness ----------


def _comparison_digest(cmp: Comparison | None) -> str | None:
    if cmp is None:
        return None
    return canonical_sha256(cmp.model_dump(mode="json", exclude={"basis"}))


def _verdict_digest(v: PackageVerdict | None) -> str | None:
    if v is None:
        return None
    return canonical_sha256(v.model_dump(mode="json", exclude={"basis"}))


def _recorded_inputs(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> tuple[Comparison | None, PackageVerdict | None]:
    m = pkg.load()
    if cmp is None and pkg.path("comparison.json").is_file():
        try:
            cmp = Comparison.model_validate(pkg.read_json("comparison.json"))
        except ValueError:
            cmp = None
    if v is None and m.reprocrowd.track == "original_code":
        try:
            v = verdict.recorded(pkg)
        except ValueError:
            v = None
    return cmp, v


def context_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _context_of(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> str | None:
    """The context the model would be sent now; None if it can't be built (the basis then differs from any saved one)."""
    try:
        return build_context(pkg, cmp, v)[0]
    except (ValueError, OSError):
        return None


def basis(pkg: Package, cmp: Comparison | None = None, v: PackageVerdict | None = None, *, context: str | None = None,
          with_context: bool = True) -> InterpretationBasis:
    """The current basis of an interpretation of ``pkg``: the deterministic files, and the hash of the evidence the model is sent
    (``context``, built here if not given; left out with ``with_context=False``, the cheap part)."""
    m = pkg.load()
    cmp, v = _recorded_inputs(pkg, cmp, v)
    if with_context and context is None:
        context = _context_of(pkg, cmp, v)
    run = evidence.latest_run(pkg)
    return InterpretationBasis(
        track=m.reprocrowd.track,
        results_schema_sha256=evidence.digest(pkg, "results_schema.json"),
        results_sha256=evidence.digest(pkg, RESULTS),
        comparison_content_sha256=_comparison_digest(cmp),
        verdict_content_sha256=_verdict_digest(v),
        original_code_sha256=evidence.digest(pkg, original_code.FILE) if m.reprocrowd.track == "original_code" else None,
        attestations_sha256=evidence.digest(pkg, attestations.FILE) if m.reprocrowd.track == "original_code" else None,
        run_job_id=run.id if run else None,
        compare_rounding=cmp.settings.rounding if cmp else None,
        compare_threshold=cmp.settings.threshold if cmp else None,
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
    return Interpretation.model_validate(pkg.read_json(FILE))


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
    if saved is None:
        try:
            saved = load(pkg)
        except ValueError:
            return True, f"{FILE} is not readable"
    if saved is None:
        return False, None
    cmp, v = _recorded_inputs(pkg, cmp, v)
    current = basis(pkg, cmp=cmp, v=v, with_context=False)
    if same_basis(saved.basis, current, context=False):  # cheap part first; then the evidence that was sent
        if saved.basis.context_sha256 == basis(pkg, cmp=cmp, v=v).context_sha256:
            return False, None
        return True, "the stored interpretation is out of date (the evidence it was based on changed: paper excerpts, scripts, plan, log or execution evidence)"
    reasons: list[str] = []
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
        reasons.append("figure attestations changed")
    detail = "; ".join(reasons) or "the report inputs changed"
    return True, f"the stored interpretation is out of date ({detail})"


def status(pkg: Package, saved: Interpretation) -> tuple[bool, str | None]:
    """Staleness, and also whether the deterministic report it sits in is still the package's (report.recorded): an assessment
    of a report that has to be regenerated isn't shown either."""
    from . import report

    stale, reason = staleness(pkg, saved)
    if stale:
        return stale, reason
    try:
        report.recorded(pkg)
    except ApiError as e:
        if e.code != "report_stale":
            raise
        return True, f"the deterministic report is out of date ({e.message})"
    return False, None


def require_publishable(pkg: Package) -> None:
    """Before an archive is handed out or uploaded: an assessment in the package must be readable and current (report_stale)."""
    if not pkg.path(FILE).is_file():
        return
    stale, reason = status(pkg, get(pkg))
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


def _require_report(pkg: Package) -> tuple[Comparison | None, PackageVerdict | None]:
    """Require an existing, current deterministic report before running the interpretive pass."""
    from . import report

    m = pkg.load()
    if not m.get("report"):
        raise conflict("report_missing", "create the deterministic report first (PUT …/report)")
    return report.recorded(pkg)


# ---------- context assembly ----------


def _truncate_head_tail(text: str, budget: int, label: str = "content") -> str:
    """At most ``budget`` characters: the head and the tail of ``text`` with a note of what was left out."""
    if len(text) <= budget:
        return text
    marker = "\n\n[... {} characters of " + label + " omitted ...]\n\n"
    room = budget - len(marker.format(len(text)))
    if room < 40:
        return text[:max(0, budget)]
    head = room * 45 // 100
    tail = room - head
    return text[:head] + marker.format(len(text) - head - tail) + text[len(text) - tail:]


def _numbered_log(pkg: Package, text: str, budget: int) -> str:
    lines = text.splitlines()
    if not lines:
        return "(empty)"
    numbered = [f"L{i + 1}: {verdict.public_text(pkg, line)}" for i, line in enumerate(lines)]
    joined = "\n".join(numbered)
    return _truncate_head_tail(joined, budget, "log")


def _format_passage_line(ex_name: str, pid: str, text: str) -> str:
    clean = " ".join(text.split())
    return f"[{ex_name}:{pid}] {clean}"


def _collect_paper_excerpts(pkg: Package, targets: list, priority_target_ids: set[str]) -> tuple[str, list[str]]:
    """Build bounded paper excerpts with [extraction:id] tags, guaranteeing all target-referenced passages.
    Falls back to readable text fulltexts (e.g. fulltext/paper.md) if no structured extractions exist."""
    m = pkg.load()
    ex_resources = m.by_kind("extraction")
    if not ex_resources:
        md_chunks: list[str] = []
        md_sources: list[str] = []
        for r in m.by_kind("fulltext"):
            if r.reprocrowd.flavor in ("md", "txt") or r.path.lower().endswith((".md", ".txt")):
                p = pkg.path(r.path)
                if p.is_file():
                    md_sources.append(r.path)
                    txt = p.read_text(encoding="utf-8", errors="replace")
                    md_chunks.append(f"### Full text (`{r.path}` — no structured passage IDs; cite via evidence source='paper')\n" + txt)
        if md_chunks:
            return _truncate_head_tail("\n\n".join(md_chunks), _PAPER_BUDGET, "paper text"), md_sources
        return "(no paper extractions or readable text fulltexts in package)", []

    sources: list[str] = []
    docs: dict[str, Any] = {}
    for r in ex_resources:
        try:
            _, doc = get_extraction(pkg, r.name)
            docs[r.name] = doc
            sources.append(r.path)
        except Exception:
            continue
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

    # 2. Build full outline across extractions.
    full_chunks: list[str] = []
    for ex_name, doc in docs.items():
        lines = [f"### Extraction: {ex_name}" + (f" ({doc.title})" if doc.title else "")]
        for sec in doc.sections:
            lines.append(f"## {sec.title} (section {sec.id}; cite its sentences, not the section)")
            for p in sec.paragraphs:
                for s in p.sentences:
                    lines.append(_format_passage_line(ex_name, s.id, s.text))
        for tab in doc.tables:
            cap = " ".join(s.text for s in tab.caption)
            rows_preview = " | ".join(" ; ".join(r) for r in tab.rows[:12])
            if len(tab.rows) > 12:
                rows_preview += f" | ... ({len(tab.rows)} rows total)"
            lines.append(_format_passage_line(ex_name, tab.id, f"{tab.label}: {cap} :: {rows_preview}"))
        for fig in doc.figures:
            cap = " ".join(s.text for s in fig.caption)
            lines.append(_format_passage_line(ex_name, fig.id, f"{fig.label}: {cap}"))
        full_chunks.append("\n".join(lines))

    full_text = "\n\n".join(full_chunks)
    if len(full_text) <= _PAPER_BUDGET:
        return full_text, sources

    # Over budget: put guaranteed target-referenced passages first, then fill remaining budget with outline.
    out_lines: list[str] = ["### Target-referenced passages (guaranteed)"]
    used, skipped = len(out_lines[0]), 0
    for ex_name, pid in guaranteed:
        txt = passages.text(Ref(extraction=ex_name, id=pid)) or ""
        line = _truncate_head_tail(_format_passage_line(ex_name, pid, txt), _PASSAGE_CAP, "passage")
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
        out_lines.append(_truncate_head_tail(full_text, remaining, "paper outline"))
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
        return f"### Master script (`{rel}`, {len(lines)} lines)\n" + _truncate_head_tail(numbered, _SCRIPT_BUDGET, "script"), [rel]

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


def _format_target_rows(targets: list, cmp: Comparison | None, v: PackageVerdict | None, only: str | None = None) -> str:
    """One row per target with its comparison and verdict fields; ``only`` ("comparison" or "verdict"): the same rows with the
    target's own fields and just that source's, as sent (for checking citations against the source they name)."""
    cmp_by_id = {r.target: r for r in cmp.rows} if cmp else {}
    claim_by_id = {c.target_id: c for c in v.claims} if v else {}
    lines: list[str] = []
    keep = lambda owner: only is None or owner in ("target", only)  # noqa: E731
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
        if r:
            parts += [("comparison", f"cmp={r.status}"), ("comparison", f"expected={r.expected_text!r}"), ("comparison", f"reproduced={r.reproduced_text!r}")]
            if r.deviation is not None:
                parts.append(("comparison", f"dev={r.deviation:.2f}%"))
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
        parts.append(("target", f"desc={t.description!r}"))
        if r and r.note:
            parts.append(("comparison", f"note={r.note!r}"))
        elif t.note:
            parts.append(("target", f"target_note={t.note!r}"))
        if c and c.reason:
            parts.append(("verdict", f"verdict_reason={c.reason!r}"))
        if c and c.figure_attestation:
            att = c.figure_attestation
            parts.append(("verdict", f"figure_attestation={att.verdict!r} (by {att.attested_by}: {att.note!r})"))
        lines.append(" | ".join(text for owner, text in parts if keep(owner)))

        # Include non-matching table cells so the LLM sees exactly what differed inside tables.
        if r and r.cells and keep("comparison"):
            diffs = []
            headers = [cell.expected for cell in r.cells[0]] if r.cells else []
            for ri, row in enumerate(r.cells):
                row_lbl = row[0].expected if row else str(ri)
                for ci, cell in enumerate(row):
                    if cell.status != "match":
                        col_lbl = headers[ci] if ci < len(headers) else str(ci)
                        dev_s = f", dev={cell.deviation:.2f}%" if cell.deviation is not None else ""
                        diffs.append(f"    cell({row_lbl!r}, {col_lbl!r}): exp={cell.expected!r} vs rep={cell.reproduced!r} [{cell.status}{dev_s}]")
            if diffs:
                lines.extend(diffs[:_MAX_NON_MATCHING_CELLS])
                if len(diffs) > _MAX_NON_MATCHING_CELLS:
                    lines.append(f"    ... ({len(diffs) - _MAX_NON_MATCHING_CELLS} more non-matching table cells)")
    return "\n".join(lines) if lines else "(no frozen targets)"


def _rows_by_target(lines: list[str]) -> list[list[str]]:
    """Target rows with their cell lines, grouped; the first line of each group is the target's own row."""
    groups: list[list[str]] = []
    for line in lines:
        if line.startswith("- **") or not groups:
            groups.append([line])
        else:
            groups[-1].append(line)
    return groups


def build_context(pkg: Package, cmp: Comparison | None, v: PackageVerdict | None) -> tuple[str, list[str], dict[str, str]]:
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
    cite: dict[str, list[list[str]]] = {}
    whole: set[str] = set()  # sources registered from text built only for checking, not filtered by what survived the cap

    def by(source: str, lines: list[str]) -> list[str]:
        """Register ``lines`` (the list itself: lines appended later count too) as sent under ``source``."""
        cite.setdefault(source, []).append(lines)
        return lines

    # 1. Package metadata & inputs
    from .report import _report_title

    work = pkg.read_json("metadata/openalex.json") if m.get("metadata-openalex") else {}
    idents = ", ".join(f"{k}:{val}" for k, val in m.reprocrowd.identifiers.items()) or "none"
    inp_lines = [
        f"- `{r.path}` (role={r.reprocrowd.role}, used={'yes' if r.reprocrowd.used else 'no'}"
        + (f", note={r.reprocrowd.note!r}" if r.reprocrowd.note else "") + ")"
        for r in m.by_kind("input")[:_MAX_INPUT_LINES]
    ]
    if len(m.by_kind("input")) > _MAX_INPUT_LINES:
        inp_lines.append(f"- ... ({len(m.by_kind('input')) - _MAX_INPUT_LINES} more input files)")
    meta_lines = by("evidence", [f"- Title: {_report_title(m, work if isinstance(work, dict) else {}, {}, pkg)}", f"- Identifiers: {idents}",
                                 f"- Track: {track or 'unspecified (older package)'}"])
    sections.append("### Package metadata\n" + "\n".join(meta_lines) + "\n### Input files\n" + ("\n".join(by("evidence", inp_lines)) if inp_lines else "(none)"))

    # 2. Deterministic summaries
    det_lines: list[str] = []
    if v is not None:
        det_lines = by("verdict", det_lines)
        det_lines.append(f"- Track A verdict status: `{v.package_status}` — {v.reason}")
        det_lines.append(f"- Verdict policy: `{v.policy}`, total frozen targets: {v.total_targets}, claim counts: {json.dumps(v.counts)}")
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
        cmp_lines = by("comparison", [])
        cmp_lines.append(
            f"- Comparison ({cmp.policy}, rounding={cmp.settings.rounding}, threshold={cmp.settings.threshold}%): "
            f"summary={json.dumps(cmp.summary)}"
        )
        if cmp.output_errors:
            cmp_lines.append(f"- Output format errors: {cmp.output_errors}")
        if cmp.output_warnings:
            cmp_lines.append(f"- Output coverage warnings: {cmp.output_warnings}")
        det_lines = det_lines + cmp_lines
    sections.append("### Deterministic summary\n" + "\n".join(det_lines))

    # 3. Execution evidence & Track A/B metadata
    ev_lines: list[str] = by("evidence", [])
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

    spec_lines: list[str] = by("original_code", [])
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
                spec_lines.append("- Extraction mappings with specification differences or shipped intermediates:")
                for mp in diff_maps:
                    spec_lines.append(
                        f"  - {mp.target_id} ({mp.entrypoint}:{mp.artifact_relpath}): "
                        f"spec={mp.specification_status} ({mp.specification_note or '—'}), shipped_intermediate={mp.uses_shipped_intermediate}"
                    )
        notes_path = pkg.path(repairs.NOTES)
        if notes_path.is_file():
            sources.append(repairs.NOTES)
            notes_lines = by("reproduction_notes", _truncate_head_tail(notes_path.read_text(encoding="utf-8", errors="replace"), 4000, repairs.NOTES).splitlines())
    else:
        plan = load_plan(pkg)
        if plan and plan.steps:
            sources.append("analysis_plan.json")
            plan_lines = by("evidence", [
                f"- {s.id} [{s.kind}]: {s.summary} (inputs={s.inputs}, produces={s.produces})"
                + (f" note={s.note!r}" if s.note else "")
                for s in plan.steps[:60]
            ])
    blocks = ev_lines + spec_lines
    if notes_lines:
        blocks += [f"### Approved repairs and ported scripts (`{repairs.NOTES}`)", *notes_lines]
    if plan_lines:
        blocks += ["### Analysis plan", *plan_lines]
    sections.append("### Execution evidence & workflow context\n" + ("\n".join(blocks) if blocks else "(none)"))

    # Identify priority targets (non-matching, failed, blocked, different-spec, or carrying notes)
    priority_ids: set[str] = set()
    if cmp:
        for r in cmp.rows:
            if r.status != "match" or r.note:
                priority_ids.add(r.target)
    if v:
        for c in v.claims:
            if c.status not in ("verified", "verified_within_rounding"):
                priority_ids.add(c.target_id)

    # 4. Target-by-target comparison / verdict table
    rows = _truncate_head_tail(_format_target_rows(targets, cmp, v), _TARGETS_BUDGET, "target rows").splitlines()
    sections.append("### Targets, comparison, and verdict details\n" + "\n".join(rows))
    # each source is checked against its own fields of the rows that were sent (the rows hold both; a quote that spans both
    # counts as a paraphrase); for that, the rows of the targets whose row was sent are rendered again with one source's fields
    sent_ids = {line[4:].split("**", 1)[0] for line in rows if line.startswith("- **")}
    for source, sent in (("comparison", cmp is not None), ("verdict", v is not None)):
        if sent:
            whole.add(source)
            by(source, [line for group in _rows_by_target(_format_target_rows(targets, cmp, v, only=source).splitlines())
                        if group[0][4:].split("**", 1)[0] in sent_ids for line in group])

    # 5. Track B: the generated master script. Track A sends nothing the archive wouldn't publish: not the authors' outputs
    #    (jobs/…/artifacts, which can hold participant-level data) and not the run log (it can echo their source and data);
    #    their values reach the model through the extracted target values and the archived execution evidence above.
    if track != "original_code":
        script_text, script_sources = _script_excerpt(pkg, priority_ids)
        if script_text:
            sections.append(script_text)
            by("script", script_text.splitlines())
            sources.extend(script_sources)

    # 6. Execution log: only the archived one (Track B; evidence.write keeps Track A's out of the package)
    if m.get("evidence-log") and pkg.path("evidence/run.log").is_file():
        sources.append("evidence/run.log")
        raw_log = pkg.path("evidence/run.log").read_text(encoding="utf-8", errors="replace")
        log_text = _numbered_log(pkg, raw_log, _LOG_BUDGET)
        sections.append("### Execution log (`evidence/run.log`)\n" + log_text)
        by("run_log", log_text.splitlines())

    # 7. Paper excerpts
    paper_text, paper_sources = _collect_paper_excerpts(pkg, targets, priority_ids)
    sources.extend(paper_sources)
    sections.append("### Paper excerpts (cite using `[extraction:passage_id]`)\n" + paper_text)
    by("paper", paper_text.splitlines())

    unique_sources = list(dict.fromkeys(sources))
    full = "\n\n".join(sections)
    text = _truncate_head_tail(full, _CONTEXT_BUDGET, "context")
    kept = set(text.splitlines()) if len(text) < len(full) else None  # cut by the overall cap: only what survived counts as sent
    if kept is not None:  # cut by the overall cap: the rows of targets whose row was cut aren't citable either
        alive = {line[4:].split("**", 1)[0] for line in kept if line.startswith("- **")}
        for src in whole:
            cite[src] = [[line for g in _rows_by_target([x for lines in cite[src] for x in lines]) if g[0][4:].split("**", 1)[0] in alive for line in g]]
    parts = {src: "\n".join(line for lines in groups for line in lines if kept is None or src in whole or line in kept) for src, groups in cite.items()}
    parts = {src: t for src, t in parts.items() if t.strip()}
    return text, unique_sources, parts


# ---------- prompt rendering & preview ----------


def _render(context_text: str, *, instructions: str = "", prompt: str | None = None) -> str:
    tpl = prompt if prompt is not None else llm.load_prompt(PROMPT_NAME)
    extra = f"\nAdditional instructions from the user:\n{instructions.strip()}\n" if instructions.strip() else ""
    return llm.render(tpl, {"instructions": extra, "schema": json_schema_text(LLM_OUTPUT_SCHEMA), "context": context_text},
                      required=("schema", "context"))


def render_prompt(pkg: Package, *, instructions: str = "", prompt: str | None = None) -> tuple[str, list[str]]:
    """Build the full interpretive prompt and the list of package-relative sources consulted."""
    cmp, v = _require_report(pkg)
    context_text, sources, _ = build_context(pkg, cmp, v)
    return _render(context_text, instructions=instructions, prompt=prompt), sources


def preview(pkg: Package, *, instructions: str = "", prompt: str | None = None,
            profile: str | None = None, model: str | None = None) -> tuple[str, list[str], str, Any, list[str], str | None]:
    """Build the prompt and resolved LLM command without running anything."""
    text, sources = render_prompt(pkg, instructions=instructions, prompt=prompt)
    name, prof, argv, structured = llm.command(profile, read_files=False, schema=LLM_OUTPUT_SCHEMA, model=model)
    return text, sources, name, prof, argv, structured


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


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2013", "-"), ("\u2014", "-")):
        text = text.replace(a, b)
    return " ".join(text.split())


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
    if e.source in ("run_log", "script") and (nums := [int(n) for n in _LINE_NO.findall(e.locator)]):
        wanted = {f"L{n}: " for n in _cited_lines(nums) or ()}
        return "\n".join(line for line in lines if line.split(": ", 1)[0] + ": " in wanted)
    if e.source == "paper" and (refs := _PASSAGE_LOCATOR.findall(e.locator)):
        return "\n".join(line for line in lines if any(line.startswith(f"[{ref}]") for ref in refs))
    if e.source in ("comparison", "verdict") and (tids := set(_TARGET_ID.findall(e.locator))):
        out, keep = [], False
        for line in lines:
            if line.startswith("- **"):
                keep = line[4:].split("**", 1)[0] in tids
            if keep:
                out.append(line)
        return "\n".join(out)
    if e.source in ("run_log", "script", "comparison", "verdict", "paper"):
        return ""
    return cited


_MIN_FRAGMENT = 6  # shorter parts (a number, a word) match by chance


def _cite(pkg: Package, items: list[EvidenceExcerpt], parts: dict[str, str]) -> list[CitedEvidence]:
    """Path-sanitized citations, each marked verbatim if every part of its quote (parts joined by '…') is in the entry its locator
    names within the cited source."""
    out = []
    for e in items:
        cited = _norm(_cited_entry(e, _cited_text(e, parts)))
        frags = [f.strip(" \"'") for f in re.split(r"\s*(?:\u2026|\.\.\.)\s*", _norm(e.quote))]
        frags = [f for f in frags if f]
        out.append(CitedEvidence(source=e.source, locator=verdict.public_text(pkg, e.locator)[:200], quote=verdict.public_text(pkg, e.quote),
                                 verbatim=bool(frags) and all(len(f) >= _MIN_FRAGMENT and f in cited for f in frags)))
    return out


def _dedup(seq: list[str]) -> list[str]:
    return list(dict.fromkeys(seq))


# ---------- generate / delete ----------


def generate(pkg: Package, *, instructions: str = "", prompt: str | None = None,
             profile: str | None = None, model: str | None = None) -> tuple[Interpretation, bool]:
    """Run the opt-in interpretive LLM pass, check its grounding, save interpretation.json and refresh report.html.
    (interpretation, created): created if there was none before. The context is built once: the prompt, the checks of the
    citations and the basis all use that snapshot, and the commit re-checks the basis (context included) under the lock."""
    from . import report

    jobs.ensure_idle(pkg)
    cmp, v = _require_report(pkg)
    before = revision(pkg)  # a removal or another generation while the model runs wins over this one
    valid_targets = {t.id for t in frozen_targets(pkg)}
    context_text, sources, parts = build_context(pkg, cmp, v)
    current_basis = basis(pkg, cmp=cmp, v=v, context=context_text)
    prompt_text = _render(context_text, instructions=instructions, prompt=prompt)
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
    for name in ("claim_assessments", "false_assurance_flags", "paper_error_candidates", "scope_and_limitations"):
        for i, item in enumerate(getattr(parsed, name)):
            ref_errors += _evidence_errors(f"{name}[{i}].evidence", item.evidence, parts, valid_targets)
    if ref_errors:
        raise llm.output_invalid(call, "references", ref_errors)

    status_map = _deterministic_status_map(cmp, v)

    def stored(cls, item, statuses: bool = True):
        tids = _dedup(item.target_ids)
        extra = {"deterministic_statuses": {t: status_map[t] for t in tids if t in status_map}} if statuses else {}
        return cls(**item.model_dump(exclude={"target_ids", "evidence"}), target_ids=tids, evidence=_cite(pkg, item.evidence, parts), **extra)

    interp = Interpretation(
        advisory_notice=ADVISORY_NOTICE,
        basis=current_basis,
        provenance=InterpretationProvenance(
            llm_call_id=call.id, profile=call.profile, model=call.model, effort=call.effort, template=call.template,
            instructions=instructions, generated_at=now(), duration_ms=call.duration_ms, sources_consulted=sources,
        ),
        overall_assessment=parsed.overall_assessment,
        executive_summary=parsed.executive_summary,
        claim_assessments=[stored(ClaimAssessment, x) for x in parsed.claim_assessments],
        false_assurance_flags=[stored(FalseAssuranceFlag, x) for x in parsed.false_assurance_flags],
        paper_error_candidates=[stored(PaperErrorCandidate, x) for x in parsed.paper_error_candidates],
        scope_and_limitations=[stored(ScopeNote, x, statuses=False) for x in parsed.scope_and_limitations],
    )

    with pkg.locked():  # report writes, removal and archiving take the same lock
        jobs.ensure_idle(pkg)
        if revision(pkg) != before:
            raise conflict("interpretation_changed", "the interpretive assessment was removed or replaced while this one was being generated; nothing was saved")
        live_cmp, live_v = _require_report(pkg)
        if not same_basis(current_basis, basis(pkg, cmp=live_cmp, v=live_v)):
            raise conflict("report_stale", "the package, results, or report changed while the interpretation was running; regenerate the report and try again")
        created = pkg.load().get(RESOURCE) is None
        # interpretation.json and report.html change together: the report is rendered first (nothing written if that fails), and if
        # saving fails part-way, both files get their earlier bytes back (the manifest isn't saved then either)
        schema_copy = f"schemas/{SCHEMA}.schema.json"  # write_json refreshes the package's copy of the schema
        saved = {rel: (pkg.path(rel).read_bytes() if pkg.path(rel).is_file() else None) for rel in (FILE, report.REPORT, schema_copy, MANIFEST)}
        try:
            with pkg.edit() as m:  # first the assessment, so that the report's file summary shows it with its hash
                pkg.write_json(m, RESOURCE, FILE, interp, schema=SCHEMA, meta=OtherMeta(kind="report", added_at=now()))
            html = report.render_html(pkg, assessment=interp)
            with pkg.edit() as m:
                report._put_report(pkg, m, html)
                m.reprocrowd.interpretation_revision += 1
        except BaseException:
            for rel, data in saved.items():
                if data is None:
                    pkg.path(rel).unlink(missing_ok=True)
                elif rel == MANIFEST:
                    pkg.save(Manifest.model_validate_json(data))  # through save, which records it as the package's own write
                else:
                    atomic_write(pkg.path(rel), data)
            raise
    return interp, created


def _archive_members(pkg: Package, rel: str) -> set[str]:
    import zipfile

    try:
        with zipfile.ZipFile(pkg.path(rel)) as z:
            return set(z.namelist())
    except (OSError, zipfile.BadZipFile):
        return set()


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
    from . import report

    with pkg.locked():
        jobs.ensure_idle(pkg)
        m = pkg.load()
        if not m.get(RESOURCE) and not pkg.path(FILE).exists():
            raise not_found("interpretation", FILE)
        report.withdraw_interpretation(pkg, "The interpretive assessment was removed.")
        gone: list[str] = [FILE]
        with pkg.edit() as m:  # the record first; the files only once it is saved
            if m.get(RESOURCE):
                pkg.remove(m, RESOURCE, delete_file=False)
            # the archive made with it would still hand out what was opted out of
            if m.reprocrowd.archive is not None and FILE in _archive_members(pkg, m.reprocrowd.archive.path):
                gone.append(m.reprocrowd.archive.path)
                m.reprocrowd.archive = None
            m.reprocrowd.interpretation_revision += 1
        for rel in gone:
            pkg.path(rel).unlink(missing_ok=True)
        if pkg.load().get("report"):
            try:
                report.refresh_html(pkg)
            except ApiError:
                pass  # the report itself needs regenerating; it already has no assessment
