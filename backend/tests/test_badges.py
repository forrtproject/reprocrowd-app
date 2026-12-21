"""The provisional award rules of the three badges (badges.py) and their artwork."""
from types import SimpleNamespace as NS

import pytest

from reprocrowd import badges


def verdict(status, total=4, machine=0, **counts):
    return NS(package_status=status, total_targets=total, machine_confirmed=machine, reason="",
              counts={"verified": 0, "verified_within_rounding": 0, "failed_verification": 0, "different_specification": 0,
                      "unverifiable_blocked": 0, **counts})


@pytest.mark.parametrize("status, level", [
    ("reproduced_original", "earned"), ("reproduced_with_technical_adaptations", "earned"), ("reproduced_with_translation", "earned"),
    ("reproduced_with_approved_changes", "earned"), ("reproduced_with_translation_and_approved_changes", "earned"),
    ("partial_reproduction", "partial"), ("failed_reproduction", "not_earned"),
    ("blocked", "not_assessed"), ("inconclusive", "not_assessed"), ("stale_or_invalid", "not_assessed")])
def test_computational_follows_the_package_status(status, level):
    assert badges.computational(verdict(status, verified=3, unverifiable_blocked=1), None).level == level


def test_computational_reads_the_verdict_the_report_leads_with():
    certified = verdict("blocked", unverifiable_blocked=4)
    machine = verdict("partial_reproduction", machine=2, verified=2, unverifiable_blocked=2)
    b = badges.computational(certified, machine)
    assert (b.level, b.machine, b.line, b.certified) == ("partial", True, "2 of 4 selected results reproduced, 2 could not be checked.", "blocked")
    # a machine verdict no model's work decides is the certified one: not labelled machine-generated
    b = badges.computational(certified, verdict("blocked", unverifiable_blocked=4))
    assert (b.level, b.machine, b.line, b.certified) == ("not_assessed", False, "Blockers prevented checking any of the paper's results.", None)
    # inconclusive is not assessed, though results reproduced: the line says why
    b = badges.computational(NS(**(vars(verdict("inconclusive", verified=4)) | {"reason": "The code ran outside a sandbox."})), None)
    assert (b.level, b.line) == ("not_assessed", "Inconclusive: The code ran outside a sandbox. 4 of 4 selected results reproduced.")
    b = badges.computational(verdict("failed_reproduction", verified=1, failed_verification=1, different_specification=1, unverifiable_blocked=1), None)
    assert b.line == "1 of 4 selected results reproduced, 1 did not, 1 computed differently from the paper, 1 could not be checked."


@pytest.mark.parametrize("summary, level, line", [
    ({"match": 4, "figure": 2}, "earned", "4 of 4 selected results match the paper; 2 figures compared visually."),
    ({"match": 2, "within": 1, "deviation": 1}, "partial", "2 of 4 selected results match the paper."),  # within a tolerance is no match
    ({"match": 1, "missing": 2}, "not_earned", "1 of 3 selected results match the paper."),
    ({"figure": 1}, "not_assessed", "No results to compare automatically. 1 figure compared visually."),
    ({}, "not_assessed", "No results to compare automatically.")])
def test_recreation_counts_exact_matches_without_figures(summary, level, line):
    b = badges.recreation(NS(summary=summary))
    assert (b.level, b.line, b.machine) == (level, line, True)


def desc(statuses, *, code_only=(), complete=True, omitted=0):
    return NS(reported_analyses=[NS(status=s) for s in statuses], code_only=[NS(kind=k) for k in code_only],
              coverage=NS(complete=complete and not omitted, omitted=[NS()] * omitted))


def test_descriptive_needs_every_analysis_consistent_nothing_unreported_and_full_coverage():
    assert badges.descriptive(desc(["consistent"] * 3)).level == "earned"
    assert badges.descriptive(desc(["consistent"] * 3, code_only=["step"])).level == "earned"  # a processing step isn't an analysis
    b = badges.descriptive(desc(["consistent"] * 3, code_only=["variant"]))
    assert (b.level, b.line) == ("partial", "3 of 3 reported analyses described consistently with the code; the code holds 1 unreported "
                                            "analysis or variant.")
    assert badges.descriptive(desc(["consistent"] * 3, complete=False)).level == "partial"
    assert badges.descriptive(desc(["consistent", "differs", "unclear"])).level == "partial"
    assert badges.descriptive(desc(["differs", "not_found_in_code"])).level == "not_earned"
    assert (badges.descriptive(desc([])).level, badges.descriptive(None).line) == ("not_assessed", "Not run.")
    assert badges.descriptive(desc(["consistent"])).line == "1 of 1 reported analysis described consistently with the code."


def test_descriptive_does_not_hold_analyses_against_the_paper_when_scripts_were_left_out():
    b = badges.descriptive(desc(["not_found_in_code"] * 3, omitted=2))
    assert (b.level, b.line) == ("not_assessed", "None of the 3 reported analyses could be checked: 2 author scripts left out of the check "
                                                 "may hold them.")
    b = badges.descriptive(desc(["not_found_in_code"] * 3, omitted=2, code_only=["analysis"]))
    assert (b.level, b.line) == ("not_assessed", "None of the 3 reported analyses could be checked: 2 author scripts left out of the check "
                                                 "may hold them; the code holds 1 unreported analysis or variant.")
    b = badges.descriptive(desc(["consistent", "not_found_in_code"], omitted=1))
    assert (b.level, b.line) == ("partial", "1 of 2 reported analyses described consistently with the code; 1 not found, but 1 author script "
                                            "left out of the check may hold it.")
    assert badges.descriptive(desc(["differs", "not_found_in_code"], omitted=1)).level == "not_earned"
    assert badges.descriptive(desc(["not_found_in_code"] * 3, complete=False)).level == "not_earned"  # only the paper was excerpted


def test_every_level_has_artwork_without_ids():
    for kind in ("computational", "descriptive", "recreation"):
        for level in badges.LEVEL_LABEL:
            art = badges.svg(badges.not_assessed(kind, "x").model_copy(update={"level": level}))
            assert art.startswith("<svg") and ' id="' not in art  # inlined several times on one page


def caveat(*kinds, marked=False, certified=None):
    """The summary's caveat for checks of these kinds resting on AI work (descriptive marked as this package's own)."""
    from reprocrowd import report
    env = report.template_env()
    checks = [{"badge": badges.not_assessed(k, "x").model_copy(update={"machine": k in kinds, "certified": certified if k == "computational" else None}),
               "marked": marked and k == "descriptive"} for k in ("computational", "descriptive", "recreation")]
    return env.from_string('{% import "_report_checks.html.j2" as chk with context %}{{ chk.caveat() }}').render(checks=checks, provisional=None)


@pytest.mark.parametrize("kinds, left", [
    (("descriptive",), ""),  # the whole caveat goes
    (("computational", "descriptive"), "computational reproducibility."),
    (("descriptive", "recreation"), "recreation."),
    (("computational", "descriptive", "recreation"), "computational reproducibility · recreation.")])
def test_a_withdrawn_descriptive_check_leaves_the_caveat_whole(kinds, left):
    from reprocrowd import report
    html = caveat(*kinds, marked=True)
    assert html.count('<p class="machine-caveat">') == 1
    stripped = report.strip_block(html, "descriptive", "Removed.")
    assert "descriptive" not in stripped
    if left:
        assert f"not reviewed by a person:</b> {left}" in stripped
    else:
        assert "machine-caveat" not in stripped


def test_the_caveat_names_only_the_checks_resting_on_ai_work():
    assert caveat() == ""  # nothing rests on AI work: no caveat
    html = caveat("recreation")
    assert "not reviewed by a person:</b> recreation.</p>" in html and "certified" not in html
    html = caveat("computational", certified="partial_reproduction")
    assert "its certified verdict is <b>partially reproduced</b>" in html
    assert "its certified verdict is <b>some new status</b>" in caveat("computational", certified="some_new_status")  # no crash


def test_a_damaged_other_track_file_fails_validation():
    from pydantic import ValidationError

    from reprocrowd.schemas.badges import Badge, OtherTrack

    with pytest.raises(ValidationError):  # a certified verdict belongs only to a machine-generated computational badge
        Badge(kind="recreation", level="earned", line="x", machine=True, certified="blocked")
    ok = {"package_id": "p", "track": "original_code", "folder": "original_code", "taken_at": "2026-12-19T00:00:00Z", "current": True,
          "has_report": True, "badges": [{"kind": "computational", "level": "earned", "line": "x", "machine": False}]}
    OtherTrack.model_validate(ok)
    for bad in ({"folder": ".."}, {"folder": "a/b"}, {"track": "recreation"}, {"badges": ok["badges"] * 2}):
        with pytest.raises(ValidationError):
            OtherTrack.model_validate({**ok, **bad})

    # the published schema says the same, except that it can't see a repeated kind
    import json
    from pathlib import Path

    from jsonschema import Draft202012Validator
    v = Draft202012Validator(json.loads((Path(__file__).parents[1] / "schemas" / "other-track.schema.json").read_text()))
    assert v.is_valid(ok)
    certified_elsewhere = [{"kind": "descriptive", "level": "earned", "line": "x", "machine": True, "certified": "blocked"}]
    for bad in ({"folder": ".."}, {"folder": "a/b"}, {"track": "recreation"}, {"badges": certified_elsewhere},
                {"badges": ok["badges"] * 3}):
        assert not v.is_valid({**ok, **bad}), bad


@pytest.mark.parametrize("track_a, expected", [
    (False, "Scope: every selected result was added by hand or imported · 2 of the selected could not be checked · "),
    (True, "Scope: every selected result was added by hand or imported · "),  # Track A's badge line gives that count
])
def test_the_summary_scope_line_of_a_selection_made_by_hand(track_a, expected):
    from reprocrowd import report
    coverage = NS(recorded=True, left_out=0, selection=NS(extraction_runs=[]), unchecked_count=2)
    html = report.template_env().from_string('{% import "_report_checks.html.j2" as chk with context %}{{ chk.scope_brief() }}').render(
        coverage=coverage, verdict=NS() if track_a else None)
    assert " ".join(html.split()) == f'<p class="scope-line">{expected}<a href="#what-was-not-checked">What was not checked</a></p>'
