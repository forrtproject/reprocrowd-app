"""The fail-closed verdict on an original-code package (verdict.json, policy ``reprocrowd-verdict/4``).

Independent of the exploratory comparison: it compares again, strictly (reported rounding, nothing partial), and takes everything
else from the backend's own records of the latest run. ``decide_claim`` and ``decide_package`` hold the two decision tables as
pure functions; ``evaluate`` gathers the facts they decide on. Whatever can't be established counts against a claim: a claim is
verified only if nothing stands in the way.
"""
from __future__ import annotations

import hashlib
import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, get_args

from . import attestations, evidence, extractor, original_code, repairs, versions
from .compare import (LABEL_NOTE, SIGN_NOTE, _PERCENT, _as_percent, align_table, coarse_outcome, compare, not_produced_text, nothing_compared,
                      comparison_number, table_notes, target_exponent, cell_differences, unbracket, unchecked_text, undecided, unit_ambiguous)
from .curation import canonical_sha256, load_frozen, target_set_sha256
from .errors import ApiError, conflict
from .extractions import Passages
from .inputs import guess_role
from .numbers import has_decimals, parse_printed, reproduced_decimal, rounded_both, unit_limits
from .package import Package
from .run import RESULTS
from .schemas.common import now
from .schemas.comparison import CURRENT_POLICY, CompareRow, CompareSettings, units_text
from .schemas.curation import Target
from .schemas.evidence import ExecutionEvidence
from .schemas.exports import OutputResult, ReproducedOutput, ResultsSchema
from .schemas.jobs import EntrypointRunRecord, Job, RunResult
from .schemas.original_code import (Blocker, BlockerCode, ClaimStatus, ClaimVerdict, DerivedValueSelector,
                                    Judgement, FigureAttestation, MatchBasis, OriginalCodeSpec, PackageStatus, PackageVerdict,
                                    TableCellsSelector, TableSource, VerdictBasis, console_artifacts, operand_artifacts)
from .validation import Issue, ValidationReport, validate_package

FILE = "verdict.json"
RESOURCE = "verdict"
#: Resources the report step writes itself: out of date or damaged copies don't invalidate what they are computed from.
GENERATED = {"report", "comparison", RESOURCE, "execution-evidence", "evidence-log", "interpretation", "descriptive",
             "other-track"}
STATUSES: tuple[ClaimStatus, ...] = get_args(ClaimStatus)
STATUS_LABEL: dict[str, str] = {
    "verified": "✓ reproduced", "verified_within_rounding": "✓ within rounding", "different_specification": "≠ different specification",
    "unverifiable_blocked": "∅ not checked", "failed_verification": "✗ did not reproduce"}
PACKAGE_LABEL: dict[str, str] = {
    "reproduced_original": "Reproduced (unmodified author code)", "reproduced_with_technical_adaptations": "Reproduced (technical adaptations only)",
    "reproduced_with_translation": "Reproduced (translation of the authors' code)",
    "reproduced_with_approved_changes": "Reproduced (with changes that may affect results)",
    "reproduced_with_translation_and_approved_changes": "Reproduced (translation and changes that may affect results)",
    "partial_reproduction": "Partially reproduced", "blocked": "Blocked", "failed_reproduction": "Did not reproduce", "inconclusive": "Inconclusive",
    "stale_or_invalid": "Stale or invalid"}
#: Blockers a person declares because the code can't show it; the others follow from the inputs and the run.
DECLARABLE = {"private_data", "license_restricted", "missing_input", "inaccessible_output", "not_computed_by_code"}
#: A rounding match counts as a match everywhere else, but never verifies the original code (docs/contracts.md).
_STRICT = CompareSettings(rounding="reported", rounding_match=False, partial_units=0)
#: Reader-facing names of a claim's provenance (ProvenanceClass). An approved change records a change to the code, not an error by its authors.
PROVENANCE_LABEL: dict[str, str] = {
    "unmodified_author_code": "unmodified author code", "technical_adaptation": "technical adaptation",
    "approved_change": "change that may affect results", "translated": "translation",
    "translated_with_approved_change": "translation with a change that may affect results", "reconstructed": "reconstructed",
    "code_correction": "change that may affect results"}  # as runs recorded a change before reprocrowd-verdict/2
_VALID_PROVENANCE = {"unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change"}
#: Approved by a person and disclosed, but not the authors' code as they wrote it: a translation, an output-changing change, or both.
_TRANSLATED = {"translated", "translated_with_approved_change"}
_CHANGED = {"approved_change", "translated_with_approved_change"}
#: Patch categories that change the statistical specification itself rather than fixing portability/dependencies.
_SPEC_CHANGING_PATCHES = {"estimator_change", "data_filter_change"}


# ---------- one claim ----------


@dataclass(frozen=True)
class ClaimFacts:
    """What decides one claim. ``blocker`` and ``unverified``: (code, explanation)."""

    invalid: str | None = None
    blocker: tuple[str, str] | None = None
    unverified: tuple[str, str] | None = None
    provenance: str | None = "unmodified_author_code"
    spec_changing_patch: bool = False
    different: str | None = None
    figure: str | None = None  # figure targets: pending, match, mismatch
    row: str | None = "match"  # the strict comparison's status; tables: without missing cells
    basis: MatchBasis | None = "exact"
    unclear_direction: bool = False


@dataclass(frozen=True)
class Decision:
    status: ClaimStatus
    tier: int
    reason: str
    code: str | None = None
    basis: MatchBasis | None = None


def decide_claim(f: ClaimFacts) -> Decision:
    """The eight tiers, in order; every claim stops at the first that applies."""
    def blocked(tier: int, code: str, detail: str) -> Decision:
        return Decision("unverifiable_blocked", tier, f"{code}: {detail}", code)

    if f.invalid:
        return blocked(1, "stale_or_invalid", f.invalid)
    if f.blocker:
        return blocked(2, *f.blocker)
    if f.unverified:
        return blocked(3, *f.unverified)
    if f.row in (None, "missing", "unparsable"):
        return blocked(3, f.row or "missing", "The output holds no comparable value.")
    if f.spec_changing_patch:
        return Decision("different_specification", 4, "A patch upstream of this value changes the estimator or data filter.")
    if f.different:
        return Decision("different_specification", 5, f"Computed differently from the paper: {f.different}")
    if f.provenance not in _VALID_PROVENANCE:
        return blocked(3, "provenance_unknown", "The run records no usable provenance.")
    if f.row == "figure":
        if f.figure == "mismatch":
            return Decision("failed_verification", 7, "Did not reproduce in this environment.")
        if f.figure == "match":
            return Decision("verified", 8, "A reviewer attested that the reproduced figure matches.", basis="figure_attested")
        return blocked(6, "figure_pending_visual", "Awaiting a visual comparison with the original figure.")
    if f.row in ("deviation", "partial", "rounding_match"):  # neither a rounding match nor a partial result verifies
        if f.unclear_direction:
            return Decision("unverifiable_blocked", 6, "Same size, opposite sign. The paper doesn't state the direction, "
                            "so check how the contrast is coded.", "contrast_direction_unclear")
        return Decision("failed_verification", 7, "Did not reproduce in this environment.")
    if f.row == "match" and f.basis in ("rounded", "tie"):
        return Decision("verified_within_rounding", 8, "Equal at the printed precision.", basis=f.basis)
    if f.row == "match" and f.basis == "categorical_predicate":
        return Decision("verified", 8, "The code's output gives the reported finding.", basis=f.basis)
    if f.row == "match" and f.basis == "categorical_exact":
        return Decision("verified", 8, "Text matches ignoring case and extra whitespace.", basis=f.basis)
    if f.row == "match" and f.basis in ("exact", "bound_satisfied"):
        return Decision("verified", 8, "The stated bound is satisfied." if f.basis == "bound_satisfied" else "Equal to the printed value.", basis=f.basis)
    return blocked(3, "unverified_extraction", "The comparison has no usable basis.")


def changing_patch_ids(applied: list[dict[str, Any]]) -> set[str]:
    """The approved patches of a run that may change its output (any not recorded as mechanical)."""
    return {p["id"] for p in applied if p.get("output_changing") is not False}


def claim_provenance(rec: EntrypointRunRecord, output_changing_patch_ids: set[str]) -> str | None:
    """A claim's provenance (ProvenanceClass) from its entrypoint's run record, keeping both facts of a translation that also rests
    on an approved output-changing patch. Runs recorded before ``reprocrowd-verdict/2`` named a change
    ``code_correction`` and let a translation hide it; the run's applied patches still show it."""
    if rec.provenance is None:
        return None
    changed = rec.provenance in ("code_correction", *_CHANGED) or any(p in output_changing_patch_ids for p in rec.applied_patch_ids)
    if rec.provenance in _TRANSLATED:
        return "translated_with_approved_change" if changed else "translated"
    if changed:
        return "approved_change"
    return rec.provenance


# ---------- the package ----------


@dataclass(frozen=True)
class PackageFacts:
    """What decides the package. ``blocked`` counts the claims stopped by a blocker (tier 2)."""

    problem: str | None = None
    no_code: str | None = None  # why nothing can be run, if no entrypoint is enabled and there was no run
    total: int = 0
    verified: int = 0
    rounded: int = 0
    different: int = 0
    unverifiable: int = 0
    failed: int = 0
    blocked: int = 0
    has_run: bool = True
    compat: bool = False  # a verified claim rests on a compatibility patch
    translated: bool = False  # a verified claim rests on a translation
    changed: bool = False  # a verified claim rests on an approved patch that may change the output
    incomplete: str | None = None
    script_failures: str | None = None
    script_error: str | None = None


def _failure_count(failed: int, required: int) -> str:
    return f"{failed} of {required} required script{'s' if required != 1 else ''} failed"


def decide_package(f: PackageFacts) -> tuple[PackageStatus, str]:
    """The package's status and why; the first rule that applies. Total: anything not covered is inconclusive."""
    if f.problem:
        return "stale_or_invalid", f.problem
    if f.no_code:
        return "blocked", f.no_code
    if f.has_run and f.incomplete:
        return "inconclusive", f.incomplete
    failures = f" {f.script_failures}." if f.script_failures else ""
    detail = failures + (f" {f.script_error}" if f.script_error else "")
    if f.total > 0 and f.blocked == f.total:
        return "blocked", "Every reported result is blocked." + detail
    if not f.total:
        return "inconclusive", "There are no reported results to check."
    if not f.has_run:
        return "inconclusive", "The authors' code has not been run."
    ok = f.verified + f.rounded
    if not ok and not f.failed:
        return "inconclusive", "No result could be compared." + detail
    if f.failed > ok:
        return "failed_reproduction", "Fewer than half of the checked results reproduced." + failures
    if f.failed:
        return "partial_reproduction", "At least half of the checked results reproduced." + failures
    if f.script_failures:
        return "partial_reproduction", f"All checked results reproduced, but {f.script_failures}."
    reason = "All checked results reproduced."
    if f.translated and f.changed:
        return "reproduced_with_translation_and_approved_changes", reason
    if f.translated:
        return "reproduced_with_translation", reason
    if f.changed:
        return "reproduced_with_approved_changes", reason
    return ("reproduced_with_technical_adaptations" if f.compat else "reproduced_original"), reason


def headline(v: PackageVerdict) -> str:
    k = v.counts
    ok = k["verified"] + k["verified_within_rounding"]
    failed = k["failed_verification"]
    parts = [PACKAGE_LABEL[v.package_status], v.judged_by, f"{ok} of {ok + failed} checked results reproduced",
             f"{failed} did not reproduce", f"{v.total_targets - ok - failed} not checked"]
    if k["different_specification"]:
        parts[-1] += f" (including {k['different_specification']} computed differently)"
    if v.failed_required_scripts:
        parts.append(_failure_count(v.failed_required_scripts, v.required_scripts))
    if v.confined is False:
        parts.append("No OS sandbox")
    return " · ".join(p for p in parts if p)


# ---------- match basis ----------


def _is_bound(value: Any) -> bool:
    """The output gives a bound or an approximation ('<.001') where a value is needed."""
    try:
        return isinstance(value, str) and parse_printed(value).comparator not in (None, "=")
    except ValueError:
        return False


def numeric_basis(printed, value, comparator: str, exponent: int) -> MatchBasis:
    """How a matching number matches."""
    if comparator in ("<", "<=", ">", ">="):
        return "bound_satisfied"
    if value == printed:
        return "exact"
    down, up = rounded_both(value, exponent)
    return "rounded" if down == up else "tie"


def number_basis(t: Target, out: OutputResult) -> MatchBasis:
    """As compare.compare_target reads the two numbers. An output that agrees only at the precision it prints (``coarse_outcome``)
    matches within rounding, never exactly."""
    printed = parse_printed(t.printed if t.printed is not None else repr(t.expected))
    exponent = target_exponent(t)
    if (outcome := coarse_outcome(t, out, exponent)) and outcome[0] == "within_rounding":
        return "rounded"
    if _is_bound(out.value):  # Called only for a match, so the bound implies the paper's.
        return "bound_satisfied"
    value = reproduced_decimal(out.value)
    if (t.unit or "").strip().lower() in _PERCENT and out.unit == "proportion":
        value = _as_percent(value)
    return numeric_basis(printed.value, value, t.comparator or "=", exponent)


def _close(t: Target) -> int:
    """How many units off the exploratory comparison would still count as a rounding match or partial by default."""
    printed = parse_printed(t.printed if t.printed is not None else repr(t.expected))
    return max(unit_limits(printed.value, target_exponent(t), has_decimals(printed.token), CompareSettings().partial_units))


NOTHING_COMPARED = "The mapping leaves out every printed number, so none was compared."


def table_facts(t: Target, out: OutputResult, layout: TableCellsSelector | None = None) -> tuple[str | None, str, MatchBasis | None, bool]:
    """(why cells are missing, row status, basis, whether a bound is satisfied), from the raw cells in the comparison's alignment."""
    exp, rep = t.expected, out.table or []
    (cells, _, _), row_off, col_off = align_table(exp, rep, _STRICT, layout)
    numeric: list[MatchBasis] = []
    texts = 0
    missing = wrong = False
    for i, row in enumerate(cells):
        for j, cell in enumerate(row):
            if cell.status in {"not_produced", "not_checked"}:  # declared in the mapping and disclosed separately
                continue
            missing |= cell.status in ("missing", "unparsable")
            wrong |= cell.status in ("deviation", "partial", "rounding_match") and cell.reason != LABEL_NOTE
            if cell.parts:
                if cell.status == "match":
                    numeric.extend(numeric_basis(parse_printed(p.printed).value, parse_printed(p.reproduced).value,
                                                 p.comparator or "=", p.quantum) for p in cell.parts)
                continue
            if cell.printed is None:
                if not layout or (i >= row_off and j >= col_off and not layout.empty_slot(i - row_off, j - col_off)):
                    texts += bool(str(exp[i][j]).strip())
                continue
            if cell.status in ("missing", "unparsable"):
                continue
            raw = unbracket(rep[i - row_off][j - col_off])
            if cell.status == "match":
                if _is_bound(raw):
                    numeric.append("bound_satisfied")
                    continue
                p = parse_printed(cell.printed, cell.comparator)
                value = reproduced_decimal(raw)
                if layout and (address := layout.address(i - row_off, j - col_off)) and address.reversed_contrast:
                    value = value.copy_negate()
                numeric.append(numeric_basis(p.value, value, p.comparator or "=", cell.quantum))
    bound = "bound_satisfied" in numeric
    if nothing_compared(cells):
        return NOTHING_COMPARED, "missing", None, False
    if missing or not (numeric or texts or wrong):
        return "Cells of the table are missing or can't be read as values.", "missing", None, False
    if wrong:
        return None, "deviation", None, False
    basis: MatchBasis = next((b for b in ("tie", "rounded", "exact", "bound_satisfied") if b in numeric), "categorical_exact")
    return None, "match", basis, bound


# ---------- the recorded run ----------


def public_text(pkg: Package, text: str | None) -> str:
    """An error text without this machine's folders: it ends up in published files."""
    out = text or ""
    for path in (pkg.root, Path(tempfile.gettempdir()), Path.home()):
        for form in {str(path), str(path.resolve())}:
            out = out.replace(form, "…")
    return " ".join(out.split())[:500]


def checked_attempt(pkg: Package, job: Job) -> tuple[dict[str, Any], list[dict], list[OutputResult]]:
    """The run record and published outputs, checked against the job, extraction and artifact bytes."""
    result = job.result
    if not isinstance(result, RunResult) or not result.attempt_file or not result.extraction_file:
        raise ValueError("no attempt is recorded")
    base = f"jobs/{job.id}"
    if (result.attempt_file, result.extraction_file) != (f"{base}/attempt.json", f"{base}/extraction.json"):
        raise ValueError("the attempt record is not the run's own")
    attempt = pkg.read_json(result.attempt_file)
    if attempt.get("job_id") != job.id:
        raise ValueError("the attempt record belongs to another job")
    runs = attempt["runs"]
    if result.runs not in (1, 2) or job.request["runs"] != result.runs or len(runs) > result.runs or (
            job.status == "succeeded" and len(runs) != result.runs):
        raise ValueError("the repeat count disagrees with the job")
    if (attempt["status"], attempt["exit_code"], attempt["applied_patches"]) != (job.status, job.exit_code, result.applied_patches):
        raise ValueError("the attempt and job disagree about completion or repairs")
    if attempt.get("staged_sha256", {}) != result.staged_sha256:
        raise ValueError("the attempt and job disagree about the staged files")
    isolation = result.isolation.model_dump(mode="json", exclude_none=True) if result.isolation else None
    if attempt["isolation"] != isolation or (isolation and isolation.get("confined") and any(
            not (r["isolation"] or {}).get("confined") for r in runs)):
        raise ValueError("the attempt and job disagree about isolation")
    for number, repeat in enumerate(runs, 1):
        path = f"{base}/extraction_run{number}.json"
        entries = repeat["extractions"]
        if repeat["run"] != number or repeat["extraction_file"] != path or len({x["target_id"] for x in entries}) != len(entries):
            raise ValueError(f"run {number} or its target IDs are inconsistent")
        if pkg.read_json(path) != {"run": number, "entries": entries, "entrypoints_sha256": canonical_sha256(repeat["entrypoints"])}:
            raise ValueError(f"the extraction record differs from run {number}")
        _check_artifacts(pkg, base, repeat)
    # Older jobs compared every figure byte, including document timestamps.
    artifacts = pkg.path(f"{base}/artifacts") if job.request.get("ignore_pdf_dates") is True else None
    det = original_code.claim_determinism([r["extractions"] for r in runs], result.runs, artifacts)
    if det != result.claim_determinism or attempt["claim_determinism"] != (det.model_dump(mode="json", exclude_none=True) if det else None):
        raise ValueError("the reported repeat check differs from the recorded extractions")
    entries = original_code.comparison_entries([r["extractions"] for r in runs], result.entrypoints)
    if (runs[-1]["entrypoints"] if runs else []) != [e.model_dump(mode="json", exclude_none=True) for e in result.entrypoints]:
        raise ValueError("the latest attempt and job disagree about the entrypoints")
    if pkg.read_json(result.extraction_file) != {"run": len(runs), "entries": entries}:
        raise ValueError("the extraction record differs from the latest attempt")
    if attempt["results_sha256"] != result.results_sha256 or attempt["snapshot"] != result.snapshot:
        raise ValueError("the attempt and job disagree about the inputs or results")
    return attempt, entries, _check_outputs(pkg, entries)


def _check_copies(pkg: Package, spec: OriginalCodeSpec, attempt: dict[str, Any]) -> None:
    """Reconstruct the initial workspace, including the composed approved edits and enabled translations."""
    patched = repairs.apply_approved(pkg)
    staged = set(original_code.staging_map(pkg, spec)) | set(original_code.ported_paths(spec, enabled_only=True))
    hashes = {"sha256:" + hashlib.sha256(patched[p]).hexdigest() if p in patched else attempt["snapshot"][p] for p in staged}
    mappings = {m.target_id: m for m in spec.mappings}
    for run in attempt["runs"]:
        for x in run["extractions"]:
            m = mappings[x["target_id"]]
            if (x["entrypoint"], x["artifact_relpath"], x["mapping_fingerprint"]) != (
                    m.entrypoint, m.artifact_relpath, original_code.mapping_fingerprint(m)):
                raise ValueError(f"the extraction of {m.target_id} disagrees with its mapping")
            sources = operand_artifacts(m)
            if x["ok"] and set(x.get("operand_artifacts") or {}) != set(sources):
                raise ValueError(f"the extraction of {m.target_id} doesn't record every table its cells read "
                                 "and every log its console operands read")
            copied = x["artifact_sha256"] in hashes or any(d in hashes for d in (x.get("operand_artifacts") or {}).values())
            if x["ok"] and x["copied_from_workspace"] is not copied:
                raise ValueError(f"the recorded copy status of {x['target_id']} disagrees with the staged files")


def _check_ports(pkg: Package, spec: OriginalCodeSpec) -> None:
    """Every enabled translation is still approved and matches its approved file hashes."""
    for e in spec.entrypoints:
        if e.enabled and e.ported_from and (problem := original_code.port_problem(pkg, e)):
            raise ValueError(problem[1])


def _check_artifacts(pkg: Package, base: str, repeat: dict[str, Any]) -> None:
    recorded = {e["id"]: e for e in repeat["entrypoints"]}
    if len(recorded) != len(repeat["entrypoints"]):
        raise ValueError("duplicate entrypoints in a repeat")
    hashes = {}
    for x in repeat["extractions"]:
        if type(x["ok"]) is not bool or not {"raw_token", "artifact_sha256", "copied_from_workspace", "error_code"} <= x.keys():
            raise ValueError("incomplete extraction record")
        if not x["ok"]:
            continue
        step, path = x["entrypoint"], x["artifact_relpath"]
        rel = f"{base}/artifacts/run{repeat['run']}/{step}/{path}"
        if rel not in hashes:  # several targets may come from the same table
            hashes[rel] = evidence.digest(pkg, rel)
        digest = hashes[rel]
        if (not digest or digest != x["artifact_sha256"] or recorded[step]["status"] != "succeeded"
                or digest != recorded[step]["artifacts"].get(path)):
            raise ValueError(f"the recorded output file of {x['target_id']} is missing or changed")
        if x["figure_sha256"] is not None and (x["figure_sha256"] != digest or x["figure_source_relpath"] != path):
            raise ValueError(f"the figure of {x['target_id']} differs from the extracted artifact")
        for source, recorded_digest in (x.get("operand_artifacts") or {}).items():
            rel = f"{base}/artifacts/run{repeat['run']}/{step}/{source}"
            if rel not in hashes:
                hashes[rel] = evidence.digest(pkg, rel)
            if not hashes[rel] or hashes[rel] != recorded_digest or hashes[rel] != recorded[step]["artifacts"].get(source):
                raise ValueError(f"a recorded source of {x['target_id']} is missing or changed")


def _check_outputs(pkg: Package, entries: list[dict[str, Any]]) -> list[OutputResult]:
    """The published results are exactly the selected extractions from the checked repeats."""
    rows = [x for x in entries if x["ok"]]
    if not pkg.path(RESULTS).is_file():
        return []
    outputs = ReproducedOutput.model_validate(pkg.read_json(RESULTS)).results
    if [o.id for o in outputs] != [x["target_id"] for x in rows]:
        raise ValueError(f"{RESULTS} doesn't hold the run's extractions")
    for o, x in zip(outputs, rows):
        want = OutputResult(id=x["target_id"], value=x["value"], table=x["table"], interval=x.get("interval"), file=o.file, unit=x["unit"],
                            step=x["entrypoint"])
        if o != want or (o.file is None) != (x["figure_sha256"] is None):
            raise ValueError(f"{RESULTS}: {o.id} is not the extracted value")
        if o.file is not None:
            p = PurePosixPath(o.file)
            if str(p.parent) != "outputs/figures" or p.stem != o.id or evidence.digest(pkg, o.file) != x["figure_sha256"]:
                raise ValueError(f"the reproduced figure of {o.id} is missing or changed since the run")
    return outputs


# ---------- gathering the facts ----------


def basis(pkg: Package) -> VerdictBasis:
    try:
        frozen = load_frozen(pkg)
    except ValueError:
        frozen = None
    run = evidence.latest_run(pkg)
    return VerdictBasis(compare_policy=CURRENT_POLICY, results_schema_sha256=evidence.digest(pkg, "results_schema.json"),
                        target_set_sha256=target_set_sha256(frozen.results) if frozen else None,
                        original_code_sha256=evidence.digest(pkg, original_code.FILE), attempt_job_id=run.id if run else None,
                        results_sha256=evidence.digest(pkg, RESULTS), attestations_sha256=evidence.digest(pkg, attestations.FILE), created_at=now())


def same_basis(a: VerdictBasis, b: VerdictBasis) -> bool:
    return a.model_dump(exclude={"created_at"}) == b.model_dump(exclude={"created_at"})


def _validation_problem(pkg: Package, validation: ValidationReport | None = None) -> str | None:
    def counts(e: Issue) -> bool:
        return e.stage == "manifest" or (e.stage in ("frictionless", "jsonschema", "model", "semantic") and e.resource not in GENERATED)

    report = validation if validation is not None else validate_package(pkg)
    errors = [e for e in report.errors if counts(e)]
    if not errors:
        return None
    e = errors[0]
    return f"The package doesn't validate ({e.stage}{', ' + e.resource if e.resource else ''}: {public_text(pkg, e.message)})."


def _run_problem(ev, run: Job) -> str | None:
    if run.status == "running":
        return "A run is in progress."
    if ev.stale is None:
        return f"The latest run can't be used: {ev.stale_reason}."
    if ev.stale or ev.added_since_run:
        return f"Changed since the run: {', '.join([*ev.stale, *ev.added_since_run])}."
    if ev.results_match_run is False:
        return f"{RESULTS} differs from the one the run wrote."
    return None


def _code_blockers(pkg: Package, spec: OriginalCodeSpec | None) -> tuple[bool, list[Blocker]]:
    """A missing native runner alone says nothing about whether the code can be translated."""
    inputs = original_code.used_inputs(pkg.load())
    if spec and any(b.code in ("no_author_code", "unsupported_language") for b in spec.blockers):
        return False, []
    if any(not r.path.lower().endswith(".spv") and ("code" in (guess_role(r.path), r.reprocrowd.role)) for r in inputs):
        return True, []
    return False, [Blocker(code="no_author_code", origin="backend", detail="The inputs hold no author code.")]


def _run_blockers(pkg: Package, spec: OriginalCodeSpec, records: dict[str, EntrypointRunRecord], recovered: set[str]) -> list[Blocker]:
    out = []
    for e in spec.entrypoints:
        rec = records.get(e.id)
        if rec is None or rec.status == "succeeded":
            continue
        code = rec.blocker_code if rec.blocker_code in get_args(BlockerCode) else "entrypoint_failed"
        affected = {x.target_id for x in spec.mappings if x.entrypoint == e.id} | set(e.produces_targets)
        if affected and affected <= recovered:
            continue
        out.append(Blocker(code=code, origin="backend", entrypoint=e.id, target_ids=sorted(affected - recovered), detail=public_text(pkg, rec.error) or f"{e.id}: {rec.status}"))
    return out


def _declared_covers(b: Blocker, target: str, entrypoints: set[str]) -> bool:
    if b.target_ids or b.entrypoint:
        return target in b.target_ids or (b.entrypoint in entrypoints and not b.target_ids)
    return True


def _upstream(spec: OriginalCodeSpec, entrypoints: set[str]) -> set[str]:
    by_id = {e.id: e for e in spec.entrypoints}
    seen, stack = set(), list(entrypoints)
    while stack:
        if (e := stack.pop()) not in seen and e in by_id:
            seen.add(e)
            stack += by_id[e].depends_on
    return seen


@dataclass
class _Context:
    pkg: Package
    passages: Passages
    spec: OriginalCodeSpec | None
    frozen_sha: str | None
    run: Job | None
    no_code: tuple[str, str] | None
    records: dict[str, EntrypointRunRecord]
    extractions: dict[str, dict[str, Any]]
    rows: dict[str, CompareRow]
    outputs: dict[str, OutputResult]
    attested: list[FigureAttestation]
    spec_changing_patch_ids: set[str]
    output_changing_patch_ids: set[str]
    table_layouts: dict[str, TableCellsSelector]
    recovered: dict[str, EntrypointRunRecord]
    ai_translations: set[str]
    ai_changes: set[str]

    def record(self, target: str, step: str) -> EntrypointRunRecord | None:
        return self.recovered.get(target) or self.records.get(step)


def _blocker_for(c: _Context, t: Target, entrypoints: set[str]) -> tuple[tuple[str, str], bool] | None:
    """The tier-2 blocker that covers the claim, and whether a person declared it (not the backend's finding about the code or
    the run, whatever its code)."""
    if c.no_code:
        return c.no_code, False
    if c.run is not None and c.spec is not None:
        check = sorted(entrypoints)
        if not check:
            enabled = [e.id for e in c.spec.entrypoints if e.enabled]
            if enabled and not any(c.records.get(e) and c.records[e].status == "succeeded" for e in enabled):
                check = sorted(enabled)
        for e in check:
            rec, ep = c.record(t.id, e), next((x for x in c.spec.entrypoints if x.id == e), None)
            if ep is None or not ep.enabled:
                continue
            if rec is None or rec.status != "succeeded":
                code = rec.blocker_code if rec and rec.blocker_code in get_args(BlockerCode) else "entrypoint_failed"
                reason = f"{e} ({ep.path}) {'did not run' if rec is None else rec.status}."
                if rec and rec.error:
                    reason += f" {public_text(c.pkg, rec.error)}"
                return (code, reason), False
    for b in c.spec.blockers if c.spec else []:
        if b.code in DECLARABLE and _declared_covers(b, t.id, _upstream(c.spec, entrypoints)):
            return (b.code, f"Declared: {b.detail}"), True
    return None


def _unverified(c: _Context, t: Target) -> tuple[tuple[str, str] | None, bool]:
    """Why the claim stops at tier 3, and whether its mapping decided the claim."""
    m = next((x for x in c.spec.mappings if x.target_id == t.id), None) if c.spec else None
    if c.spec is None:
        return ("not_configured", "The authors' code is not configured."), False
    if m is None:
        return ("no_mapping", "No extraction mapping says where this result is."), False
    if c.run is None:
        return ("not_run", "The authors' code has not been run."), False
    x = c.extractions.get(t.id)
    if x is None:
        return ("artifact_missing", "The run extracted nothing for this target."), False
    if not x["ok"]:
        if x["error_code"] == "insufficient_precision":
            return ("insufficient_precision", "A console value is printed to too few decimals to decide a condition of the predicate."), False
        if x["error_code"] == "unresolved_outcome":
            return ("unresolved_outcome", "The output doesn't single out one of the claim's answers: the conditions of none, or of "
                    "several, of the mapping's outcomes hold."), False
        # only the code: the detail, kept with the run, can quote the output
        if x["error_code"] == "artifact_missing" and not x.get("artifact_sha256"):  # the mapped file itself, not a log it also reads
            return ("artifact_missing", f"The run did not produce {m.artifact_relpath}, the file the mapping reads (from {m.entrypoint})."), False
        if x["error_code"] == "artifact_missing":
            return ("artifact_missing", f"The run did not produce a file the mapping also reads: {public_text(c.pkg, x.get('error_detail'))}"), False
        return (x["error_code"] or "unverified_extraction", "The extraction failed; the run's extraction record says why."), False
    if x["copied_from_workspace"]:
        return ("copied_from_workspace", "The file is identical to one shipped with the code, so the run didn't compute it."), False
    fingerprint = original_code.mapping_fingerprint(m)
    if not (m.mapping_fingerprint == x["mapping_fingerprint"] == fingerprint) or m.target_freeze_sha256 != c.frozen_sha:
        return ("unverified_extraction", "The mapping is not the one the run used for these targets."), False
    return _unverified_value(c, t), True


def _unverified_value(c: _Context, t: Target) -> tuple[str, str] | None:
    """Why the mapping's value can't be compared (tier 3), if it can't."""
    row, out = c.rows.get(t.id), c.outputs.get(t.id)
    if t.type == "table" and row is not None and out is not None and row.status == "missing" and row.cells and nothing_compared(row.cells):
        return "missing", NOTHING_COMPARED
    if row is None or out is None or row.status == "missing":
        return "missing", "The output holds no value."
    if t.type == "number" and _is_bound(out.value) and row.status != "match":
        return "bound_in_output", "The output bound or approximation cannot establish the reported result."
    if t.type == "number" and unit_ambiguous(t, out):
        return "unparsable", row.note or "The output can't be compared."
    if t.type == "number" and (problem := undecided(t, out, target_exponent(t))):
        return "insufficient_precision", problem
    if row.status == "unparsable" and t.type != "table":
        return "unparsable", row.note or "The output can't be compared."
    return None


def _ai_translations(spec: OriginalCodeSpec) -> set[str]:
    """Mirror the runner's dependencies, including earlier steps when none are specified."""
    affected: set[str] = set()
    for e in original_code.execution_order(spec):
        if e.port_approved_by == repairs.AI_ATTESTER or (affected.intersection(e.depends_on) if e.depends_on else affected):
            affected.add(e.id)
    return affected


def _claim(c: _Context, t: Target, invalid: str | None) -> tuple[ClaimVerdict, Decision, Blocker | None]:
    """The decision and any AI suggestion it used."""
    base: dict[str, Any] = {"target_id": t.id, "external_id": t.external_id, "type": t.type}
    if invalid:
        d = decide_claim(ClaimFacts(invalid=invalid))
        return ClaimVerdict(**base, status=d.status, reason=d.reason, blocker_code=d.code), d, None
    m = next((x for x in c.spec.mappings if x.target_id == t.id), None) if c.spec else None
    entrypoints = {m.entrypoint} if m else {e.id for e in c.spec.entrypoints if t.id in e.produces_targets} if c.spec else set()
    x, row, out = c.extractions.get(t.id), c.rows.get(t.id), c.outputs.get(t.id)
    rec = c.record(t.id, m.entrypoint) if m else None
    provenance = claim_provenance(rec, c.output_changing_patch_ids) if rec and rec.status == "succeeded" else None
    spec_changing = bool(rec and any(pid in c.spec_changing_patch_ids for pid in rec.applied_patch_ids))
    found_blocker, suggested = _blocker_for(c, t, entrypoints), None
    blocker, declared = found_blocker or (None, False)
    # a suggestion never overrides a mapping: it could hide a claim the mapping shows failing
    if blocker is None and m is None and (suggested := _suggestion(c, t, entrypoints, declarable=True)):
        blocker = (suggested.code, public_text(c.pkg, suggested.detail))
    unverified, mapped = _unverified(c, t)
    facts = ClaimFacts(blocker=blocker, unverified=unverified, provenance=provenance,
                       spec_changing_patch=spec_changing,
                       different=(m.specification_note or "no reason recorded") if m and m.specification_status == "different" else None,
                       row=row.status if row else None, basis=None)
    attestation, bound = None, False
    if facts.unverified is None and row is not None and out is not None:
        if t.type == "figure":
            original = evidence.digest(c.pkg, attestations.original_path(t.id))
            attestation = next((a for a in c.attested if (a.target_id, a.attempt_job_id, a.reproduced_figure_sha256, a.original_figure_sha256) ==
                                (t.id, c.run.id, x["figure_sha256"], original)), None)
            facts = replace(facts, figure=attestation.verdict if attestation else "pending")
        elif t.type == "table":
            missing, status, found, bound = table_facts(t, out, c.table_layouts.get(t.id))
            facts = replace(facts, row=status, basis=found, unverified=("incomplete_table_extraction", missing) if missing else None)
        elif t.type == "number" and m and SIGN_NOTE in (row.note or ""):
            facts = replace(facts, unclear_direction=extractor.unclear_sign(t, m, c.passages))
        elif row.status == "match":
            if t.type == "number":
                found = number_basis(t, out)
            else:
                found = "categorical_predicate" if m and m.kind == "categorical_predicate" else "categorical_exact"
            facts, bound = replace(facts, basis=found), found == "bound_satisfied"
    d = decide_claim(facts)
    observed = None
    if x and x["ok"] and t.type in ("number", "categorical"):
        observed = x["raw_token"] if x["raw_token"] is not None else str(x["value"])
    derivation = _derivation(m, x)
    suggestion = _suggestion(c, t, entrypoints) if d.status == "unverifiable_blocked" and suggested is None else None
    reason = d.reason
    if t.type == "number" and d.tier > 6 and out is not None and (outcome := coarse_outcome(t, out, target_exponent(t))):
        note = f"{outcome[1][0].upper()}{outcome[1][1:]}."  # compared at the precision the output prints
        reason = note if outcome[0] == "within_rounding" else f"{reason} {note}"
    if t.type == "number" and d.status == "failed_verification" and row is not None and row.units_off and row.units_off <= _close(t):
        reason = f"{reason} {units_text(row, 'reported').capitalize()}."  # close, but not verified
    if t.type == "table" and row is not None and row.cells is not None and row.not_produced and d.tier > 2:  # not for a table the output lacks
        reason = f"{reason} {not_produced_text(row.not_produced, (row.total or 0) + row.not_produced).capitalize()}."
    if row and row.cells and (unchecked := unchecked_text(row.cells)):
        if d.status in {"verified", "verified_within_rounding"}:
            reason = "The checked cells match at the printed precision."
        reason = f"{reason} {unchecked.capitalize()}."
    if row and row.cells and (differences := cell_differences(row.cells)):
        reason = f"{reason} {differences.capitalize()}."
    if derivation and d.status != "unverifiable_blocked":
        reason = f"{reason} Derived from the authors' output: {derivation}."
    if row and d.tier >= 7:
        notes = table_notes(row.cells)
        if m and m.direction:
            notes.append(m.direction.note)
        elif t.type == "number" and SIGN_NOTE in (row.note or ""):
            notes.append(SIGN_NOTE)
        if notes:
            reason = " ".join([reason, *notes])
    if suggestion:
        reason = f"{reason} Suggested by the assistant, not reviewed: {suggestion.code} ({public_text(c.pkg, suggestion.detail)})."
    judge: Judgement | None = None
    if d.tier == 2:
        judge = "Judged by AI" if suggested else "Judged by a person" if declared else None
    elif m and mapped and d.code != "figure_pending_visual":
        unreviewed = m.author == "llm" and not (m.confirmed_by or "").strip()
        ai_code = rec and ((provenance in _TRANSLATED and rec.id in c.ai_translations)
                           or (provenance in _CHANGED and c.ai_changes.intersection(rec.applied_patch_ids)))
        judge = "Judged by AI" if (unreviewed and not attestation) or ai_code else "Judged by a person"
    return ClaimVerdict(**base, status=d.status, reason=reason, match_basis=d.basis, bound_satisfied=bound and d.basis is not None, provenance=provenance,
                        entrypoint=m.entrypoint if m else None, artifact_relpath=m.artifact_relpath if m else None,
                        artifact_sha256=x["artifact_sha256"] if x else None, copied_from_workspace=bool(x and x["copied_from_workspace"]),
                        blocker_code=d.code, observed_raw=observed, deviation=row.relative_error if row else None, derivation=derivation,
                        suggested_blocker=suggestion.code if suggestion else None, figure_attestation=attestation, judged_by=judge), d, suggested


def _derivation(m, x: dict[str, Any] | None) -> str | None:
    """How a derived value was computed, from the run's own extraction record."""
    if m is None or m.kind != "derived_value" or not x or not x["ok"] or not x.get("operand_values"):
        return None
    (total, expression), = x["operand_values"]
    known = f", known to lie in [{', '.join(x['interval'])}]" if x.get("interval") else ""
    selector = DerivedValueSelector.model_validate(m.selector)
    tables = sorted({s.artifact_relpath or m.artifact_relpath for s in selector.sources() if isinstance(s, TableSource)})
    sources = ([f"cells of {', '.join(tables)}"] if tables else []) + (
        [f"console output in {', '.join(logs)}"] if (logs := console_artifacts(m)) else [])
    return f"{expression} = {total} ({' and '.join(sources)}{known})"


def _suggestion(c: _Context, t: Target, entrypoints: set[str], *, declarable: bool = False) -> Blocker | None:
    """A suggestion covering the claim, optionally restricted to declarable blockers."""
    for b in c.spec.suggested_blockers if c.spec else []:
        if (b.code in DECLARABLE or not declarable) and _declared_covers(b, t.id, _upstream(c.spec, entrypoints)):
            return b
    return None


def _read(read, errors: list[str]):
    """A file of the package; unreadable or tampered files are recorded instead of raised."""
    try:
        return read()
    except (ApiError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
        errors.append(str(e).splitlines()[0] if str(e) else type(e).__name__)
        return None


def evaluate(pkg: Package, *, ev: ExecutionEvidence | None = None, validation: ValidationReport | None = None) -> PackageVerdict:
    """The verdict on the package as it is now. Writes nothing."""
    with pkg.locked():
        # Older setups lack preparation records. Leave historical grades in their saved reports.
        version = versions.ensure_readable(pkg.root)
        if any(f.schema_name in {original_code.RESOURCE, RESOURCE} for f in version.files):
            raise versions.refusal(version)
        return _evaluate(pkg, ev, validation=validation)


def _script_outcomes(pkg: Package, spec: OriginalCodeSpec, runs: list[dict]) -> tuple[int, str | None, dict[str, str]]:
    """Count a required script once even when both attempts failed. Report single-run failures by script."""
    required = {e.id for e in spec.entrypoints if e.enabled and e.required}
    failed, notes = set(), {}
    succeeded = {r["id"] for run in runs for r in run["entrypoints"] if r["status"] == "succeeded"}
    error = None
    for repeat in runs:
        for record in repeat["entrypoints"]:
            step, status = record["id"], record["status"]
            if status in {"succeeded", "cancelled"}:
                continue
            if step in required:
                failed.add(step)
            detail = public_text(pkg, record.get("error")) or status
            name = f"{step} ({public_text(pkg, record['staged_path'])})"
            if error is None and status in {"failed", "timeout"}:
                error = f"{name} {status} in run {repeat['run']}. {detail}"
            if step in succeeded:
                notes[step] = f"{name} {status} in run {repeat['run']}. {detail}"
    return len(failed), error, notes


def _evaluate(pkg: Package, ev: ExecutionEvidence | None = None, *, validation: ValidationReport | None = None) -> PackageVerdict:
    problem = _validation_problem(pkg, validation=validation)
    bad: list[str] = []
    frozen: ResultsSchema | None = _read(lambda: load_frozen(pkg), bad)
    spec: OriginalCodeSpec | None = _read(lambda: original_code.load_spec(pkg), bad)
    run: Job | None = _read(lambda: evidence.latest_run(pkg), bad)
    attested = _read(lambda: attestations.load(pkg), bad)
    found = None if bad else _read(lambda: basis(pkg), bad)
    result = run.result if run and isinstance(run.result, RunResult) else None
    records, extractions, rows, outputs, spec_changing_patch_ids, output_changing_patch_ids = {}, {}, {}, {}, set(), set()
    confined: bool | None = None
    targets = frozen.results if frozen else []
    incomplete = None
    required = sum(e.enabled and e.required for e in spec.entrypoints) if spec else 0
    failed_required, script_error, repeat_notes = 0, None, {}
    recovered = {}
    ai_translations, ai_changes = set(), set()
    layouts = original_code.table_layouts(spec)
    passages = Passages(pkg)
    if ev is None and not bad and not problem:
        ev = _read(lambda: evidence.collect(pkg), bad)
    if bad and problem is None:
        problem = f"A file of the package can't be read: {public_text(pkg, bad[0])}."
    if problem is None and run is not None:
        problem = _run_problem(ev, run)
    if problem is None and run is not None and result is not None:
        try:
            if spec is None:
                raise ValueError(f"{original_code.FILE} is missing")
            attempt, entries, found_outputs = checked_attempt(pkg, run)
            _check_ports(pkg, spec)
            ai_translations = _ai_translations(spec)
            ai_changes = {p["id"] for p in attempt["applied_patches"] if p.get("attested_by") == repairs.AI_ATTESTER and p.get("output_changing")}
            _check_copies(pkg, spec, attempt)
            if attempt["applied_patches"]:
                spec_changing_patch_ids = {p["id"] for p in attempt["applied_patches"] if p.get("category") in _SPEC_CHANGING_PATCHES}
                output_changing_patch_ids = changing_patch_ids(attempt["applied_patches"])
            runs = attempt["runs"]
            if run.status not in {"succeeded", "failed"} or len(runs) != result.runs:
                incomplete = f"The run ended with status {run.status}."
            elif any({e["id"] for e in r["entrypoints"]} != {e.id for e in spec.entrypoints if e.enabled} for r in runs):
                raise ValueError("the run does not record every enabled script")
            failed_required, script_error, repeat_notes = _script_outcomes(pkg, spec, runs)
            records = {r.id: r for r in result.entrypoints}
            extractions = {x["target_id"]: x for x in entries}
            # A script may supply only some of its targets in the successful repeat.
            earlier = {x["target_id"]: x["entrypoint"] for x in entries if x.get("source_run") == 1}
            if earlier:
                first = {e["id"]: EntrypointRunRecord.model_validate(e) for e in runs[0]["entrypoints"]}
                recovered = {target: first[step] for target, step in earlier.items()}
            by_id = {t.id: t for t in targets}
            for mapping in spec.mappings:
                if mapping.target_id in extractions and extractions[mapping.target_id]["ok"]:
                    if errors := original_code.declaration_errors(mapping, by_id.get(mapping.target_id), passages):
                        raise ValueError(errors[0])
            directions = original_code.directions(spec)
            outputs = {o.id: comparison_number(by_id[o.id], o, directions[o.id]) if o.id in directions else o for o in found_outputs}
            if pkg.path(RESULTS).is_file():  # never comparison.json, whose settings are the caller's
                comparison = compare(targets, pkg.read_json(RESULTS), _STRICT, root=pkg.root, table_layouts=layouts,
                                     trusted_intervals=True, directions=directions)
                rows = {r.target: r for r in comparison.rows}
            confined = bool(runs) and all((r["isolation"] or {}).get("confined") is True for r in runs) and bool(result.isolation and result.isolation.confined)
        except (ApiError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
            problem = f"The record of the latest run is missing or was changed: {public_text(pkg, (getattr(e, 'message', None) or str(e) or type(e).__name__).splitlines()[0])}."
    blockers = list(spec.blockers) if spec else []
    no_code: tuple[str, str] | None = None
    no_code_reason = None
    if problem is None and run is None and not (spec and any(e.enabled for e in spec.entrypoints)):
        runnable, derived = _code_blockers(pkg, spec)
        blockers += derived
        if not runnable or spec is not None:  # an unconfigured package with runnable code isn't blocked, only unfinished
            first = next((b for b in blockers if b.code in ("no_author_code", "unsupported_language")), None)
            no_code = (first.code, first.detail) if first else ("no_enabled_entrypoint", "None of the authors' scripts is enabled.")
            no_code_reason = f"None of the authors' code can be run ({no_code[0]}): {no_code[1]}"
    if problem is None and run is not None and spec is not None:
        blockers += _run_blockers(pkg, spec, records, set(recovered))
    c = _Context(pkg, passages, spec, target_set_sha256(targets) if frozen else None, run, no_code, records, extractions, rows, outputs,
                 attested.figures if attested else [], spec_changing_patch_ids, output_changing_patch_ids, layouts, recovered, ai_translations, ai_changes)
    decided = [_claim(c, t, problem) for t in targets]
    claims = [v for v, _, _ in decided]
    ai_blockers = []
    for _, _, suggestion in decided:
        if suggestion and (safe := suggestion.model_copy(update={"detail": public_text(pkg, suggestion.detail)})) not in ai_blockers:
            ai_blockers.append(safe)
    judges = {v.judged_by for v in claims}
    judge = "Judged by AI" if "Judged by AI" in judges else "Judged by a person" if "Judged by a person" in judges else None
    if problem is None and result and result.claim_determinism:
        by_target = {v.target_id: v for v in claims}
        for v in claims:
            if v.entrypoint in repeat_notes:
                v.repeat_note = repeat_notes[v.entrypoint]
                if v.status in ("verified", "verified_within_rounding", "failed_verification"):
                    v.repeat_note += f" The comparison uses run {1 if v.target_id in recovered else 2}."
        for diff in result.claim_determinism.differences:
            if diff.target in by_target:
                v = by_target[diff.target]
                if diff.kind == "file_changed":
                    note = "Figure file bytes differed between runs. Visual equivalence was not tested automatically."
                elif diff.kind == "missing_in_run":
                    if v.repeat_note:
                        continue
                    note = "Extraction succeeded in only one run."
                elif diff.detail == "Extracted copied_from_workspace changed.":
                    note = "Only one run copied the supplied output."
                else:
                    note = "The extracted result differed between runs. The comparison uses the latest run."
                if not v.repeat_note or note not in v.repeat_note:
                    v.repeat_note = f"{v.repeat_note} {note}" if v.repeat_note else note
    count = Counter(v.status for v in claims)
    good = [v for v in claims if v.status in ("verified", "verified_within_rounding")]
    determinism = result.claim_determinism.status if problem is None and result and result.claim_determinism else None
    failure_count = _failure_count(failed_required, required) if failed_required else None
    status, reason = decide_package(PackageFacts(
        problem=problem, no_code=no_code_reason, total=len(claims), verified=count["verified"], rounded=count["verified_within_rounding"],
        different=count["different_specification"], unverifiable=count["unverifiable_blocked"], failed=count["failed_verification"],
        blocked=sum(d.tier == 2 for _, d, _ in decided), has_run=run is not None,
        script_failures=failure_count, script_error=script_error,
        compat=any(v.provenance == "technical_adaptation" for v in good),
        incomplete=incomplete, translated=any(v.provenance in _TRANSLATED for v in good), changed=any(v.provenance in _CHANGED for v in good)))
    assessed = PackageVerdict(package_status=status, reason=reason, basis=found or VerdictBasis(compare_policy=CURRENT_POLICY, created_at=now()), total_targets=len(claims),
                          disabled_targets=frozen.disabled_targets if frozen else [], counts={s: count[s] for s in STATUSES},
                          figures_pending_visual=sum(v.blocker_code == "figure_pending_visual" for v in claims),
                          provenance_counts=dict(Counter(v.provenance for v in claims if v.provenance)), blockers=blockers,
                          suggested_blockers=[b.model_copy(update={"detail": public_text(pkg, b.detail)}) for b in spec.suggested_blockers] if spec else [],
                          confined=confined, run_complete=run is not None and not problem and incomplete is None,
                          required_scripts=required, failed_required_scripts=failed_required,
                          judged_by=judge, ai_blockers=ai_blockers, claim_determinism_status=determinism, claims=claims)
    if judge == "Judged by AI" and attested and attestations.current_review(attested, assessed):
        assessed.judged_by = "Judged by a person"
    return assessed


def strict_rows(pkg: Package, targets: list[Target], spec: OriginalCodeSpec | None) -> dict[str, CompareRow]:
    """Each target's comparison as the verdict makes it (reported rounding, nothing partial), for the report's Results section: how
    far numbers are off, and a table's Code column, cell-by-cell view and cell count. The exploratory comparison depends on the
    report's settings. Empty without results."""
    if not pkg.path(RESULTS).is_file():
        return {}
    try:
        rows = compare(targets, pkg.read_json(RESULTS), _STRICT, root=pkg.root, table_layouts=original_code.table_layouts(spec), trusted_intervals=True,
                       directions=original_code.directions(spec)).rows
    except (OSError, ValueError):
        return {}
    return {r.target: r for r in rows}


# ---------- the recorded verdict ----------


def recorded(pkg: Package) -> PackageVerdict | None:
    p = pkg.path(FILE)
    return PackageVerdict.model_validate(pkg.read_json(FILE)) if p.is_file() else None


def summary(v: PackageVerdict) -> dict[str, Any]:
    return {"policy": v.policy, "package_status": v.package_status, "reason": v.reason, "total_targets": v.total_targets, "counts": dict(v.counts),
            "figures_pending_visual": v.figures_pending_visual, "judged_by": v.judged_by, "confined": v.confined, "headline": headline(v),
            "run_complete": v.run_complete, "required_scripts": v.required_scripts, "failed_required_scripts": v.failed_required_scripts}


def require_current(pkg: Package, ev: ExecutionEvidence, *, validation: ValidationReport | None = None) -> PackageVerdict:
    """The verdict published with the report, if the package still gives the same one; anything else is ``report_stale``."""
    def stale(why: str) -> ApiError:
        return conflict("report_stale", f"{why}; regenerate the report and archive")

    try:
        saved = recorded(pkg)
    except ValueError:
        raise stale(f"{FILE} is not readable")
    if saved is None:
        raise stale(f"there is no {FILE}")
    if not same_basis(saved.basis, basis(pkg)):
        raise stale("the targets, original_code.json, the run, its results or the review record changed since the report")
    live = _evaluate(pkg, ev, validation=validation)
    if live.model_dump(exclude={"basis"}) != saved.model_dump(exclude={"basis"}):
        raise stale("the verdict is no longer the one in the report")
    return saved
