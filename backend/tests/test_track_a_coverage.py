"""Track A coverage: console values addressed past repeated lines, values derived from cells, the precision of console prints,
and the assistant's blockers kept as suggestions that do not change the official verdict."""
import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from reprocrowd.curation import canonical_sha256
from reprocrowd.compare import coarse_outcome, compare_target, output_interval, target_exponent, undecided
from reprocrowd.numbers import compare_num, decide_interval
from reprocrowd.extractor import extract
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.original_code import Blocker, ExtractionMapping
from reprocrowd.verdict import number_basis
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
    assert log(tmp_path, pattern=AIC, after={"pattern": POOLED, "occurrence": 1}).interval == ["13131.115", "13131.125"]
    # a model's call is a unique anchor; the value is the first matching line after it
    o = log(tmp_path, pattern=r"^Hypothesis ([0-9.]+) .*$", after={"pattern": r"^with\.mids\(data = MI_data_ai, .*$"})
    assert (o.raw_token, o.value, o.interval) == ("0.4674", 0.4674, ["0.46735", "0.46745"])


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
    assert (o.ok, o.value, o.interval) == (True, "< 2.2e-16", None)


def test_saved_selectors_load_and_are_checked():
    m = {"target_id": "T001", "entrypoint": "E01", "artifact_relpath": "out.log", "kind": "log_regex"}
    assert ExtractionMapping.model_validate(m | {"selector": {"regex": AIC}})  # the older spelling
    for bad in ({"pattern": "unanchored ([0-9]+)"}, {"pattern": r"^(a)(b)$"}, {"pattern": AIC, "within_lines": 2}):
        with pytest.raises(ValidationError):
            ExtractionMapping.model_validate(m | {"selector": bad})


# ---------- the paper's precision ----------


def num(printed, **kw):
    return Target(id="T001", type="number", description="F", expected=printed, printed=printed, unreferenced=True, note="test", **kw)


def printed(value, interval):
    return OutputResult(id="T001", value=value, interval=interval)


@pytest.mark.parametrize(("target", "out", "status"), [
    # the console printed fewer decimals: compared at its precision, where the paper's 0.263 is one of the values 0.26 stands for
    ("0.263", printed(0.26, ["0.255", "0.265"]), "match"),
    ("0.27", printed(0.26, ["0.255", "0.265"]), "deviation"),  # 0.27 isn't, though the two ranges meet at the tie 0.265
    ("0.268", printed(0.26, ["0.255", "0.265"]), "deviation"),  # no value 0.26 stands for rounds to 0.268
    ("0.27", printed(0.265, ["0.2645", "0.2655"]), "unparsable"),  # the paper is coarser: 0.2646 rounds to 0.26, 0.2654 to 0.27
    ("0.3", printed(0.25, ["0.245", "0.255"]), "unparsable"),  # likewise: 0.246 rounds to 0.2, 0.254 to 0.3
    ("2.6", printed(2.68, ["2.62", "2.74"]), "unparsable"),  # a derived 2.68: 2.62 to 2.65 rounds to 2.6, the rest doesn't
    ("0.28", printed(0.28, ["0.27", "0.29"]), "match"),  # 0.14 + 0.14: 0.28 is among the values the sum stands for
    ("0.263", OutputResult(id="T001", value=0.26), "deviation"),  # a file's value is taken as written
    ("0.26", printed(0.263, ["0.2625", "0.2635"]), "match"),
    ("0.27", printed(0.263, ["0.2625", "0.2635"]), "deviation"),  # finer than printed: still compared strictly
    ("13131", printed(13131.12, ["13131.115", "13131.125"]), "match"),
    ("< .001", printed(0.01, ["0.005", "0.015"]), "deviation"),  # no value it may stand for satisfies the bound
    ("< .05", printed(0.05, ["0.045", "0.055"]), "unparsable"),  # some do, some don't: a coarse value can't confirm a bound
    (">= .05", printed(0.04, ["0.035", "0.045"]), "unparsable"),  # only the tie 0.045 rounds to 0.05
    ("> .05", printed(0.06, ["0.055", "0.065"]), "match"),
])
def test_a_value_known_to_its_printed_precision_is_compared_at_that_precision(target, out, status):
    row = compare_target(num(target), out, CompareSettings(rounding="reported", threshold=0))
    assert row.status == status, row
    assert (undecided(num(target), out, target_exponent(num(target))) is not None) == (status == "unparsable")
    outcome = coarse_outcome(num(target), out, target_exponent(num(target))) if out.interval else None
    if status == "unparsable":
        assert "not comparable at the printed precision" in row.note
    elif outcome:  # the interval alone didn't decide: the note says the output's precision did
        assert outcome[0] == ("within_rounding" if status == "match" else "deviation")
        assert ("agrees" if status == "match" else "differs") + " at the precision the output prints" in row.note
    else:
        assert "at the precision the output prints" not in (row.note or "")


def test_a_match_at_the_outputs_precision_is_within_rounding_never_exact():
    t, out = num("0.263"), printed(0.26, ["0.255", "0.265"])
    assert number_basis(t, out) == "rounded"
    assert number_basis(num("0.26"), out) == "exact"  # every value 0.26 stands for rounds to the paper's 0.26
    assert coarse_outcome(t, out, -3)[1] == ("agrees at the precision the output prints: it may stand for any value from 0.255 to 0.265, "
                                             "the paper's 0.263 among them")


def test_a_proportion_scales_the_interval():
    t = num("9.7", unit="%")
    strict = CompareSettings(rounding="reported", threshold=0)
    assert compare_target(t, OutputResult(id="T001", value=0.0969, unit="proportion", interval=["0.09685", "0.09695"]), strict).status == "match"
    assert compare_target(t, OutputResult(id="T001", value=0.097, unit="proportion", interval=["0.092", "0.102"]), strict).status == "match"
    # 9.645% to 9.655%: finer than the paper, some of it rounds to 9.7, some to 9.6
    assert compare_target(t, OutputResult(id="T001", value=0.0965, unit="proportion", interval=["0.09645", "0.09655"]), strict).status == "unparsable"
    # scaled exactly: 30 significant digits survive the scaling (the default context keeps 28)
    long = OutputResult(id="T001", value="0.0970000000000000000000000000001", unit="proportion",
                        interval=["0.0970000000000000000000000000001", "0.0970000000000000000000000000002"])
    assert output_interval(t, long) == (Decimal("9.70000000000000000000000000001"), Decimal("9.70000000000000000000000000002"))


@pytest.mark.parametrize("interval", [["0.27", "0.25"], ["0.2", "0.25"], ["1e-2", "0.3"], ["0.26", "x"]])
def test_an_interval_must_be_two_decimals_around_the_value(interval):
    with pytest.raises(ValidationError):
        OutputResult(id="T001", value=0.26, interval=interval)
    with pytest.raises(ValidationError):
        OutputResult(id="T001", value="< 0.3", interval=["0.2", "0.3"])


def test_a_zero_width_interval_decides_as_the_point_comparison():
    values = [Decimal(x) for x in ("0.044", "0.045", "0.0449", "0.05", "0.0549", "0.055", "0.0551", "0.06", "-0.05", "0")]
    for comparator in ("=", "~", "<", "<=", ">", ">="):
        for exponent in (-2, -3):
            for v in values:
                status, _ = compare_num(Decimal("0.05"), v, comparator, exponent, 0)
                assert decide_interval(Decimal("0.05"), comparator, exponent, v, v) is (status == "match"), (comparator, exponent, v)


# ---------- rounded outputs (each reproduces a false verdict of a point comparison) ----------

ROUNDED_LOG = "b = 0.14\nc = 0.14\nd = 0.02\ne = 0.02\nf = 0.009\na = 1.17\ng = 0.3\nx = 0.265\ny = 0.05\n"


def rounded(tmp_path, *names, kind="derived_value"):
    (tmp_path / "out.log").write_text(ROUNDED_LOG)
    if kind == "log_regex":
        return extract({"artifact_relpath": "out.log", "kind": kind, "selector": {"pattern": rf"^{names[0]} = (.+)$"}}, tmp_path)
    terms = [{"console": {"pattern": rf"^{n} = (.+)$", "artifact_relpath": "out.log"}} for n in names]
    return extract({"artifact_relpath": "out.log", "kind": kind, "selector": {"terms": terms}}, tmp_path)


@pytest.mark.parametrize(("names", "kind", "interval", "target", "status"), [
    # the paper's value is one the output may stand for: it agrees at the output's precision
    (("b", "c"), "derived_value", ["0.27", "0.29"], "0.28", "match"),  # 0.28 by its printed terms, though it may round to 0.27 or 0.29
    (("b", "c"), "derived_value", ["0.27", "0.29"], "0.29", "match"),
    (("a", "g"), "derived_value", ["1.415", "1.525"], "1.5", "match"),  # mixed precision: 1.17 + 0.26 = 1.43 would round to 1.4
    (("a", "g"), "derived_value", ["1.415", "1.525"], "1.53", "deviation"),  # 1.525 to 1.535 only touches it, at the tie
    (("a", "g"), "derived_value", ["1.415", "1.525"], "1.4", "unparsable"),  # 1.415 to 1.45 rounds to 1.4: undecided, not failed
    (("d", "e", "f"), "derived_value", ["0.0385", "0.0595"], "< 0.05", "unparsable"),  # 0.049 may exceed 0.05: a bound stays undecided
    (("x",), "log_regex", ["0.2645", "0.2655"], "0.27", "unparsable"),  # a printed tie and a coarser paper: 0.2646 rounds to 0.26
    (("y",), "log_regex", ["0.045", "0.055"], "< 0.05", "unparsable"),  # a print at the bound may lie on either side
])
def test_a_rounded_output_whose_interval_straddles_is_compared_at_its_own_precision(tmp_path, names, kind, interval, target, status):
    o = rounded(tmp_path, *names, kind=kind)
    assert (o.ok, o.interval) == (True, interval), o
    out = OutputResult(id="T001", value=o.value, interval=o.interval)
    row = compare_target(num(target), out, CompareSettings(rounding="reported", threshold=0))
    assert row.status == status, row
    if status == "unparsable":
        assert "not comparable at the printed precision" in row.note, row
    assert (undecided(num(target), out, target_exponent(num(target))) is not None) == (status == "unparsable")  # insufficient_precision


def test_a_rounded_output_decides_when_every_value_agrees(tmp_path):
    strict = CompareSettings(rounding="reported", threshold=0)
    o = rounded(tmp_path, "b", "c")
    out = OutputResult(id="T001", value=o.value, interval=o.interval)
    assert compare_target(num("0.3"), out, strict).status == "match"  # 0.27 to 0.29 all round to 0.3
    assert compare_target(num("< 0.3"), out, strict).status == "match"
    row = compare_target(num("0.35"), out, strict)
    assert (row.status, round(row.deviation, 1)) == ("deviation", 20.0)  # none does: the deviation of the printed sum
    assert compare_target(num("0.35"), out, CompareSettings(rounding="reported", threshold=25)).status == "within"
    o = rounded(tmp_path, "y", kind="log_regex")
    assert compare_target(num("< 0.04"), OutputResult(id="T001", value=o.value, interval=o.interval), strict).status == "deviation"


@pytest.mark.parametrize(("line", "interval", "target", "status"), [
    ("Total: 1,234.5", ["1234.45", "1234.55"], "1,234.50", "match"),  # within rounding, at the output's precision
    ("Total: 1,234.5", ["1234.45", "1234.55"], "1,234.5", "match"),
    ("Total: 1,234.5", ["1234.45", "1234.55"], "1,234", "unparsable"),  # a tie at the units, and the paper is coarser
    ("Total: 1,234.5", ["1234.45", "1234.55"], "1,234.62", "deviation"),
    ("Total: −0.26", ["-0.265", "-0.255"], "-0.263", "match"),
    ("Total: −0.26", ["-0.265", "-0.255"], "0.263", "deviation"),
    ("Total: 0.26*", ["0.255", "0.265"], "0.263", "match"),
    ("Total: 9.7%", ["9.65", "9.75"], "9.73", "match"),
    ("Total: = 0.26", ["0.255", "0.265"], "0.263", "match"),
    ("Total: 0.26***", ["0.255", "0.265"], "0.26", "match"),
])
def test_a_formatted_console_number_keeps_its_precision(tmp_path, line, interval, target, status):
    (tmp_path / "out.log").write_text(line + "\n")
    o = extract({"artifact_relpath": "out.log", "kind": "log_regex", "selector": {"pattern": r"^Total: (.+)$"}}, tmp_path)
    assert (o.ok, o.interval) == (True, interval), o
    row = compare_target(num(target), OutputResult(id="T001", value=o.value, interval=o.interval), CompareSettings(rounding="reported", threshold=0))
    assert row.status == status, row


def test_a_formatted_console_operand_is_a_number(tmp_path):
    (tmp_path / "out.log").write_text("est = 0.26*\nneg = −0.26\napprox = ~0.26\np = < .001\n")

    def decide(name, op, right):
        side = {"console": {"pattern": rf"^{name} = (.+)$", "artifact_relpath": "out.log"}}
        return extract({"artifact_relpath": "out.log", "kind": "categorical_predicate",
                        "selector": {"conditions": [{"left": side, "op": op, "right": right}], "when_true": "yes", "when_false": "no"}}, tmp_path)

    assert decide("est", ">", "0.2").value == "yes"
    assert decide("est", ">", "0.26").error_code == "insufficient_precision"
    assert decide("neg", "<", "-0.2").value == "yes"
    assert decide("p", "<", "0.05").value == "yes"  # a bound stays a bound
    assert decide("approx", ">", "0").error_code == "invalid_predicate_operand"


def test_a_long_console_print_keeps_its_interval(tmp_path):
    long = "1.0000000000000000000000000001"  # 29 significant digits: more than the default decimal context holds
    (tmp_path / "out.log").write_text(f"v = {long}\n")
    side = {"console": {"pattern": r"^v = (.+)$", "artifact_relpath": "out.log"}}
    o = extract({"artifact_relpath": "out.log", "kind": "categorical_predicate",
                 "selector": {"conditions": [{"left": side, "op": "=", "right": long}], "when_true": "yes", "when_false": "no"}}, tmp_path)
    assert o.error_code == "insufficient_precision", o


def test_a_console_print_with_fewer_decimals_is_checked_at_its_own_precision(confined, pkg_a, tmp_path):
    code = writes(out__log="F = 0.26\nF = 0.26\nmodel 2\nF = 0.26\np = 0.05\n")
    m = mapping(artifact_relpath="out.log", kind="log_regex", selector={"pattern": r"^F = ([0-9.]+)$", "after": {"pattern": "^model 2$"}})
    same = {k: m[k] for k in ("artifact_relpath", "kind", "selector")}
    p = mapping("T005", artifact_relpath="out.log", kind="log_regex", selector={"pattern": r"^p = ([0-9.]+)$"})
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()],
                       mappings=[m, mapping("T002", **same), mapping("T003", **same), mapping("T004", **same), p],
                       targets=[target("0.263"), target("0.26"), target("0.268"), target("0.27"), target("0.05", comparator="<")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    c = claim(v)  # 0.263 is one of the values the console's 0.26 stands for
    assert (c["status"], c["match_basis"], c["observed_raw"]) == ("verified_within_rounding", "rounded", "0.26")
    assert "Agrees at the precision the output prints: it may stand for any value from 0.255 to 0.265, the paper's 0.263 among them." in c["reason"]
    assert (claim(v, "T002")["status"], claim(v, "T002")["match_basis"]) == ("verified", "exact")
    assert claim(v, "T003")["status"] == "failed_verification"  # 0.268 rounds to 0.27
    c = claim(v, "T004")  # 0.27 at the console's own precision
    assert c["status"] == "failed_verification" and "Differs at the precision the output prints" in c["reason"]
    assert (claim(v, "T005")["status"], claim(v, "T005")["blocker_code"]) == ("unverifiable_blocked", "insufficient_precision")  # 0.05 vs < 0.05
    assert v["package_status"] == "partial_reproduction"


# ---------- derived values ----------

TABLE = "term,M1,M2\nhum,1.17,NA\nstatus,0.3,0.2\noutcome,-1.1,-1.12\nbias,-1.05,-0.77\ntransp,0.53,0.52\n"


def term(row, col="M1", **kw):
    return {"cell": {"row": row, "col": col}} | kw


def derived(tmp_path, **selector):
    (tmp_path / "t.csv").write_text(TABLE)
    return extract({"artifact_relpath": "t.csv", "kind": selector.pop("kind", "derived_value"), "selector": selector}, tmp_path)


def test_a_linear_combination_is_exact_and_keeps_the_rounding_of_its_cells(tmp_path):
    o = derived(tmp_path, terms=[term("hum"), term("status")])
    assert (o.ok, o.value, o.raw_token, o.interval) == (True, 1.47, "1.47", ["1.415", "1.525"])  # 0.3 is 0.25 to 0.35
    assert o.operand_values == [("1.47", "1×1.17 + 1×0.3")]
    o = derived(tmp_path, terms=[term("outcome", weight="-1"), term("bias", abs=True), term("transp")])
    assert (o.raw_token, o.interval, o.operand_values[0][1]) == ("2.68", ["2.62", "2.74"], "-1×-1.1 + 1×|-1.05| + 1×0.53")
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
    m = mapping(artifact_relpath="t.csv", kind="derived_value", selector={"terms": [term("hum"), term("transp")]}, confirmed_by="LW")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(t__csv=TABLE)}, entrypoints=[py()],
                       mappings=[m, mapping("T002", artifact_relpath="t.csv", kind="derived_value", selector=selector),
                                 mapping("T003", artifact_relpath="t.csv", kind="derived_value", selector=selector, confirmed_by="LW"),
                                 mapping("T004", artifact_relpath="t.csv", kind="derived_value", selector=selector, confirmed_by="LW")],
                       targets=[target("1.7"), target("1.5"), target("1.47"), target("1.5", comparator="~")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    v = verdict_of(confined, url)
    c = claim(v)
    assert (c["status"], c["match_basis"], c["observed_raw"]) == ("verified", "exact", "1.70")  # every value from 1.69 to 1.71 rounds to 1.7
    assert c["derivation"] == "1×1.17 + 1×0.53 = 1.70 (cells of t.csv, known to lie in [1.69, 1.71])" and "Derived from the authors' output" in c["reason"]
    assert claim(v, "T002")["judged_by"] == "Judged by a person"
    # 0.3 may stand for 0.25 to 0.35, so the sum for 1.415 to 1.525: the paper's 1.47 and ~1.5 are among those values
    for t in ("T003", "T004"):
        c = claim(v, t)
        assert (c["status"], c["match_basis"]) == ("verified_within_rounding", "rounded"), c
        assert "Agrees at the precision the output prints: it may stand for any value from 1.415 to 1.525" in c["reason"]
    report(confined, url)
    assert "1×1.17 + 1×0.53 = 1.70" in pkg_a.path("report.html").read_text()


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


def test_reviewing_a_suggested_blocker_changes_the_judge(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], targets=[target("42"), target("0.08")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    before = verdict_of(confined, url)
    s = suggest(confined, url, NOT_COMPUTED | {"origin": "declared", "accepted_by": "someone"})
    assert s["suggested_blockers"] == [NOT_COMPUTED | {"entrypoint": None, "origin": "assistant", "accepted_by": None, "accepted_at": None}]
    # blockers change no run: original_code.json stays the run's launch evidence apart from them
    assert confined.get(url + "/evidence").json()["stale"] == []
    v = verdict_of(confined, url)
    assert v["package_status"] == before["package_status"] == "reproduced_original"
    assert v["judged_by"] == "Judged by AI" and before["judged_by"] == "Judged by a person"
    assert claim(v, "T002")["blocker_code"] == "not_computed_by_code"
    assert claim(v)["suggested_blocker"] is None and v["blockers"] == [] and len(v["suggested_blockers"]) == 1
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert "Judged by AI" in html
    group = html[html.index('<h3 id="not-checked">'):]
    group = group[group.index("Not computed by the authors&#39; code"):]
    assert 'id="target-T002"' in group[:group.index("</div>")] and "(suggested by the AI model, not individually confirmed)" in html

    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    problem(confined.post(url + "/original-code/suggested-blockers/0:accept", json={"expected_spec_sha256": "sha256:" + "0" * 64, "accepted_by": "LW"}),
            409, "mapping_stale")
    problem(confined.post(url + "/original-code/suggested-blockers/1:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"}), 404, "not_found")
    r = confined.post(url + "/original-code/suggested-blockers/0:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"})
    assert r.status_code == 200, r.text
    b, = r.json()["blockers"]
    assert (b["origin"], b["accepted_by"], r.json()["suggested_blockers"]) == ("declared", "LW", [])
    # accepting needs no new run, but the report made before it is out of date: the verdict uses the current blockers
    assert confined.get(url + "/evidence").json()["stale"] == []
    problem(confined.put(url + "/archive"), 409, "report_stale")
    v = verdict_of(confined, url)
    assert (claim(v, "T002")["status"], claim(v, "T002")["blocker_code"]) == ("unverifiable_blocked", "not_computed_by_code")
    assert claim(v)["status"] == "verified" and v["judged_by"] == "Judged by a person"
    # an acceptance survives a person's save of the same blocker, but can't be written by hand
    s = confined.get(url + "/original-code").json()
    assert confined.put(url + "/original-code", json=s).json()["blockers"][0]["accepted_by"] == "LW"
    s["blockers"][0]["detail"] = "changed"
    assert confined.put(url + "/original-code", json=s).json()["blockers"][0]["accepted_by"] is None


def test_blockers_are_not_launch_evidence_but_mappings_are(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "n"})], targets=[target("42"), target("0.08")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    stale = lambda: confined.get(url + "/evidence").json()["stale"]  # noqa: E731
    s = suggest(confined, url, NOT_COMPUTED)
    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    assert confined.post(url + "/original-code/suggested-blockers/0:dismiss", json={"expected_spec_sha256": sha}).status_code == 200
    s = confined.get(url + "/original-code").json()
    s["blockers"] = [NOT_COMPUTED]
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert stale() == [] and claim(verdict_of(confined, url), "T002")["blocker_code"] == "not_computed_by_code"
    # a run recorded before blockers were left out holds the hash of the file's bytes: current while the bytes are
    from reprocrowd import evidence, jobs
    from reprocrowd.package import sha256_file
    run = next(j for j in reversed(jobs.list_jobs(pkg_a)) if j.type == "run")
    path = pkg_a.path(f"jobs/{run.id}.json")
    record = json.loads(path.read_text())
    record["result"]["snapshot"]["original_code.json"] = "sha256:" + sha256_file(pkg_a.path("original_code.json"))
    path.write_text(json.dumps(record))
    assert evidence.snapshot(pkg_a)["original_code.json"].startswith("launch2-sha256:")
    assert stale() == []
    s["blockers"] = []
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert stale() == ["original_code.json"]  # an old record can't tell which bytes changed
    # where the authors' deposit can be obtained changes no run: it can be added after the run (repairs/patch.json names it)
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded" and stale() == []
    s = confined.get(url + "/original-code").json()
    s["source_bundle"] |= {"source_url": "https://example.org/other", "record_id": "10.5281/zenodo.2", "commit": "abc"}
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert stale() == []
    # a run recorded with the earlier launch hash (blockers left out, the locator not): current while that hash is the same
    run = next(j for j in reversed(jobs.list_jobs(pkg_a)) if j.type == "run")
    path = pkg_a.path(f"jobs/{run.id}.json")
    record = json.loads(path.read_text())
    data = json.loads(pkg_a.path("original_code.json").read_bytes())
    earlier = "launch-" + canonical_sha256({k: v for k, v in data.items() if k not in ("blockers", "suggested_blockers")})
    record["result"]["snapshot"]["original_code.json"] = earlier
    path.write_text(json.dumps(record))
    assert stale() == []
    s["source_bundle"]["source_url"] = "https://example.org/third"
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert stale() == ["original_code.json"]
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded" and stale() == []
    # a mapping is launch evidence
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded" and stale() == []
    s = confined.get(url + "/original-code").json()
    s["mappings"].append(mapping("T002", artifact_relpath="res.csv", selector={"row": 1, "col": "n"}))
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert stale() == ["original_code.json"] and verdict_of(confined, url)["package_status"] == "stale_or_invalid"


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
    assert (o.ok, o.raw_token, o.interval) == (True, "5.00", ["4.99", "5.01"])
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


def test_a_record_without_the_logs_its_console_operands_read_is_invalid(confined, pkg_a, tmp_path):
    code = writes(t__csv=CSV) + "\nprint('[1] \"Pooled AIC\"')\nprint('[1] 13131.12')\nprint('[1] \"Pooled AIC\"')\nprint('[1] 13136.12')\n"
    aic = {"conditions": [{"left": console(1, artifact_relpath=None), "op": "<", "right": console(2, artifact_relpath=None)}],
           "when_true": "favors M1", "when_false": "not"}
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()],
                       mappings=[mapping(artifact_relpath="t.csv", kind="categorical_predicate", selector=aic, confirmed_by="LW")],
                       targets=[target("favors M1", type="categorical")])
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    assert claim(verdict_of(confined, url))["status"] == "verified"
    # delete the evidence of the log from every copy of the record: the verdict must not trust a tampered log it no longer checks
    job = next(pkg_a.path("jobs").glob("*/attempt.json")).parent
    attempt = json.loads((job / "attempt.json").read_text())
    for repeat in attempt["runs"]:
        for x in repeat["extractions"]:
            del x["operand_artifacts"]
        record = job / f"extraction_run{repeat['run']}.json"
        record.write_text(json.dumps(json.loads(record.read_text()) | {"entries": repeat["extractions"]}))
    (job / "attempt.json").write_text(json.dumps(attempt))
    (job / "extraction.json").write_text(json.dumps({"run": len(attempt["runs"]), "entries": attempt["runs"][-1]["extractions"]}))
    log = job / "artifacts" / "run2" / "E01" / "stdout.log"
    log.write_text(log.read_text().replace("13136.12", "13131.00"))
    v = verdict_of(confined, url)
    assert v["package_status"] == "stale_or_invalid" and "every log its console operands read" in v["reason"], v["reason"]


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


def test_a_weight_scales_the_rounding_error(tmp_path):
    # 1.17 stands for 1.165 to 1.175; ten times it for 11.65 to 11.75
    assert derived(tmp_path, terms=[term("hum", weight="10")]).interval == ["11.65", "11.75"]
    assert derived(tmp_path, terms=[term("hum", weight="0.5")]).interval == ["0.5825", "0.5875"]


def test_a_grouped_console_number_keeps_its_precision(tmp_path):
    (tmp_path / "out.log").write_text("[1] 1,250.50\n")
    o = extract({"artifact_relpath": "out.log", "kind": "log_regex", "selector": {"pattern": r"^\[1\] ([0-9,.]+)$"}}, tmp_path)
    assert (o.ok, o.value, o.interval) == (True, 1250.5, ["1250.495", "1250.505"])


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


def test_integer_cells_of_a_derived_value_are_counts_taken_as_written(tmp_path):
    (tmp_path / "n.csv").write_text("term,n\nwave1,578\nwave2,578\n")
    o = extract({"artifact_relpath": "n.csv", "kind": "derived_value",
                 "selector": {"terms": [{"cell": {"row": "wave1", "col": "n"}}, {"cell": {"row": "wave2", "col": "n"}}]}}, tmp_path)
    assert o.ok and o.value == 1156 and o.interval is None  # exact: compared as a point


def test_percent_outputs_scale_exactly_and_a_missing_unit_is_not_a_precision_problem():
    from reprocrowd.compare import compare_target, undecided
    from reprocrowd.verdict import number_basis
    pct = dict(type="number", description="Share", unit="%", unreferenced=True, note="fixture")
    t = Target(id="T001", expected="9.7", printed="9.7", **pct)
    assert number_basis(t, OutputResult(id="T001", value="0.0970000000000000000000000000001", unit="proportion")) == "rounded"
    # 0.00 is ±0.005% as a percentage but ±0.5% as a proportion: without a unit it can't be compared
    for printed in ("0.00", "0.1"):
        t = Target(id="T001", expected=printed, printed=printed, **pct)
        row = compare_target(t, OutputResult(id="T001", value=0.0, interval=["-0.005", "0.005"]), CompareSettings(threshold=0))
        assert row.status == "unparsable" and "percentage or a proportion" in row.note


def test_intervals_stay_exact_for_long_and_large_numbers():
    from decimal import Decimal
    from reprocrowd.numbers import decide_interval, printed_interval
    value = Decimal("0." + "1" * 205)
    lo, hi = printed_interval(value, -205)
    assert lo < value < hi
    lo, hi = Decimal("9" * 250 + ".99"), Decimal("9" * 250 + ".999")
    assert decide_interval(Decimal("1e250"), "=", -2, lo, hi) is None


def test_a_derived_value_outside_the_float_range_fails_its_extraction(tmp_path):
    (tmp_path / "big.csv").write_text("term,v\na,1e308\nb,1e308\n")
    o = extract({"artifact_relpath": "big.csv", "kind": "derived_value",
                 "selector": {"terms": [{"cell": {"row": "a", "col": "v"}}, {"cell": {"row": "b", "col": "v"}}]}}, tmp_path)
    assert not o.ok and o.error_code == "invalid_predicate_operand"


def test_a_strict_bound_operand_decides_its_own_bound(tmp_path):
    (tmp_path / "stdout.log").write_text("p-value: < 0.05\n")
    sel = {"conditions": [{"left": {"console": {"pattern": r"^p-value: (.+)$"}}, "op": "<", "right": "0.05"}],
           "when_true": "significant", "when_false": "not significant"}
    o = extract({"artifact_relpath": "stdout.log", "kind": "categorical_predicate", "selector": sel}, tmp_path)
    assert o.ok and o.value == "significant", o.error_detail


def test_the_tolerance_decides_an_interval_only_when_its_whole_range_agrees():
    from reprocrowd.compare import compare_target
    props = dict(type="number", description="Mean", unreferenced=True, note="fixture")
    t = Target(id="T001", expected="0.263", printed="0.263", **props)
    # 0.26 stands for 0.255-0.265, the paper's 0.263 among them: a match within rounding, before any tolerance
    assert compare_target(t, OutputResult(id="T001", value=0.26, interval=["0.255", "0.265"]), CompareSettings(threshold=5)).status == "match"
    # 0.265 stands for 0.2645-0.2655: some values round to the paper's 0.27, some don't, and all are within 5% of it
    coarse = Target(id="T001", expected="0.27", printed="0.27", **props)
    assert compare_target(coarse, OutputResult(id="T001", value=0.265, interval=["0.2645", "0.2655"]), CompareSettings(threshold=5)).status == "within"
    # 0.25 stands for 0.245-0.255: none rounds to 0.263; only the top of the range is within 5% of it
    row = compare_target(t, OutputResult(id="T001", value=0.25, interval=["0.245", "0.255"]), CompareSettings(threshold=5))
    assert row.status == "unparsable" and "tolerance" in row.note
    t = Target(id="T001", expected="5", printed="5", unit="%", **props)
    assert compare_target(t, OutputResult(id="T001", value="n/a"), CompareSettings()).status == "unparsable"


@pytest.mark.parametrize(("value", "threshold", "description", "status"), [
    # 0.155-0.165 only touches the values that round to 0.17, at the tie: rounding says deviation, then the tolerance decides
    (0.16, 5, "F", "unparsable"),  # 0.155 is 8.8% from 0.17, 0.165 is 2.9%: partly within 5%
    (0.165, 10, "F", "within"),  # every value is within 10%, whichever the output prints
    (0.16, 2, "F", "deviation"),  # none is within 2%
    (0.165, 10, "AIC", "deviation"),  # a likelihood criterion gets no tolerance
])
def test_the_tolerance_on_an_interval_is_that_of_every_value_it_may_stand_for(value, threshold, description, status):
    t = num("0.17")
    t = t.model_copy(update={"description": description})
    row = compare_target(t, OutputResult(id="T001", value=value, interval=["0.155", "0.165"]), CompareSettings(rounding="reported", threshold=threshold))
    assert row.status == status, row
    assert ("partly within the tolerance" in row.note) == (status == "unparsable")
    assert "differs at the precision the output prints" in row.note


def test_a_bound_on_an_interval_gets_no_tolerance():
    out = OutputResult(id="T001", value=0.06, interval=["0.055", "0.065"])
    assert compare_target(num("< 0.05"), out, CompareSettings(rounding="reported", threshold=50)).status == "deviation"


def test_combinations_stay_exact_beyond_200_digits(tmp_path):
    long = "0." + "1" * 250
    (tmp_path / "t.csv").write_text(f"term,v\na,{long}\nb,1\n")
    o = extract({"artifact_relpath": "t.csv", "kind": "derived_value",
                 "selector": {"terms": [{"cell": {"row": "a", "col": "v"}}, {"cell": {"row": "b", "col": "v"}}]}}, tmp_path)
    assert o.ok and o.raw_token == "1." + "1" * 250


def test_only_a_declarable_suggestion_can_be_accepted(confined, pkg_a, tmp_path):
    url = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n1\n")}, entrypoints=[py()], mappings=[],
                    targets=[target("1")])[0]
    suggest(confined, url, {"code": "missing_runtime", "detail": "no R", "target_ids": ["T001"]})
    sha = confined.get(url + "/original-code/mappings").json()["spec_sha256"]
    problem(confined.post(url + "/original-code/suggested-blockers/0:accept", json={"expected_spec_sha256": sha, "accepted_by": "LW"}),
            422, "blocker_not_declarable")


# ---------- derived aggregates ----------


def test_range_from_four_html_cells_matches_both_printed_endpoints(tmp_path):
    rows = "".join(f"<tr><td>{label}</td><td>{value}</td></tr>" for label, value in zip("abcd", (".37", ".35", ".38", ".36")))
    (tmp_path / "report.html").write_text("<table><tr><td>Other</td></tr></table>"
                                          f"<table><tr><th>Pair</th><th>r</th></tr>{rows}</table>")
    operands = [{"row": label, "col": "r", "table_index": 1} for label in "abcd"]
    for aggregate, printed, interval in [("min", ".35", ["0.345", "0.355"]), ("max", ".38", ["0.375", "0.385"])]:
        m = mapping(kind="derived_value", artifact_relpath="report.html", selector={"aggregate": aggregate, "operands": operands})
        o = extract(m, tmp_path)
        assert (o.ok, o.value, o.interval) == (True, float(printed), interval)
        assert o.operand_values[0][1].count("report.html, table_index=1") == 4
        out = OutputResult(id="T001", value=o.value, interval=o.interval)
        assert compare_target(num(printed), out, CompareSettings(rounding="reported", threshold=0)).status == "match"


def test_extreme_endpoints_can_come_from_different_sources(tmp_path):
    (tmp_path / "stdout.log").write_text("estimate = 0.3\np = < .01\n")
    cell = {"row": "status", "col": "M1"}  # exact 0.3 in an aggregate
    log = {"console": {"pattern": "^estimate = (.+)$"}}  # 0.25 to 0.35
    for aggregate, interval in [("min", ["0.25", "0.3"]), ("max", ["0.3", "0.35"])]:
        o = derived(tmp_path, aggregate=aggregate, operands=[cell, log])
        assert (o.value, o.interval, set(o.operand_artifacts)) == (0.3, interval, {"stdout.log"})
    bound = {"console": {"pattern": "^p = (.+)$"}}
    assert derived(tmp_path, aggregate="max", operands=[cell, bound]).error_code == "invalid_predicate_operand"
    o = derived(tmp_path, aggregate="count", conditions=[{"left": bound, "op": "<", "right": ".01"}])
    assert (o.value, o.interval) == (1, None)


def test_count_uses_exact_csv_p_values_and_blocks_on_a_coarse_print(confined, pkg_a, tmp_path):
    csv = "pair,p\na,.002\nb,.010\nc,.03\nd,.0099\ne,.5\nf,.001\n"
    conditions = [{"left": {"row": label, "col": "p"}, "op": "<", "right": ".01"} for label in "abcdef"]
    count = mapping(kind="derived_value", artifact_relpath="p.csv", selector={"aggregate": "count", "conditions": conditions})
    (tmp_path / "p.csv").write_text(csv)
    o = extract(count, tmp_path)
    assert (type(o.value), o.value, o.raw_token, o.interval) == (int, 3, "3", None)
    coarse = {"left": {"console": {"pattern": "^p = (.+)$"}}, "op": "<", "right": ".01"}
    blocked = count | {"target_id": "T002", "selector": {"aggregate": "count", "conditions": [conditions[2], coarse]}}
    code = writes(p__csv=csv) + "print('p = .01')\n"
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, entrypoints=[py()], mappings=[count, blocked],
                       targets=[target("3"), target("0")])
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    c = claim(v)
    assert (c["status"], c["match_basis"]) == ("verified", "exact")
    assert c["derivation"].count(" < .01") == 6 and ") = 3 (cells of p.csv)" in c["derivation"]
    c = claim(v, "T002")
    assert (c["status"], c["blocker_code"]) == ("unverifiable_blocked", "insufficient_precision")


def test_aggregates_enforce_kind_shape_and_size():
    cell = {"row": "a", "col": "p"}
    condition = {"left": cell, "op": "<", "right": ".01"}
    for selector, message in [
        ({"aggregate": "mean", "operands": [cell]}, "aggregate must be min, max or count"),
        ({"aggregate": "max", "operands": [cell] * 33}, "at most 32"),
        ({"aggregate": "count", "conditions": [condition] * 33}, "at most 32"),
        ({"aggregate": "min", "operands": []}, "at least 1"),
        ({"aggregate": "min", "operands": [cell], "terms": [term("a")]}, "Extra inputs"),
    ]:
        with pytest.raises(ValidationError, match=message):
            ExtractionMapping.model_validate(mapping(kind="derived_value", selector=selector))
