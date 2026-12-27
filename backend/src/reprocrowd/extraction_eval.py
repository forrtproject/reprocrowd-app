"""Deterministic scoring of a standalone paper extraction against an external reference JSON."""
from __future__ import annotations

import json
import os
from collections import deque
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
    try:
        path = given.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise invalid("reference_invalid", f"invalid reference path: {exc}") from exc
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


def _cells_equal(pred_cell: Any, ref_cell: Any) -> bool:
    pn, rn = _parse_num(pred_cell), _parse_num(ref_cell)
    if pn is not None and rn is not None:
        return pn == rn
    return _norm_text(pred_cell) == _norm_text(ref_cell)


def _table_labels(docs: dict[str, Document]) -> dict[tuple[str, str], str]:
    labels: dict[tuple[str, str], str] = {}
    for ext_name, doc in docs.items():
        for t in doc.tables:
            labels[(ext_name, t.id)] = _norm_text(t.label)
    return labels


def _place_overlap(pred: Target, ref: ReferenceTarget, table_labels: dict[tuple[str, str], str], *, single_doc_labels: dict[str, str] | None = None) -> bool:
    if ref.refs:
        want_refs = set(ref.refs)
        if ref.extraction is not None:
            if any(r.extraction == ref.extraction and r.id in want_refs for r in pred.refs):
                return True
        elif any(r.id in want_refs for r in pred.refs):
            return True
    if ref.table_label is not None:
        want = _norm_text(ref.table_label)
        for r in pred.refs:
            if ref.extraction is not None and r.extraction != ref.extraction:
                continue
            label = table_labels.get((r.extraction, r.id))
            if label is None and single_doc_labels is not None:
                label = single_doc_labels.get(r.id)
            if label == want or _norm_text(r.id) == want:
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
                ok = _cells_equal(pred_cell, ref.expected)
                return ok, ok
            return False, False
        if isinstance(ref.expected, list):
            if len(pred.expected) != len(ref.expected):
                return False, False
            for pred_row, ref_row in zip(pred.expected, ref.expected):
                if len(pred_row) != len(ref_row):
                    return False, False
                if not all(_cells_equal(pc, rc) for pc, rc in zip(pred_row, ref_row)):
                    return False, False
            return True, True
        return False, False
    # figure
    return pred.type == "figure", pred.type == "figure"


def _match_targets(
    preds: list[Target],
    refs: list[ReferenceTarget],
    table_labels: dict[tuple[str, str], str],
    *,
    single_doc_labels: dict[str, str] | None = None,
) -> list[tuple[int, int, bool]]:
    """Maximum-cardinality 1-to-1 matching by place and value (never by ID); score breaks ties.

    Returns list of ``(pred_idx, ref_idx, exact_value)``.
    """
    n_pred = len(preds)
    n_ref = len(refs)
    if not n_pred or not n_ref:
        return []

    edge_meta: dict[tuple[int, int], tuple[int, bool]] = {}
    for pi, pred in enumerate(preds):
        for ri, ref in enumerate(refs):
            if not _place_overlap(pred, ref, table_labels, single_doc_labels=single_doc_labels):
                continue
            val_ok, exact = _value_match(pred, ref)
            if not val_ok:
                continue
            score = (4 if exact else 2) + (1 if pred.type == ref.type else 0)
            edge_meta[(pi, ri)] = (score, exact)
    if not edge_meta:
        return []

    # Successive shortest augmenting path (min-cost max-flow) on unit-capacity bipartite graph.
    src = 0
    pred_off = 1
    ref_off = 1 + n_pred
    sink = 1 + n_pred + n_ref
    n_nodes = sink + 1
    w_card = max(10, (n_pred + n_ref) * 10)

    # graph[u] stores [to, rev_idx, cap, cost]
    graph: list[list[list[int]]] = [[] for _ in range(n_nodes)]

    def add_edge(u: int, v: int, cap: int, cost: int) -> tuple[int, int]:
        graph[u].append([v, len(graph[v]), cap, cost])
        graph[v].append([u, len(graph[u]) - 1, 0, -cost])
        return u, len(graph[u]) - 1

    for pi in range(n_pred):
        add_edge(src, pred_off + pi, 1, 0)
    for ri in range(n_ref):
        add_edge(ref_off + ri, sink, 1, 0)

    tracked: list[tuple[int, int, int, int, bool]] = []
    for (pi, ri), (score, exact) in sorted(edge_meta.items()):
        u, idx = add_edge(pred_off + pi, ref_off + ri, 1, -(w_card + score))
        tracked.append((u, idx, pi, ri, exact))

    inf = 10**18
    while True:
        dist = [inf] * n_nodes
        in_q = [False] * n_nodes
        parent: list[tuple[int, int] | None] = [None] * n_nodes
        dist[src] = 0
        q: deque[int] = deque([src])
        in_q[src] = True
        while q:
            u = q.popleft()
            in_q[u] = False
            du = dist[u]
            for ei, (v, _, cap, cost) in enumerate(graph[u]):
                if cap > 0 and du + cost < dist[v]:
                    dist[v] = du + cost
                    parent[v] = (u, ei)
                    if not in_q[v]:
                        q.append(v)
                        in_q[v] = True
        if parent[sink] is None:
            break
        v = sink
        while v != src:
            par = parent[v]
            assert par is not None
            u, ei = par
            edge = graph[u][ei]
            rev = graph[v][edge[1]]
            edge[2] -= 1
            rev[2] += 1
            v = u

    return [(pi, ri, exact) for u, idx, pi, ri, exact in tracked if graph[u][idx][2] == 0]


def _doc_coverage(docs: dict[str, Document], shown_by_doc: dict[str | None, set[str]]) -> tuple[int, int]:
    """Return ``(total_chars, covered_chars)`` across documents at leaf granularity, scoped per extraction."""
    total = 0
    covered = 0
    single = len(docs) == 1
    for ext_name, doc in docs.items():
        shown_passages = set(shown_by_doc.get(ext_name, ()))
        if single:
            shown_passages.update(shown_by_doc.get(None, ()))
        for sec in doc.sections:
            sec_len = len(sec.title)
            total += sec_len
            if sec.id in shown_passages:
                covered += sec_len
            for p in sec.paragraphs:
                p_shown = sec.id in shown_passages or p.id in shown_passages
                for s in p.sentences:
                    s_len = len(s.text)
                    total += s_len
                    if p_shown or s.id in shown_passages:
                        covered += s_len
        for fig in doc.figures:
            fig_len = len(fig.label) + sum(len(s.text) for s in fig.caption)
            total += fig_len
            if fig.id in shown_passages or any(s.id in shown_passages for s in fig.caption):
                covered += fig_len
        for tbl in doc.tables:
            tbl_len = len(tbl.label) + sum(len(s.text) for s in tbl.caption) + sum(len(cell) for row in tbl.rows for cell in row)
            total += tbl_len
            if tbl.id in shown_passages or any(s.id in shown_passages for s in tbl.caption):
                covered += tbl_len
    return total, covered


def _pairs(groups: Iterable[Iterable[str]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for members in groups:
        uniq = sorted(set(members))
        for a, b in combinations(uniq, 2):
            out.add((a, b))
    return out


def _member_target_id(key: str) -> str:
    return key.split("[", 1)[0].split("#", 1)[0]


def _map_pred_key(key: str, pred_id_to_ref_id: dict[str, str]) -> str:
    """Map a predicted target or table-cell key into the shared comparison namespace without dropping unmatched items."""
    base = _member_target_id(key)
    suffix = key[len(base):]
    if base in pred_id_to_ref_id:
        return f"ref:{pred_id_to_ref_id[base]}{suffix}"
    return f"pred:{base}{suffix}"


def _llm_call_files(pkg: Package) -> list[Path]:
    calls_dir = pkg.path("llm-calls")
    if not calls_dir.is_dir():
        return []
    out: list[Path] = []
    for call_json in sorted(calls_dir.glob("*/call.json")):
        if call_json.is_symlink() or not call_json.is_file():
            continue
        try:
            if call_json.resolve() != call_json:
                continue
        except OSError:
            continue
        out.append(call_json)
    return out


def _extract_cost(pkg: Package, call_ids: set[str] | None = None) -> ExtractionCost:
    call_files = _llm_call_files(pkg)
    calls = 0
    input_tokens = 0
    output_tokens = 0
    duration_ms = 0
    for call_json in call_files:
        if call_ids is not None and call_json.parent.name not in call_ids:
            continue
        try:
            data = json.loads(call_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        calls += 1
        duration_ms += int(data.get("duration_ms") or 0)
        if isinstance(data.get("usage"), dict):
            input_tokens += int(data["usage"].get("input_tokens") or 0)
            output_tokens += int(data["usage"].get("output_tokens") or 0)
    return ExtractionCost(calls=calls, input_tokens=input_tokens, output_tokens=output_tokens, duration_s=round(duration_ms / 1000.0, 3))


def _load_usage_cost(pkg: Package, call_ids: set[str] | None = None) -> ExtractionCost:
    call_files = [p for p in _llm_call_files(pkg) if call_ids is None or p.parent.name in call_ids]
    llm_call_ids = {p.parent.name for p in call_files}
    duration_ms = 0
    for call_json in call_files:
        try:
            duration_ms += int(json.loads(call_json.read_text(encoding="utf-8")).get("duration_ms") or 0)
        except (OSError, ValueError):
            pass
    try:
        rep = usage.report(pkg)
    except Exception:  # noqa: BLE001 - fall back to direct call.json scan
        return _extract_cost(pkg, call_ids=call_ids)
    # Restrict aggregation strictly to the evaluated extraction's llm-calls records.
    llm_calls = [c for c in rep.calls if c.id in llm_call_ids]
    input_tokens = sum(c.usage.input_tokens for c in llm_calls if c.usage is not None)
    output_tokens = sum(c.usage.output_tokens for c in llm_calls if c.usage is not None)
    return ExtractionCost(
        calls=len(llm_calls),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        duration_s=round(duration_ms / 1000.0, 3),
    )


def _snapshot_view(snap: ExtractionSnapshot) -> tuple[extraction_stage.PaperExtraction, dict[str, Document], dict[str, str]]:
    """Build a ``PaperExtraction`` view from an immutable snapshot (without mutating the package)."""
    import tempfile

    from . import extractions, main_claims, same_results
    from .curation import Curation
    from .package import atomic_write, dump_json, init_package
    from .schemas.common import now
    from .schemas.curation import TargetsFile
    from .schemas.manifest import ExtractionMeta

    with tempfile.TemporaryDirectory(prefix="reprocrowd-eval-") as tmpdir:
        root = Path(tmpdir) / "pkg"
        init_package(root, "eval", None, track=None)
        scratch = Package("eval", root)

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

    cited_names = {t.extraction for t in view.texts if t.cited}
    docs = {d.name: d.document for d in snap.documents if (d.name in cited_names if cited_names else True)}
    call_exts = {r.id: r.request["extraction"] for r in snap.llm_runs if isinstance(r.request.get("extraction"), str)}
    return view, docs, call_exts


def evaluate(
    extraction: extraction_stage.PaperExtraction,
    reference: ExtractionReference,
    *,
    document: Document | None = None,
    documents: dict[str, Document] | Iterable[Document] | None = None,
    call_extractions: dict[str, str] | None = None,
    cost: ExtractionCost | None = None,
    package_id: str | None = None,
    snapshot_number: int | None = None,
) -> ExtractionEvaluation:
    """Score a ``PaperExtraction`` deterministically against an ``ExtractionReference``."""
    if isinstance(documents, dict):
        docs = dict(documents)
    elif documents is not None:
        docs = {f"__doc{i}__": d for i, d in enumerate(documents)}
    elif document is not None:
        docs = {"__doc0__": document}
    else:
        docs = {}
    table_labels = _table_labels(docs)
    single_doc_labels = {tid: label for (_, tid), label in table_labels.items()} if len(docs) == 1 else None
    preds = list(extraction.targets)
    refs = list(reference.targets)
    matched = _match_targets(preds, refs, table_labels, single_doc_labels=single_doc_labels)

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

    # Passage recall and excluded text fraction (union across chunked calls, scoped per extraction)
    label_to_ids: dict[str, set[tuple[str, str]]] = {}
    for key, label in table_labels.items():
        label_to_ids.setdefault(label, set()).add(key)
    shown_by_doc: dict[str | None, set[str]] = {}
    shown_passages: set[str] = set()
    shown_chars: list[int] = []
    any_shown = False
    for call in extraction.calls:
        if isinstance(call.shown, dict):
            any_shown = True
            call_ext = call_extractions.get(call.run) if call_extractions else None
            passages_set = {str(p) for p in (call.shown.get("passages") or ())}
            shown_passages.update(passages_set)
            shown_by_doc.setdefault(call_ext, set()).update(passages_set)
            if isinstance(call.shown.get("characters"), int):
                shown_chars.append(call.shown["characters"])
    ref_passages = {pid for r in refs for pid in r.refs}
    # Resolve table labels to table IDs and deduplicate against explicit refs so a table cited both ways counts once.
    extra_label_wants: list[str] = []
    seen_wants: set[str] = set()
    for r in refs:
        if r.table_label is None:
            continue
        want = _norm_text(r.table_label)
        if want in seen_wants:
            continue
        seen_wants.add(want)
        keys = label_to_ids.get(want)
        if keys:
            tids = {tid for _, tid in keys}
            if tids & ref_passages:
                continue
        elif want in {_norm_text(p) for p in ref_passages}:
            continue
        extra_label_wants.append(want)
    total_ref_passages = len(ref_passages) + len(extra_label_wants)
    if total_ref_passages and any_shown:
        recalled = len(ref_passages & shown_passages)
        for want in extra_label_wants:
            keys = label_to_ids.get(want)
            if keys:
                if any(
                    tid in shown_by_doc.get(ext_name, set())
                    or (len(docs) == 1 and tid in shown_by_doc.get(None, set()))
                    for ext_name, tid in keys
                ):
                    recalled += 1
            elif want in {_norm_text(p) for p in shown_passages}:
                recalled += 1
        p_recall: float | None = recalled / total_ref_passages
    else:
        recalled = 0
        p_recall = None
    total_chars, covered_chars = _doc_coverage(docs, shown_by_doc)
    if total_chars > 0 and shown_passages:
        frac = 1.0 - (min(covered_chars, total_chars) / total_chars)
        excluded_frac: float | None = max(0.0, min(1.0, frac))
    elif total_chars > 0 and shown_chars:
        frac = 1.0 - (min(sum(shown_chars), total_chars) / total_chars)
        excluded_frac = max(0.0, min(1.0, frac))
    else:
        excluded_frac = None
    passage_eval = PassageEval(
        reference_passages=total_ref_passages,
        recalled_passages=recalled,
        recall=p_recall,
        text_excluded_fraction=excluded_frac,
    )

    # Maps between matched predicted target IDs and reference target IDs
    pred_id_to_ref_id: dict[str, str] = {}
    for pi, ri, _ in matched:
        rid = refs[ri].id
        if rid is not None:
            pred_id_to_ref_id[preds[pi].id] = rid

    # Bundle pairwise P/R/F1 + role accuracy (preserve unmatched predicted targets!)
    pred_bundles: dict[str, list[str]] = {}
    for t in preds:
        if t.bundle:
            pred_bundles.setdefault(t.bundle, []).append(_map_pred_key(t.id, pred_id_to_ref_id))
    ref_bundles: dict[str, list[str]] = {}
    for r in refs:
        if r.bundle and r.id is not None:
            ref_bundles.setdefault(r.bundle, []).append(f"ref:{r.id}")
    for b in reference.bundles:
        if b.members:
            mapped_members = [f"ref:{m}" for m in b.members]
            ref_bundles[b.id] = list(dict.fromkeys([*ref_bundles.get(b.id, []), *mapped_members]))
    pred_bundle_pairs = _pairs(pred_bundles.values())
    ref_bundle_pairs = _pairs(ref_bundles.values())
    role_pairs = [(pi, ri) for pi, ri, _ in matched if refs[ri].role is not None]
    role_acc = (sum(1 for pi, ri in role_pairs if _norm_text(preds[pi].role) == _norm_text(refs[ri].role)) / len(role_pairs)) if role_pairs else None
    bundle_eval = BundleEval(
        pairwise=_pr(len(pred_bundle_pairs & ref_bundle_pairs), len(pred_bundle_pairs), len(ref_bundle_pairs)),
        role_accuracy=role_acc,
    )

    # Same-result pairwise P/R/F1 (preserve full result keys and unmatched predictions; exclude ambiguous groups)
    ambiguous_pairs: set[tuple[str, str]] = set()
    ref_sr_groups: list[list[str]] = []
    for g in reference.same_results:
        mapped = [f"ref:{m}" for m in g.members]
        if g.ambiguous:
            ambiguous_pairs |= _pairs([mapped])
        else:
            ref_sr_groups.append(mapped)
    ref_sr_pairs = _pairs(ref_sr_groups) - ambiguous_pairs
    pred_sr_groups = [
        [_map_pred_key(m.key, pred_id_to_ref_id) for m in g.members]
        for g in extraction.same_results.linked
    ]
    pred_sr_pairs = _pairs(pred_sr_groups) - ambiguous_pairs
    sr_eval = SameResultEval(
        pairwise=_pr(len(pred_sr_pairs & ref_sr_pairs), len(pred_sr_pairs), len(ref_sr_pairs)),
        ambiguous_pairs_excluded=len(ambiguous_pairs),
    )

    # Main claims: sentence P/R/F1 and direct estimate P/R/F1 (preserve unmatched predictions!)
    pred_claim_sents = {q.id for c in extraction.main_claims.claims for q in c.quotes}
    ref_claim_sents = {sid for c in reference.main_claims for sid in c.sentences}
    pred_direct = {_map_pred_key(_member_target_id(e.key), pred_id_to_ref_id) for c in extraction.main_claims.claims for e in c.direct}
    ref_direct = {f"ref:{tid}" for c in reference.main_claims for tid in c.direct_targets}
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
    from .errors import conflict
    from .package import sha256_file
    from .schemas.curation import TargetsFile

    ref_file = resolve_reference_path(reference_path)
    try:
        reference = ExtractionReference.model_validate_json(ref_file.read_bytes())
    except (OSError, ValueError) as exc:
        raise invalid("reference_invalid", f"invalid extraction reference JSON: {exc}") from exc

    docs: dict[str, Document] = {}
    call_exts: dict[str, str] = {}
    call_ids: set[str] | None = None
    if snapshot is not None:
        snap = extraction_stage.get_snapshot(pkg, snapshot)
        tf_snap = TargetsFile(manual=snap.manual, bundles=snap.bundles, llm_runs=snap.llm_runs,
                              last_item=snap.last_item, last_run=snap.last_run, last_bundle=snap.last_bundle)
        extraction_stage._verify_snapshot_hash(snap, tf_snap)
        extraction, docs, call_exts = _snapshot_view(snap)
        if extraction.sha256 != snap.sha256:
            raise conflict("package_invalid", f"snapshot #{snap.number} hash mismatch")
        call_ids = {c.call for c in snap.calls}
        if snap.passages_selection and isinstance(snap.passages_selection.get("call"), str):
            call_ids.add(snap.passages_selection["call"])
        if snap.same_results and snap.same_results.run and snap.same_results.run.call:
            call_ids.add(snap.same_results.run.call)
        if snap.main_claims and snap.main_claims.run and snap.main_claims.run.call:
            call_ids.add(snap.main_claims.run.call)
        snap_num: int | None = snap.number
    else:
        from .curation import Curation

        extraction = extraction_stage.load(pkg)
        snap_num = None
        cited = [t.extraction for t in extraction.texts if t.cited]
        picks = cited or [t.extraction for t in extraction.texts]
        manifest = pkg.load()
        for pick in picks:
            r = manifest.get(pick)
            if r is None:
                continue
            path = extraction_stage._local_path(pkg, r.path)
            if not path.is_file():
                continue
            if f"sha256:{sha256_file(path)}" != r.hash:
                raise conflict("package_invalid", f"extraction {pick!r} changed since it was recorded")
            try:
                docs[pick] = versions.read("document", json.loads(path.read_bytes()))
            except (OSError, ValueError) as exc:
                raise conflict("package_invalid", f"extraction {pick!r} is unreadable: {exc}") from exc
        call_ids = {c.call for c in extraction.calls}
        if extraction.same_results.search and extraction.same_results.search.call:
            call_ids.add(extraction.same_results.search.call)
        if extraction.main_claims.search and extraction.main_claims.search.call:
            call_ids.add(extraction.main_claims.search.call)
        try:
            tf = Curation(pkg, "targets").load()
            call_exts = {r.id: r.request["extraction"] for r in tf.llm_runs if isinstance(r.request.get("extraction"), str)}
        except (OSError, ValueError):
            call_exts = {}

    # Reject ambiguous unnamespaced reference passages when multiple documents share local IDs.
    if len(docs) > 1:
        id_counts: dict[str, int] = {}
        for doc in docs.values():
            seen: set[str] = set()
            for sec in doc.sections:
                seen.add(sec.id)
                for p in sec.paragraphs:
                    seen.add(p.id)
                    seen.update(s.id for s in p.sentences)
            for fig in doc.figures:
                seen.add(fig.id)
                seen.update(s.id for s in fig.caption)
            for tbl in doc.tables:
                seen.add(tbl.id)
                seen.update(s.id for s in tbl.caption)
            for pid in seen:
                id_counts[pid] = id_counts.get(pid, 0) + 1
        for r in reference.targets:
            if r.extraction is None:
                for pid in r.refs:
                    if id_counts.get(pid, 0) > 1:
                        raise invalid("reference_invalid", f"ambiguous reference passage {pid!r} across multiple documents; specify extraction")

    return evaluate(
        extraction,
        reference,
        documents=docs,
        call_extractions=call_exts,
        cost=_load_usage_cost(pkg, call_ids=call_ids),
        package_id=pkg.id,
        snapshot_number=snap_num,
    )
