"""A categorical predicate emits only an answer its output establishes. A two-label predicate decides between two answers, so it
is admitted only for a target with two (or none listed): for three or more, ``when_false`` stands for several answers and once
labelled a significant positive effect "not significant". Such a target needs ``outcomes``, each answer with its own conditions,
and an output that singles out none of them, or several, stays unresolved (``unresolved_outcome``)."""
import json

import pytest
from pydantic import ValidationError

from reprocrowd import original_code
from reprocrowd.errors import ApiError
from reprocrowd.report import recorded_comparison
from reprocrowd.extractor import extract
from reprocrowd.schemas.original_code import CategoricalPredicateSelector, ExtractionMapping, console_selections
from test_api import problem
from test_categorical_options import cat
from test_original_code_e2e import claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a  # noqa: F401
from test_track_a_assist import assist, ok  # noqa: F401

POS, NS, NEG = "significant positive", "not significant", "significant negative"
SIGNS = [POS, NS, NEG]
# the issue's rows: estimate, p, and the answer the output establishes
ROWS = {"r1": ("-0.4", "0.01", NEG), "r2": ("0.4", "0.01", POS), "r3": ("0.4", "0.40", NS)}
CSV = "row,estimate,p\n" + "".join(f"{r},{e},{p}\n" for r, (e, p, _) in ROWS.items()) + "tie,1.5,1.5\nlow,1.2,1.5\nhigh,1.8,1.5\n"


def cond(row, col, op, right):
    return {"left": {"row": row, "col": col}, "op": op, "right": right}


def signs(row):
    """The three answers, each established by its own conditions."""
    return {"outcomes": [{"label": POS, "conditions": [cond(row, "estimate", ">", "0"), cond(row, "p", "<", "0.05")]},
                         {"label": NS, "conditions": [cond(row, "p", ">=", "0.05")]},
                         {"label": NEG, "conditions": [cond(row, "estimate", "<", "0"), cond(row, "p", "<", "0.05")]}]}


def binary(row):
    """The audit's generated mapping: significant negative if estimate < 0 and p < .05, otherwise "not significant"."""
    return {"conditions": [cond(row, "estimate", "<", "0"), cond(row, "p", "<", "0.05")], "when_true": NEG, "when_false": NS}


def compare(row, *, tie=True):
    """lower / higher / no difference for a = estimate vs b = p (two columns of the same row)."""
    a, b = {"row": row, "col": "estimate"}, {"row": row, "col": "p"}
    outcomes = [{"label": "lower", "conditions": [{"left": a, "op": "<", "right": b}]},
                {"label": "higher", "conditions": [{"left": a, "op": ">", "right": b}]}]
    return {"outcomes": outcomes + ([{"label": "no difference", "conditions": [{"left": a, "op": "=", "right": b}]}] if tie else [])}


def run(tmp_path, selector):
    (tmp_path / "res.csv").write_text(CSV)
    return extract({"artifact_relpath": "res.csv", "kind": "categorical_predicate", "selector": selector}, tmp_path)


def predicate(tid, selector, **kw):
    return mapping(tid, artifact_relpath="res.csv", kind="categorical_predicate", selector=selector, **kw)


# ---------- extraction ----------


@pytest.mark.parametrize("row", ROWS)
def test_each_of_the_issues_rows_gets_the_answer_its_output_establishes(tmp_path, row):
    o = run(tmp_path, signs(row))
    assert (o.ok, o.value) == (True, ROWS[row][2]), o
    assert len(o.operand_values) == 5  # every condition of every outcome, for the repeatability check


def test_the_two_label_mapping_of_the_issue_calls_a_significant_positive_effect_not_significant(tmp_path):
    """What the false branch says, which is why such a mapping isn't admitted for a three-answer target (below)."""
    assert [run(tmp_path, binary(r)).value for r in ROWS] == [NEG, NS, NS]
    errors = original_code.option_errors(ExtractionMapping.model_validate(predicate("T001", binary("r2"))), SIGNS)
    assert len(errors) == 1 and "can only decide between two answers, and the target has 3" in errors[0]


@pytest.mark.parametrize(("row", "answer"), [("low", "lower"), ("high", "higher"), ("tie", "no difference")])
def test_a_comparison_names_lower_higher_and_a_tie(tmp_path, row, answer):
    assert run(tmp_path, compare(row)).value == answer


def test_a_tie_no_outcome_establishes_stays_unresolved(tmp_path):
    o = run(tmp_path, compare("tie", tie=False))
    assert (o.ok, o.error_code) == (False, "unresolved_outcome")
    assert "establishes none of the mapped answers ('lower', 'higher')" in o.error_detail and "1.5 vs 1.5" in o.error_detail
    assert run(tmp_path, compare("low", tie=False)).value == "lower"


def test_overlapping_outcomes_stay_unresolved(tmp_path):
    overlap = {"outcomes": [{"label": "positive", "conditions": [cond("r2", "estimate", ">", "0")]},
                            {"label": "significant", "conditions": [cond("r2", "p", "<", "0.05")]}]}
    o = run(tmp_path, overlap)
    assert (o.ok, o.error_code) == (False, "unresolved_outcome")
    assert "'positive' and 'significant' all hold" in o.error_detail


def test_a_console_value_that_cant_decide_an_outcome_blocks_it(tmp_path):
    (tmp_path / "out.log").write_text("p = 0.05\n")
    p = {"console": {"pattern": r"^p = (.+)$", "artifact_relpath": "out.log"}}
    selector = {"outcomes": [{"label": "significant", "conditions": [{"left": p, "op": "<", "right": "0.05"}]},
                             {"label": "not significant", "conditions": [{"left": p, "op": ">=", "right": "0.05"}]}]}
    assert console_selections("categorical_predicate", selector)[0].artifact_relpath == "out.log"  # hashed with the run
    o = extract({"artifact_relpath": "out.log", "kind": "categorical_predicate", "selector": selector}, tmp_path)
    assert (o.ok, o.error_code) == (False, "insufficient_precision")  # 0.05 stands for 0.045 to 0.055
    (tmp_path / "out.log").write_text("p = 0.01\n")
    o = extract({"artifact_relpath": "out.log", "kind": "categorical_predicate", "selector": selector}, tmp_path)
    assert (o.ok, o.value, o.operand_values) == (True, "significant", [("0.01 (out.log)", "0.05"), ("0.01 (out.log)", "0.05")])


def test_an_outcome_a_condition_rules_out_needs_no_more_precision(tmp_path):
    """A null effect printed as estimate = 0.00: its sign is undecided, but with p = 0.80 both significant outcomes fail."""
    est, p = ({"console": {"pattern": rf"^{name} = (.+)$", "artifact_relpath": "out.log"}} for name in ("estimate", "p"))
    selector = {"outcomes": [{"label": POS, "conditions": [{"left": est, "op": ">", "right": "0"}, {"left": p, "op": "<", "right": "0.05"}]},
                             {"label": NS, "conditions": [{"left": p, "op": ">=", "right": "0.05"}]},
                             {"label": NEG, "conditions": [{"left": est, "op": "<", "right": "0"}, {"left": p, "op": "<", "right": "0.05"}]}]}

    def run_log(text):
        (tmp_path / "out.log").write_text(text)
        return extract({"artifact_relpath": "out.log", "kind": "categorical_predicate", "selector": selector}, tmp_path)

    assert run_log("estimate = 0.00\np = 0.80\n").value == NS
    o = run_log("estimate = 0.00\np = 0.01\n")  # significant, but in which direction?
    assert (o.ok, o.error_code) == (False, "insufficient_precision")
    assert f"can't tell whether '{POS}', '{NEG}' holds" in o.error_detail
    # two outcomes that both hold are unresolved even while a third is open
    selector["outcomes"][1]["conditions"].append({"left": est, "op": ">", "right": "-1"})
    selector["outcomes"].append({"label": "printed", "conditions": [{"left": p, "op": ">", "right": "0"}]})
    selector["outcomes"].append({"label": "positive", "conditions": [{"left": est, "op": ">", "right": "0"}]})  # open
    o = run_log("estimate = 0.00\np = 0.80\n")
    assert (o.ok, o.error_code) == (False, "unresolved_outcome") and f"'{NS}' and 'printed' all hold" in o.error_detail


@pytest.mark.parametrize(("selector", "why"), [
    ({"outcomes": [{"label": "a", "conditions": [cond(1, "p", "<", "1")]}], "when_true": "a"}, "takes no conditions"),
    ({"conditions": [cond(1, "p", "<", "1")], "when_true": "a"}, "either conditions"),
    ({"outcomes": [{"label": "A", "conditions": [cond(1, "p", "<", "1")]}, {"label": " a", "conditions": [cond(1, "p", ">", "1")]}]},
     "distinct"),
    ({"outcomes": [{"label": "x", "conditions": [cond(1, "p", "<", "1")] * 9}, {"label": "y", "conditions": [cond(1, "p", "<", "1")] * 8}]},
     "at most 16"),
    ({"outcomes": []}, "at least 1"),
])
def test_a_predicate_has_one_form(selector, why):
    with pytest.raises(ValidationError, match=why):
        CategoricalPredicateSelector.model_validate(selector)


# ---------- admission: a person, the assistant, a stored mapping ----------


def test_option_errors_keep_valid_binary_mappings():
    m = lambda s: ExtractionMapping.model_validate(predicate("T001", s))  # noqa: E731
    two = ["significant", "not significant"]
    assert original_code.option_errors(m(binary("r1") | {"when_true": "Significant", "when_false": "not significant"}), two) == []
    assert original_code.option_errors(m(binary("r1")), None) == []  # a target listing no answers: unchanged
    assert original_code.option_errors(m(signs("r1")), SIGNS) == []
    assert original_code.option_errors(m(compare("tie", tie=False)), ["lower", "higher", "no difference"]) == []  # a partial set
    bad, = original_code.option_errors(m(signs("r1") | {"outcomes": signs("r1")["outcomes"][:2] + [
        {"label": "negative", "conditions": [cond("r1", "estimate", "<", "0")]}]}), SIGNS)
    assert "'negative' isn't one of the target's answers" in bad


def test_a_persons_two_label_predicate_needs_a_two_answer_target(client, pkg_a, tmp_path):
    url = f"/v1/packages/{pkg_a.id}"
    configure(client, pkg_a, tmp_path, {"a.py": writes(res__csv=CSV)}, entrypoints=[py()], mappings=[],
              targets=[cat(NS, options=SIGNS), cat("significant", options=["significant", "not significant"])])
    s = client.get(url + "/original-code").json()
    body = problem(client.put(url + "/original-code", json=s | {"mappings": [predicate("T001", binary("r2"))]}), 422, "invalid_reference")
    assert "mapping T001: when_true and when_false can only decide between two answers" in json.dumps(body)
    two = binary("r2") | {"when_true": "significant", "when_false": "not significant"}
    r = client.put(url + "/original-code", json=s | {"mappings": [predicate("T001", signs("r2")), predicate("T002", two)]})
    assert r.status_code == 200, r.text
    assert client.get(url + "/validation").json()["valid"]


def test_the_assistants_two_label_predicate_for_three_answers_is_dropped(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv=CSV)}, entrypoints=[py()], mappings=[],
                       targets=[cat(NS, options=SIGNS), cat(NS, options=SIGNS)])
    assist()  # sets the profile up
    agent = {"mappings": [predicate("T001", signs("r3")), predicate("T002", binary("r3"))]}
    edit = ("s = json.loads(Path('original_code.json').read_text())\ns.update(json.loads(" + repr(json.dumps(agent)) + "))\n"
            "Path('original_code.json').write_text(json.dumps(s))")
    result = ok(assist(edit))
    assert [m["target_id"] for m in confined.get(url + "/original-code").json()["mappings"]] == ["T001"]
    dropped, = result["rejected"]
    assert "mapping T002 dropped" in dropped and "can only decide between two answers" in dropped


# ---------- the verdict, comparison and report ----------


def test_outcomes_verify_only_the_established_answer(confined, pkg_a, tmp_path):
    targets = [cat(NEG, options=SIGNS), cat(NS, options=SIGNS), cat(NS, options=SIGNS),
               cat("no difference", options=["lower", "higher", "no difference"]), cat("no difference", options=["lower", "higher", "no difference"])]
    mappings = [predicate("T001", signs("r1"), confirmed_by="LW"), predicate("T002", signs("r2"), confirmed_by="LW"),
                predicate("T003", signs("r3"), confirmed_by="LW"), predicate("T004", compare("tie"), confirmed_by="LW"),
                predicate("T005", compare("tie", tie=False), confirmed_by="LW")]
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv=CSV)}, entrypoints=[py()], mappings=mappings, targets=targets)
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    got = {t: (claim(v, t)["status"], claim(v, t)["observed_raw"], claim(v, t)["blocker_code"]) for t in ("T001", "T002", "T003", "T004", "T005")}
    assert got == {"T001": ("verified", NEG, None), "T002": ("failed_verification", POS, None), "T003": ("verified", NS, None),
                   "T004": ("verified", "no difference", None), "T005": ("unverifiable_blocked", None, "unresolved_outcome")}
    assert "doesn't single out one of the claim's answers" in claim(v, "T005")["reason"]
    report(confined, url)
    rows = {r["target"]: r["status"] for r in json.loads(pkg_a.path("comparison.json").read_bytes())["rows"]}
    assert (rows["T002"], rows["T005"]) == ("deviation", "missing")
    html = pkg_a.path("report.html").read_text()
    assert "doesn&#39;t single out one of the claim&#39;s answers" in html or "doesn't single out one of the claim's answers" in html


def test_a_two_label_mapping_run_before_the_check_credits_nothing(confined, pkg_a, tmp_path, monkeypatch):
    """A three-answer target mapped with when_true/when_false and run before such mappings were refused: the run's records hold
    "not significant" for a significant positive effect, the paper's answer. Package validation now reports the mapping, so the
    verdict, the preliminary verdict and the report credit nothing until it is replaced."""
    checked = original_code.option_errors
    monkeypatch.setattr(original_code, "option_errors", lambda x, options: [])  # as before the check
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv=CSV)}, entrypoints=[py()],
                       mappings=[predicate("T001", binary("r2"), confirmed_by="LW")], targets=[cat(NS, options=SIGNS)])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert (claim(verdict_of(confined, url))["status"], claim(verdict_of(confined, url))["observed_raw"]) == ("verified", NS)  # the defect
    report(confined, url)  # its comparison counts "not significant" as a match
    monkeypatch.setattr(original_code, "option_errors", checked)
    with pytest.raises(ApiError) as stale:  # the recorded comparison is no longer accepted for archiving or depositing
        recorded_comparison(pkg_a)
    assert stale.value.code == "report_stale"

    v = verdict_of(confined, url)
    assert v["package_status"] == "stale_or_invalid"
    assert (claim(v)["status"], claim(v)["blocker_code"]) == ("unverifiable_blocked", "stale_or_invalid")
    p = confined.get(url + "/verdict/provisional").json()
    assert claim(p)["status"] == "unverifiable_blocked" and p["counts"].get("verified", 0) == 0
    errors = [e["message"] for e in confined.get(url + "/validation").json()["errors"]]
    assert any("can only decide between two answers" in e for e in errors)
    # the report's comparison counts the published "not significant" as missing, not as the paper's answer
    report(confined, url)
    rows = {r["target"]: r["status"] for r in json.loads(pkg_a.path("comparison.json").read_bytes())["rows"]}
    assert rows["T001"] == "missing"
    assert "1 of 1 results match" not in pkg_a.path("report.html").read_text()
    # the mapping review flags it, and confirming it again is refused
    review = confined.get(url + "/original-code/mappings").json()
    assert [t["incompatible"] for t in review["targets"]] == [True]
    shas = {"expected_spec_sha256": review["spec_sha256"], "expected_target_set_sha256": review["target_set_sha256"]}
    problem(confined.put(url + "/original-code/mappings/T001", json=shas | {"mapping": {"reviewer": "LW"}}), 422, "invalid_reference")
    # saved unchanged it is kept; an edit that keeps its confirmation would confirm other content, and is refused
    s = confined.get(url + "/original-code").json()
    assert confined.put(url + "/original-code", json=s).status_code == 200
    s["mappings"][0]["specification_status"], s["mappings"][0]["specification_note"] = "different", "other controls"
    assert "can only decide between two answers" in json.dumps(problem(confined.put(url + "/original-code", json=s), 422, "invalid_reference"))
    # a new run doesn't extract it: nothing is published for the target
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    results = pkg_a.path("outputs/results.json")
    assert not results.exists() or "T001" not in [r["id"] for r in json.loads(results.read_bytes())["results"]]
    assert claim(verdict_of(confined, url))["status"] == "unverifiable_blocked"
    # replacing it with outcomes is accepted, and once run gives the established answer
    s = confined.get(url + "/original-code").json()
    s["mappings"] = [predicate("T001", signs("r2"), confirmed_by="LW")]
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    c = claim(verdict_of(confined, url))
    assert (c["status"], c["observed_raw"]) == ("failed_verification", POS)
