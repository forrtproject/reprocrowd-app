import pytest
from decimal import Decimal

from reprocrowd.numbers import parse_printed, round_to
from reprocrowd.compare import compare, compare_target
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.schemas.comparison import CompareSettings, absolute_text, units_text


@pytest.mark.parametrize("token,value,exponent", [(".17", ".17", -2), ("0.1700", ".17", -4),
    ("1.20e-5", ".000012", -7), ("1.2e3", "1200", 2), ("−.30", "-.30", -2), ("1,234", "1234", 0)])
def test_printed(token, value, exponent):
    parsed = parse_printed(token)
    assert parsed.value == Decimal(value) and parsed.quantum == exponent


def row(expected, value, **kwargs):
    t = Target(id="T001", type="number", description="value", expected=expected,
               unreferenced=True, note="test", **kwargs)
    return compare_target(t, OutputResult(id=t.id, value=value), CompareSettings())


def test_precision_and_ties():
    assert row("1.2e-5", 9e-5).status == "deviation"
    assert row("1.2e-5", 1.24e-5).status == "match"
    assert row(".170", .1749).status == "partial"
    assert row(".170", .1704).status == "match"
    assert row("~10.0", 10.4).status == "partial"
    assert row("<.001", .001001).status == "deviation"
    # A tie matches either neighbour: authors' software rounds half-up or half-even.
    for printed, value in ((".12", .125), (".13", .125), ("2.67", 2.675), ("2.68", 2.675), ("-2.67", -2.675), ("-2.68", -2.675)):
        assert row(printed, value).status == "match", (printed, value)
    assert row("2.68", 2.6749).status == "rounding_match"  # not a tie
    assert "2.67 or 2.68 (tie)" in row("2.68", 2.675).reproduced_text
    assert row("<=.05", .055).status == "match" and row("<=.05", .0551).status != "match"
    assert row(">=.06", .055).status == "match" and row(">=.06", .0549).status != "match"
    assert row(.17, .1704, decimals=2).status == "match"
    assert row(.17, .1704).precision == "inferred"
    assert round_to(Decimal("1200"), 2) == Decimal("1.2e3")


def test_comparison_keeps_the_digits_that_decide_a_strict_bound():
    value = 0.0499999999
    scalar = row("<.05", value)
    assert scalar.status == "match" and scalar.reproduced_text == "0.0499999999 (unrounded)"
    share = Target(id="T001", type="number", description="share", expected=">5", unit="%", unreferenced=True, note="test")
    observed = OutputResult(id=share.id, value=.0501, unit="proportion")
    assert compare_target(share, observed, CompareSettings(rounding=0)).reproduced_text == "5.0100% (0.0501 as a proportion)"
    t = Target(id="T001", type="table", description="p", expected=[["<.05"]], unreferenced=True, note="test")
    table = compare_target(t, OutputResult(id=t.id, table=[[value]]), CompareSettings())
    assert table.status == "match" and table.cells[0][0].reproduced == str(value)


@pytest.mark.parametrize("printed,value,status,units", [
    ("0.42", .4249, "match", 0), ("0.42", .43, "rounding_match", 1), ("0.42", .41, "rounding_match", 1), ("0.42", .44, "partial", 2),
    ("0.42", .40, "partial", 2), ("0.42", .47, "partial", 5), ("0.42", .48, "deviation", 6), ("0.42", .37, "partial", 5), ("0.42", .36, "deviation", 6),
    ("0.170", .176, "deviation", 6), ("78.3", 79.12, "deviation", 8), ("0.011", .0119, "rounding_match", 1), ("-0.42", -.43, "rounding_match", 1),
    ("0.49", .50, "rounding_match", 1), ("9.9", 10.0, "rounding_match", 1), ("0.99", 1.04, "partial", 5),  # numeric distance, across a carry
    ("0.42", .475, "partial", 5), ("0.42", .4751, "deviation", 6), ("0.42", .425, "match", 0), ("0.42", .435, "rounding_match", 1),  # the smaller distance at a tie
    # integers have no rounding match
    ("91", 91.4, "match", 0), ("91", 90, "partial", 1), ("91", 96, "partial", 5), ("91", 97, "deviation", 6), ("1234", 1235, "partial", 1), ("1234", 1240, "deviation", 6),
    ("91.0", 91.1, "rounding_match", 1), ("42%", 43, "partial", 1), ("42.0%", 42.1, "rounding_match", 1),
    # scientific notation: decimals in the mantissa
    ("1.2e3", 1300, "rounding_match", 1), ("1.2e3", 1700, "partial", 5), ("1.2e3", 1800, "deviation", 6), ("12e2", 1300, "partial", 1),
    ("1.2e-3", .0013, "rounding_match", 1), ("12e-4", .0013, "partial", 1),
    # one significant digit: the last digit is also the leading one
    ("5", 2.64, "deviation", 2), ("5", 6, "partial", 1), ("5", 7, "deviation", 2), ("0.5", .6, "rounding_match", 1), ("0.5", .7, "deviation", 2),
    (".05", .06, "rounding_match", 1), (".05", .07, "deviation", 2), ("0.001", .003, "deviation", 2), ("9", 10, "partial", 1), ("9", 8, "partial", 1),
    ("~80", 90, "partial", 1), ("~80", 100, "deviation", 2),
    ("0.50", .55, "partial", 5), ("50", 55, "partial", 5), ("10", 15, "partial", 5),  # printed zeros count
    # a printed zero has no significant digit: only its neighbours
    ("0.00", .004, "match", 0), ("0.00", .01, "rounding_match", 1), ("0.00", -.01, "rounding_match", 1), ("0.00", .02, "deviation", 2), ("0", 1, "partial", 1), ("0", 2, "deviation", 2),
    # opposite signs, neither of them zero
    ("0.01", -.004, "deviation", 1), ("0.01", .0, "rounding_match", 1), ("-0.42", .42, "deviation", 84), ("0.02", -.02, "deviation", 4),
])
def test_a_number_is_judged_by_units_of_its_last_digit(printed, value, status, units):
    r = row(printed, value)
    assert (r.status, r.units_off) == (status, units)
    strict = compare_target(Target(id="T001", type="number", description="value", expected=printed, unreferenced=True, note="test"),
                            OutputResult(id="T001", value=value), CompareSettings(rounding_match=False, partial_units=0))
    assert strict.status == ("match" if status == "match" else "deviation") and strict.units_off == units


def test_errors_are_recorded_and_relative_error_decides_nothing():
    r = row("1234", 1240)
    assert (r.status, r.absolute_error, r.units_off) == ("deviation", 6, 6) and r.relative_error == pytest.approx(.486, abs=.001)
    assert row("0.02", .03).relative_error == pytest.approx(50) and row("0.02", .03).status == "rounding_match"
    zero = row("0.00", .01)
    assert (zero.absolute_error, zero.relative_error) == (.01, None)  # infinite
    assert row("0.42", .42).relative_error == 0
    t = Target(id="T001", type="table", description="d", unreferenced=True, note="test",
               expected=[["", "M", "CI"], ["a", "1.00", "0.42 [0.10, 0.70]"], ["b", "100", "text"], ["c", "0.00", "2"]])
    out = [["", "M", "CI"], ["a", 1.04, "0.42 [0.11, 0.79]"], ["b", 102, "text"], ["c", .01, 2]]
    r = compare_target(t, OutputResult(id=t.id, table=out), CompareSettings())
    parts = r.cells[1][2].parts
    assert [(p.status, p.units_off) for p in parts] == [("match", 0), ("rounding_match", 1), ("deviation", 9)]
    assert r.cells[1][2].units_off == r.units_off == 9 and units_text(r.cells[1][2], "reported") == "off by up to 9 in the last digit"
    assert (r.status, r.units_off, r.absolute_error) == ("deviation", 9, 2) and r.relative_error == pytest.approx(12.857, abs=.001)
    r = compare_target(t, OutputResult(id=t.id, table=[["", "M", "CI"], ["a", 1, "0.42 [0.10, 0.70]"], ["b", 100, "text"], ["c", 0, 2]]), CompareSettings())
    assert (r.status, r.units_off, r.absolute_error, r.relative_error) == ("match", None, None, None)


def test_a_rounding_match_counts_as_a_match_and_keeps_its_own_status():
    """Paper 0.42: 0.41 and 0.43 are green in every total, but told apart from exact matches."""
    from reprocrowd import badges, revision
    from reprocrowd.schemas.comparison import matched_count

    targets = [Target(id=i, type="number", description=i, expected="0.42", unreferenced=True, note="test") for i in ("T001", "T002")]
    targets.append(Target(id="T003", type="table", description="d", expected=[["0.42", "0.42"], ["0.42 (0.10)", "1"]], unreferenced=True, note="test"))
    result = compare(targets, {"results": [{"id": "T001", "value": .42}, {"id": "T002", "value": .43},
                                           {"id": "T003", "table": [[.42, .41], ["0.43 (0.10)", 1]]}]}, CompareSettings())
    assert [(r.status, r.units_off) for r in result.rows] == [("match", 0), ("rounding_match", 1), ("rounding_match", 1)]
    assert {units_text(r, "reported") for r in result.rows[1:]} == {"off by 1 in the last digit"}
    assert result.summary == {"match": 1, "rounding_match": 2} and matched_count(result.summary) == 3
    assert (result.rows[2].matched, result.rows[2].total) == (4, 4) and result.table_cells.matched == 4
    assert badges.recreation(result).level == "earned" and "3 of 3" in badges.recreation(result).line
    assert not revision.REVIEW_STATUSES & {r.status for r in result.rows}  # nothing for an informed revision
    strict = compare(targets, {"results": [{"id": "T002", "value": .43}]}, CompareSettings(rounding_match=False, partial_units=0))
    assert strict.rows[1].status == "deviation"  # as an original-code verdict compares
    worst = compare(targets[2:], {"results": [{"id": "T003", "table": [[.43, .44], ["0.42 (0.10)", 1]]}]}, CompareSettings()).rows[0]
    assert (worst.status, worst.units_off, worst.matched) == ("partial", 2, 3)


def test_a_combined_approximate_integer_is_off_in_its_tens_digit():
    t = Target(id="T001", type="table", description="d", expected=[["~80 (0.42)", "80 (0.42)"]], unreferenced=True, note="test")
    cells = compare([t], {"results": [{"id": "T001", "table": [["90 (0.42)", "81 (0.42)"]]}]}, CompareSettings()).rows[0].cells[0]
    assert [units_text(c, "reported") for c in cells] == ["off by 1 in the tens digit", "off by 1 in the last digit"]


def test_a_fixed_number_of_decimals_sets_the_unit():
    def at(rounding, printed, value):
        t = Target(id="T001", type="number", description="value", expected=printed, unreferenced=True, note="test")
        r = compare_target(t, OutputResult(id="T001", value=value), CompareSettings(rounding=rounding))
        return r.status, r.units_off
    assert at(3, "2.31", 2.3149) == ("partial", 5) and at(1, "2.31", 2.44) == ("rounding_match", 1)
    assert at(4, "0.05", .0504) == ("partial", 4)  # 0.0500 has three significant digits
    assert at(0, "0.42", 1.9) == ("deviation", 2) and at(0, "0.42", 1.2) == ("partial", 1)  # no decimal is compared
    assert at(2, "5", 5.01) == ("partial", 1)  # none is printed


def test_bounds_and_information_criteria():
    for printed, value, status in (("<.05", .049, "match"), ("<.05", .0501, "deviation"), ("<.05", .06, "deviation"), (">10", 9, "deviation"),
                                   ("<=.05", .06, "deviation"), (">=.05", .04, "deviation")):
        r = row(printed, value)
        assert r.status == status, (printed, value)
        assert (r.absolute_error is None) == (status == "match")  # a satisfied bound has no error
    # Units of the last digit don't depend on the scale of a likelihood, so these need no rule of their own.
    for value, status in ((13131.2, "match"), (13133, "partial"), (13036.5, "deviation")):
        t = Target(id="T001", type="number", description="AIC for model 1", expected="13131", unreferenced=True, note="test")
        assert compare_target(t, OutputResult(id=t.id, value=value), CompareSettings()).status == status


@pytest.mark.parametrize("description,printed,value,noted", [
    ("p value of the t test", ".04", .0501, "below .05 and the reproduced one is not"), ("Interaction, p", ".051", .049, "not below .05 and the reproduced one is below it"),
    ("p value", ".03", .04, None), ("p value", ".049", .06, None),  # both below; a deviation
    ("Mean pain", ".04", .0501, None), ("Effects with p < .05", ".04", .0501, None),
])
def test_a_p_value_a_little_off_that_crosses_05_is_noted(description, printed, value, noted):
    t = Target(id="T001", type="number", description=description, expected=printed, unreferenced=True, note="test")
    note = compare_target(t, OutputResult(id="T001", value=value), CompareSettings()).note
    assert (noted in note) if noted else note is None
    if noted:
        t = Target(id="T001", type="table", description="d", expected=[["", "M", "p"], ["a", "1.0", printed]], unreferenced=True, note="test")
        r = compare_target(t, OutputResult(id="T001", table=[["", "M", "p"], ["a", 1.0, value]]), CompareSettings())
        assert noted in r.cells[1][2].reason and noted in r.note


def test_table_operators_and_scientific():
    t = Target(id="T001", type="table", description="table", expected=[["≤ .05", "1.2e-5"]], unreferenced=True, note="test")
    r = compare_target(t, OutputResult(id=t.id, table=[[.03, 9e-5]]), CompareSettings())
    assert [c.status for c in r.cells[0]] == ["match", "deviation"]
    assert r.cells[0][0].comparator == "<=" and r.cells[0][1].quantum == -6


def test_api_normalization_and_contradictions(client, pkg):
    url = f"/v1/packages/{pkg}/targets"
    base = dict(type="number", description="value", unreferenced=True, note="test")
    r = client.post(url, json=base | {"expected": "0.1700"})
    assert r.status_code == 201, r.text
    assert (r.json()["expected"], r.json()["printed"], r.json()["decimals"]) == (.17, "0.1700", 4)
    for bad in ({"expected": .17, "printed": ".18"}, {"expected": "<.001", "comparator": ">"},
                {"expected": ".170", "decimals": 2}):
        r = client.post(url, json=base | bad)
        assert r.status_code == 422 and r.json()["code"] == "target_contradiction", r.text
    assert client.post(url, json=base | {"expected": "1,5"}).status_code == 422
    for bad in ("0,512", "12,34", "1,2345"):  # decimal commas or malformed grouping never become integers
        assert client.post(url, json=base | {"expected": bad}).status_code == 422, bad
    r = client.post(url, json=base | {"expected": "12,345.60"})
    assert (r.json()["expected"], r.json()["printed"]) == (12345.6, "12345.60")
    r = client.patch(url + "/T001", json={"expected": ".170"})
    assert r.status_code == 200, r.text
    assert r.json()["item"]["printed"] == ".170" and r.json()["item"]["decimals"] == 3


def test_edited_operator_replaces_stored_comparator(client, pkg):
    url = f"/v1/packages/{pkg}/targets"
    base = dict(type="number", description="bound", unreferenced=True, note="test")
    assert client.post(url, json=base | {"expected": "> .10"}).status_code == 201
    r = client.patch(url + "/T001", json={"expected": "< .05"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["comparator"], r.json()["item"]["printed"]) == ("<", ".05")
    r = client.patch(url + "/T001", json={"expected": ".04"})  # no operator typed: the stored one stays
    assert (r.json()["item"]["comparator"], r.json()["item"]["printed"]) == ("<", ".04")
    r = client.patch(url + "/T001", json={"expected": ">= .05", "printed": ".05"})  # a typed operator is never dropped
    assert r.status_code == 200 and r.json()["item"]["comparator"] == ">=", r.text
    r = client.patch(url + "/T001", json={"expected": "< .05", "comparator": ">"})
    assert r.status_code == 422 and r.json()["code"] == "target_contradiction"
    # Only number targets take a comparator from the typed value: a categorical value that looks like a bound stays text.
    cat = dict(type="categorical", description="verdict", unreferenced=True, note="test", expected="significant")
    tid = client.post(url, json=cat).json()["id"]
    r = client.patch(f"{url}/{tid}", json={"expected": "< .05"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["expected"], r.json()["item"]["comparator"]) == ("< .05", None)
    # Changing the type to number in the same edit does take it.
    r = client.patch(f"{url}/{tid}", json={"type": "number", "expected": "> .10"})
    assert r.status_code == 200 and r.json()["item"]["comparator"] == ">", r.text


def test_long_token_survives_model_roundtrip():
    target = Target(id="T001", type="number", description="long decimal", expected="0.12345678901234567890", unreferenced=True, note="test")
    assert Target.model_validate(target.model_dump()).printed == "0.12345678901234567890"
    with pytest.raises(ValueError):
        Target(id="T002", type="number", description="contradiction", expected="<.001", comparator="=", unreferenced=True, note="test")


def test_table_inclusive_bounds_round_at_printed_precision():
    target = Target(id="T001", type="table", description="bound", expected=[["≤ .05", "1.2e-5"]], unreferenced=True, note="test")
    good = compare_target(target, OutputResult(id="T001", table=[[.054, 1.24e-5]]), CompareSettings())
    assert [cell.status for cell in good.cells[0]] == ["match", "match"]
    bad = compare_target(target, OutputResult(id="T001", table=[[.056, 9e-5]]), CompareSettings())
    assert all(cell.status != "match" for cell in bad.cells[0])


def test_llm_precision_edit_preserves_base(client, pkg):
    from test_api import setup_paper
    setup_paper(client, pkg)
    url = f"/v1/packages/{pkg}/targets"
    run = client.post(url + "/runs", json={"extraction": "ex-paper-tei"}).json()
    item = run["entries"][0]["base"]
    response = client.patch(url + "/" + item["id"], json={"expected": "0.170"})
    assert response.status_code == 200, response.text
    assert response.json()["item"]["printed"] == "0.170" and response.json()["item"]["decimals"] == 3
    raw = client.get(url, params={"view": "raw"}).json()
    assert raw["llm_runs"][0]["entries"][0]["base"] == item


def test_type_transitions_clear_number_fields(client, pkg):
    url = f"/v1/packages/{pkg}/targets"
    base = dict(description="value", unreferenced=True, note="test")
    ids = [client.post(url, json=base | {"type": "number", "expected": "< .050"}).json()["id"] for _ in range(3)]
    r = client.patch(f"{url}/{ids[0]}", json={"type": "categorical", "expected": "significant"})
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert (item["type"], item["expected"], item["printed"], item["decimals"], item["comparator"]) == ("categorical", "significant", None, None, None)
    r = client.patch(f"{url}/{ids[1]}", json={"type": "figure", "expected": None})
    assert r.status_code == 200 and r.json()["item"]["expected"] is None and r.json()["item"]["comparator"] is None, r.text
    r = client.patch(f"{url}/{ids[2]}", json={"type": "table", "expected": [["< .05", "1.20"]]})
    assert r.status_code == 200 and r.json()["item"]["expected"] == [["< .05", "1.20"]] and r.json()["item"]["decimals"] is None, r.text
    # And back: a categorical becomes a number with the typed precision and operator.
    r = client.patch(f"{url}/{ids[0]}", json={"type": "number", "expected": ">= 0.10"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["printed"], r.json()["item"]["decimals"], r.json()["item"]["comparator"]) == ("0.10", 2, ">=")
    # A figure without an expected value in the patch: it is cleared, not kept.
    tid = client.post(url, json=base | {"type": "number", "expected": "2.5"}).json()["id"]
    r = client.patch(f"{url}/{tid}", json={"type": "figure"})
    assert r.status_code == 200 and r.json()["item"]["expected"] is None, r.text
    # Explicit number-only fields on another type are still rejected.
    tid = client.post(url, json=base | {"type": "number", "expected": "2.5"}).json()["id"]
    r = client.patch(f"{url}/{tid}", json={"type": "categorical", "expected": "x", "printed": "2.5"})
    assert r.status_code == 422 and r.json()["code"] == "target_contradiction", r.text
    for bad in ({"comparator": "<"}, {"decimals": 1}):
        r = client.patch(f"{url}/{tid}", json={"type": "categorical", "expected": "x"} | bad)
        assert r.status_code == 422 and r.json()["code"] == "schema_invalid", r.text
    # An incompatible value for the new type is rejected.
    assert client.patch(f"{url}/{tid}", json={"type": "table", "expected": "x"}).status_code == 422


def test_legacy_number_without_printed_changes_type(client, pkg):
    import json
    from pathlib import Path

    url = f"/v1/packages/{pkg}/targets"
    base = dict(description="value", unreferenced=True, note="test")
    tid = client.post(url, json=base | {"type": "number", "expected": 0.05, "decimals": 2, "comparator": "<"}).json()["id"]
    root = Path(client.get(f"/v1/packages/{pkg}").json()["path"])
    raw = json.loads((root / "targets.json").read_text())
    assert raw["manual"][0].get("printed") is None and raw["manual"][0]["decimals"] == 2  # a legacy number: no printed token
    r = client.patch(f"{url}/{tid}", json={"type": "categorical", "expected": "p < .05"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["decimals"], r.json()["item"]["comparator"]) == (None, None)


def test_llm_entry_type_change_preserves_base(client, pkg):
    from test_api import setup_paper
    setup_paper(client, pkg)
    url = f"/v1/packages/{pkg}/targets"
    run = client.post(url + "/runs", json={"extraction": "ex-paper-tei"}).json()
    entry = next(e["base"] for e in run["entries"] if e["base"]["type"] == "number")
    assert client.patch(f"{url}/{entry['id']}", json={"expected": "< 0.170"}).status_code == 200  # an edit with number-only fields
    r = client.patch(f"{url}/{entry['id']}", json={"type": "categorical", "expected": "large"})
    assert r.status_code == 200, r.text
    assert (r.json()["item"]["type"], r.json()["item"]["printed"], r.json()["item"]["decimals"]) == ("categorical", None, None)
    raw = client.get(url, params={"view": "raw"}).json()
    stored = next(e for e in raw["llm_runs"][0]["entries"] if e["base"]["id"] == entry["id"])
    assert stored["base"] == entry
    r = client.patch(f"{url}/{entry['id']}", json={"type": "figure", "expected": None})
    assert r.status_code == 200 and r.json()["item"]["expected"] is None, r.text


def test_percentages():
    for expected, value, unit, wanted in (("0.06", .0632, None, "unparsable"), ("0.06", .0632, "proportion", "deviation"),
                                          ("6.32", .0632, "proportion", "match"), ("81.8", 81.82, None, "match")):
        t = Target(id="T001", type="number", description="share", expected=expected, unit="%", unreferenced=True, note="test")
        assert compare_target(t, OutputResult(id=t.id, value=value, unit=unit), CompareSettings()).status == wanted
    from reprocrowd.compare import _PERCENT
    for unit in [u.title() if u[0].isalpha() else u for u in sorted(_PERCENT - {"%", "percent", "per cent", "percentage"})]:
        t = Target(id="T001", type="number", description="difference", expected="-7.0", unit=unit, unreferenced=True, note="test")
        assert compare_target(t, OutputResult(id=t.id, value=-.0699712, unit="proportion"), CompareSettings()).status == "match"
        assert compare_target(t, OutputResult(id=t.id, value=-.0699712, unit=None), CompareSettings()).status == "unparsable"
    assert row("20.77", 20.768, unit="years").status == "match"
    assert row("<=.050", .052).status == "deviation"


@pytest.mark.parametrize("expected,observed,matched", [
    ([["0.91", "0.92"], ["0.50", "0.52"], ["0.51", "0.53"]], [[.50, .52], [.51, .53]], 4),  # first row missing
    ([["0.91", "0.92"], ["0.50", "0.52"], ["0.51", "0.53"]], [[.91, .92], [.50, .52]], 4),  # last row missing
    ([["0.91", "0.92"], ["0.50", "0.52"]], [[.92], [.52]], 2),                              # first column missing
])
def test_omitted_numbers_are_missing(expected, observed, matched):
    t = Target(id="T001", type="table", description="table", expected=expected, unreferenced=True, note="test")
    r = compare_target(t, OutputResult(id=t.id, table=observed), CompareSettings())
    assert r.status == "deviation" and r.matched == matched and r.total == sum(map(len, expected))


def test_omitted_header_and_labels_still_match():
    t = Target(id="T001", type="table", description="table", unreferenced=True, note="test",
               expected=[["", "M", "SD"], ["Age", "0.20", "0.10"], ["", "(0.05)", ""], ["Sex", "0.30", "0.20"]])
    for table in ([["Age", .2, .1], ["", "(0.05)", ""], ["Sex", .3, .2]], [[.2, .1], ["(0.05)", ""], [.3, .2]]):
        assert compare_target(t, OutputResult(id=t.id, table=table), CompareSettings()).status == "match"


def test_duplicate_result_is_not_scored():
    t = Target(id="T001", type="number", description="value", expected=".17", unreferenced=True, note="test")
    out = {"results": [{"id": "T001", "value": .4}, {"id": "T001", "value": .17}]}
    result = compare([t], out, CompareSettings())
    assert result.summary == {"missing": 1}
    assert result.output_errors == ["results[1] (T001): duplicate id"]


def test_a_table_that_lost_its_last_row_is_not_read_as_one_that_lost_its_header():
    """Both alignments match one number when values repeat; the labels decide."""
    t = Target(id="T001", type="table", description="means", unreferenced=True, note="test",
               expected=[["Group", "M"], ["A", "1.0"], ["B", "1.0"]])
    row = compare_target(t, OutputResult(id=t.id, table=[["Group", "M"], ["A", 1.0]]), CompareSettings())
    assert [[c.status for c in r] for r in row.cells] == [["match", "match"], ["match", "match"], ["missing", "missing"]]
    assert (row.status, row.matched, row.total) == ("deviation", 1, 2)
    # an omitted header is still recognised
    row = compare_target(t, OutputResult(id=t.id, table=[["A", 1.0], ["B", 1.0]]), CompareSettings())
    assert (row.status, row.matched, row.total) == ("match", 2, 2)


def test_percent_scaling_applies_to_scalars_only():
    """A % unit scales a scalar's proportion; a table cell printed as a percentage is compared as written."""
    scalar = Target(id="T001", type="number", description="share", expected="50%", unit="%", unreferenced=True, note="test")
    assert compare_target(scalar, OutputResult(id="T001", value=0.5, unit="proportion"), CompareSettings()).status == "match"
    table = Target(id="T002", type="table", description="shares", unreferenced=True, note="test", expected=[["Group", "Share"], ["A", "50%"]])
    assert compare_target(table, OutputResult(id="T002", table=[["Group", "Share"], ["A", 50]]), CompareSettings()).status == "match"
    assert compare_target(table, OutputResult(id="T002", table=[["Group", "Share"], ["A", 0.5]]), CompareSettings()).status == "deviation"


def test_bound_and_printed_token_are_reconciled_before_scoring(client, pkg):
    url = f"/v1/packages/{pkg}/targets"
    base = dict(type="number", description="p", unreferenced=True, note="test")
    response = client.post(url, json=base | {"expected": "< .05", "printed": ".05"})
    assert response.status_code == 201, response.text
    t = Target.model_validate(response.json())
    assert t.comparator == "<"
    assert compare_target(t, OutputResult(id=t.id, value=.05), CompareSettings()).status == "deviation"
    for expected, printed in ((">.05", "<.05"), (".050", ".05"), ("1.2e3", "1200")):
        response = client.post(url, json=base | {"expected": expected, "printed": printed})
        assert response.status_code == 422 and response.json()["code"] == "target_contradiction", response.text


@pytest.mark.parametrize("value", [True, False])
def test_booleans_are_not_target_or_result_numbers(client, pkg, value):
    from reprocrowd.schemas.curation import TargetLlmItem

    url = f"/v1/packages/{pkg}/targets"
    base = dict(type="number", description="count", unreferenced=True, note="test")
    assert client.post(url, json=base | {"expected": value}).status_code == 422
    with pytest.raises(ValueError):
        TargetLlmItem(type="number", description="count", expected=value, refs=["sec1.p1.s1"])
    t = Target.model_validate(client.post(url, json=base | {"expected": str(int(value))}).json())
    assert client.patch(f"{url}/{t.id}", json={"expected": value}).status_code == 422
    table = Target(id=t.id, type="table", description="count", expected=[[str(int(value))]], unreferenced=True, note="test")
    for target, result in ((t, {"value": value}), (table, {"table": [[value]]})):
        cmp = compare([target], {"results": [{"id": t.id, **result}]}, CompareSettings())
        assert cmp.output_errors and cmp.summary == {"missing": 1}


@pytest.mark.parametrize("expected", [[], [[]], [["", " "], ["\t"]]])
def test_blank_tables_are_missing_in_comparisons_as_in_track_a_verdicts(expected):
    t = Target(id="T001", type="table", description="table", expected=expected, unreferenced=True, note="test")
    for table in (expected, [["A", 1]]):
        result = compare_target(t, OutputResult(id=t.id, table=table), CompareSettings())
        assert result.status == "missing" and "No reported cells" in result.reproduced_text


def test_report_and_live_comparison_accept_the_same_rounding_range(client, pkg):
    import json
    from test_run import package_with_targets

    root = package_with_targets(client, pkg)
    p = f"/v1/packages/{pkg}"
    (root / "outputs").mkdir(exist_ok=True)
    (root / "outputs/results.json").write_text(json.dumps({"results": [{"id": "T001", "value": 4.99}]}))
    for rounding in ("reported", 0, 10):
        live = client.get(p + "/comparison", params={"rounding": rounding})
        report = client.put(p + "/report", json={"rounding": rounding})
        assert live.is_success and report.is_success
        assert live.json()["summary"] == report.json()["summary"] == {"deviation": 1, "missing": 3}
    recorded = (root / "comparison.json").read_bytes()
    for rounding in (-1, 11, True, "invalid"):
        assert client.get(p + "/comparison", params={"rounding": rounding}).status_code == 422
        assert client.put(p + "/report", json={"rounding": rounding}).status_code == 422
    assert client.get(p + "/comparison", params={"partial_units": 10}).status_code == 422
    assert (root / "comparison.json").read_bytes() == recorded
    # An older report may have been saved with an invalid setting. Guide the user to regenerate it.
    old = json.loads(recorded)
    old["settings"]["rounding"] = -1
    (root / "comparison.json").write_text(json.dumps(old))
    stale = client.put(p + "/archive")
    assert stale.status_code == 409 and stale.json()["code"] == "report_stale"


def test_cli_rejects_invalid_comparison_settings(monkeypatch):
    from rich.text import Text
    from typer.testing import CliRunner
    from reprocrowd import cli

    monkeypatch.setattr(cli, "call", lambda *a, **kw: pytest.fail("invalid settings sent to the service"))
    for command in ("compare", "report"):
        for option, value in (("--rounding", "-1"), ("--rounding", "two"), ("--partial-units", "10")):
            result = CliRunner().invoke(cli.app, [command, "pkg", option, value])
            assert result.exit_code == 2
            assert option in Text.from_ansi(result.output).plain


@pytest.mark.parametrize("observed", [">.01", "<.051", "≤ .05", ">=.01", "~.05", "≈ .05"])
def test_output_thresholds_are_not_measurements(observed):
    props = dict(description="p", unreferenced=True, note="fixture")
    targets = [
        Target(id="T001", type="number", expected="<.05", **props),
        Target(id="T002", type="table", expected=[["<.05", ".05"]], **props),
        Target(id="T003", type="categorical", expected=observed, **props),
    ]
    result = compare(targets, {"results": [
        {"id": "T001", "value": observed, "note": "From the script."},
        {"id": "T002", "table": [[observed, "=.05"]]},
        {"id": "T003", "value": observed},
    ]}, CompareSettings())
    assert result.policy == "reprocrowd-compare/12"
    assert result.summary == {"unparsable": 2, "match": 1}
    assert len(result.output_errors) == 2
    assert all("bound or approximation" in error for error in result.output_errors)
    scalar, table, category = result.rows
    assert scalar.note.startswith("From the script.") and scalar.reproduced_text == observed
    assert [cell.status for cell in table.cells[0]] == ["unparsable", "match"]
    assert table.matched == 1 and category.status == "match"
    assert row(".05", "<.05").status == "unparsable"
    assert row("<.05", ".01").status == "match"


@pytest.mark.parametrize("value,status", [("  YeS    indeed ", "match"), (" Yes instead ", "deviation")])
def test_text_normalization_in_categories_and_table_cells(value, status):
    props = dict(description="label", unreferenced=True, note="fixture")
    targets = [Target(id="T001", type="categorical", expected="yes indeed", **props),
               Target(id="T002", type="table", expected=[["yes indeed"]], **props)]
    result = compare(targets, {"results": [{"id": "T001", "value": value}, {"id": "T002", "table": [[value]]}]}, CompareSettings())
    assert result.summary == {status: 2}


def test_run_validation_uses_the_mapped_numeric_cells():
    from reprocrowd.compare import check_output
    from reprocrowd.schemas.original_code import TableCellsSelector

    t = Target(id="T001", type="table", expected=[["Term", "SE"], ["A", "(.05)"]],
               description="SE", unreferenced=True, note="fixture")
    layout = TableCellsSelector(omit_header=True, omit_row_labels=True,
                                cells=[[{"row": 0, "col": 1, "parenthesized": True}]])
    raw = {"results": [{"id": "T001", "table": [["<.05"]]}]}
    assert not check_output(raw, [t])[0]  # unmapped parentheses are literal text
    errors, _, _ = check_output(raw, [t], table_layouts={t.id: layout})
    assert errors == compare([t], raw, CompareSettings(), table_layouts={t.id: layout}).output_errors
    assert len(errors) == 1 and "bound or approximation" in errors[0]


@pytest.mark.parametrize("token,comparator,exponent", [("80", "~", 1), ("100", "~", 1), ("-20", "~", 1), ("1,500", "~", 1),
                                                       ("0", "~", 0), ("85", "~", 0), ("80", None, 0), ("80", "=", 0), ("2.60", "~", -2)])
def test_approximate_integers_ending_in_zero_round_to_tens(token, comparator, exponent):
    from reprocrowd.numbers import approximate_quantum

    assert approximate_quantum(token, comparator, parse_printed(token).quantum) == exponent


def test_approximate_scalar_target_is_read_to_the_nearest_ten():
    props = dict(type="number", description="Mean response time per vignette", unreferenced=True, note="fixture")
    targets = [Target(id="T001", expected="~80", **props), Target(id="T002", expected="80", **props),
               Target(id="T003", expected="~80", **props)]
    result = compare(targets, {"results": [{"id": "T001", "value": 77.77}, {"id": "T002", "value": 77.77},
                                           {"id": "T003", "value": 74.9}]}, CompareSettings(rounding_match=False, partial_units=0))
    approx, exact, far = result.rows
    assert approx.status == "match" and approx.quantum == 1 and "nearest 10" in approx.note
    assert exact.status == "deviation" and exact.quantum == 0
    assert far.status == "deviation"


def test_a_hedged_decimal_keeps_its_printed_precision():
    """"~2.6" means "rounds to 2.6": no tolerance beyond the printed digit, and no note."""
    props = dict(type="number", description="Mean rating", unreferenced=True, note="fixture")
    targets = [Target(id="T001", expected="~2.6", **props), Target(id="T002", expected="~2.6", **props), Target(id="T003", expected="~2.6", **props)]
    result = compare(targets, {"results": [{"id": "T001", "value": 2.64}, {"id": "T002", "value": 2.68}, {"id": "T003", "value": 2.55}]},
                     CompareSettings(rounding_match=False, partial_units=0))
    near, far, tie = result.rows
    assert (near.status, near.quantum, far.status, tie.status) == ("match", -1, "deviation", "match")
    assert "nearest 10" not in (near.note or "")


def test_parenthesized_cells_compare_as_numbers_when_both_sides_are_parenthesized():
    props = dict(type="table", description="Regression table", unreferenced=True, note="fixture")
    t = Target(id="T001", expected=[["", "(1)", "(2)"], ["Status", "0.42***", "0.40**"], ["", "(0.07)", "(0.10)"]], **props)
    table = [["", "(1)", "(2)"], ["Status", "0.4213***", "0.3961**"], ["", "(0.067962)", "0.10"]]
    row = compare([t], {"results": [{"id": "T001", "table": table}]}, CompareSettings()).rows[0]
    statuses = [[c.status for c in r] for r in row.cells]
    assert statuses[0] == ["match", "match", "match"]  # model labels stay text, not numeric cells
    assert statuses[2] == ["match", "match", "deviation"]  # a bare number is not read as the parenthesized value (text)
    assert (row.matched, row.total) == (3, 3)
    assert row.cells[2][1].printed == "0.07"


def test_parenthesized_cell_with_a_bound_in_the_output_is_unparsable():
    t = Target(id="T001", type="table", expected=[["Term", "SE"], ["A", "(.05)"]], description="SE", unreferenced=True, note="fixture")
    row = compare([t], {"results": [{"id": "T001", "table": [["Term", "SE"], ["A", "(<.05)"]]}]}, CompareSettings()).rows[0]
    assert row.cells[1][1].status == "unparsable" and row.status == "unparsable"


def _table(expected, table, st=None, layout=None):
    from reprocrowd.compare import compare_target
    t = Target(id="T001", type="table", expected=expected, description="Regression table", unreferenced=True, note="fixture")
    return t, compare_target(t, OutputResult(id="T001", table=table), st or CompareSettings(), table_layout=layout)


def test_combined_cells_compare_in_order_at_each_printed_precision():
    from reprocrowd.verdict import table_facts

    expected = [["Term", "Estimate", "Test"], ["A", ".53 [.33, .68]***", "−3.0 (p < .05)"]]
    output = [["Term", "Estimate", "Test"], ["A", "0.5291 (0.3310, 0.6826)", "-3.01 [0.049]"]]
    t, row = _table(expected, output)
    assert (row.status, row.matched, row.total) == ("match", 2, 2)
    assert [p.quantum for p in row.cells[1][1].parts] == [-2, -2, -2]
    assert table_facts(t, OutputResult(id=t.id, table=output)) == (None, "match", "rounded", True)
    output[1][1] = "0.5291 [0.6826, 0.3310]"
    _, row = _table(expected, output)
    assert (row.status, row.matched, row.total) == ("deviation", 1, 2)
    assert [p.status for p in row.cells[1][1].parts] == ["match", "deviation", "deviation"]
    output[1][1] = "0.5291 [0.3310]"
    _, row = _table(expected, output)
    assert (row.status, row.matched, row.total) == ("deviation", 1, 2)
    assert "1 combined cell differs (row 2, column 2)" in row.reproduced_text and "text cell" not in row.reproduced_text
    output[1][2] = "-3.01 (p < .05)"
    assert _table(expected, output)[1].cells[1][2].status == "match"
    output[1][2] = "-3.01 (p ≤ .05)"
    assert _table(expected, output)[1].status == "unparsable"


@pytest.mark.parametrize(("actual", "status"), [
    (None, "missing"), ("", "missing"), ("0.5291 [0.3310]", "deviation"),
    ("unreadable", "deviation"), (0.5291, "deviation"), ("0.5291 [0.3310, 0.87]", "deviation"),
])
def test_failed_combined_result_counts_once_but_unchecked_cell_stays_out(actual, status):
    from reprocrowd.schemas.original_code import TableCellsSelector

    layout = TableCellsSelector(cells=[[{"row": 0, "col": 0}, {"row": 0, "col": 1}, None]],
                                not_checked=[{"row": 0, "col": 2, "reason": "SE missing"}])
    _, row = _table([["3.1", ".53 [.33, .68]", "572 (22)"]], [[3.1, actual, None]], layout=layout)
    assert [c.status for c in row.cells[0]] == ["match", status, "not_checked"]
    assert (row.status, row.matched, row.total) == ("deviation", 1, 2)
    assert "1/2 numeric cells match" in row.reproduced_text


def test_absent_tables_and_missing_combined_cells_count_each_result_once():
    expected = [["Term", "Mean (SE)", "Estimate [CI]"], ["Reading", "572 (22)", ".53 [.33, .68]"]]
    target, complete = _table(expected, expected)
    absent = compare_target(target, None, CompareSettings())
    assert complete.total == absent.total == 2 and absent.matched == 0
    assert "0/2 numeric cells match" in absent.reproduced_text
    _, partial = _table(expected, [expected[0], ["Writing", None, ".53 [.33, .68]"]])
    assert (partial.matched, partial.total) == (1, 2)
    assert "1 combined cell is missing (row 2, column 2)" in partial.reproduced_text
    assert "1 text cell differs (row 2, column 1)" in partial.reproduced_text


def test_compact_intervals_are_numeric_and_numbered_label_differences_are_disclosed():
    _, row = _table([["Group 1 vs Group 2", ".53 [.33,.68]***"]], [["Arm 1 vs Arm 2", "0.5291 [0.3310,0.6826]"]])
    assert (row.status, row.matched, row.total) == ("match", 1, 1) and "label differs" in row.note
    assert row.cells[0][0].status == "deviation" and "parts" not in row.cells[0][0].model_dump(mode="json")
    assert len(row.cells[0][1].parts) == 3


def test_all_numbers_can_match_when_a_label_is_wrong_or_missing():
    for label in ("Other", None):
        _, row = _table([["Label", "Mean"], ["Reading", "5.4"]], [["Label", "Mean"], [label, "5.412"]])
        assert row.status == ("match" if label else "deviation") and "1/1 numeric cells match" in row.reproduced_text
        assert "text cell" in row.reproduced_text and "row 2, column 1" in row.reproduced_text


def test_the_verdict_reads_parenthesized_cells_and_approximate_values_like_the_comparison():
    from reprocrowd.verdict import number_basis, table_facts
    t, row = _table([["Term", "SE"], ["A", "(0.07)"]], [["Term", "SE"], ["A", "(0.067962)"]])
    assert row.status == "match"
    assert table_facts(t, OutputResult(id="T001", table=[["Term", "SE"], ["A", "(0.067962)"]]))[1:3] == ("match", "rounded")
    props = dict(type="number", description="Mean response time", unreferenced=True, note="fixture")
    t = Target(id="T001", expected="~80", **props)
    assert number_basis(t, OutputResult(id="T001", value=75)) == "tie"
    assert number_basis(t, OutputResult(id="T001", value=77.5)) == "rounded"
    t, row = _table([["Metric", "Value"], ["Mean", "~80"]], [["Metric", "Value"], ["Mean", 75]])
    assert row.status == "match" and row.cells[1][1].quantum == 1 and "nearest 10" in row.note
    assert table_facts(t, OutputResult(id="T001", table=[["Metric", "Value"], ["Mean", 75]]))[2] == "tie"


def test_parenthesized_numbers_in_an_omitted_row_or_column_are_missing():
    _, row = _table([["(0.91)", "(0.92)"], ["(0.50)", "(0.52)"], ["(0.51)", "(0.53)"]], [["(0.50)", "(0.52)"], ["(0.51)", "(0.53)"]])
    assert row.status == "deviation" and (row.matched, row.total) == (4, 6)
    _, row = _table([["(0.07)", "0.42"], ["(0.10)", "0.40"]], [["0.42"], ["0.40"]])
    assert row.status == "deviation" and (row.matched, row.total) == (2, 4)


def test_parenthesized_pairs_count_as_combined_results_but_integer_labels_stay_text():
    with pytest.raises(ValueError):
        parse_printed("1, 234")
    _, row = _table([["Term", "df", "CI"], ["A", "(1, 234)", "(-2, 100)"]], [["Term", "df", "CI"], ["A", "(1234)", "(-2100)"]])
    assert (row.status, row.matched, row.total) == ("deviation", 0, 2)
    _, row = _table([["", "DV: Y", "DV: Y"], ["", "(1)", "(2)"], ["X", "0.42", "0.40"], ["", "(0.07)", "(0.10)"]],
                    [["", "DV: Y", "DV: Y"], ["", "(1.4)", "(2)"], ["X", "0.42", "0.40"], ["", "(0.07)", "(0.10)"]])
    assert (row.matched, row.total) == (4, 4) and row.cells[1][1].status == "deviation"


def test_a_layout_marked_parenthesized_cell_reads_an_output_that_prints_parentheses_too():
    from reprocrowd.schemas.original_code import TableCellsSelector
    layout = TableCellsSelector(omit_header=True, omit_row_labels=True, cells=[[{"row": 0, "col": 1, "parenthesized": True}]])
    _, row = _table([["", "SE"], ["A", "(0.07)"]], [["(0.067962)"]], layout=layout)
    assert row.cells[1][1].status == "match" and row.status == "match"


def test_the_approximate_note_appears_only_when_the_paper_s_precision_is_used():
    t = Target(id="T001", type="number", expected="~80", description="Mean", unreferenced=True, note="fixture")
    row = compare([t], {"results": [{"id": "T001", "value": 77.77}]}, CompareSettings(rounding=2, rounding_match=False, partial_units=0)).rows[0]
    assert row.status == "deviation" and not (row.note or "").count("nearest 10")


def test_approximate_values_match_at_the_nearest_ten_tie_and_in_scientific_notation():
    from reprocrowd.numbers import approximate_quantum
    assert approximate_quantum("1" + "0" * 40, "~", 0) == 1  # beyond the default Decimal precision
    assert approximate_quantum("80e0", "~", 0) == 1 and approximate_quantum("0", "~", 0) == 0 and approximate_quantum("85", "~", 0) == 0
    props = dict(type="number", description="Mean response time", unreferenced=True, note="fixture")
    rows = compare([Target(id="T001", expected="~80", **props), Target(id="T002", expected="~80", **props)],
                   {"results": [{"id": "T001", "value": 75}, {"id": "T002", "value": 85}]}, CompareSettings(rounding_match=False, partial_units=0)).rows
    assert [r.status for r in rows] == ["match", "match"]
    _, row = _table([["Metric", "Value"], ["Mean", "~80"]], [["Metric", "Value"], ["Mean", 77.77]])
    assert row.status == "match" and row.cells[1][1].status == "match"


@pytest.mark.parametrize(("paper", "code", "established"), [
    ("< .001", "< 2.2e-16", True), ("<.001", "<.001", True), ("<.001", "≤.0009", True),
    ("≤.001", "<.001", True), ("≤.001", "<=.001", True), ("<.001", "≤.001", False),
    ("<.001", "<.01", False), ("<.001", ">.0001", False), ("≤.001", "<.00100000000000000001", False),
    ("> -3", "≥ -2", True), (">=1", ">1", True), (">1", ">1", True), (">1", "≥1", False),
    (">1", ">.99", False), (">1", "<2", False), ("≥1", "≥1", True),
    ("~.05", "<.05", False), (".05", "<.05", False), ("<.05", "≈.01", False),
])
def test_output_bound_must_imply_paper_bound_for_numbers_and_cells(paper, code, established):
    from reprocrowd.compare import check_output
    from reprocrowd.verdict import table_facts

    props = dict(description="Threshold", unreferenced=True, note="fixture")
    targets = [Target(id="T001", type="number", expected=paper, **props),
               Target(id="T002", type="table", expected=[["Statistic"], [paper]], **props)]
    table = [["Statistic"], [code]]
    raw = {"results": [{"id": "T001", "value": code}, {"id": "T002", "table": table}]}
    result = compare(targets, raw, CompareSettings(rounding=0, partial_units=9))
    assert check_output(raw, targets)[0] == result.output_errors
    assert len(result.output_errors) == (0 if established else 2)
    scalar, tab = result.rows
    assert scalar.status == tab.status == tab.cells[1][0].status == ("match" if established else "unparsable")
    assert scalar.relative_error is None and scalar.units_off is None and scalar.reproduced_text == code
    facts = table_facts(targets[1], OutputResult(id="T002", table=table))
    if established:
        assert facts == (None, "match", "bound_satisfied", True)
    else:
        assert facts[0] and facts[2] is None


def test_percentage_bounds_require_a_known_scale():
    t = Target(id="T001", type="number", description="Rate", expected="<.5", unit="%", unreferenced=True, note="fixture")
    for unit, bound, status in [(None, "<.01", "unparsable"), ("proportion", "<.01", "unparsable"),
                                ("proportion", "<.005", "match"), ("%", "<.01", "match")]:
        result = compare([t], {"results": [{"id": t.id, "value": bound, "unit": unit}]}, CompareSettings())
        assert result.rows[0].status == status and bool(result.output_errors) == (status != "match")


def test_absolute_errors_read_as_in_the_app():
    assert [absolute_text(x) for x in (None, 0.0, .0043946, .0000123, .000001, .00000012, 999.4, 999.6, 1234.5, 12345.6)] == ["—", "0", "0.00439", "0.0000123", "0.000001", "1.2e-7", "999", "1,000", "1,235", "12,346"]
