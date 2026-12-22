"""Score descriptive checks (``descriptive.json``) against human reference annotations (#162, #198).

Offline research tool. It is not part of the app's workflow, schemas, reports or archives, and it defines no gold labels:
the reference, the pairing of model rows to reference items and any citation reviews are inputs that people prepare and
freeze before scoring.

    uv run --project backend python -m reprocrowd.descriptive_eval \\
        --reference reference.json --pairing pairing.json --predictions runs/ --split held_out [--citations reviews.json]

``--predictions`` holds one ``<paper>.descriptive.json`` per paper, validated with the app's ``Descriptive`` model.

Rules (see ``docs/research/descriptive-evaluation.md``):

* **Split.** ``DEVELOPMENT`` papers and papers with recorded development use are never in held-out estimates.
  Papers with unavailable or changed materials, or with model rows awaiting review, are excluded with their reason.
* **Reference states stay distinct.** A dimension is rated with the app's status names (``consistent``, ``differs``,
  ``unclear``), or it has no rating. No rating is excluded and counted, never treated as a match. The tool maps no
  rater codes: a thesis rating of 99 is not read as ``unclear``; whoever prepares the reference decides what it becomes.
  An analysis the reference marks as missing from code is scored only for detection of missing code.
* **Pairing is an input.** A reference item can pair with several model rows (split) and a row with several items
  (grouped). A split item takes the strongest status of its rows (differs > unclear > consistent, as in the app).
  Unpaired items stay in the denominators as ``not_inventoried``; unpaired rows lower only inventory or code-only precision.
  An item counts as found when any of its rows finds it.
* **Accepted labels.** A rating is one label by default. A list of several accepted labels is used only when the
  reference gives one explicitly; a one-element list is the same as a single label. A prediction agrees when it is one of the item's accepted labels. Confusion-matrix rows are the
  accepted label sets (``consistent|unclear``). Recall for a label counts only items whose sole accepted label it is;
  items that also accept other labels are reported as ``ambiguous``.
* **Denominators.** Every proportion carries numerator, denominator and a Wilson 95% interval (null when the
  denominator is 0), per paper and pooled over the scored papers.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import versions
from .schemas.descriptive import DIMENSION_ORDER, Descriptive, DescriptiveDimension

#: Reserved for development in #162 (Wittmann's sheets ``bloy`` and ``radtke``); never part of held-out estimates.
DEVELOPMENT = frozenset({"bloy", "radtke"})

#: A reference label is one of the app's dimension statuses; the tool translates no rater codes.
Label = Literal["consistent", "differs", "unclear"]
#: Predicted columns of a dimension matrix, beyond the app's three dimension statuses.
PREDICTED = ("consistent", "differs", "unclear", "not_assessed", "not_found_in_code", "not_inventoried")
_STRENGTH = {"differs": 3, "unclear": 2, "consistent": 1}
Split = Literal["held_out", "development"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReferenceItem(_Input):
    id: str = Field(min_length=1)
    analysis: str = Field(min_length=1, description="the reported analysis, as fixed in the paper-driven inventory")
    in_code: bool = Field(description="false: the reference judges the analysis missing from the scripts")
    ratings: dict[DescriptiveDimension, Label | list[Label]] = Field(
        default_factory=dict,
        description="one label per rated dimension, or an explicit list of accepted alternatives; "
                    "a dimension that is absent has no rating")

    def accepted(self, dim: DescriptiveDimension) -> set[str] | None:
        labels = self.ratings.get(dim)
        return None if labels is None else {labels} if isinstance(labels, str) else set(labels)

    @model_validator(mode="after")
    def _check(self):
        for dim, labels in self.ratings.items():
            if isinstance(labels, list) and (not labels or len(set(labels)) != len(labels)):
                raise ValueError(f"{self.id}: {dim} needs one or more distinct accepted labels (omit the dimension if unrated)")
        if not self.in_code and self.ratings:
            raise ValueError(f"{self.id}: an analysis missing from code has no dimension ratings")
        return self


class ReferenceCodeOnly(_Input):
    id: str = Field(min_length=1)
    description: str = Field(min_length=1)


class ReferencePaper(_Input):
    paper: str = Field(min_length=1, description="paper key, e.g. the workbook sheet name")
    materials: Literal["as_cited", "unavailable", "changed"] = "as_cited"
    materials_note: str | None = None
    development_use: str | None = Field(default=None, min_length=1, pattern=r"\S",
                                        description="any use in development before scoring; excludes the paper from held-out")
    items: list[ReferenceItem] = Field(default_factory=list)
    code_only: list[ReferenceCodeOnly] = Field(default_factory=list, description="extra code the reference found, kept apart from paper claims")

    @model_validator(mode="after")
    def _unique(self):
        for ids in ([i.id for i in self.items], [c.id for c in self.code_only]):
            if len(ids) != len(set(ids)):
                raise ValueError(f"{self.paper}: duplicate reference ids")
        return self


class Reference(_Input):
    dimensions: list[DescriptiveDimension] = Field(min_length=1, description="dimensions the reference annotated")
    papers: list[ReferencePaper]

    @model_validator(mode="after")
    def _check(self):
        _unique_papers(self.papers, "reference")
        if len(set(self.dimensions)) != len(self.dimensions):
            raise ValueError("reference: dimensions listed more than once")
        for paper in self.papers:
            for item in paper.items:
                if undeclared := set(item.ratings) - set(self.dimensions):
                    raise ValueError(f"{paper.paper}/{item.id}: ratings for undeclared dimensions {sorted(undeclared)}")
        return self


def _unique_papers(papers: list, where: str) -> None:
    names = [p.paper.strip().casefold() for p in papers]
    if dup := sorted({n for n in names if names.count(n) > 1}):
        raise ValueError(f"{where}: duplicate papers {dup}")


class Pair(_Input):
    reference: str
    prediction: str = Field(pattern=r"^[DC]\d{2,}$")


class PaperPairing(_Input):
    paper: str
    pairs: list[Pair] = Field(default_factory=list, description="reference item ↔ model row (D…)")
    code_only_pairs: list[Pair] = Field(default_factory=list, description="reference code-only item ↔ model code-only item (C…)")
    pending_review: list[str] = Field(default_factory=list, description="model rows not yet reviewed; the paper is not scored")

    @model_validator(mode="after")
    def _check(self):
        for name, pairs, prefix in (("pairs", self.pairs, "D"), ("code_only_pairs", self.code_only_pairs, "C")):
            keys = [(p.reference, p.prediction) for p in pairs]
            if len(set(keys)) != len(keys):
                raise ValueError(f"{self.paper}: {name} repeats a pair")
            if wrong := sorted({p.prediction for p in pairs if not p.prediction.startswith(prefix)}):
                raise ValueError(f"{self.paper}: {name} must link {prefix}… items, not {', '.join(wrong)}")
        if bad := [r for r in self.pending_review if not re.fullmatch(r"[DC]\d{2,}", r)]:
            raise ValueError(f"{self.paper}: pending_review holds unknown row ids {bad}")
        return self


class Pairing(_Input):
    papers: list[PaperPairing]

    @model_validator(mode="after")
    def _check(self):
        _unique_papers(self.papers, "pairing")
        return self


class CitationReview(_Input):
    paper: str
    row: str = Field(pattern=r"^[DCS]\d{2,}$")
    kind: Literal["paper", "code"]
    dimension: DescriptiveDimension | None = Field(default=None, description="null: the row's own evidence")
    index: int = Field(ge=0, description="0-based position in that evidence list")
    correct: bool


class CitationReviews(_Input):
    reviews: list[CitationReview]

    @model_validator(mode="after")
    def _check(self):
        keys = [(r.paper, r.row, r.kind, r.dimension, r.index) for r in self.reviews]
        if dup := sorted({k for k in keys if keys.count(k) > 1}, key=str):
            raise ValueError(f"citation reviewed more than once: {dup}")
        return self


# ---------- counting ----------


def proportion(numerator: int, denominator: int) -> dict:
    """Count with a Wilson 95% interval; value and interval are null for an empty denominator."""
    if not denominator:
        return {"numerator": numerator, "denominator": 0, "value": None, "ci95": None}
    z, n, p = 1.959963984540054, denominator, numerator / denominator
    centre, half = (p + z * z / (2 * n)) / (1 + z * z / n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return {"numerator": numerator, "denominator": n, "value": p, "ci95": [max(0.0, centre - half), min(1.0, centre + half)]}


def _key(accepted: set[str]) -> str:
    return "|".join(s for s in ("consistent", "differs", "unclear") if s in accepted)


def _rows(d: Descriptive) -> dict[str, dict]:
    ids = [r.id for r in d.reported_analyses] + [c.id for c in d.code_only]
    if dup := sorted({i for i in ids if ids.count(i) > 1}):
        raise ValueError(f"descriptive.json repeats row ids {dup}")
    # An unverified citation leaves no judgement to compare with the human rating.
    rows = {r.id: {"status": r.status, "dims": {c.dimension: c.status for c in r.dimensions if c.status != "unverified"}}
            for r in d.reported_analyses}
    # The reference rates each analysis including upstream steps. A verified
    # contradiction takes precedence over any local rating on that dimension.
    for rule in d.shared_differences:
        for rid in rule.affected_analyses:
            rows[rid]["dims"][rule.dimension] = "differs"
    # A covered finding can sit on a neighbouring dimension of its shared difference.
    for r in d.reported_analyses:
        for c in r.shared_dimensions:
            rows[r.id]["dims"][c.dimension] = "differs"
    return rows


def _citations(d: Descriptive) -> dict[tuple, bool]:
    """(row, kind, dimension, index) → verbatim, for every citation in the check."""
    out = {}
    for r in d.reported_analyses:
        for kind, evs, dim in [("paper", r.paper_evidence, None), ("code", r.code_evidence, None),
                               *[(k, getattr(c, f"{k}_evidence"), c.dimension) for c in [*r.dimensions, *r.shared_dimensions] for k in ("paper", "code")]]:
            out |= {(r.id, kind, dim, i): ev.verbatim for i, ev in enumerate(evs)}
    for rule in d.shared_differences:
        for kind, citations in (("paper", rule.paper_evidence), ("code", rule.code_evidence)):
            out |= {(f"S{rule.id:02d}", kind, None, i): ev.verbatim for i, ev in enumerate(citations)}
    for c in d.code_only:
        out |= {(c.id, "code", None, i): ev.verbatim for i, ev in enumerate(c.code_evidence)}
    return out


def score_paper(ref: ReferencePaper, pairing: PaperPairing, pred: Descriptive, dimensions: list[str],
                reviews: list[CitationReview]) -> dict:
    """Raw counts for one paper (pooled by adding them up)."""
    rows, items = _rows(pred), {i.id: i for i in ref.items}
    code_only_pred, code_only_ref = {c.id for c in pred.code_only}, {c.id for c in ref.code_only}
    for p in pairing.pairs:
        if p.reference not in items or p.prediction not in rows:
            raise ValueError(f"{ref.paper}: pair {p.reference}–{p.prediction} names an unknown reference item or model row")
    for p in pairing.code_only_pairs:
        if p.reference not in code_only_ref or p.prediction not in code_only_pred:
            raise ValueError(f"{ref.paper}: code-only pair {p.reference}–{p.prediction} names an unknown item")
    rows_of = {i: [p.prediction for p in pairing.pairs if p.reference == i] for i in items}
    paired_rows = {p.prediction for p in pairing.pairs}

    counts: Counter = Counter()
    counts["items"], counts["items_paired"] = len(items), sum(bool(v) for v in rows_of.values())
    counts["rows"], counts["rows_paired"] = len(rows), len(paired_rows & rows.keys())
    counts["code_only_ref"], counts["code_only_pred"] = len(code_only_ref), len(code_only_pred)
    counts["code_only_ref_paired"] = len({p.reference for p in pairing.code_only_pairs})
    counts["code_only_pred_paired"] = len({p.prediction for p in pairing.code_only_pairs})

    in_code: Counter = Counter()  # (reference in_code, predicted) → n
    matrices = {d: Counter() for d in dimensions}  # dimension → (accepted key, predicted) → n
    for iid, item in items.items():
        paired = [rows[r] for r in rows_of[iid]]
        found = [r for r in paired if r["status"] != "not_found_in_code"]
        predicted_in_code = "not_inventoried" if not paired else ("found" if found else "not_found_in_code")
        in_code[(item.in_code, predicted_in_code)] += 1
        if not item.in_code:
            continue
        for dim in dimensions:
            accepted = item.accepted(dim)
            if accepted is None:
                counts[f"no_rating:{dim}"] += 1
                continue
            statuses = [r["dims"][dim] for r in found if dim in r["dims"]]
            if statuses:
                predicted = max(statuses, key=_STRENGTH.__getitem__)
            else:
                predicted = "not_inventoried" if not paired else ("not_found_in_code" if not found else "not_assessed")
            matrices[dim][(_key(accepted), predicted)] += 1

    verbatim = _citations(pred)
    counts["citations"], counts["citations_verbatim"] = len(verbatim), sum(verbatim.values())
    for rv in reviews:
        if (rv.row, rv.kind, rv.dimension, rv.index) not in verbatim:
            raise ValueError(f"{ref.paper}: reviewed citation {rv.row} {rv.kind} {rv.dimension} #{rv.index} is not in the check")
    counts["citations_reviewed"], counts["citations_correct"] = len(reviews), sum(rv.correct for rv in reviews)
    return {
        "counts": counts, "in_code": in_code, "matrices": matrices,
        "unpaired": {"reference_items": sorted(i for i, v in rows_of.items() if not v),
                     "model_rows": sorted(rows.keys() - paired_rows),
                     "reference_code_only": sorted(code_only_ref - {p.reference for p in pairing.code_only_pairs}),
                     "model_code_only": sorted(code_only_pred - {p.prediction for p in pairing.code_only_pairs})},
    }


def metrics(raw: dict, dimensions: list[str]) -> dict:
    c, in_code = raw["counts"], raw["in_code"]
    missing_pred = sum(n for (_, p), n in in_code.items() if p == "not_found_in_code")
    missing_ref = sum(n for (ref, _), n in in_code.items() if not ref)
    missing_hit = in_code[(False, "not_found_in_code")]
    out = {
        "inventory": {"recall": proportion(c["items_paired"], c["items"]), "precision": proportion(c["rows_paired"], c["rows"])},
        "code_only": {"recall": proportion(c["code_only_ref_paired"], c["code_only_ref"]),
                      "precision": proportion(c["code_only_pred_paired"], c["code_only_pred"])},
        "missing_from_code": {"recall": proportion(missing_hit, missing_ref), "precision": proportion(missing_hit, missing_pred),
                              "matrix": {f"{'in_code' if ref else 'missing'}->{p}": n for (ref, p), n in sorted(in_code.items())}},
        "dimensions": {},
        "citations": {"verbatim": proportion(c["citations_verbatim"], c["citations"]),
                      "reviewed_correct": proportion(c["citations_correct"], c["citations_reviewed"]),
                      "reviewed": c["citations_reviewed"], "total": c["citations"]},
        "unpaired": raw.get("unpaired"),
    }
    for dim in dimensions:
        m = raw["matrices"][dim]
        rated = sum(m.values())
        agree = sum(n for (key, p), n in m.items() if p in key.split("|"))
        labels = {}
        for label in ("differs", "unclear"):
            predicted = sum(n for (_, p), n in m.items() if p == label)
            sole = sum(n for (key, _), n in m.items() if key == label)
            labels[label] = {
                "precision": proportion(sum(n for (key, p), n in m.items() if p == label and label in key.split("|")), predicted),
                "recall": proportion(m[(label, label)], sole),
                "ambiguous": sum(n for (key, _), n in m.items() if label in key.split("|") and key != label),
            }
        out["dimensions"][dim] = {
            "agreement": proportion(agree, rated), "no_rating": c[f"no_rating:{dim}"], **labels,
            "matrix": {key: {p: m[(key, p)] for p in PREDICTED if m[(key, p)]} for key in sorted({k for k, _ in m})},
        }
    return out


def _config(d: Descriptive) -> dict:
    p = d.provenance
    return {"policy": d.policy, "profile": p.profile, "model": p.model, "model_used": p.model_used, "effort": p.effort,
            "template": p.template,
            "instructions": hashlib.sha256(p.instructions.strip().encode()).hexdigest()[:12] if p.instructions.strip() else None,
            "budgets": d.coverage.budgets.model_dump() if d.coverage.budgets else None}


def evaluate(reference: Reference, pairing: Pairing, predictions: dict[str, Descriptive], split: Split,
             reviews: CitationReviews | None = None) -> dict:
    if split not in ("held_out", "development"):
        raise ValueError(f"unknown split {split!r}")
    dims = [d for d in DIMENSION_ORDER if d in reference.dimensions]
    pairs = {p.paper: p for p in pairing.papers}
    excluded, scored, configs, incomplete = {}, {}, [], []
    for ref in reference.papers:
        development = ref.paper.strip().casefold() in DEVELOPMENT or ref.development_use is not None
        if (split == "held_out") == development:
            excluded[ref.paper] = "development paper" if development else "held-out paper"
        elif ref.materials != "as_cited":
            excluded[ref.paper] = f"materials {ref.materials}" + (f": {ref.materials_note}" if ref.materials_note else "")
        elif ref.paper not in predictions:
            excluded[ref.paper] = "no descriptive.json"
        elif ref.paper not in pairs:
            excluded[ref.paper] = "no pairing"
        elif pending := pairs[ref.paper].pending_review:
            pred = predictions[ref.paper]
            if unknown_rows := sorted(set(pending) - {r.id for r in pred.reported_analyses} - {c.id for c in pred.code_only}):
                raise ValueError(f"{ref.paper}: pending_review names rows not in the check: {', '.join(unknown_rows)}")
            excluded[ref.paper] = "model rows awaiting review: " + ", ".join(pairs[ref.paper].pending_review)
        else:
            pred = predictions[ref.paper]
            scored[ref.paper] = score_paper(ref, pairs[ref.paper], pred, dims,
                                            [r for r in (reviews.reviews if reviews else []) if r.paper == ref.paper])
            configs.append(_config(pred))
            if not pred.coverage.complete:
                incomplete.append(ref.paper)
    unknown = set(predictions) - {r.paper for r in reference.papers}
    if unknown:
        raise ValueError(f"predictions for papers not in the reference: {', '.join(sorted(unknown))}")
    if unscored := sorted({r.paper for r in (reviews.reviews if reviews else [])} - set(scored) - set(excluded)):
        raise ValueError(f"citation reviews for papers not in the reference: {', '.join(unscored)}")
    if unknown_pairing := sorted(set(pairs) - {r.paper for r in reference.papers}):
        raise ValueError(f"pairings for papers not in the reference: {', '.join(unknown_pairing)}")

    pooled = {"counts": Counter(), "in_code": Counter(), "matrices": {d: Counter() for d in dims}}
    for raw in scored.values():
        pooled["counts"] += raw["counts"]
        pooled["in_code"] += raw["in_code"]
        for d in dims:
            pooled["matrices"][d] += raw["matrices"][d]
    distinct = [json.loads(s) for s in sorted({json.dumps(c, sort_keys=True) for c in configs})]
    return {
        "split": split, "dimensions": dims, "not_annotated": [d for d in DIMENSION_ORDER if d not in dims],
        "papers_scored": sorted(scored), "papers_excluded": excluded,
        "configurations": distinct, "mixed_configurations": len(distinct) > 1, "incomplete_coverage": sorted(incomplete),
        "by_paper": {paper: metrics(raw, dims) for paper, raw in sorted(scored.items())},
        "pooled": {k: v for k, v in metrics(pooled, dims).items() if k != "unpaired"},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--reference", type=Path, required=True)
    ap.add_argument("--pairing", type=Path, required=True)
    ap.add_argument("--predictions", type=Path, required=True, help="folder of <paper>.descriptive.json files")
    ap.add_argument("--split", choices=["held_out", "development"], required=True)
    ap.add_argument("--citations", type=Path, help="reviewed citations (optional)")
    ap.add_argument("--json", type=Path, help="write the full result here (default: stdout)")
    a = ap.parse_args(argv)
    if not a.predictions.is_dir():
        ap.error(f"--predictions must be a folder: {a.predictions}")
    predictions = {p.name.removesuffix(".descriptive.json"): versions.read("descriptive", json.loads(p.read_bytes()))
                   for p in sorted(a.predictions.glob("*.descriptive.json"))}
    result = evaluate(Reference.model_validate_json(a.reference.read_text(encoding="utf-8")),
                      Pairing.model_validate_json(a.pairing.read_text(encoding="utf-8")), predictions, a.split,
                      CitationReviews.model_validate_json(a.citations.read_text(encoding="utf-8")) if a.citations else None)
    text = json.dumps(result, indent=2) + "\n"  # ASCII escapes: safe on any console encoding
    a.json.write_text(text, encoding="utf-8") if a.json else sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
