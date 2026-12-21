"""Scoring harness for descriptive checks against human references (#162, #198). Synthetic data only: the papers,
references, pairings and model rows below are invented to exercise each rule, not taken from any annotated study."""
from __future__ import annotations

import json

import pytest

from reprocrowd.descriptive_eval import (
    DEVELOPMENT, CitationReviews, Pairing, Reference, ReferenceItem, evaluate, main, proportion)
from reprocrowd.schemas.descriptive import Descriptive

DIMS = ["test", "variable", "transformation", "inference"]  # the thesis's four dimensions


def code(line: int = 1, verbatim: bool = True) -> dict:
    return {"path": "analysis.R", "sha256": "0" * 64, "line_start": line, "line_end": line, "verbatim": verbatim}


def quote(verbatim: bool = True) -> dict:
    return {"passage": "sec2.p1.s1", "quote": "We ran a t-test.", "verbatim": verbatim}


def dim(name: str, status: str) -> dict:
    out = {"dimension": name, "status": status, "paper_says": "p", "code_does": "c", "paper_evidence": [quote()], "code_evidence": [code()]}
    return out | ({"note": "which fact decides"} if status == "unclear" else {})


def row(rid: str, dims: dict[str, str] | None) -> dict:
    """A stored row; dims=None: not found in code."""
    checks = [dim(k, v) for k, v in (dims or {}).items()]
    statuses = set((dims or {}).values())
    status = "not_found_in_code" if dims is None else "differs" if "differs" in statuses else "unclear" if "unclear" in statuses else "consistent"
    return {"id": rid, "title": rid, "paper_description": "d", "summary": "s", "status": status,
            "differing_dimensions": [c["dimension"] for c in checks if c["status"] == "differs"],
            "dimensions": checks, "paper_evidence": [quote()], "code_evidence": [] if dims is None else [code()]}


def check(rows: list[dict], code_only: list[str] = (), model: str = "model-a", complete: bool = True) -> Descriptive:
    counts = {s: sum(r["status"] == s for r in rows) for s in ("consistent", "differs", "not_found_in_code", "unclear")}
    return Descriptive.model_validate({
        "policy": "reprocrowd-descriptive/3",
        "basis": {"policy": "reprocrowd-descriptive/3", "paper_sha256": "a", "code_sha256": "b", "code_quotes": "withheld",
                  "created_at": "2026-12-01T00:00:00Z"},
        "provenance": {"llm_call_id": "x", "profile": "claude", "model": model, "effort": "medium", "template": "default",
                       "generated_at": "2026-12-01T00:00:00Z", "duration_ms": 1, "context_sha256": "c"},
        "coverage": {"paper_complete": complete, "complete": complete},
        "summary": "s", "counts": counts, "reported_analyses": rows,
        "code_only": [{"id": c, "title": c, "kind": "analysis", "description": "d", "code_evidence": [code()]} for c in code_only],
    })


def reference(*papers: dict) -> Reference:
    return Reference.model_validate({"dimensions": DIMS, "papers": list(papers)})


def item(iid: str, in_code: bool = True, **ratings: str | list[str]) -> dict:
    return {"id": iid, "analysis": iid, "in_code": in_code, "ratings": ratings}


def pairing(*papers: dict) -> Pairing:
    return Pairing.model_validate({"papers": list(papers)})


def pairs(paper: str, *links: tuple[str, str], pending: list[str] = (), code_only: list[tuple[str, str]] = ()) -> dict:
    return {"paper": paper, "pairs": [{"reference": r, "prediction": p} for r, p in links],
            "code_only_pairs": [{"reference": r, "prediction": p} for r, p in code_only], "pending_review": list(pending)}


# ---------- one paper, every rule ----------

REF = {"paper": "alpha", "items": [
    item("A1", test="consistent", variable="consistent", transformation="differs"),  # transformation: no model row assesses it
    item("A2", test="differs"),  # split over D02 and D03
    item("A3", test=["consistent", "unclear"]),  # two accepted labels
    item("A4", test="unclear"),  # grouped with A3 in D04
    item("A5", in_code=False),  # missing from code
    item("A6", test="consistent"),  # the model never lists it
], "code_only": [{"id": "X1", "description": "extra robustness model"}, {"id": "X2", "description": "unreported filter"}]}

PRED = check([
    row("D01", {"test": "consistent", "variable": "differs"}),
    row("D02", {"test": "consistent"}),
    row("D03", {"test": "differs"}),
    row("D04", {"test": "unclear"}),
    row("D05", None),
    row("D06", {"test": "consistent"}),  # unpaired model row
], code_only=["C01", "C02"])
PRED.reported_analyses[5].paper_evidence[0].verbatim = False

PAIRS = pairs("alpha", ("A1", "D01"), ("A2", "D02"), ("A2", "D03"), ("A3", "D04"), ("A4", "D04"), ("A5", "D05"),
              code_only=[("X1", "C01")])


def result(split: str = "held_out", **kw):
    return evaluate(reference(REF), pairing(PAIRS), {"alpha": PRED}, split, **kw)


def test_inventory_counts_unpaired_items_and_rows():
    m = result()["by_paper"]["alpha"]
    assert m["inventory"]["recall"]["numerator"] == 5 and m["inventory"]["recall"]["denominator"] == 6
    assert m["inventory"]["precision"]["numerator"] == 5 and m["inventory"]["precision"]["denominator"] == 6
    assert m["unpaired"] == {"reference_items": ["A6"], "model_rows": ["D06"], "reference_code_only": ["X2"], "model_code_only": ["C02"]}
    assert (m["code_only"]["recall"]["numerator"], m["code_only"]["recall"]["denominator"]) == (1, 2)
    assert (m["code_only"]["precision"]["numerator"], m["code_only"]["precision"]["denominator"]) == (1, 2)


def test_dimension_matrix_keeps_every_state():
    test = result()["by_paper"]["alpha"]["dimensions"]["test"]
    assert test["matrix"] == {
        "consistent": {"consistent": 1, "not_inventoried": 1},  # A1, and A6 that the model never listed
        "differs": {"differs": 1},  # A2: split rows, differs beats consistent
        "consistent|unclear": {"unclear": 1},  # A3: an accepted alternative
        "unclear": {"unclear": 1},  # A4: grouped row
    }
    # A5 (missing from code) is not in any dimension matrix, and unpaired A6 stays in the denominator
    assert (test["agreement"]["numerator"], test["agreement"]["denominator"]) == (4, 5)
    transformation = result()["by_paper"]["alpha"]["dimensions"]["transformation"]
    assert transformation["matrix"] == {"differs": {"not_assessed": 1}}
    assert transformation["agreement"]["numerator"] == 0 and transformation["no_rating"] == 4


def test_missing_ratings_are_never_matches():
    variable = result()["by_paper"]["alpha"]["dimensions"]["variable"]
    # only A1 rates the variable dimension; D01's "differs" there disagrees, and the unrated items are counted, not scored
    assert variable["matrix"] == {"consistent": {"differs": 1}}
    assert variable["no_rating"] == 4 and variable["agreement"]["denominator"] == 1
    inference = result()["by_paper"]["alpha"]["dimensions"]["inference"]
    assert inference["matrix"] == {} and inference["agreement"]["value"] is None and inference["no_rating"] == 5


def test_label_precision_recall_and_ambiguous_items():
    test = result()["by_paper"]["alpha"]["dimensions"]["test"]
    # unclear predicted twice (A3, A4), both accepted; only A4's sole label is unclear, A3 is ambiguous
    assert test["unclear"]["precision"]["numerator"] == 2 and test["unclear"]["precision"]["denominator"] == 2
    assert test["unclear"]["recall"]["numerator"] == 1 and test["unclear"]["recall"]["denominator"] == 1
    assert test["unclear"]["ambiguous"] == 1
    assert (test["differs"]["precision"]["numerator"], test["differs"]["precision"]["denominator"]) == (1, 1)
    assert (test["differs"]["recall"]["numerator"], test["differs"]["recall"]["denominator"]) == (1, 1)


def test_missing_from_code_detection():
    m = result()["by_paper"]["alpha"]["missing_from_code"]
    assert (m["recall"]["numerator"], m["recall"]["denominator"]) == (1, 1)
    assert (m["precision"]["numerator"], m["precision"]["denominator"]) == (1, 1)
    assert m["matrix"] == {"in_code->found": 4, "in_code->not_inventoried": 1, "missing->not_found_in_code": 1}


def test_citations_verbatim_and_reviewed():
    reviews = CitationReviews.model_validate({"reviews": [
        {"paper": "alpha", "row": "D01", "kind": "code", "dimension": "variable", "index": 0, "correct": False},
        {"paper": "alpha", "row": "D03", "kind": "paper", "index": 0, "correct": True}]})
    c = result(reviews=reviews)["by_paper"]["alpha"]["citations"]
    # 6 rows (row and dimension evidence) and 2 code-only items: 25 citations, one quote not matched verbatim
    assert c["total"] == c["verbatim"]["denominator"] == 25 and c["verbatim"]["numerator"] == 24
    assert (c["reviewed_correct"]["numerator"], c["reviewed_correct"]["denominator"], c["reviewed"]) == (1, 2, 2)
    bad = CitationReviews.model_validate({"reviews": [{"paper": "alpha", "row": "D01", "kind": "code", "index": 5, "correct": True}]})
    with pytest.raises(ValueError, match="not in the check"):
        result(reviews=bad)


# ---------- split, exclusions and pooling ----------


def test_development_papers_never_enter_held_out():
    assert DEVELOPMENT == {"bloy", "radtke"}
    ref = reference({"paper": "bloy", "items": [item("B1", test="consistent")]}, REF,
                    {"paper": "gamma", "development_use": "used to debug matching", "items": []},
                    {"paper": "delta", "materials": "unavailable", "materials_note": "OSF file removed", "items": []},
                    {"paper": "epsilon", "items": [item("E1", test="consistent")]})
    preds = {"bloy": check([row("D01", {"test": "consistent"})]), "alpha": PRED,
             "epsilon": check([row("D01", {"test": "consistent"})])}
    pr = pairing(pairs("bloy", ("B1", "D01")), PAIRS, pairs("epsilon", ("E1", "D01"), pending=["D01"]))
    held = evaluate(ref, pr, preds, "held_out")
    assert held["papers_scored"] == ["alpha"]
    assert held["papers_excluded"] == {"bloy": "development paper", "gamma": "development paper",
                                       "delta": "materials unavailable: OSF file removed",
                                       "epsilon": "model rows awaiting review: D01"}
    upper = reference(REF, {"paper": "Bloy", "items": []})
    assert evaluate(upper, pairing(PAIRS), {"alpha": PRED}, "held_out")["papers_excluded"]["Bloy"] == "development paper"
    dev = evaluate(ref, pr, preds, "development")
    assert dev["papers_scored"] == ["bloy"] and dev["papers_excluded"]["alpha"] == "held-out paper"
    assert "gamma" in dev["papers_excluded"] and dev["papers_excluded"]["gamma"] == "no descriptive.json"


def test_pooled_counts_add_up_and_configurations_are_reported():
    beta = {"paper": "beta", "items": [item("B1", test="differs"), item("B2", in_code=False)]}
    beta_pred = check([row("D01", {"test": "consistent"}), row("D02", {"test": "consistent"})], model="model-b", complete=False)
    out = evaluate(reference(REF, beta), pairing(PAIRS, pairs("beta", ("B1", "D01"), ("B2", "D02"))),
                   {"alpha": PRED, "beta": beta_pred}, "held_out")
    pooled = out["pooled"]
    assert (pooled["inventory"]["recall"]["numerator"], pooled["inventory"]["recall"]["denominator"]) == (7, 8)
    assert pooled["dimensions"]["test"]["matrix"]["differs"] == {"differs": 1, "consistent": 1}
    assert (pooled["missing_from_code"]["recall"]["numerator"], pooled["missing_from_code"]["recall"]["denominator"]) == (1, 2)
    assert "unpaired" not in pooled and out["by_paper"]["beta"]["unpaired"]["model_rows"] == []
    assert out["mixed_configurations"] and [c["model"] for c in out["configurations"]] == ["model-a", "model-b"]
    assert out["incomplete_coverage"] == ["beta"]
    assert out["not_annotated"] == ["coding", "parameter_model", "sample"]


# ---------- input validation ----------


def test_inputs_are_checked():
    with pytest.raises(ValueError, match="no dimension ratings"):
        ReferenceItem.model_validate(item("Z", in_code=False, test="consistent"))
    with pytest.raises(ValueError, match="distinct accepted labels"):
        ReferenceItem.model_validate(item("Z", test=[]))
    for code in ("uncertain", "99", 99, "match"):  # rater codes are not translated, so 99 never becomes `unclear`
        with pytest.raises(ValueError):
            ReferenceItem.model_validate(item("Z", test=code))
    with pytest.raises(ValueError, match="unknown reference item or model row"):
        evaluate(reference(REF), pairing(pairs("alpha", ("A1", "D09"))), {"alpha": PRED}, "held_out")
    with pytest.raises(ValueError, match="not in the reference"):
        evaluate(reference(REF), pairing(PAIRS), {"alpha": PRED, "zeta": PRED}, "held_out")
    with pytest.raises(ValueError, match="duplicate papers"):
        reference(REF, REF)
    with pytest.raises(ValueError, match="duplicate papers"):
        pairing(PAIRS, pairs("alpha", pending=["D01"]))
    with pytest.raises(ValueError, match="undeclared dimensions"):
        reference({"paper": "z", "items": [item("Z1", sample="consistent")]})
    review = {"paper": "alpha", "row": "D01", "kind": "code", "index": 0, "correct": True}
    with pytest.raises(ValueError, match="more than once"):
        CitationReviews.model_validate({"reviews": [review, review]})
    with pytest.raises(ValueError, match="citation reviews for papers not in the reference"):
        result(reviews=CitationReviews.model_validate({"reviews": [review | {"paper": "alhpa"}]}))
    with pytest.raises(ValueError, match="pairings for papers not in the reference"):
        evaluate(reference(REF), pairing(PAIRS, pairs("zeta")), {"alpha": PRED}, "held_out")
    repeated = check([row("D01", {"test": "consistent"}), row("D01", {"test": "consistent"})])
    with pytest.raises(ValueError, match="repeats row ids"):
        evaluate(reference(REF), pairing(pairs("alpha")), {"alpha": repeated}, "held_out")
    with pytest.raises(ValueError, match="unknown split"):
        evaluate(reference(REF), pairing(PAIRS), {"alpha": PRED}, "held-out")
    with pytest.raises(ValueError, match="duplicate papers"):
        reference(REF, REF | {"paper": "Alpha"})
    with pytest.raises(ValueError):
        reference(REF | {"development_use": " "})
    with pytest.raises(ValueError, match="more than once"):
        Reference.model_validate({"dimensions": ["test", "test"], "papers": []})
    with pytest.raises(ValueError, match="repeats a pair"):
        pairing(pairs("alpha", ("A1", "D01"), ("A1", "D01")))
    with pytest.raises(ValueError, match="must link D"):
        pairing(pairs("alpha", ("A1", "C01")))
    with pytest.raises(ValueError, match="pending_review names rows not in the check"):
        evaluate(reference(REF), pairing(pairs("alpha", pending=["D99"])), {"alpha": PRED}, "held_out")
    with pytest.raises(ValueError, match="unknown row ids"):
        pairing(pairs("alpha", pending=[""]))


def test_proportion():
    assert proportion(0, 0) == {"numerator": 0, "denominator": 0, "value": None, "ci95": None}
    p = proportion(8, 10)
    assert p["value"] == 0.8 and 0.49 < p["ci95"][0] < 0.5 and 0.94 < p["ci95"][1] < 0.95  # Wilson interval
    assert proportion(0, 5)["ci95"][0] == 0.0 and proportion(5, 5)["ci95"][1] == 1.0


def test_cli(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "alpha.descriptive.json").write_text(PRED.model_dump_json(), encoding="utf-8")
    (tmp_path / "reference.json").write_text(reference(REF).model_dump_json(), encoding="utf-8")
    (tmp_path / "pairing.json").write_text(pairing(PAIRS).model_dump_json(), encoding="utf-8")
    assert main(["--reference", str(tmp_path / "reference.json"), "--pairing", str(tmp_path / "pairing.json"),
                 "--predictions", str(tmp_path / "runs"), "--split", "held_out", "--json", str(tmp_path / "out.json")]) == 0
    out = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert out["papers_scored"] == ["alpha"] and out["pooled"]["inventory"]["recall"]["denominator"] == 6
    with pytest.raises(SystemExit):
        main(["--reference", str(tmp_path / "reference.json"), "--pairing", str(tmp_path / "pairing.json"),
              "--predictions", str(tmp_path / "missing"), "--split", "held_out"])


def test_unverified_dimension_is_unassessed():
    prediction = row("D01", {"test": "unclear"})
    prediction["dimensions"][0].update(status="unverified", code_evidence=[], paper_evidence=[], note="Quote missing")
    ref = reference({"paper": "alpha", "items": [item("A1", test="consistent")]})
    pairs_ = pairing(pairs("alpha", ("A1", "D01")))
    result = evaluate(ref, pairs_, {"alpha": check([prediction], complete=False)}, "held_out")
    assert result["by_paper"]["alpha"]["dimensions"]["test"]["matrix"] == {"consistent": {"not_assessed": 1}}


def test_shared_difference_scores_each_affected_reference_once():
    raw = check([
        row("D01", {"test": "consistent"}),
        row("D02", {"sample": "consistent"}),
        row("D03", {"sample": "unclear", "test": "differs"}),
        row("D04", {"sample": "consistent"}),
    ]).model_dump()
    raw["policy"] = raw["basis"]["policy"] = "reprocrowd-descriptive/5"
    raw["counts"]["shared_differences"] = 1
    raw["shared_differences"] = [{
        "id": 1, "dimension": "sample", "affected_analyses": ["D01", "D02", "D03"],
        "paper_says": "All visits", "code_does": "First visits only",
        "paper_evidence": [quote() | {"quote": "We analysed all visits."}], "code_evidence": [code()],
    }]
    for analysis in raw["reported_analyses"][:3]:
        analysis["shared_difference_ids"] = [1]
    pred = Descriptive.model_validate(raw)
    before = pred.model_dump()
    ref = Reference.model_validate({"dimensions": ["sample", "test"], "papers": [{"paper": "visits", "items": [
        item("A1", sample="differs", test="consistent"), item("A2", sample="differs", test="differs"),
        item("A3", sample="consistent"),
    ]}]})
    links = pairing(pairs("visits", ("A1", "D01"), ("A2", "D02"), ("A2", "D03"), ("A3", "D04")))
    result = evaluate(ref, links, {"visits": pred}, "held_out")
    for metrics in (result["by_paper"]["visits"], result["pooled"]):
        sample = metrics["dimensions"]["sample"]
        assert sample["matrix"] == {"differs": {"differs": 2}, "consistent": {"consistent": 1}}
        assert sample["differs"]["recall"]["value"] == sample["differs"]["precision"]["value"] == 1
        assert metrics["dimensions"]["test"]["matrix"] == {"consistent": {"consistent": 1}, "differs": {"differs": 1}}
        assert metrics["citations"]["total"] == 20  # 4 rows, 5 local dimensions and 1 shared rule
    assert pred.model_dump() == before
