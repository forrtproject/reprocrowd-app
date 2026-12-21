"""Opt-in Track A descriptive reproducibility check (descriptive.json).

Compares what the paper describes doing against what the authors' scripts in inputs/ actually implement,
using the seven-dimension taxonomy of Cummins, Elson & DeVito (2026) ("Descriptive Reproducibility",
MetaArXiv 5439n_v1).

Decoupled from execution, targets, comparison.json, verdict.json, and interpretation.json:
- Requires only a Track A package with readable paper text (extractions or text fulltexts) and at least
  one readable author script in inputs/ — no run, report, targets, or original_code.json needed.
- Never alters comparison.json, verdict.json, or interpretation.json.
- Verifies every paper passage ref, script path, line range, and verbatim quote against what was sent.
- Stores verbatim author code snippets only when license_info.redistribution_allowed == "yes"; otherwise
  stores path, SHA-256, line range, notebook cell index, and verbatim flag, and redacts copied script
  lines (>= 30 chars) from prose fields and non-verbatim paper quotes.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import discovery, evidence, jobs, licensing, llm, original_code, portability, versions
from .config import settings
from .curation import canonical_sha256
from .errors import ApiError, conflict, not_found, pydantic_errors
from .grounding import (
    atomic_package_update,
    context_digest,
    delete_opt_in,
    extraction_header,
    figure_passage_text,
    format_figure_line,
    format_passage_line,
    is_text_fulltext,
    is_verbatim,
    load_extractions,
    load_text_fulltexts,
    sanitize_paths,
    section_entries,
    table_passage_text,
)
from .package import Package
from .schemas import json_schema_text
from .schemas.common import now
from .schemas.descriptive import (
    ADVISORY_NOTICE,
    DIMENSION_ORDER,
    DIMENSIONS,
    CodeCitation,
    CodeCitationLlm,
    CodeOnlyItem,
    CodeQuotesPolicy,
    Descriptive,
    DescriptiveBasis,
    DescriptiveBudgets,
    DescriptiveCoverage,
    DescriptiveDimension,
    DescriptiveLlmOutput,
    DescriptiveProvenance,
    DimensionCheck,
    InspectedScript,
    LEGACY_BUDGETS,
    OmittedScript,
    PaperQuote,
    PaperQuoteLlm,
    ReportedAnalysis,
    RowStatus,
    derive_row_status,
)
from .schemas.manifest import OtherMeta

FILE = "descriptive.json"
RESOURCE = "descriptive"
SCHEMA = "descriptive"
LLM_OUTPUT_SCHEMA = "descriptive-llm-output"
PROMPT_NAME = "descriptive"

#: Author script suffixes inspected by the descriptive check (derived from discovery constants).
SCRIPT_SUFFIXES: frozenset[str] = (
    frozenset(discovery.RUNNERS) | discovery.UNSUPPORTED | discovery.UNSUPPORTED_OTHER | {".ado", ".stan", ".sql"}
)

_LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".r": "r",
    ".rmd": "r_markdown",
    ".qmd": "quarto",
    ".py": "python",
    ".ipynb": "jupyter",
    ".do": "stata",
    ".ado": "stata",
    ".sas": "sas",
    ".sps": "spss",
    ".m": "matlab",
    ".jl": "julia",
    ".stan": "stan",
    ".sql": "sql",
    ".sh": "shell",
    ".bash": "shell",
    ".pl": "perl",
    ".rb": "ruby",
    ".java": "java",
    ".scala": "scala",
    ".go": "go",
    ".rs": "rust",
    ".f90": "fortran",
}

# Prompt budgets (characters) come from the service config ([descriptive]) or the request, and are recorded in
# coverage.budgets. Whole-file script inclusion keeps not_found_in_code sound when coverage.complete is true.
#: A paper document of at most this share of the paper budget (e.g. a supplement) is kept whole ahead of longer ones.
_SMALL_DOCUMENT_SHARE = 0.1
#: Minimum normalized line length for redacting copied author source lines when quotes are withheld.
_REDACT_MIN_CHARS = 30

_METHODS_RESULTS_RE = re.compile(
    r"\b(?:method\w*|material\w*|participant\w*|sample\w*|procedure\w*|design\w*|measure\w*|variable\w*|"
    r"analytic\w*|analys[ie]s|statistical\w*|model\w*|estimat\w*|result\w*|finding\w*|sensitivit\w*|"
    r"robustness|supplement\w*|appendi(?:x|ces)|exclusion\w*|data\s+(?:cleaning|prep\w*|process\w*|screen\w*)|"
    r"preregist\w*)\b",
    re.I,
)
_BACKMATTER_RE = re.compile(
    r"\b(?:reference\w*|bibliograph\w*|acknowledg\w*|funding|author\s+contribution\w*|conflict\w*|"
    r"competing\s+interest\w*|declaration\w*|ethic\w*|consent|data\s+availability|code\s+availability|"
    r"open\s+practices?)\b",
    re.I,
)
_CELL_MARKER_RE = re.compile(r"^# --- cell \d+ ---$")


@dataclass
class _ScriptEntry:
    path: str
    sha256: str
    language: str
    lines: list[str]
    #: For .ipynb notebooks: 1-based rendered line -> (1-based notebook cell index, 1-based line within cell; 0 for cell marker).
    line_map: dict[int, tuple[int, int]] | None
    rendered_text: str
    #: For .Rmd/.qmd files: 1-based executable code chunk line numbers, and chunk+enclosing-fence line numbers.
    code_chunk_lines: frozenset[int] | None = None
    code_chunk_fence_lines: frozenset[int] | None = None


# ---------- script selection & notebook rendering ----------


def _decode_script(raw: bytes) -> str:
    """Decode an author script from UTF-8 (with optional BOM), falling back to cp1252 for legacy Stata/R files."""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8-sig", errors="replace")


def _render_notebook(raw_text: str) -> tuple[list[str], dict[int, tuple[int, int]]] | None:
    """Render code cells of a Jupyter notebook with sequential L1..Ln numbering and 1-based notebook cell indices."""
    try:
        nb = json.loads(raw_text)
        raw_cells = nb.get("cells", [])
        if not isinstance(raw_cells, list):
            return None
    except (ValueError, AttributeError, TypeError):
        return None
    rendered: list[str] = []
    line_map: dict[int, tuple[int, int]] = {}
    for cell_idx, cell in enumerate(raw_cells, 1):
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        rendered.append(f"# --- cell {cell_idx} ---")
        line_map[len(rendered)] = (cell_idx, 0)
        src = cell.get("source")
        if isinstance(src, list):
            if not all(isinstance(part, str) for part in src):
                return None
            text = "".join(src)
        elif isinstance(src, str) or src is None:
            text = src or ""
        else:
            return None
        cell_lines = text.splitlines() or [""]
        for cl_idx, line in enumerate(cell_lines, 1):
            rendered.append(line)
            line_map[len(rendered)] = (cell_idx, cl_idx)
    return (rendered, line_map) if rendered else None


def _safe_spec(pkg: Package):
    try:
        return original_code.load_spec(pkg)
    except (ValueError, OSError):
        return None


def _ordered_candidate_scripts(pkg: Package) -> list[str]:
    """Package-relative paths of used author code inputs, ordered by spec entrypoints (if any) then path."""
    m = pkg.load()
    used = original_code.used_inputs(m)
    containers = {r.reprocrowd.archive for r in used if r.reprocrowd.archive}
    spec = _safe_spec(pkg)
    quarantined = set(spec.quarantine_preexisting) if spec else set()

    candidates: list[str] = []
    for r in used:
        if r.name in containers or r.path in quarantined:
            continue
        if set(r.path.split("/")[:-1]) & discovery.VENDORED:
            continue
        suffix = posixpath.splitext(r.path)[1].lower()
        if suffix in SCRIPT_SUFFIXES:
            candidates.append(r.path)

    candidate_set = set(candidates)
    prioritized: list[str] = []
    if spec is not None and spec.entrypoints:
        try:
            staged = original_code.staging_map(pkg, spec)
        except ApiError:
            staged = {}
        for ep in spec.entrypoints:
            if ep.ported_from:
                continue
            resolved = ep.path if ep.path in candidate_set else original_code.resolve_entrypoint(staged, ep.path)
            if resolved and resolved in candidate_set and resolved not in prioritized:
                prioritized.append(resolved)

    return prioritized + [p for p in sorted(candidates) if p not in prioritized]


def budgets(*, paper: int | None = None, code: int | None = None) -> DescriptiveBudgets:
    """The prompt budgets for one check: the service config, with the request's overrides."""
    cfg = settings()
    return DescriptiveBudgets(
        paper=paper if paper is not None else cfg.descriptive_paper_budget,
        code=code if code is not None else cfg.descriptive_code_budget,
        script=cfg.descriptive_script_budget,
    )


def _select_scripts(pkg: Package, limits: DescriptiveBudgets) -> tuple[list[_ScriptEntry], list[OmittedScript]]:
    """Select whole author scripts within size and total budgets, recording any omitted scripts with reasons."""
    ordered = _ordered_candidate_scripts(pkg)
    root = pkg.root.resolve()
    included: list[_ScriptEntry] = []
    omitted: list[OmittedScript] = []
    used_chars = 0

    for rel in ordered:
        p = pkg.path(rel)
        if p.is_symlink() or not p.exists() or not p.is_file() or not p.resolve().is_relative_to(root):
            omitted.append(OmittedScript(path=rel, reason="missing, symbolic link, or outside package"))
            continue
        # Reject huge files before reading them into memory (notebooks with base64 outputs can be slightly larger on disk
        # than their extracted code, so cap raw disk reads at discovery.MAX_SCRIPT and apply the per-script budget to rendered code).
        if p.stat().st_size > discovery.MAX_SCRIPT:
            omitted.append(OmittedScript(path=rel, reason=f"exceeds maximum readable file size ({discovery.MAX_SCRIPT:,} bytes)"))
            continue
        suffix = posixpath.splitext(rel)[1].lower()
        raw_bytes = p.read_bytes()
        raw_text = _decode_script(raw_bytes)
        code_chunk_lines: frozenset[int] | None = None
        code_chunk_fence_lines: frozenset[int] | None = None
        if suffix == ".ipynb":
            parsed = _render_notebook(raw_text)
            if parsed is None:
                omitted.append(OmittedScript(path=rel, reason="invalid notebook or contains no code cells"))
                continue
            lines, line_map = parsed
        else:
            lines = raw_text.splitlines()
            line_map = None
            if suffix in (".rmd", ".qmd"):
                chunks = portability.code_chunks("\n".join(lines))
                chunk_set = {ln for _, start, end in chunks for ln in range(start + 1, min(end, len(lines)) + 1)}
                if not chunk_set:
                    omitted.append(OmittedScript(path=rel, reason="contains no executable code chunks"))
                    continue
                fence_set = set(chunk_set)
                for _, start, end in chunks:
                    if start >= 1:
                        fence_set.add(start)
                    if end + 1 <= len(lines):
                        fence_set.add(end + 1)
                code_chunk_lines = frozenset(chunk_set)
                code_chunk_fence_lines = frozenset(fence_set)

        numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, 1)) if lines else "(empty file)"
        if len(numbered) > limits.script:
            omitted.append(OmittedScript(path=rel, reason=f"exceeds per-script budget ({limits.script:,} characters)"))
            continue
        if used_chars + len(numbered) > limits.code:
            omitted.append(OmittedScript(path=rel, reason=f"exceeds total code budget ({limits.code:,} characters)"))
            continue

        used_chars += len(numbered)
        included.append(
            _ScriptEntry(
                path=rel,
                sha256=f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}",
                language=_LANGUAGE_BY_SUFFIX.get(suffix, suffix.lstrip(".")),
                lines=lines,
                line_map=line_map,
                rendered_text=numbered,
                code_chunk_lines=code_chunk_lines,
                code_chunk_fence_lines=code_chunk_fence_lines,
            )
        )
    return included, omitted


# ---------- paper selection & methods-first budgeting ----------


def _paper_source_files(pkg: Package) -> tuple[str, list[str]]:
    """(mode, paths) of paper sources that descriptive check reads: 'extractions' if any exist, else 'fulltexts'."""
    m = pkg.load()
    exs = m.by_kind("extraction")
    if exs:
        return "extractions", [r.path for r in exs]
    return "fulltexts", [r.path for r in m.by_kind("fulltext") if is_text_fulltext(pkg, r)]


def _paper_digest(pkg: Package) -> str | None:
    """Canonical digest of the paper sources on disk without parsing extraction JSON."""
    mode, paths = _paper_source_files(pkg)
    if not paths:
        return None
    pairs = sorted([rel, evidence.digest(pkg, rel)] for rel in paths)
    if not any(d for _, d in pairs):
        return None
    return canonical_sha256({"mode": mode, "files": pairs})


def _section_tier(title: str) -> int:
    if _BACKMATTER_RE.search(title):
        return 3
    if _METHODS_RESULTS_RE.search(title):
        return 0
    return 2


@dataclass
class _PaperUnit:
    order: int
    tier: int
    ex_name: str
    entries: list[tuple[str, tuple[str, str] | None, str]]
    table_rows: int = 0

    @property
    def text(self) -> str:
        return "\n".join(line for line, _, _ in self.entries)

    @property
    def passages(self) -> dict[tuple[str, str], str]:
        return {key: raw for _, key, raw in self.entries if key is not None}


def _partial_unit(u: _PaperUnit, room: int) -> tuple[str, dict[tuple[str, str], str]] | None:
    """The leading whole sentence lines of ``u`` that fit in ``room`` characters, with an omission marker."""
    marker = "[... remainder of section omitted (budget) ...]"
    kept_lines: list[str] = []
    kept_pmap: dict[tuple[str, str], str] = {}
    used = len(marker) + 1
    for line, key, raw in u.entries:
        if used + len(line) + 1 > room:
            break
        kept_lines.append(line)
        used += len(line) + 1
        if key is not None:
            kept_pmap[key] = raw
    if not kept_pmap:
        return None
    return "\n".join([*kept_lines, marker]), kept_pmap


def _collect_paper_context(pkg: Package, budget: int) -> tuple[str, list[str], bool, bool, dict[tuple[str, str], str]]:
    """Build methods-prioritized paper text of at most ``budget`` characters for the descriptive prompt.

    Returns ``(text, paper_sources, paper_complete, has_structured_extractions, sent_passages)``.
    Raises ``descriptive_inputs_missing`` if no readable paper extraction or text fulltext exists.
    """
    m = pkg.load()
    small_doc = int(budget * _SMALL_DOCUMENT_SHARE)
    if m.by_kind("extraction"):
        docs, sources = load_extractions(pkg, strict=True)
        if not docs:
            raise conflict("descriptive_inputs_missing", "paper extractions exist in the manifest but none could be read")
        units: list[_PaperUnit] = []
        order = 0
        for ex_name, doc in docs.items():
            for sec in doc.sections:
                units.append(_PaperUnit(order, _section_tier(sec.title), ex_name, section_entries(ex_name, sec)))
                order += 1
            for tab in doc.tables:
                raw_text = table_passage_text(tab)
                line = format_passage_line(ex_name, tab.id, raw_text)
                units.append(_PaperUnit(order, 1, ex_name, [(line, (ex_name, tab.id), raw_text)], table_rows=len(tab.rows)))
                order += 1
            for fig in doc.figures:
                raw_text = figure_passage_text(fig)
                units.append(_PaperUnit(order, 1, ex_name, [(format_figure_line(ex_name, fig), (ex_name, fig.id), raw_text)]))
                order += 1

        headers = {ex_name: extraction_header(ex_name, doc) for ex_name, doc in docs.items()}
        full_blocks: dict[str, str] = {}
        all_passages: dict[tuple[str, str], str] = {}
        for ex_name in docs:
            ex_units = [u for u in units if u.ex_name == ex_name]
            full_blocks[ex_name] = "\n".join([headers[ex_name], *(u.text for u in ex_units)])
            for u in ex_units:
                all_passages.update(u.passages)
        full_text = "\n\n".join(full_blocks.values())
        if len(full_text) <= budget:
            return full_text, sources, True, True, all_passages

        # Over budget: select units by priority tier (Methods/Results first, then tables/figures, then other body, then
        # backmatter). A small document (e.g. a supplement, often robustness and methods detail) ranks first, except its
        # backmatter, so a long article, or one parsed as a single untitled section, can't crowd it out.
        small = {ex_name for ex_name, block in full_blocks.items() if len(block) <= small_doc}

        def rank(u: _PaperUnit) -> int:
            return 0 if u.ex_name in small and u.tier < 3 else u.tier

        header_overhead = sum(len(h) + 2 for h in headers.values()) + 200
        remaining = max(0, budget - header_overhead)
        kept_orders: set[int] = set()
        partial_units: dict[int, tuple[str, dict[tuple[str, str], str]]] = {}
        fill: _PaperUnit | None = None
        for u in sorted(units, key=lambda item: (rank(item), item.ex_name not in small, item.order)):
            need = len(u.text) + 1
            if fill is not None and rank(u) > rank(fill):
                break  # lower-ranked units (e.g. references) never take budget the cut section is waiting for
            if need <= remaining:
                kept_orders.add(u.order)
                remaining -= need
            elif len(u.entries) > 1 and (rank(u) == 0 or not kept_orders) and _partial_unit(u, remaining) is not None:
                # A prioritized Methods/Results section (or the very first unit) exceeds remaining budget:
                # keep intact sentence lines up to budget rather than dropping the whole section.
                fill = u
                break
            elif fill is None and rank(u) < 3 and len(u.entries) > 1:
                fill = u  # the first divisible body section that didn't fit gets whatever budget is left at the end
        if fill is not None and (part := _partial_unit(fill, remaining)) is not None:
            partial_units[fill.order] = part
            kept_orders.add(fill.order)

        sent_passages: dict[tuple[str, str], str] = {}
        out_blocks: list[str] = []
        omitted_count = len(units) - len(kept_orders)
        for ex_name in docs:
            lines = [headers[ex_name]]
            for u in units:
                if u.ex_name != ex_name or u.order not in kept_orders:
                    continue
                if u.order in partial_units:
                    pt, pm = partial_units[u.order]
                    lines.append(pt)
                    sent_passages.update(pm)
                else:
                    lines.append(u.text)
                    sent_passages.update(u.passages)
            if len(lines) > 1:
                out_blocks.append("\n".join(lines))
        if omitted_count > 0:
            omitted_rows = sum(u.table_rows for u in units if u.order not in kept_orders)
            detail = f" (including {omitted_rows} table rows)" if omitted_rows else ""
            out_blocks.append(f"[... {omitted_count} paper sections/items omitted{detail} to stay within the {budget:,}-character paper budget ...]")
        return "\n\n".join(out_blocks), sources, False, True, sent_passages

    # Fallback: plain-text fulltexts (md/txt). Small files are kept whole; longer ones keep their leading text rather than
    # head+tail, so Methods/Results survive ahead of References.
    fulltexts = load_text_fulltexts(pkg, max_chars=budget + 1)
    if not fulltexts:
        raise conflict("descriptive_inputs_missing", "no readable paper extraction or text fulltext in package")
    sources = [rel for rel, _ in fulltexts]
    chunks = [f"### Full text (`{rel}` — plain text fallback; set extraction=null and passage=null)\n{txt}" for rel, txt in fulltexts]
    joined = "\n\n".join(chunks)
    if len(joined) <= budget:
        return joined, sources, True, False, {}
    note = "\n\n[... trailing paper text omitted (budget) ...]"
    dropped_note = "\n\n[... further plain-text documents omitted (budget) ...]"
    room = budget - len(dropped_note) - 2 * (len(chunks) - 1)
    kept: dict[int, str] = {}
    for idx in sorted(range(len(chunks)), key=lambda k: (len(chunks[k]) > small_doc, k)):
        chunk = chunks[idx]
        if len(chunk) <= room:
            kept[idx] = chunk
            room -= len(chunk)
        elif room > len(note) + 1:
            kept[idx] = chunk[: room - len(note)] + note
            room = 0
    text = "\n\n".join(kept[k] for k in sorted(kept))
    if len(kept) < len(chunks):
        text += dropped_note
    return text, sources, False, False, {}


# ---------- basis, policy, staleness ----------


def code_quotes_policy(pkg: Package) -> CodeQuotesPolicy:
    """Author code quotes may be stored only when source_bundle.license_info.redistribution_allowed == 'yes'."""
    info = licensing.source_license(pkg)
    return "included" if info is not None and info.redistribution_allowed == "yes" else "withheld"


def _code_digest(included: list[_ScriptEntry], omitted: list[OmittedScript]) -> str:
    """Order-independent canonical digest of the selected scripts and omitted script paths."""
    return canonical_sha256(
        {
            "included": sorted([s.path, s.sha256] for s in included),
            "omitted": sorted([o.path, o.reason] for o in omitted),
        }
    )


def basis(
    pkg: Package,
    limits: DescriptiveBudgets,
    *,
    included: list[_ScriptEntry] | None = None,
    omitted: list[OmittedScript] | None = None,
) -> DescriptiveBasis:
    """Current input/policy basis for descriptive.json under ``limits`` (which decide the script selection). Reads and
    hashes the paper files and used author scripts on disk without rendering the prompt or checking report.recorded()."""
    original_code.require_track(pkg)
    paper_sha = _paper_digest(pkg)
    if paper_sha is None:
        raise conflict("descriptive_inputs_missing", "no readable paper extraction or text fulltext in package")
    if included is None or omitted is None:
        included, omitted = _select_scripts(pkg, limits)
    if not included:
        detail = f" ({len(omitted)} script(s) omitted: {'; '.join(f'{o.path}: {o.reason}' for o in omitted[:3])})" if omitted else ""
        raise conflict("descriptive_inputs_missing", f"no readable author scripts found among used inputs{detail}")
    return DescriptiveBasis(
        policy="reprocrowd-descriptive/3",
        paper_sha256=paper_sha,
        code_sha256=_code_digest(included, omitted),
        code_quotes=code_quotes_policy(pkg),
        created_at=now(),
    )


def same_basis(a: DescriptiveBasis, b: DescriptiveBasis) -> bool:
    return a.model_dump(exclude={"created_at"}) == b.model_dump(exclude={"created_at"})


def for_export(d: Descriptive) -> Descriptive:
    """The copy the shareable ZIP carries, and its report shows: the paper's words are left out of every paper citation (the
    ZIP doesn't redistribute the paper's text; extraction and passage still locate each one). Code quotes follow
    ``code_quotes_policy`` already."""
    def rows(items):
        return [row.model_copy(update={"paper_evidence": [q.model_copy(update={"quote": None}) for q in row.paper_evidence],
                                       **({"dimensions": rows(row.dimensions)} if hasattr(row, "dimensions") else {})}) for row in items]
    return d.model_copy(update={"reported_analyses": rows(d.reported_analyses)})


def load(pkg: Package) -> Descriptive | None:
    """Stored descriptive.json; None if absent, ValueError if unreadable."""
    p = pkg.path(FILE)
    if not p.is_file():
        return None
    saved = versions.read("descriptive", pkg.read_json(FILE))
    rows = [*saved.reported_analyses, *(dc for a in saved.reported_analyses for dc in a.dimensions)]
    if any(q.quote is None for row in rows for q in row.paper_evidence):
        raise ValueError("a paper citation has no quote; only the shareable ZIP's copy leaves quotes out")
    return saved


def get(pkg: Package) -> Descriptive:
    """For the API: track_mismatch on non-Track A, not_found if absent, descriptive_invalid (409) if corrupt."""
    original_code.require_track(pkg)
    try:
        saved = load(pkg)
    except ValueError as e:
        raise conflict("descriptive_invalid", f"{FILE} can't be read ({str(e).splitlines()[0]}); regenerate it or remove it (DELETE …/descriptive)")
    if saved is None:
        raise not_found("descriptive", FILE)
    return saved


def staleness(pkg: Package, saved: Descriptive | None = None) -> tuple[bool, str | None]:
    """(is_stale, reason). Hashes paper sources and used scripts on disk under the budgets the check was made with (a
    changed default budget doesn't make it stale); never renders the prompt or checks report.recorded()."""
    if saved is None:
        try:
            saved = load(pkg)
        except ValueError:
            return True, f"{FILE} is not readable"
    if saved is None:
        return False, None
    try:
        current = basis(pkg, saved.coverage.budgets or LEGACY_BUDGETS)
    except ApiError as e:
        return True, f"the stored descriptive check is out of date ({e.message})"
    if same_basis(saved.basis, current):
        return False, None
    reasons: list[str] = []
    if saved.basis.policy != current.policy:
        reasons.append("the descriptive assessment policy changed")
    if saved.basis.paper_sha256 != current.paper_sha256:
        reasons.append("paper text or extractions changed")
    if saved.basis.code_sha256 != current.code_sha256:
        reasons.append("author scripts or used inputs changed")
    if saved.basis.code_quotes != current.code_quotes:
        reasons.append("source licence quote policy changed")
    detail = "; ".join(reasons) or "inputs changed"
    return True, f"the stored descriptive check is out of date ({detail})"


def status(pkg: Package, saved: Descriptive) -> tuple[bool, str | None, bool]:
    """(stale, stale_reason, in_report) for API views."""
    from . import report

    stale, reason = staleness(pkg, saved)
    if stale:
        # report.served_html withdraws stale checks, so a stale check is never live in the served report.
        return stale, reason, False
    in_report = False
    p = pkg.path(report.REPORT)
    if pkg.load().get("report") and p.is_file():
        try:
            in_report = report.shown_descriptive(p.read_text(encoding="utf-8")) == saved.provenance.llm_call_id
        except OSError:
            in_report = False
    return stale, reason, in_report


def require_current(pkg: Package) -> Descriptive | None:
    """Return stored descriptive.json if present and current; raise descriptive_invalid or report_stale otherwise."""
    if not pkg.path(FILE).is_file():
        return None
    try:
        saved = load(pkg)
    except ValueError as e:
        raise conflict("descriptive_invalid", f"{FILE} can't be read ({str(e).splitlines()[0]}); regenerate or remove it before archiving")
    if saved is None:
        return None
    stale, reason = staleness(pkg, saved)
    if stale:
        raise conflict(
            "report_stale",
            f"{reason}; regenerate (PUT …/descriptive) or remove (DELETE …/descriptive) the descriptive check, then create the archive again",
        )
    return saved


def revision(pkg: Package) -> int:
    return pkg.load().reprocrowd.descriptive_revision


# ---------- context assembly & prompt rendering ----------


def _dimensions_prompt_block() -> str:
    return "\n".join(f"- `{dim}` (**{DIMENSIONS[dim][0]}**): {DIMENSIONS[dim][2]}" for dim in DIMENSION_ORDER)


@dataclass
class _BuiltContext:
    text: str
    coverage: DescriptiveCoverage
    basis: DescriptiveBasis
    has_structured_extractions: bool
    sent_paper_text: str
    sent_passages: dict[tuple[str, str], str]
    script_index: dict[str, _ScriptEntry]


def build_context(pkg: Package, limits: DescriptiveBudgets | None = None) -> _BuiltContext:
    """Assemble the full grounded prompt context from paper text/extractions and author scripts (default budgets: the
    service config)."""
    original_code.require_track(pkg)
    limits = limits or budgets()
    included, omitted = _select_scripts(pkg, limits)
    current_basis = basis(pkg, limits, included=included, omitted=omitted)
    paper_text, paper_sources, paper_complete, has_structured, sent_passages = _collect_paper_context(pkg, limits.paper)

    script_blocks: list[str] = []
    for entry in included:
        note = " (Jupyter notebook — code cells rendered sequentially; cite within one cell)" if entry.line_map is not None else ""
        script_blocks.append(f"### Script: {entry.path} ({entry.language}, {len(entry.lines)} lines){note}\n{entry.rendered_text}")

    coverage_lines = [
        f"- Paper sources ({len(paper_sources)}, {'complete' if paper_complete else f'excerpted to the {limits.paper:,}-character budget'}): "
        f"{', '.join(paper_sources)}",
        f"- Author scripts included ({len(included)}): {', '.join(s.path for s in included)}",
    ]
    if omitted:
        coverage_lines.append(
            "- Author scripts omitted due to size/budget or format limits (do NOT assume omitted scripts lack an analysis): "
            + "; ".join(f"{o.path} ({o.reason})" for o in omitted)
        )

    sections = [
        "### Coverage summary\n" + "\n".join(coverage_lines),
        "### Paper text" + (" (cite using exact extraction and passage IDs shown in `[extraction:passage_id]`)" if has_structured else " (plain text fallback)") + "\n" + paper_text,
        "### Author scripts (cite using exact script path and 1-based `L<n>` line numbers)\n" + "\n\n".join(script_blocks),
    ]
    full_text = "\n\n".join(sections)

    coverage = DescriptiveCoverage(
        paper_sources=paper_sources,
        paper_complete=paper_complete,
        scripts=[InspectedScript(path=s.path, sha256=s.sha256, language=s.language, lines=len(s.lines)) for s in included],
        omitted=omitted,
        complete=paper_complete and not omitted,
        budgets=limits,
    )
    return _BuiltContext(
        text=full_text,
        coverage=coverage,
        basis=current_basis,
        has_structured_extractions=has_structured,
        sent_paper_text=paper_text,
        sent_passages=sent_passages,
        script_index={s.path: s for s in included},
    )


def _render(context_text: str, *, instructions: str = "", prompt: str | None = None) -> str:
    tpl = prompt if prompt is not None else llm.load_prompt(PROMPT_NAME)
    extra = f"\nAdditional instructions from the user:\n{instructions.strip()}\n" if instructions.strip() else ""
    return llm.render(
        tpl,
        {
            "dimensions": _dimensions_prompt_block(),
            "instructions": extra,
            "schema": json_schema_text(LLM_OUTPUT_SCHEMA),
            "context": context_text,
        },
        required=("schema", "context"),
    )


def preview(
    pkg: Package,
    *,
    instructions: str = "",
    prompt: str | None = None,
    profile: str | None = None,
    model: str | None = None,
    paper_budget: int | None = None,
    code_budget: int | None = None,
) -> tuple[str, _BuiltContext, str, Any, list[str], str | None]:
    ctx = build_context(pkg, budgets(paper=paper_budget, code=code_budget))
    text = _render(ctx.text, instructions=instructions, prompt=prompt)
    name, prof, argv, structured = llm.command(profile, read_files=False, schema=LLM_OUTPUT_SCHEMA, model=model)
    return text, ctx, name, prof, argv, structured


# ---------- reference validation, verbatim checking & quote withholding ----------


def _validate_paper_quotes(path: str, quotes: list[PaperQuoteLlm], ctx: _BuiltContext) -> list[str]:
    errors: list[str] = []
    for i, q in enumerate(quotes):
        where = f"{path}[{i}]"
        if ctx.has_structured_extractions:
            if not q.extraction or not q.passage:
                errors.append(f"{where}: extraction and passage are required when structured paper extractions are provided")
            elif (q.extraction, q.passage) not in ctx.sent_passages:
                errors.append(f"{where}: passage {q.extraction}:{q.passage} wasn't among the paper excerpts sent to the model")
        else:
            if q.extraction is not None and q.extraction not in ctx.coverage.paper_sources:
                errors.append(f"{where}: unknown plain-text source {q.extraction!r} (use null for plain fulltext fallback)")
    return errors


def _validate_code_citations(path: str, citations: list[CodeCitationLlm], ctx: _BuiltContext) -> list[str]:
    errors: list[str] = []
    for i, c in enumerate(citations):
        where = f"{path}[{i}]"
        entry = ctx.script_index.get(c.path)
        if entry is None:
            errors.append(f"{where}.path: script {c.path!r} was not among the scripts sent to the model")
            continue
        max_line = len(entry.lines)
        if c.line_start > max_line or c.line_end > max_line:
            errors.append(f"{where}: lines L{c.line_start}-L{c.line_end} exceed {c.path} ({max_line} lines)")
            continue
        if entry.line_map is not None:
            code_cells = {entry.line_map[n][0] for n in range(c.line_start, c.line_end + 1) if entry.line_map[n][1] > 0}
            if not code_cells:
                errors.append(f"{where}: lines L{c.line_start}-L{c.line_end} in {c.path} hit only a cell header marker, not code lines")
            elif len(code_cells) > 1:
                errors.append(f"{where}: lines L{c.line_start}-L{c.line_end} in {c.path} span multiple notebook cells; cite within one code cell")
        elif entry.code_chunk_lines is not None and entry.code_chunk_fence_lines is not None:
            cited_range = range(c.line_start, c.line_end + 1)
            if not any(n in entry.code_chunk_lines for n in cited_range) or any(n not in entry.code_chunk_fence_lines for n in cited_range):
                errors.append(f"{where}: lines L{c.line_start}-L{c.line_end} in {c.path} cite Markdown prose outside executable code chunks")
    return errors


def _validate_references(out: DescriptiveLlmOutput, ctx: _BuiltContext) -> list[str]:
    errors: list[str] = []
    for i, row in enumerate(out.reported_analyses):
        errors += _validate_paper_quotes(f"reported_analyses[{i}].paper_evidence", row.paper_evidence, ctx)
        if not row.found_in_code:
            continue
        errors += _validate_code_citations(f"reported_analyses[{i}].code_evidence", row.code_evidence, ctx)
        for j, dim in enumerate(row.dimensions):
            errors += _validate_paper_quotes(f"reported_analyses[{i}].dimensions[{j}].paper_evidence", dim.paper_evidence, ctx)
            errors += _validate_code_citations(f"reported_analyses[{i}].dimensions[{j}].code_evidence", dim.code_evidence, ctx)
    for i, item in enumerate(out.code_only):
        errors += _validate_code_citations(f"code_only[{i}].code_evidence", item.code_evidence, ctx)
    return errors


class _CodeRedactor:
    """Fast whitespace- and case-insensitive redactor for copied author code lines (>= _REDACT_MIN_CHARS chars)."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = [(line.lower(), line) for line in lines]
        self._compiled: dict[str, re.Pattern[str]] = {}

    def redact(self, text: str) -> str:
        if not self._lines or len(text) < _REDACT_MIN_CHARS:
            return text
        norm_text = " ".join(text.split()).lower()
        out = text
        for low, line in self._lines:
            if low not in norm_text:
                continue
            pat = self._compiled.get(line)
            if pat is None:
                pat = re.compile(r"\s+".join(re.escape(tok) for tok in line.split()), re.IGNORECASE)
                self._compiled[line] = pat
            out = pat.sub("[code not shown]", out)
        return out


def _build_redactor(ctx: _BuiltContext) -> _CodeRedactor:
    """Collect candidate code lines for redaction (skipping markdown prose outside chunks in .Rmd/.qmd)."""
    unique: set[str] = set()
    for entry in ctx.script_index.values():
        if entry.code_chunk_lines is not None:
            source_lines = [entry.lines[ln - 1] for ln in sorted(entry.code_chunk_lines)]
        else:
            source_lines = entry.lines
        for raw_line in source_lines:
            stripped = raw_line.strip()
            if not stripped or _CELL_MARKER_RE.match(stripped):
                continue
            collapsed = " ".join(stripped.split())
            if len(collapsed) >= _REDACT_MIN_CHARS:
                unique.add(collapsed)
    return _CodeRedactor(sorted(unique, key=len, reverse=True))


def _clean_prose(pkg: Package, text: str, redactor: _CodeRedactor | None) -> str:
    # Redact copied author code BEFORE stripping local paths, so lines like setwd("/Users/...") still match.
    cleaned = redactor.redact(text) if redactor is not None else text
    return sanitize_paths(pkg, cleaned)


def _store_paper_quotes(pkg: Package, quotes: list[PaperQuoteLlm], ctx: _BuiltContext, redactor: _CodeRedactor | None) -> list[PaperQuote]:
    out: list[PaperQuote] = []
    for q in quotes:
        if ctx.has_structured_extractions and q.extraction and q.passage:
            target = ctx.sent_passages.get((q.extraction, q.passage), "")
        else:
            target = ctx.sent_paper_text
        verbatim = is_verbatim(q.quote, target)
        # Verbatim quotes are verified against the paper text; non-verbatim quotes are redacted like prose so author code can't leak.
        stored_quote = sanitize_paths(pkg, q.quote) if verbatim else _clean_prose(pkg, q.quote, redactor)
        out.append(
            PaperQuote(
                extraction=q.extraction if ctx.has_structured_extractions else None,
                passage=q.passage if ctx.has_structured_extractions else None,
                quote=stored_quote,
                verbatim=verbatim,
            )
        )
    return out


def _store_code_citations(pkg: Package, citations: list[CodeCitationLlm], ctx: _BuiltContext, *, include_quotes: bool) -> list[CodeCitation]:
    out: list[CodeCitation] = []
    for c in citations:
        entry = ctx.script_index[c.path]
        if entry.line_map is None:
            if entry.code_chunk_lines is not None:
                cited_slice = "\n".join(entry.lines[n - 1] for n in range(c.line_start, c.line_end + 1) if n in entry.code_chunk_lines)
            else:
                cited_slice = "\n".join(entry.lines[c.line_start - 1 : c.line_end])
            cell_idx, line_start, line_end = None, c.line_start, c.line_end
        else:
            # Validated to stay within a single code cell; exclude synthetic # --- cell k --- markers from verbatim matching.
            code_points = [(n, *entry.line_map[n]) for n in range(c.line_start, c.line_end + 1) if entry.line_map[n][1] > 0]
            cited_slice = "\n".join(entry.lines[n - 1] for n, _, _ in code_points)
            cell_idx = code_points[0][1]
            line_start = code_points[0][2]
            line_end = code_points[-1][2]
        out.append(
            CodeCitation(
                path=c.path,
                sha256=entry.sha256,
                line_start=line_start,
                line_end=line_end,
                cell=cell_idx,
                verbatim=is_verbatim(c.quote, cited_slice),
                quote=sanitize_paths(pkg, c.quote) if include_quotes else None,
            )
        )
    return out


# ---------- generate / delete ----------


def generate(
    pkg: Package,
    *,
    instructions: str = "",
    prompt: str | None = None,
    profile: str | None = None,
    model: str | None = None,
    paper_budget: int | None = None,
    code_budget: int | None = None,
) -> tuple[Descriptive, bool, bool]:
    """Run the opt-in Track A descriptive reproducibility check, save descriptive.json, and update report.html if current.

    Returns ``(descriptive, created, in_report)``.
    """
    from . import report

    original_code.require_track(pkg)
    jobs.ensure_idle(pkg)
    before = revision(pkg)
    ctx = build_context(pkg, budgets(paper=paper_budget, code=code_budget))
    prompt_text = _render(ctx.text, instructions=instructions, prompt=prompt)

    with tempfile.TemporaryDirectory(prefix="reprocrowd-descriptive-") as cwd:
        call = llm.run(
            pkg,
            "descriptive",
            prompt_text,
            profile_name=profile,
            template="custom" if prompt is not None else "default",
            instructions=instructions,
            read_files=False,
            schema=LLM_OUTPUT_SCHEMA,
            model=model,
            cwd=Path(cwd),
        )
    try:
        raw = llm.output_json(call)
    except ValueError as e:
        raise llm.output_invalid(call, "json", [str(e)])
    try:
        parsed = DescriptiveLlmOutput.model_validate(raw)
    except ValidationError as e:
        raise llm.output_invalid(call, "schema", pydantic_errors(e))

    ref_errors = _validate_references(parsed, ctx)
    if ref_errors:
        raise llm.output_invalid(call, "references", ref_errors)

    include_quotes = ctx.basis.code_quotes == "included"
    redactor = None if include_quotes else _build_redactor(ctx)
    dim_rank = {d: i for i, d in enumerate(DIMENSION_ORDER)}

    reported: list[ReportedAnalysis] = []
    counts: dict[RowStatus, int] = {"consistent": 0, "differs": 0, "not_found_in_code": 0, "unclear": 0}

    for idx, item in enumerate(parsed.reported_analyses, 1):
        stored_dims: list[DimensionCheck] = []
        if item.found_in_code:
            for d in sorted(item.dimensions, key=lambda x: dim_rank[x.dimension]):
                stored_dims.append(
                    DimensionCheck(
                        dimension=d.dimension,
                        status=d.status,
                        paper_says=_clean_prose(pkg, d.paper_says, redactor),
                        code_does=_clean_prose(pkg, d.code_does, redactor),
                        note=_clean_prose(pkg, d.note, redactor) if d.note else None,
                        paper_evidence=_store_paper_quotes(pkg, d.paper_evidence, ctx, redactor),
                        code_evidence=_store_code_citations(pkg, d.code_evidence, ctx, include_quotes=include_quotes),
                    )
                )
        row_status, differing = derive_row_status(item.found_in_code, stored_dims)
        counts[row_status] += 1
        reported.append(
            ReportedAnalysis(
                id=f"D{idx:02d}",
                title=_clean_prose(pkg, item.title, redactor),
                paper_description=_clean_prose(pkg, item.paper_description, redactor),
                status=row_status,
                differing_dimensions=differing,
                summary=_clean_prose(pkg, item.summary, redactor),
                dimensions=stored_dims,
                paper_evidence=_store_paper_quotes(pkg, item.paper_evidence, ctx, redactor),
                code_evidence=_store_code_citations(pkg, item.code_evidence, ctx, include_quotes=include_quotes) if item.found_in_code else [],
            )
        )

    code_only: list[CodeOnlyItem] = [
        CodeOnlyItem(
            id=f"C{idx:02d}",
            title=_clean_prose(pkg, item.title, redactor),
            kind=item.kind,
            dimension=item.dimension,
            description=_clean_prose(pkg, item.description, redactor),
            code_evidence=_store_code_citations(pkg, item.code_evidence, ctx, include_quotes=include_quotes),
        )
        for idx, item in enumerate(parsed.code_only, 1)
    ]

    desc = Descriptive(
        advisory_notice=ADVISORY_NOTICE,
        policy=ctx.basis.policy,
        basis=ctx.basis,
        provenance=DescriptiveProvenance(
            llm_call_id=call.id,
            profile=call.profile,
            model=call.model,
            model_used=call.model_used,
            effort=call.effort,
            vetting=call.vetting,
            template=call.template,
            instructions=instructions,
            generated_at=now(),
            duration_ms=call.duration_ms,
            context_sha256=context_digest(ctx.text),
        ),
        coverage=ctx.coverage,
        summary=_clean_prose(pkg, parsed.summary, redactor),
        counts=counts,
        reported_analyses=reported,
        code_only=code_only,
    )

    in_report = False
    with pkg.locked():
        jobs.ensure_idle(pkg)
        if revision(pkg) != before:
            raise conflict("descriptive_changed", "the descriptive check was removed or replaced while this one was being generated; nothing was saved")
        live_basis = basis(pkg, ctx.coverage.budgets or budgets())
        if not same_basis(ctx.basis, live_basis):
            raise conflict("report_stale", "the paper, author scripts, or source licence changed while the descriptive check was running; try again")
        m_now = pkg.load()
        created = m_now.get(RESOURCE) is None
        can_render_report = False
        if m_now.get("report"):
            try:
                report.recorded(pkg)
                can_render_report = True
            except ApiError:
                can_render_report = False

        schema_copy = f"schemas/{SCHEMA}.schema.json"
        tracked = [FILE, schema_copy] + ([report.REPORT] if pkg.path(report.REPORT).is_file() else [])
        with atomic_package_update(pkg, tracked):
            if can_render_report:
                with pkg.edit() as m:  # first descriptive.json so the report's file summary shows its hash
                    pkg.write_json(m, RESOURCE, FILE, desc, schema=SCHEMA, meta=OtherMeta(kind="report", added_at=now()))
                html = report.render_html(pkg, descriptive_check=desc)
                with pkg.edit() as m:
                    report._put_report(pkg, m, html)
                    m.reprocrowd.descriptive_revision += 1
                in_report = True
            else:
                with pkg.edit() as m:
                    pkg.write_json(m, RESOURCE, FILE, desc, schema=SCHEMA, meta=OtherMeta(kind="report", added_at=now()))
                    rep_path = pkg.path(report.REPORT)
                    if m.get("report") and rep_path.is_file() and report.shown_descriptive(html := rep_path.read_text(encoding="utf-8")) is not None:
                        report._put_report(
                            pkg,
                            m,
                            report.strip_block(html, "descriptive", "A newer descriptive reproducibility check was generated; regenerate the report to include it."),
                        )
                    m.reprocrowd.descriptive_revision += 1
    from . import papers

    papers.update_other(pkg)  # the recreation's report shows this check's badge
    return desc, created, in_report


def delete(pkg: Package) -> None:
    """Remove descriptive.json (opt back out) and strip its section from report.html."""
    original_code.require_track(pkg)
    delete_opt_in(
        pkg,
        resource=RESOURCE,
        file=FILE,
        block="descriptive",
        revision_attr="descriptive_revision",
        withdrawn_reason="The descriptive reproducibility check was removed.",
    )
    from . import papers

    papers.update_other(pkg)
