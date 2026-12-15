"""Track A coverage: console values addressed past repeated lines, values derived from cells, the precision of console prints,
and the assistant's blockers kept as suggestions that change no verdict."""
import json

import pytest
from pydantic import ValidationError

from reprocrowd.compare import compare_target
from reprocrowd.extractor import extract
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import Blocker, ExtractionMapping
from test_api import problem
from test_original_code_e2e import claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, run_job
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_track_a_assist import assist, ok, refused, study  # noqa: F401

LOG = """[1] "Pooled AIC"
[1] 13131.12
Linear hypothesis test
agent_male - serialnr = 0
Hypothesis 0.0474      1 3427.3 0.8277
with.mids(data = MI_data_ai, expr = lmer(acceptance ~ agent_male +
agent_male - serialnr = 0
Hypothesis 0.4674      1 1238.2 0.4943
Hypothesis 326.67      1 3444.5 < 2.2e-16 ***
[1] "Pooled AIC"
[1] 13136.12
[1] "Pooled AIC"
[1] 3617.727
"""
AIC = r"^\[1\] ([0-9.]+)$"
POOLED = r'^\[1\] "Pooled AIC"$'


def log(tmp_path, **selector):
    (tmp_path / "out.log").write_text(LOG)
    return extract({"artifact_relpath": "out.log", "kind": "log_regex", "selector": selector}, tmp_path)


# ---------- console values ----------


def test_an_anchor_picks_one_of_repeated_lines(tmp_path):
    for occurrence, value in ((1, "13131.12"), (2, "13136.12"), (3, "3617.727")):
        o = log(tmp_path, pattern=AIC, after={"pattern": POOLED, "occurrence": occurrence}, within_lines=1)
        assert (o.ok, o.raw_token) == (True, value), o
    assert log(tmp_path, pattern=AIC, after={"pattern": POOLED, "occurrence": 1}).decimals == 2
    # a model's call is a unique anchor; the value is the first matching line after it
    o = log(tmp_path, pattern=r"^Hypothesis ([0-9.]+) .*$", after={"pattern": r"^with\.mids\(data = MI_data_ai, .*$"})
    assert (o.raw_token, o.value, o.decimals) == ("0.4674", 0.4674, 4)


@pytest.mark.parametrize(("selector", "code"), [
    ({"pattern": AIC}, "ambiguous_match"),  # the same line text repeats
    ({"pattern": AIC, "after": {"pattern": POOLED}}, "ambiguous_match"),  # so does the anchor
    ({"pattern": AIC, "after": {"pattern": POOLED, "occurrence": 4}}, "missing_match"),
    ({"pattern": AIC, "after": {"pattern": r"^nothing$"}}, "missing_match"),
    ({"pattern": r"^Hypothesis ([0-9.]+) .*$", "after": {"pattern": POOLED, "occurrence": 1}, "within_lines": 1}, "missing_match"),
    ({"pattern": AIC, "after": {"pattern": "Pooled AIC", "occurrence": 1}}, "invalid_selector"),  # anchors match whole lines too
    ({"pattern": AIC, "within_lines": 1}, "invalid_selector"),
    ({"pattern": AIC, "after": {"pattern": POOLED, "occurrence": 0}}, "invalid_selector"),
    ({"pattern": AIC, "afer": {"pattern": POOLED}}, "invalid_selector"),
])
def test_console_selections_fail_closed(tmp_path, selector, code):
    o = log(tmp_path, **selector)
    assert (o.ok, o.error_code) == (False, code), o


def test_a_printed_bound_stays_a_bound(tmp_path):
    o = log(tmp_path, pattern=r"^Hypothesis 326\.67 +\S+ +\S+ +(< ?[0-9.e+-]+)(?: .*)?$")
    assert (o.ok, o.value, o.decimals) == (True, "< 2.2e-16", None)


def test_saved_selectors_load_and_are_checked():
    m = {"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "out.log", "kind": "log_regex"}
    assert ExtractionMapping.model_validate(m | {"selector": {"regex": AIC}})  # the older spelling
    for bad in ({"pattern": "unanchored ([0-9]+)"}, {"pattern": r"^(a)(b)$"}, {"pattern": AIC, "within_lines": 2}):
        with pytest.raises(ValidationError):
            ExtractionMapping.model_validate(m | {"selector": bad})


# ---------- the paper's precision ----------


def num(printed, **kw):
    return Target(id="T001", type="number", description="F", expected=printed, printed=printed, unreferenced=True, note="test", **kw)


@pytest.mark.parametrize(("printed", "out", "status"), [
    ("0.263", OutputResult(id="T001", value=0.26, decimals=2), "unparsable"),  # the console printed fewer decimals
    ("0.263", OutputResult(id="T001", value=0.26), "deviation"),  # a file's value is taken as written
    ("0.26", OutputResult(id="T001", value=0.263, decimals=3), "match"),
    ("0.27", OutputResult(id="T001", value=0.263, decimals=3), "deviation"),  # finer than printed: still compared strictly
    ("13131", OutputResult(id="T001", value=13131.12, decimals=2), "match"),
    ("< .001", OutputResult(id="T001", value=0.01, decimals=1), "unparsable"),
])
def test_a_value_known_to_fewer_decimals_is_not_a_deviation(printed, out, status):
    row = compare_target(num(printed), out, CompareSettings(rounding="reported", threshold=0))
    assert row.status == status, row
    if status == "unparsable":
        assert "not comparable at the printed precision" in row.note


def test_a_proportion_shifts_the_decimals():
    t = num("9.7", unit="%")
    strict = CompareSettings(rounding="reported", threshold=0)
    assert compare_target(t, OutputResult(id="T001", value=0.0969, unit="proportion", decimals=4), strict).status == "match"
    assert compare_target(t, OutputResult(id="T001", value=0.097, unit="proportion", decimals=2), strict).status == "unparsable"


def test_a_console_print_with_fewer_decimals_is_blocked_not_failed(confined, pkg_a, tmp_path):
    code = writes(out__log="F = 0.26\nF = 0.26\nmodel 2\nF = 0.26\n")
    m = mapping(artifact_relpath="out.log", kind="log_regex", selector={"pattern": r"^F = ([0-9.]+)$", "after": {"pattern": "^model 2$"}})
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=[m, mapping("T002", **{k: m[k] for k in ("artifact_relpath", "kind", "selector")})],
                       targets=[target("0.263"), target("0.26")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["blocker_code"], claim(v)["observed_raw"]) == ("unverifiable_blocked", "insufficient_precision", "0.26")
    assert (claim(v, "T002")["status"], claim(v, "T002")["match_basis"]) == ("verified", "exact")
    assert v["package_status"] == "partial_reproduction" and v["counts"]["failed_verification"] == 0


# ---------- derived values ----------

TABLE = "term,M1,M2\nhum,1.17,NA\nstatus,0.3,0.2\noutcome,-1.1,-1.12\nbias,-1.05,-0.77\ntransp,0.53,0.52\n"


def term(row, col="M1", **kw):
    return {"cell": {"row": row, "col": col}} | kw


def derived(tmp_path, **selector):
    (tmp_path / "t.csv").write_text(TABLE)
    return extract({"artifact_relpath": "t.csv", "kind": selector.pop("kind", "derived_value"), "selector": selector}, tmp_path)


def test_a_linear_combination_is_exact_and_keeps_the_fewest_decimals(tmp_path):
    o = derived(tmp_path, terms=[term("hum"), term("status")])
    assert (o.ok, o.value, o.raw_token, o.decimals) == (True, 1.47, "1.47", 1)
    assert o.operand_values == [("1.47", "1×1.17 + 1×0.3")]
    o = derived(tmp_path, terms=[term("outcome", weight="-1"), term("bias", abs=True), term("transp")])
    assert (o.raw_token, o.decimals, o.operand_values[0][1]) == ("2.68", 1, "-1×-1.1 + 1×|-1.05| + 1×0.53")
    assert derived(tmp_path, terms=[term("hum", "M2")]).error_code == "invalid_predicate_operand"
    assert derived(tmp_path, terms=[]).error_code == "invalid_selector"
    assert derived(tmp_path, terms=[term("hum", weight="two")]).error_code == "invalid_selector"


def test_a_predicate_can_compare_combinations(tmp_path):
    twice = {"terms": [term("transp", weight="2", abs=True)]}
    human = {"terms": [term("hum", abs=True)]}
    conditions = [{"left": human, "op": ">", "right": {"terms": [term(r, abs=True)]}} for r in ("outcome", "bias")]
    o = derived(tmp_path, kind="categorical_predicate", conditions=[*conditions, {"left": human, "op": ">", "right": twice}],
                when_true="larger", when_false="not larger")
    assert (o.ok, o.value) == (True, "larger")
    assert o.operand_values[2] == ("1×|1.17| = 1.17", "2×|0.53| = 1.06")
    # nine conditions (three effects in three models) fit
    nine = [{"left": {"terms": [term(r, c, abs=True)]}, "op": ">", "right": {"terms": [term("status", c, abs=True)]}}
            for r in ("outcome", "bias", "transp") for c in ("M1", "M2", "M2")]
    assert derived(tmp_path, kind="categorical_predicate", conditions=nine, when_true="each larger", when_false="not").value == "each larger"


def test_a_derived_value_is_disclosed_and_needs_confirmation(confined, pkg_a, tmp_path):
    selector = {"terms": [term("hum"), term("status")]}
    m = mapping(artifact_relpath="t.csv", kind="derived_value", selector=selector)
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=TABLE)}, entrypoints=[py()],
                       mappings=[m | {"confirmed_by": "LW"}, mapping("T002", artifact_relpath="t.csv", kind="derived_value", selector=selector),
                                 mapping("T003", artifact_relpath="t.csv", kind="derived_value", selector=selector, confirmed_by="LW")],
                       targets=[target("1.5", comparator="~"), target("1.5"), target("1.47")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    c = claim(v)
    assert (c["status"], c["match_basis"], c["observed_raw"]) == ("verified_within_rounding", "rounded", "1.47")
    assert c["derivation"] == "1×1.17 + 1×0.3 = 1.47 (cells of t.csv, known to 1 decimal)" and "Derived from the authors' output" in c["reason"]
    assert (claim(v, "T002")["status"], claim(v, "T002")["blocker_code"]) == ("unverifiable_blocked", "unconfirmed_mapping")
    # 0.3 may stand for 0.25 to 0.35: the sum can't be checked to two decimals
    assert (claim(v, "T003")["status"], claim(v, "T003")["blocker_code"]) == ("unverifiable_blocked", "insufficient_precision")
    report(confined, url)
    assert "1×1.17 + 1×0.3 = 1.47" in pkg_a.path("report.html").read_text()


def test_derived_values_are_only_for_numbers(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=TABLE)}, entrypoints=[py()], mappings=[],
                       targets=[target("yes", type="categorical")])
    review = confined.get(url + "/original-code/mappings").json()
    body = {"expected_spec_sha256": review["spec_sha256"], "expected_target_set_sha256": review["target_set_sha256"],
            "mapping": mapping(artifact_relpath="t.csv", kind="derived_value", selector={"terms": [term("hum")]})}
    problem(confined.put(url + "/original-code/mappings/T001", json=body), 422, "invalid_reference")


# ---------- the assistant's blockers ----------

NOT_COMPUTED = {"code": "not_computed_by_code", "detail": "the scripts never compute the ICC", "target_ids": ["T002"]}


def suggest(confined, url, *blockers):
    s = confined.get(url + "/original-code").json()
    s["suggested_blockers"] = list(blockers)
    r = confined.put(url + "/original-code", json=s)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_suggested_blocker_changes_no_verdict_until_a_person_accepts_it(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], targets=[target("42"), target("0.08")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    before = verdict_of(confined, url)
    s = suggest(confined, url, NOT_COMPUTED | {"origin": "declared", "accepted_by": "someone"})
    assert s["suggested_blockers"] == [NOT_COMPUTED | {"entrypoint": None, "origin": "assistant", "accepted_by": None, "accepted_at": None}]
    # original_code.json is launch evidence: any change to it, a suggestion included, makes the run out of date
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    keep = lambda x: [(c["target_id"], c["status"], c["blocker_code"]) for c in x["claims"]]  # noqa: E731
    assert (v["package_status"], v["counts"], keep(v)) == (before["package_status"], before["counts"], keep(before))
    t2 = claim(v, "T002")
    assert (t2["blocker_code"], t2["suggested_blocker"]) == ("no_mapping", "not_computed_by_code") and "not reviewed" in t2["reason"]
    assert claim(v)["suggested_blocker"] is None and v["blockers"] == [] and len(v["suggested_blockers"]) == 1
    report(confined, url)
    assert "Suggested blockers" in pkg_a.path("report.html").read_text()

    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    problem(confined.post(url + "/original-code/suggested-blockers/0:accept", json={"expected_spec_sha256": "sha256:" + "0" * 64, "accepted_by": "LW"}),
            409, "mapping_stale")
    problem(confined.post(url + "/original-code/suggested-blockers/1:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"}), 404, "not_found")
    r = confined.post(url + "/original-code/suggested-blockers/0:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"})
    assert r.status_code == 200, r.text
    b, = r.json()["blockers"]
    assert (b["origin"], b["accepted_by"], r.json()["suggested_blockers"]) == ("declared", "LW", [])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert (claim(v, "T002")["status"], claim(v, "T002")["blocker_code"]) == ("unverifiable_blocked", "not_computed_by_code")
    assert claim(v)["status"] == "verified"
    # an acceptance survives a person's save of the same blocker, but can't be written by hand
    s = confined.get(url + "/original-code").json()
    assert confined.put(url + "/original-code", json=s).json()["blockers"][0]["accepted_by"] == "LW"
    s["blockers"][0]["detail"] = "changed"
    assert confined.put(url + "/original-code", json=s).json()["blockers"][0]["accepted_by"] is None


def test_suggestions_can_be_dismissed_and_follow_the_targets(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()], mappings=[],
                       targets=[target("42"), target("0.08")])
    s = suggest(confined, url, NOT_COMPUTED, {"code": "missing_runtime", "detail": "Stata"}, NOT_COMPUTED)
    assert len(s["suggested_blockers"]) == 2  # once each
    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    r = confined.post(url + "/original-code/suggested-blockers/1:dismiss", json={"expected_spec_sha256": sha})
    assert r.status_code == 200 and [b["code"] for b in r.json()["suggested_blockers"]] == ["not_computed_by_code"] and r.json()["blockers"] == []
    with pytest.raises(ValidationError):
        Blocker.model_validate({"code": "not_computed_by_code", "detail": "no targets"})
    bad = confined.get(url + "/original-code").json()
    bad["suggested_blockers"] = [NOT_COMPUTED | {"target_ids": ["T009"]}]
    problem(confined.put(url + "/original-code", json=bad), 422, "invalid_reference")


def test_the_assistants_blockers_are_suggestions(confined, assist, study, pkg_a):
    url, _ = study
    edit = "s = json.loads(Path('original_code.json').read_text())\n{}\nPath('original_code.json').write_text(json.dumps(s))"
    blocker = {"code": "not_computed_by_code", "detail": "not in the scripts", "target_ids": ["T001"]}
    ok(assist(edit.format(f"s['blockers'] = [{blocker!r}]")))
    s = confined.get(url + "/original-code").json()
    assert s["blockers"] == [] and [(b["code"], b["origin"]) for b in s["suggested_blockers"]] == [("not_computed_by_code", "assistant")]
    refused(assist(edit.format(f"s['blockers'] = [{blocker | {'accepted_by': 'LW', 'detail': 'other'}!r}]")), "accepted the blocker")
    s = confined.get(url + "/original-code").json()
    assert s["blockers"] == [] and all(b["accepted_by"] is None for b in s["suggested_blockers"])
    # one a person accepted, the agent may leave as it is
    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    index = next(i for i, b in enumerate(s["suggested_blockers"]) if b["detail"] == "not in the scripts")
    assert confined.post(url + f"/original-code/suggested-blockers/{index}:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"}).status_code == 200
    ok(assist(edit.format("s['allow_localhost'] = False")))
    assert [b["accepted_by"] for b in confined.get(url + "/original-code").json()["blockers"]] == ["LW"]
    assert json.loads(pkg_a.path("original_code.json").read_text())["blockers"][0]["origin"] == "declared"


# ---------- console values as operands ----------

CSV = "term,estimate\nhum,1.17\ncp,-0.06\n"


def console(k=None, pattern=AIC, artifact_relpath="out.log"):
    scope = {"after": {"pattern": POOLED, "occurrence": k}, "within_lines": 1} if k else {}
    return {"console": {"pattern": pattern, **scope} | ({"artifact_relpath": artifact_relpath} if artifact_relpath else {})}


def predicate(tmp_path, *conditions, relpath="out.log"):
    (tmp_path / "out.log").write_text(LOG)
    (tmp_path / "t.csv").write_text(CSV)
    return extract({"artifact_relpath": relpath, "kind": "categorical_predicate",
                    "selector": {"conditions": list(conditions), "when_true": "yes", "when_false": "no"}}, tmp_path)


HUMCP = r"^Hypothesis 326\.67 +\S+ +\S+ +(< ?[0-9.e+-]+)(?: .*)?$"


def test_a_predicate_can_compare_console_values(tmp_path):
    o = predicate(tmp_path, {"left": console(1), "op": "<", "right": console(2)})  # T055: the lower AIC favours M1
    assert (o.ok, o.value, o.operand_values) == (True, "yes", [("13131.12 (out.log)", "13136.12 (out.log)")])
    assert o.operand_artifacts is None  # the console is the mapped file itself
    assert predicate(tmp_path, {"left": console(2), "op": "<", "right": console(1)}).value == "no"


def test_a_predicate_can_mix_cells_and_console_values(tmp_path):
    # T031: the direction from the authors' CSV, the significance from the console's linear hypothesis test, printed as a bound
    o = predicate(tmp_path, {"left": {"row": "hum", "col": "estimate"}, "op": ">", "right": {"row": "cp", "col": "estimate"}},
                  {"left": console(pattern=HUMCP), "op": "<", "right": "0.05"}, relpath="t.csv")
    assert (o.ok, o.value) == (True, "yes"), o
    assert o.operand_values[1] == ("< 2.2e-16 (out.log)", "0.05") and set(o.operand_artifacts) == {"out.log"}
    # a bound that doesn't decide the condition blocks
    o = predicate(tmp_path, {"left": console(pattern=HUMCP), "op": ">", "right": "1e-20"})
    assert (o.ok, o.error_code) == (False, "insufficient_precision")
    # the console log is the step's stdout.log by default
    o = predicate(tmp_path, {"left": console(1, artifact_relpath=None), "op": ">", "right": "0"}, relpath="t.csv")
    assert (o.error_code, "stdout.log" in o.error_detail) == ("artifact_missing", True), o


def test_console_values_carry_their_printed_precision(tmp_path):
    p = r"^Hypothesis 0\.0474 +\S+ +\S+ +([0-9.]+)$"
    assert predicate(tmp_path, {"left": console(pattern=p), "op": ">", "right": "0.05"}).value == "yes"  # 0.8277
    # 13131.12 stands for 13131.115 to 13131.125: it decides "> 13131.1" but not "> 13131.12"
    assert predicate(tmp_path, {"left": console(1), "op": ">", "right": "13131.1"}).value == "yes"
    for op in (">", ">=", "=", "<", "<="):
        assert predicate(tmp_path, {"left": console(1), "op": op, "right": "13131.12"}).error_code == "insufficient_precision", op
    # one undecided condition blocks, even if another is false
    o = predicate(tmp_path, {"left": console(1), "op": "<", "right": "0"}, {"left": console(1), "op": "<", "right": "13131.12"})
    assert (o.ok, o.error_code) == (False, "insufficient_precision")


def test_virtually_identical_needs_a_stated_tolerance(tmp_path):
    # T019: |a − b| ≤ c with c a reviewer's constant; 13131.12 and 13136.12 differ by 5 ± 0.01
    diff = {"terms": [{"console": console(1)["console"]}, {"console": console(2)["console"], "weight": "-1"}], "abs": True}
    o = predicate(tmp_path, {"left": diff, "op": "<=", "right": "6"})
    assert (o.value, o.operand_values[0][0]) == ("yes", "|1×13131.12 (out.log) + -1×13136.12 (out.log)| = [4.99, 5.01]")
    assert predicate(tmp_path, {"left": diff, "op": "<=", "right": "4"}).value == "no"
    assert predicate(tmp_path, {"left": diff, "op": "<=", "right": "5"}).error_code == "insufficient_precision"


def test_a_derived_value_can_use_console_values(tmp_path):
    (tmp_path / "out.log").write_text(LOG)
    o = extract({"artifact_relpath": "out.log", "kind": "derived_value",
                 "selector": {"terms": [{"console": console(2)["console"]}, {"console": console(1)["console"], "weight": "-1"}]}}, tmp_path)
    assert (o.ok, o.raw_token, o.decimals) == (True, "5.00", 2)
    o = extract({"artifact_relpath": "out.log", "kind": "derived_value", "selector": {"terms": [console(pattern=HUMCP)]}}, tmp_path)
    assert o.error_code == "invalid_predicate_operand"  # a bound is no value


def test_console_operands_are_checked_like_log_selectors(tmp_path):
    m = {"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "t.csv", "kind": "categorical_predicate"}
    good = {"conditions": [{"left": console(1), "op": "<", "right": console(2)}], "when_true": "a", "when_false": "b"}
    assert ExtractionMapping.model_validate(m | {"selector": good})
    for bad in ({"left": {"console": {"pattern": "unanchored ([0-9]+)"}}, "op": "<", "right": "1"},
                {"left": {"console": {"pattern": AIC, "within_lines": 1}}, "op": "<", "right": "1"},
                {"left": {"console": {"pattern": AIC, "artifact_relpath": "../x.log"}}, "op": "<", "right": "1"},
                {"left": {"terms": [{"cell": {"row": 0, "col": 0}, "console": {"pattern": AIC}}]}, "op": "<", "right": "1"}):
        with pytest.raises(ValidationError):
            ExtractionMapping.model_validate(m | {"selector": good | {"conditions": [bad]}})


def test_a_console_operand_is_evidence_of_the_run(confined, pkg_a, tmp_path):
    code = writes(t__csv=CSV) + "\nprint('[1] \"Pooled AIC\"')\nprint('[1] 13131.12')\nprint('[1] \"Pooled AIC\"')\nprint('[1] 13136.12')\n"
    aic = {"conditions": [{"left": console(1, artifact_relpath=None), "op": "<", "right": console(2, artifact_relpath=None)},
                          {"left": {"row": "hum", "col": "estimate"}, "op": ">", "right": "0"}], "when_true": "favors M1", "when_false": "not"}
    m = mapping(artifact_relpath="t.csv", kind="categorical_predicate", selector=aic, confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=[m],
                       targets=[target("favors M1", type="categorical")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["match_basis"], v["claim_determinism_status"]) == ("verified", "categorical_predicate", "identical"), claim(v)
    entry, = json.loads(next(pkg_a.path("jobs").glob("*/extraction.json")).read_text())["entries"]
    assert set(entry["operand_artifacts"]) == {"stdout.log"} and entry["operand_values"][0] == ["13131.12 (stdout.log)", "13136.12 (stdout.log)"]
    # changing the log after the run invalidates the verdict
    log = next(pkg_a.path("jobs").glob("*/artifacts/run2/E01/stdout.log"))
    log.write_text(log.read_text().replace("13136.12", "13136.13"))
    assert verdict_of(confined, url)["package_status"] == "stale_or_invalid"


# ---------- an approximate integer in the verdict ----------


def test_an_approximate_integer_is_verified_to_the_nearest_ten(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n77.8\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"}),
                                 mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
                       targets=[target("~80"), target("80")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["match_basis"]) == ("verified_within_rounding", "rounded"), claim(v)
    assert (claim(v, "T002")["status"], claim(v, "T002")["observed_raw"]) == ("failed_verification", "77.8")


# ---------- the assistant's mappings, one at a time ----------


def test_one_bad_mapping_does_not_drop_the_others(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})],
                       targets=[target("42"), target("7"), target("8")])
    before = confined.get(url + "/original-code").json()["mappings"]
    good = mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "n"})
    bad_log = mapping("T003", artifact_relpath="stdout.log", kind="log_regex", selector={"pattern": "unanchored ([0-9]+)"})
    agent = {"mappings": [mapping(artifact_relpath="stdout.log", kind="log_regex", selector={"pattern": "^(x"}), good, bad_log,
                          mapping("T009", artifact_relpath="res.csv"), good | {"artifact_relpath": "other.csv"}],
             "suggested_blockers": [NOT_COMPUTED | {"target_ids": ["T003"]}, {"code": "not_computed_by_code", "detail": "no targets"},
                                    NOT_COMPUTED | {"target_ids": ["T009"]}]}
    edit = ("s = json.loads(Path('original_code.json').read_text())\ns.update(json.loads(" + repr(json.dumps(agent)) + "))\n"
            "Path('original_code.json').write_text(json.dumps(s))")
    result = ok(assist(edit))
    s = confined.get(url + "/original-code").json()
    by_id = {m["target_id"]: m for m in s["mappings"]}
    assert set(by_id) == {"T001", "T002"} and by_id["T001"] == before[0]  # the invalid replacement left the stored mapping
    assert (by_id["T002"]["author"], by_id["T002"]["artifact_relpath"], by_id["T002"]["confirmed_by"]) == ("llm", "res.csv", None)
    assert [(b["code"], b["target_ids"], b["origin"]) for b in s["suggested_blockers"]] == [("not_computed_by_code", ["T003"], "assistant")]
    rejected = "\n".join(result["rejected"])
    for text in ("mapping T001 dropped", "the stored mapping is kept", "mapping T003 dropped", "anchored", "mapping T009 dropped",
                 "no target 'T009'", "mapping T002 dropped: a second mapping", "suggested blocker not_computed_by_code dropped"):
        assert text in rejected, (text, rejected)
    assert len(result["rejected"]) == 6
    # a file that is invalid outside its lists is still rejected whole
    result = ok(assist(edit.replace("s.update(", "s['entrypoints'] = 'none'\ns.update(")))
    assert any("original_code.json:" in r and "dropped" not in r for r in result["rejected"])
    assert {m["target_id"] for m in confined.get(url + "/original-code").json()["mappings"]} == {"T001", "T002"}


def test_a_dropped_mapping_the_agent_confirmed_is_still_a_violation(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()], mappings=[], targets=[target("42")])
    bad = mapping(artifact_relpath="stdout.log", kind="log_regex", selector={"pattern": "^(x"}, confirmed_by="agent")
    edit = f"s = json.loads(Path('original_code.json').read_text())\ns['mappings'] = [{bad!r}]\nPath('original_code.json').write_text(json.dumps(s))"
    refused(assist(edit), "confirmed the mapping of T001")


def test_a_weight_above_one_scales_the_rounding_error(tmp_path):
    # 1.17 is shown to 2 decimals; ten times it is known only to about 0.05, so to 1 decimal
    assert derived(tmp_path, terms=[term("hum", weight="10")]).decimals == 1
    assert derived(tmp_path, terms=[term("hum", weight="0.5")]).decimals == 2


def test_a_grouped_console_number_keeps_its_decimals(tmp_path):
    (tmp_path / "out.log").write_text("[1] 1,250.50\n")
    o = extract({"artifact_relpath": "out.log", "kind": "log_regex", "selector": {"pattern": r"^\[1\] ([0-9,.]+)$"}}, tmp_path)
    assert (o.ok, o.value, o.decimals) == (True, 1250.5, 2)


def test_the_cli_decides_a_suggestion_only_against_the_listed_hash(monkeypatch):
    from typer.testing import CliRunner
    from reprocrowd import cli
    sha = "sha256:" + "a" * 64
    review = {"spec": {"suggested_blockers": [{"code": "not_computed_by_code", "detail": "no ICC", "target_ids": ["T021"]}]}, "spec_sha256": sha}
    posted = []
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: review if method == "GET" else posted.append((path, body)) or {})
    runner = CliRunner()
    listing = runner.invoke(cli.app, ["original-code", "suggested-blockers", "p"])
    assert listing.exit_code == 0 and "[0] not_computed_by_code (T021): no ICC" in listing.stdout and sha in listing.stdout
    assert runner.invoke(cli.app, ["original-code", "accept-blocker", "p", "0", "--by", "LW"]).exit_code != 0  # the hash is required
    assert runner.invoke(cli.app, ["original-code", "accept-blocker", "p", "0", "--by", "LW", "--spec-sha256", sha]).exit_code == 0
    assert runner.invoke(cli.app, ["original-code", "dismiss-blocker", "p", "3", "--spec-sha256", "sha256:" + "b" * 64]).exit_code == 0
    assert posted == [("/packages/p/original-code/suggested-blockers/0:accept", {"expected_spec_sha256": sha, "accepted_by": "LW"}),
                      ("/packages/p/original-code/suggested-blockers/3:dismiss", {"expected_spec_sha256": "sha256:" + "b" * 64})]
