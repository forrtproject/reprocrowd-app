"""The verdict's two decision tables as pure functions, and how numbers and tables match."""
from itertools import product

import pytest

from reprocrowd import verdict
from reprocrowd.compare import compare
from reprocrowd.schemas.comparison import CompareSettings
from reprocrowd.schemas.curation import Target
from reprocrowd.schemas.exports import OutputResult
from reprocrowd.verdict import ClaimFacts, PackageFacts, decide_claim, decide_package

OK = {"verified", "verified_within_rounding"}


# ---------- one claim ----------


FACTS = dict(
    invalid=[None, "stale"], blocker=[None, ("missing_runtime", "Stata is unavailable.")],
    unverified=[None, ("copied_from_workspace", "copied"), ("incomplete_table_extraction", "cells")],
    provenance=["unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change", "reconstructed",
                "code_correction", None],
    spec_changing_patch=[False, True], different=[None, "other sample"], figure=[None, "pending", "match", "mismatch"],
    row=["match", "rounding_match", "partial", "deviation", "missing", "unparsable", "figure", None],
    basis=["exact", "rounded", "tie", "bound_satisfied", "categorical_exact", None])


def test_every_claim_gets_the_first_tier_that_applies():
    for values in product(*FACTS.values()):
        f = ClaimFacts(**dict(zip(FACTS, values)))
        d = decide_claim(f)
        assert d.status in verdict.STATUSES and d.reason and (d.status == "unverifiable_blocked") == (d.code is not None)
        if f.invalid:
            assert (d.tier, d.status, d.code) == (1, "unverifiable_blocked", "stale_or_invalid")
        elif f.blocker:
            assert (d.tier, d.status, d.code) == (2, "unverifiable_blocked", f.blocker[0])
        elif f.unverified:
            assert (d.tier, d.status, d.code) == (3, "unverifiable_blocked", f.unverified[0])
        elif f.row in (None, "missing", "unparsable"):
            assert (d.tier, d.status) == (3, "unverifiable_blocked")
        elif f.spec_changing_patch:
            assert (d.tier, d.status) == (4, "different_specification")
        elif f.different:
            assert (d.tier, d.status) == (5, "different_specification") and f.different in d.reason
        # whatever else is true, these can never come out verified
        if d.status in OK:
            assert f.provenance in ("unmodified_author_code", "technical_adaptation", "approved_change", "translated", "translated_with_approved_change")
            assert not f.spec_changing_patch and not f.different
            assert f.row in ("match", "figure") and (f.figure == "match" if f.row == "figure" else f.basis is not None)
            assert (d.status == "verified_within_rounding") == (d.basis in ("rounded", "tie"))
        if d.status == "failed_verification":
            assert d.reason == "Did not reproduce in this environment." and d.basis is None
            assert f.row in ("deviation", "partial", "rounding_match") or (f.row == "figure" and f.figure == "mismatch")


def test_figures_need_an_attestation():
    figure = dict(row="figure", basis=None)
    assert decide_claim(ClaimFacts(figure="pending", **figure)).code == "figure_pending_visual"
    assert decide_claim(ClaimFacts(figure="mismatch", **figure)).status == "failed_verification"
    d = decide_claim(ClaimFacts(figure="match", **figure))
    assert (d.status, d.basis) == ("verified", "figure_attested")


# ---------- the package ----------


def package_states():
    for total in range(4):
        for verified, rounded, different, failed in product(range(total + 1), repeat=4):
            unverifiable = total - verified - rounded - different - failed
            if unverifiable < 0:
                continue
            for blocked in range(unverifiable + 1):
                for problem, no_code, has_run, incomplete, compat, translated, changed in product(
                        (None, "stale"), (None, "no_author_code"), (True, False), (None, "incomplete"), (False, True), (False, True), (False, True)):
                    yield PackageFacts(problem, no_code, total, verified, rounded, different, unverifiable, failed, blocked, has_run,
                                       compat, translated, changed, incomplete)


def conditions(f: PackageFacts) -> dict[str, bool]:
    """Each status's condition stated in full, without relying on the order of the rules."""
    ok, sound = f.verified + f.rounded, f.has_run and not f.incomplete
    blocked = f.no_code is not None or (f.total > 0 and f.blocked == f.total and not (f.has_run and f.incomplete))
    live = f.problem is None and not blocked
    every = ok > 0 and not f.failed
    return {
        "stale_or_invalid": f.problem is not None,
        "blocked": f.problem is None and blocked,
        "failed_reproduction": live and sound and f.failed > ok,
        "inconclusive": live and (not sound or not (ok or f.failed)),
        "reproduced_original": live and sound and every and not f.compat and not f.translated and not f.changed,
        "reproduced_with_technical_adaptations": live and sound and every and f.compat and not f.translated and not f.changed,
        "reproduced_with_translation": live and sound and every and f.translated and not f.changed,
        "reproduced_with_approved_changes": live and sound and every and f.changed and not f.translated,
        "reproduced_with_translation_and_approved_changes": live and sound and every and f.translated and f.changed,
        "partial_reproduction": live and sound and 0 < f.failed <= ok,
    }


def test_package_verdict_is_total_and_mutually_exclusive():
    seen = set()
    for f in package_states():
        holds = [k for k, v in conditions(f).items() if v]
        status, reason = decide_package(f)
        assert holds == [status] and reason, f
        seen.add(status)
    assert seen == set(verdict.PACKAGE_LABEL)


@pytest.mark.parametrize("f,status", [
    (PackageFacts(total=2, verified=1, failed=1), "partial_reproduction"),
    (PackageFacts(total=2, verified=1, failed=1, incomplete="failed"), "inconclusive"),
    (PackageFacts(total=1, verified=1, translated=True), "reproduced_with_translation"),  # an equivalent port, no changes
    (PackageFacts(total=1, verified=1, translated=True, compat=True), "reproduced_with_translation"),
    (PackageFacts(total=1, verified=1, changed=True), "reproduced_with_approved_changes"),  # a change alone
    (PackageFacts(total=1, verified=1, changed=True, compat=True), "reproduced_with_approved_changes"),
    (PackageFacts(total=2, verified=2, translated=True, changed=True), "reproduced_with_translation_and_approved_changes"),  # mixed
    (PackageFacts(total=1, verified=1, compat=True), "reproduced_with_technical_adaptations"),  # a technical change alone
    (PackageFacts(total=2, verified=1, unverifiable=1, changed=True), "reproduced_with_approved_changes"),
    (PackageFacts(total=2, verified=1, different=1, translated=True), "reproduced_with_translation"),
    (PackageFacts(total=2, different=2), "inconclusive"),
    (PackageFacts(total=2, unverifiable=2, blocked=1), "inconclusive"),
    (PackageFacts(total=2, unverifiable=2, blocked=2), "blocked"),
    (PackageFacts(total=0, no_code="no_author_code", has_run=False), "blocked"),
    (PackageFacts(total=0), "inconclusive"),
    (PackageFacts(problem="edited", no_code="no_author_code"), "stale_or_invalid"),
])
def test_package_edge_cases(f, status):
    assert decide_package(f)[0] == status


@pytest.mark.parametrize("recorded,patches,expected", [
    ("unmodified_author_code", [], "unmodified_author_code"),
    ("technical_adaptation", ["P01"], "technical_adaptation"),
    ("approved_change", ["P02"], "approved_change"),
    ("code_correction", ["P02"], "approved_change"),  # as runs before reprocrowd-verdict/2 recorded it
    ("translated", [], "translated"),
    ("translated", ["P01"], "translated"),  # a technical patch upstream of a port leaves it a translation
    ("translated", ["P02"], "translated_with_approved_change"),  # an older run hid the change behind the translation
    ("translated_with_approved_change", ["P02"], "translated_with_approved_change"),
    (None, [], None),
])
def test_claim_provenance_keeps_a_translation_and_an_approved_change(recorded, patches, expected):
    from reprocrowd.schemas.jobs import EntrypointRunRecord
    rec = EntrypointRunRecord(id="E01", path="a.py", staged_path="a.py", runner="python", status="succeeded", provenance=recorded,
                              applied_patch_ids=patches)
    assert verdict.claim_provenance(rec, {"P02"}) == expected


# ---------- match basis ----------


def number(printed, **kw):
    return Target.model_validate({"id": "T001", "type": "number", "description": "d", "unreferenced": True, "note": "n", "expected": printed} | kw)


@pytest.mark.parametrize("printed,kw,value,unit,basis", [
    ("0.17", {}, 0.17, None, "exact"),
    ("0.170", {}, 0.17, None, "exact"),
    ("0.17", {}, 0.1712, None, "rounded"),
    ("2.67", {}, 2.675, None, "tie"), ("2.68", {}, 2.675, None, "tie"),
    ("<.001", {}, 0.00004, None, "bound_satisfied"), (">2", {}, 2.5, None, "bound_satisfied"),
    ("<=0.05", {}, 0.05, None, "bound_satisfied"), (">=3", {}, 3, None, "bound_satisfied"),
    ("6.3", {"unit": "%"}, 0.063, "proportion", "exact"), ("6.3", {"unit": "%"}, 0.0632, "proportion", "rounded"),
    ("6.3", {"unit": "percent"}, 6.3, "%", "exact"),
    ("120", {}, 120, None, "exact"), ("1.2e3", {}, 1212, None, "rounded"),
])
def test_number_basis(printed, kw, value, unit, basis):
    t, out = number(printed, **kw), OutputResult(id="T001", value=value, unit=unit)
    row, = compare([t], {"results": [out.model_dump()]}, CompareSettings(rounding_match=False, partial_units=0)).rows
    assert row.status == "match"
    assert verdict.number_basis(t, out) == basis
    assert decide_claim(ClaimFacts(row=row.status, basis=basis)).status == ("verified_within_rounding" if basis in ("rounded", "tie") else "verified")


@pytest.mark.parametrize("raw,bound", [("<.05", True), ("≤ .05", True), ("~0.05", True), (">1", True), ("0.05", False), ("=0.05", False), (0.05, False), ("text", False)])
def test_bounds_in_the_output_are_no_values(raw, bound):
    assert verdict._is_bound(raw) is bound


def table(rows, rep):
    t = Target.model_validate({"id": "T001", "type": "table", "description": "d", "unreferenced": True, "note": "n", "expected": rows})
    return verdict.table_facts(t, OutputResult(id="T001", table=rep))


def test_tables():
    expected = [["", "M", "p"], ["a", "1.23", "<.001"], ["b", "4.5", "0.20"]]
    full = [["", "M", "p"], ["a", 1.23, 0.0001], ["b", 4.5, 0.2]]

    def change(i, j, value):
        return [[value if (r, c) == (i, j) else x for c, x in enumerate(row)] for r, row in enumerate(full)]

    assert table(expected, full) == (None, "match", "exact", True)
    assert table(expected, change(1, 1, 1.2345)) == (None, "match", "rounded", True)
    assert table(expected, change(1, 1, 1.23000001)) == (None, "match", "rounded", True)  # from the raw value, not its shortened text
    assert table(expected, change(2, 1, 4.55)) == (None, "match", "tie", True)
    assert table(expected, change(1, 1, 9))[1] == "deviation"
    for hole in (None, "", "NA"):
        assert table(expected, change(1, 1, hole))[1] == "missing"
    assert table(expected, change(1, 1, None) + [])[0]  # says why
    assert table(expected, change(1, 2, "<.001")) == (None, "match", "exact", True)
    assert table(expected, change(1, 2, "≤.001"))[1] == "missing"
    assert table(expected, change(2, 2, "<.2"))[1] == "missing"
    assert table(expected, change(1, 0, None))[1] == "missing"  # a label
    assert table(expected, change(1, 0, "z")) == (None, "match", "exact", True)  # a differing label is disclosed, not a failure
    relabelled = change(1, 0, "z")
    relabelled[2][1] = 99
    assert table(expected, relabelled)[1] == "deviation"  # a wrong number still fails
    decisions = [["", "M", "Decision"], ["a", "1.23", "reject"]]
    assert table(decisions, [["", "M", "Decision"], ["a", 1.23, "reject"]])[1] == "match"
    assert table(decisions, [["", "M", "Decision"], ["a", 1.23, "retain"]])[1] == "deviation"  # so does a text result
    assert table(decisions, [["", "M", "Decision"], ["z", 1.23, "retain"]])[1] == "deviation"
    both = change(1, 1, None)
    both[2][1] = 99
    assert table(expected, both)[1] == "missing"  # incomplete comes before wrong
    assert table(expected, full[1:])[1:3] == ("match", "exact")  # without the header
    assert table(expected, [r[1:] for r in full])[1:3] == ("match", "exact")  # without the labels
    assert table(expected, full[:2])[1] == "missing"  # without a row of numbers
    assert table([["a", "b"]], [["A", " b"]]) == (None, "match", "categorical_exact", False)
    assert table([["p"], ["<.05"]], [["p"], [0.01]]) == (None, "match", "bound_satisfied", True)
    assert table([[""]], [[""]])[1] == "missing" and table([], [])[1] == "missing"  # nothing to verify


def test_one_mismatch_among_many_is_partial():
    assert decide_package(PackageFacts(total=192, verified=191, failed=1))[0] == "partial_reproduction"
