"""Deterministic scoring of a standalone paper extraction against an external reference JSON."""
from __future__ import annotations

import json
import os
from collections.abc import Iterable
from itertools import combinations
from pathlib import Path
from typing import Any

from . import extraction_stage, numbers, usage, versions
from .config import settings
from .errors import ApiError, invalid
from .package import Package
from .schemas.curation import Target
from .schemas.document import Document
from .schemas.extraction_eval import (
    BundleEval,
    ExtractionCost,
    ExtractionEvaluation,
    ExtractionReference,
    MainClaimsEval,
    PassageEval,
    PrecisionRecall,
    ReferenceTarget,
    SameResultEval,
    TargetEval,
)
from .schemas.extraction_snapshot import ExtractionSnapshot


def resolve_reference_path(raw: str | os.PathLike[str]) -> Path:
    """Resolve an external reference path: reject symlinks before resolving and enforce configured ``allowed_roots``."""
    try:
        given = Path(raw).expanduser()
    except (RuntimeError, TypeError, ValueError) as exc:
        raise invalid("reference_invalid", f"invalid reference path: {exc}") from exc
    if given.is_symlink():
        raise invalid("reference_invalid", "reference file must be a regular file (not a symlink)")
    path = given.resolve()
    if not settings().path_allowed(path):
        raise ApiError(403, "path_not_allowed", f"{path} is outside the configured allowed_roots")
    if not path.is_file():
        raise invalid("reference_invalid", f"reference file not found: {path}")
    return path


def _pr(matched: int, predicted: int, reference: int) -> PrecisionRecall:
    precision = (matched / predicted) if predicted else None
    recall = (matched / reference) if reference else None
    if precision is not None and recall is not None and (precision + recall) > 0:
        f1: float | None = (2 * precision * recall) / (precision + recall)
    elif precision == 0.0 or recall == 0.0:
        f1 = 0.0
    else:
        f1 = None
    return PrecisionRecall(matched=matched, predicted=predicted, reference=reference, precision=precision, recall=recall, f1=f1)


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


def _norm_unit(value: str | None) -> str:
    return _norm_text(value)


def _parse_num(value: Any, comparator: str | None = None) -> tuple[Any, str | None] | None:
    try:
        p = numbers.parse_printed(value, comparator)
    except Exception:  # noqa: BLE001 - non-numeric text is not a number
        return None
    comp = None if p.comparator == "=" else p.comparator
    return (p.value, comp)


def _table_labels(doc: Document | None) -> dict[str, str]:
    if doc is None:
        return {}
    return {t.id: _norm_text(t.label) for t in doc.tables}


def _place_overlap(pred: Target, ref: ReferenceTarget, table_labels: dict[str, str]) -> bool:
    pred_refs = {r.id for r in pred.refs}
    if ref.refs and (pred_refs & set(ref.refs)):
        return True
    if ref.table_label is not None:
        want = _norm_text(ref.table_label)
        if any(table_labels.get(rid) == want or _norm_text(rid) == want for rid in pred_refs):
            return True
    return False


def _value_match(pred: Target, ref: ReferenceTarget) -> tuple[bool, bool]:
    """Return ``(matches, exact_value)`` for a predicted target and reference target (never matching on ID)."""
    if ref.type == "number":
        ref_num = _parse_num(ref.expected)
        if pred.type == "number" and pred.expected is not None:
            pred_raw = pred.printed if pred.printed is not None else pred.expected
            pred_num = _parse_num(pred_raw, pred.comparator)
            if pred_num is not None and ref_num is not None:
                if pred_num == ref_num:
                    return True, True
                # Same numeric magnitude with differing comparator is not exact.
                if pred_num[0] == ref_num[0] and (pred_num[1] is None or ref_num[1] is None):
                    return True, False
        elif pred.type == "table" and ref.cell is not None and isinstance(pred.expected, list):
            r, c = ref.cell
            if 0 <= r < len(pred.expected) and 0 <= c < len(pred.expected[r]):
                cell_num = _parse_num(pred.expected[r][c])
                if cell_num is not None and ref_num is not None and cell_num == ref_num:
                    return True, True
        return False, False
    if ref.type == "categorical":
        if pred.type == "categorical" and pred.expected is not None and ref.expected is not None:
            ok = _norm_text(pred.expected) == _norm_text(ref.expected)
            return ok, ok
        return False, False
    if ref.type == "table":
        if pred.type != "table" or not isinstance(pred.expected, list):
            return False, False
        if ref.cell is not None:
            r, c = ref.cell
            if not (0 <= r < len(pred.expected) and 0 <= c < len(pred.expected[r])):
                return False, False
            pred_cell = pred.expected[r][c]
            if isinstance(ref.expected, (str, int, float)):
                pn, rn = _parse_num(pred_cell), _parse_num(ref.expected)
                if pn is not None and rn is not None:
                    ok = pn == rn
                    return ok, ok
                ok = _norm_text(pred_cell) == _norm_text(ref.expected)
                return ok, ok
            return True, False
        if isinstance(ref.expected, list):
            norm_pred = [[_norm_text(x) for x in row] for row in pred.expected]
            norm_ref = [[_norm_text(x) for x in row] for row in ref.expected]
            ok = norm_pred == norm_ref
            return ok, ok
        return True, False
    # figure
    return pred.type == "figure", pred.type == "figure"


def _match_targets(
    preds: list[Target],
    refs: list[ReferenceTarget],
    table_labels: dict[str, str],
) -> list[tuple[int, int, bool]]:
    """Greedy 1-to-1 matching by place and value (never by ID). Returns list of ``(pred_idx, ref_idx, exact_value)``."""
    candidates: list[tuple[int, int, int, bool]] = []  # (score, pred_idx, ref_idx, exact)
    for pi, pred in enumerate(preds):
        for ri, ref in enumerate(refs):
            place_ok = _place_overlap(pred, ref, table_labels)
            if not place_ok:
                continue
            val_ok, exact = _value_match(pred, ref)
            if not val_ok:
                continue
            score = (4 if exact else 2) + (1 if pred.type == ref.type else 0)
            candidates.append((score, pi, ri, exact))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_p: set[int] = set()
    used_r: set[int] = set()
    matched: list[tuple[int, int, bool]] = []
    for _, pi, ri, exact in candidates:
        if pi in used_p or ri in used_r:
            continue
        used_p.add(pi)
        used_r.add(ri)
        matched.append((pi, ri, exact))
    return matched


def _doc_chars(doc: Document | None) -> int:
    if doc is None:
        return 0
    total = 0
    for sec in doc.sections:
        total += len(sec.title)
        for p in sec.paragraphs:
            total += sum(len(s.text) for s in p.sentences)
    for fig in doc.figures:
        total += len(fig.label) + sum(len(s.text) for s in fig.caption)
    for tbl in doc.tables:
        total += len(tbl.label) + sum(len(s.text) for s in tbl.caption)
        total += sum(len(cell) for row in tbl.rows for cell in row)
    return total


def _pairs(groups: Iterable[Iterable[str]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for members in groups:
        uniq = sorted(set(members))
        for a, b in combinations(uniq, 2):
            out.add((a, b))
    return out


def _member_target_id(key: str) -> str:
    return key.split("[", 1)[0].split("#", 1)[0]


def _extract_cost(pkg: Package) -> ExtractionCost:
    calls_dir = pkg.path("llm-calls")
    if not calls_dir.is_dir():
        return ExtractionCost(calls=0, input_tokens=0, output_tokens=0, duration_s=0.0)
    calls = 0
    input_tokens = 0
    output_tokens = 0
    duration_ms = 0
    for call_json in sorted(calls_dir.glob("*/call.json")):
        if call_json.is_symlink() or not call_json.is_file():
            continue
        try:
            data = json.loads(call_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        calls += 1
        duration_ms += int(data.get("duration_ms") or 0)
        stdout = call_json.parent / "stdout.txt"
        raw_out = stdout.read_text(encoding="utf-8", errors="replace") if stdout.is_file() and not stdout.is_symlink() else (data.get("output") or "")
        fmt = data.get("output_format") or "text"
        tokens = usage.parse_tokens(fmt, raw_out) if hasattr(usage, "parse_tokens") else None
        if tokens is not None:
            input_tokens += tokens.input_tokens
            output_tokens += tokens.output_tokens
        elif isinstance(data.get("usage"), dict):
            input_tokens += int(data["usage"].get("input_tokens") or 0)
            output_tokens += int(data["usage"].get("output_tokens") or 0)
    return ExtractionCost(calls=calls, input_tokens=input_tokens, output_tokens=output_tokens, duration_s=round(duration_ms / 1000.0, 3))


def _load_usage_cost(pkg: Package) -> ExtractionCost:
    try:
        rep = usage.report(pkg)
    except Exception:  # noqa: BLE001 - fall back to direct call.json scan
        return _extract_cost(pkg)
    calls_dir = pkg.path("llm-calls")
    duration_ms = 0
    if calls_dir.is_dir():
        for call_json in calls_dir.glob("*/call.json"):
            if call_json.is_symlink() or not call_json.is_file():
                continue
            try:
                duration_ms += int(json.loads(call_json.read_text(encoding="utf-8")).get("duration_ms") or 0)
            except (OSError, ValueError):
                pass
    totals = rep.totals
    return ExtractionCost(
        calls=len(rep.calls),
        input_tokens=totals.input_tokens if totals else 0,
        output_tokens=totals.output_tokens if totals else 0,
        duration_s=round(duration_ms / 1000.0, 3),
    )


def _snapshot_view(snap: ExtractionSnapshot) -> tuple[extraction_stage.PaperExtraction, Document | None]:
    """Build a ``PaperExtraction`` view from an immutable snapshot (without mutating the package)."""
    import tempfile

    from . import main_claims, same_results
    from .curation import Curation
    from .package import dump_json, init_package
    from .schemas.curation import TargetsFile
    from .schemas.manifest import ExtractionMeta

    with tempfile.TemporaryDirectory(prefix="reprocrowd-eval-") as tmpdir:
        root = Path(tmpdir) / "pkg"
        init_package(root, "eval", None, track=None)
        scratch = Package("eval", root)
        from . import extractions
        from .package import atomic_write
        from .schemas.common import now

        for doc in snap.documents:
            document = doc.document.model_copy(deep=True)
            meta = ExtractionMeta(added_at=now(), method=doc.method, fulltexts=list(doc.fulltexts), llm_call=document.source.llm_call)
            extractions._store(scratch, doc.name, document, meta, replace=False)
        tf = TargetsFile(manual=snap.manual, bundles=snap.bundles, llm_runs=snap.llm_runs,
                         last_item=snap.last_item, last_run=snap.last_run, last_bundle=snap.last_bundle)
        Curation(scratch, "targets")._save(tf)
        for rel, value in ((same_results.FILE, snap.same_results), (main_claims.FILE, snap.main_claims)):
            if value is not None:
                atomic_write(scratch.path(rel), dump_json(value))
        view = extraction_stage.load(scratch)
    first_doc = snap.documents[0].document if snap.documents else None
    return view, first_doc


def evaluate(
    extraction: extraction_stage.PaperExtraction,
    reference: ExtractionReference,
    *,
    document: Document | None = None,
    cost: ExtractionCost | None = None,
    package_id: str | None = None,
    snapshot_number: int | None = None,
) -> ExtractionEvaluation:
    """Score a ``PaperExtraction`` deterministically against an ``ExtractionReference``."""
    table_labels = _table_labels(document)
    preds = list(extraction.targets)
    refs = list(reference.targets)
    matched = _match_targets(preds, refs, table_labels)

    # Target metrics: overall, text, table
    text_pred = [i for i, t in enumerate(preds) if t.type != "table"]
    table_pred = [i for i, t in enumerate(preds) if t.type == "table"]
    text_ref = [i for i, r in enumerate(refs) if r.type != "table"]
    table_ref = [i for i, r in enumerate(refs) if r.type == "table"]
    matched_text = sum(1 for _, ri, _ in matched if refs[ri].type != "table")
    matched_table = sum(1 for _, ri, _ in matched if refs[ri].type == "table")

    exact_rate = (sum(1 for _, _, exact in matched if exact) / len(matched)) if matched else None
    unit_pairs = [(pi, ri) for pi, ri, _ in matched if refs[ri].unit is not None]
    unit_rate = (sum(1 for pi, ri in unit_pairs if _norm_unit(preds[pi].unit) == _norm_unit(refs[ri].unit)) / len(unit_pairs)) if unit_pairs else None
    type_rate = (sum(1 for pi, ri, _ in matched if preds[pi].type == refs[ri].type) / len(matched)) if matched else None

    target_eval = TargetEval(
        overall=_pr(len(matched), len(preds), len(refs)),
        text=_pr(matched_text, len(text_pred), len(text_ref)),
        table=_pr(matched_table, len(table_pred), len(table_ref)),
        exact_value_rate=exact_rate,
        unit_match_rate=unit_rate,
        type_match_rate=type_rate,
    )

    # Passage recall and excluded text fraction
    label_to_id = {label: tid for tid, label in table_labels.items()}
    ref_passages = {pid for r in refs for pid in r.refs}
    for r in refs:
        if r.table_label is not None:
            ref_passages.add(label_to_id.get(_norm_text(r.table_label), r.table_label))
    shown_passages: set[str] = set()
    shown_chars: list[int] = []
    any_shown = False
    for call in extraction.calls:
        if isinstance(call.shown, dict):
            any_shown = True
            shown_passages.update(str(p) for p in (call.shown.get("passages") or ()))
            if isinstance(call.shown.get("characters"), int):
                shown_chars.append(call.shown["characters"])
    if ref_passages and any_shown:
        recalled = len(ref_passages & shown_passages)
        p_recall: float | None = recalled / len(ref_passages)
    elif ref_passages and not any_shown:
        recalled = 0
        p_recall = None
    else:
        recalled = 0
        p_recall = None
    total_chars = _doc_chars(document)
    if total_chars > 0 and shown_chars:
        frac = 1.0 - (min(max(shown_chars), total_chars) / total_chars)
        excluded_frac: float | None = max(0.0, min(1.0, frac))
    else:
        excluded_frac = None
    passage_eval = PassageEval(
        reference_passages=len(ref_passages),
        recalled_passages=recalled,
        recall=p_recall,
        text_excluded_fraction=excluded_frac,
    )

    # Maps between matched predicted target IDs and reference target IDs
    pred_id_to_ref_id: dict[str, str] = {}
    ref_id_to_pred_id: dict[str, str] = {}
    for pi, ri, _ in matched:
        rid = refs[ri].id
        if rid is not None:
            pred_id_to_ref_id[preds[pi].id] = rid
            ref_id_to_pred_id[rid] = preds[pi].id

    # Bundle pairwise P/R/F1 + role accuracy
    pred_bundles: dict[str, list[str]] = {}
    for t in preds:
        if t.bundle and t.id in pred_id_to_ref_id:
            pred_bundles.setdefault(t.bundle, []).append(pred_id_to_ref_id[t.id])
    ref_bundles: dict[str, list[str]] = {}
    for r in refs:
        if r.bundle and r.id is not None:
            ref_bundles.setdefault(r.bundle, []).append(r.id)
    for b in reference.bundles:
        if b.members:
            ref_bundles[b.id] = list(dict.fromkeys([*ref_bundles.get(b.id, []), *b.members]))
    pred_bundle_pairs = _pairs(pred_bundles.values())
    ref_bundle_pairs = _pairs(ref_bundles.values())
    role_pairs = [(pi, ri) for pi, ri, _ in matched if refs[ri].role is not None]
    role_acc = (sum(1 for pi, ri in role_pairs if _norm_text(preds[pi].role) == _norm_text(refs[ri].role)) / len(role_pairs)) if role_pairs else None
    bundle_eval = BundleEval(
        pairwise=_pr(len(pred_bundle_pairs & ref_bundle_pairs), len(pred_bundle_pairs), len(ref_bundle_pairs)),
        role_accuracy=role_acc,
    )

    # Same-result pairwise P/R/F1 (excluding ambiguous groups)
    ambiguous_pairs: set[tuple[str, str]] = set()
    ref_sr_groups: list[list[str]] = []
    for g in reference.same_results:
        mapped = [_member_target_id(m) for m in g.members]
        if g.ambiguous:
            ambiguous_pairs |= _pairs([mapped])
        else:
            ref_sr_groups.append(mapped)
    ref_sr_pairs = _pairs(ref_sr_groups) - ambiguous_pairs
    pred_sr_groups = [
        [pred_id_to_ref_id[tid] for m in g.members if (tid := _member_target_id(m.key)) in pred_id_to_ref_id]
        for g in extraction.same_results.linked
    ]
    pred_sr_pairs = _pairs(pred_sr_groups) - ambiguous_pairs
    sr_eval = SameResultEval(
        pairwise=_pr(len(pred_sr_pairs & ref_sr_pairs), len(pred_sr_pairs), len(ref_sr_pairs)),
        ambiguous_pairs_excluded=len(ambiguous_pairs),
    )

    # Main claims: sentence P/R/F1 and direct estimate P/R/F1
    pred_claim_sents = {q.id for c in extraction.main_claims.claims for q in c.quotes}
    ref_claim_sents = {sid for c in reference.main_claims for sid in c.sentences}
    pred_direct = {pred_id_to_ref_id[tid] for c in extraction.main_claims.claims for e in c.direct if (tid := _member_target_id(e.key)) in pred_id_to_ref_id}
    ref_direct = {tid for c in reference.main_claims for tid in c.direct_targets}
    claims_eval = MainClaimsEval(
        sentences=_pr(len(pred_claim_sents & ref_claim_sents), len(pred_claim_sents), len(ref_claim_sents)),
        direct_estimates=_pr(len(pred_direct & ref_direct), len(pred_direct), len(ref_direct)),
    )

    return ExtractionEvaluation(
        package_id=package_id,
        snapshot_number=snapshot_number,
        extraction_sha256=extraction.sha256,
        reference_paper_id=reference.paper_id,
        passages=passage_eval,
        targets=target_eval,
        bundles=bundle_eval,
        same_results=sr_eval,
        main_claims=claims_eval,
        cost=cost or ExtractionCost(calls=0, input_tokens=0, output_tokens=0, duration_s=0.0),
    )


def evaluate_package(pkg: Package, reference_path: Path | str, *, snapshot: int | None = None) -> ExtractionEvaluation:
    """Evaluate a package's live extraction or immutable snapshot against an external reference JSON file."""
    ref_file = resolve_reference_path(reference_path)
    try:
        reference = ExtractionReference.model_validate_json(ref_file.read_bytes())
    except (OSError, ValueError) as exc:
        raise invalid("reference_invalid", f"invalid extraction reference JSON: {exc}") from exc

    doc: Document | None = None
    if snapshot is not None:
        snap = extraction_stage.get_snapshot(pkg, snapshot)
        extraction, doc = _snapshot_view(snap)
        snap_num: int | None = snap.number
    else:
        extraction = extraction_stage.load(pkg)
        snap_num = None
        cited = next((t.extraction for t in extraction.texts if t.cited), None)
        pick = cited or (extraction.texts[0].extraction if extraction.texts else None)
        if pick is not None:
            r = pkg.load().get(pick)
            if r is not None and pkg.path(r.path).is_file():
                try:
                    doc = versions.read("document", json.loads(pkg.path(r.path).read_bytes()))
                except (OSError, ValueError):
                    doc = None

    return evaluate(
        extraction,
        reference,
        document=doc,
        cost=_load_usage_cost(pkg),
        package_id=pkg.id,
        snapshot_number=snap_num,
    )
