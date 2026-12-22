"""Issue #183: a recreation script can't turn a deviation into a match by declaring its own precision (``interval``). Only
the app sets an interval, for a value Track A reads from a console or derives from rounded values; the paper's own
approximations (``~60``) and the exploratory tolerance are unaffected."""
import json

import pytest

from reprocrowd.compare import INTERVAL_NOTE, compare, declared_intervals
from reprocrowd.schemas.comparison import CURRENT_POLICY, CompareSettings
from reprocrowd.schemas.curation import Target

from test_jobs import wait
from test_original_code_stage1 import pkg_a  # noqa: F401
from test_run import package_with_targets

PROPS = dict(type="number", description="Mean", unreferenced=True, note="fixture")
ONE = [Target(id="T001", expected="1", **PROPS)]
PLAIN = {"results": [{"id": "T001", "value": 5}]}
CLAIMED = {"results": [{"id": "T001", "value": 5, "interval": ["0", "10"]}]}


def test_a_declared_interval_does_not_upgrade_a_deviation():
    plain = compare(ONE, PLAIN, CompareSettings())
    claimed = compare(ONE, CLAIMED, CompareSettings())
    assert plain.rows[0].status == claimed.rows[0].status == "deviation"
    assert claimed.rows[0].relative_error == plain.rows[0].relative_error and "known to lie in" not in claimed.rows[0].reproduced_text
    assert plain.output_errors == [] and claimed.output_errors == [f"results[0] (T001): {INTERVAL_NOTE}"]
    assert claimed.summary == plain.summary == {"deviation": 1}
    # the same file written by Track A from its recorded extractions keeps its interval
    assert compare(ONE, CLAIMED, CompareSettings(), trusted_intervals=True).rows[0].status == "match"


def test_a_malformed_declared_interval_keeps_the_value():
    for interval in (["a", "b"], "wide", [1]):
        c = compare(ONE, {"results": [{"id": "T001", "value": 1, "interval": interval}]}, CompareSettings())
        assert c.output_errors == [f"results[0] (T001): {INTERVAL_NOTE}"] and c.rows[0].status == "match"
    assert [declared_intervals(raw) for raw in ({"results": 1}, {"results": True}, [], CLAIMED)] == [[], [], [], ["T001"]]


@pytest.mark.parametrize("st", [CompareSettings(), CompareSettings(rounding_match=False, partial_units=0)])
def test_the_paper_s_approximation_keeps_the_nearest_ten_and_both_ties(st):
    targets = [Target(id=f"T00{i}", expected="~60", **PROPS) for i in range(1, 6)]
    values = [54, 55, 64, 65, 66]
    rows = compare(targets, {"results": [{"id": t.id, "value": v} for t, v in zip(targets, values)]}, st).rows
    # 54 and 66 are one ten away from the paper's single significant digit
    off = "partial" if st.partial_units else "deviation"
    assert [r.status for r in rows] == [off, "match", "match", "match", off]
    assert all(r.quantum == 1 and "nearest 10" in r.note for r in rows if r.status == "match")


def test_partial_matches_ignore_a_declared_interval():
    t = [Target(id="T001", expected="~10.0", **PROPS)]
    assert compare(t, {"results": [{"id": "T001", "value": 10.4}]}, CompareSettings()).rows[0].status == "partial"
    assert compare(t, {"results": [{"id": "T001", "value": 10.4, "interval": ["0", "20"]}]}, CompareSettings()).rows[0].status == "partial"


@pytest.mark.parametrize("expected,value,interval", [("0.263", 0.26, ["0.255", "0.265"]),  # a console's 0.26
                                                     ("0.28", 0.28, ["0.27", "0.29"])])  # derived 0.14 + 0.14
def test_track_a_intervals_still_agree_at_the_output_s_precision(expected, value, interval):
    t = [Target(id="T001", expected=expected, **PROPS)]
    raw = {"results": [{"id": "T001", "value": value, "interval": interval}]}
    row = compare(t, raw, CompareSettings(rounding_match=False, partial_units=0), trusted_intervals=True).rows[0]
    assert row.status == "match" and "known to lie in" in row.reproduced_text


SCRIPT = """import json, os
os.makedirs("outputs", exist_ok=True)
json.dump({{"results": [{{"id": "T005", "value": 5{extra}, "step": "A01"}}]}}, open("outputs/results.json", "w"))
"""


def _report(client, P):
    r = client.put(P + "/report", json={})
    assert r.status_code in (200, 201), r.text
    return json.loads(client.get(P + "/comparison").text)


def test_recreation_interval_through_run_report_and_reload(client, pkg):
    from reprocrowd import evidence, report
    from reprocrowd.errors import ApiError
    from reprocrowd.package import Registry

    from test_run import REF

    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    t = client.post(P + "/targets", json={"type": "number", "description": "count", "expected": "1", "refs": REF})
    assert t.status_code == 201 and t.json()["id"] == "T005", t.text  # printed as 1: the issue's example
    assert client.put(P + "/script", json={"template": "python"}).status_code in (200, 201)  # freezes T005 too
    for extra in ("", ', "interval": ["0", "10"]'):
        (root / "analysis.py").write_text(SCRIPT.format(extra=extra))
        job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])
        assert any(INTERVAL_NOTE in e for e in job["result"]["output_errors"]) == bool(extra)
        cmp = _report(client, P)
        row = next(r for r in cmp["rows"] if r["target"] == "T005")
        assert row["status"] == "deviation" and row["relative_error"] == pytest.approx(400) and cmp["policy"] == CURRENT_POLICY
        assert any(INTERVAL_NOTE in e for e in cmp["output_errors"]) == bool(extra)
        html = (root / "report.html").read_text()
        assert "known to lie in" not in html and ("set only by the app" in html) == bool(extra)

    # reopened from disk, as a package saved by an earlier version: its schema copy doesn't know the current policy yet
    copy = root / "schemas" / "comparison.schema.json"
    copy.write_text(copy.read_text().replace(f'"{CURRENT_POLICY}",', ""))
    client.delete(P)
    again = client.post("/v1/packages", json={"path": str(root), "adopt": True})
    assert again.status_code == 201, again.text
    P2 = f"/v1/packages/{again.json()['id']}"
    cmp = json.loads(client.get(P2 + "/comparison").text)
    assert next(r for r in cmp["rows"] if r["target"] == "T005")["status"] == "deviation"
    cmp = _report(client, P2)
    assert next(r for r in cmp["rows"] if r["target"] == "T005")["status"] == "deviation"
    assert f'"{CURRENT_POLICY}"' in copy.read_text()  # refreshed with the report
    assert client.get(P2 + "/validation").json()["valid"]

    # a comparison saved under an earlier policy, which let the interval decide, is no longer published
    pkg2 = Registry().get(again.json()["id"])
    saved = json.loads(pkg2.path("comparison.json").read_text())
    report.recorded_comparison(pkg2)  # the current one is
    saved |= {"schema_version": "1.3", "settings": {"rounding": "reported", "threshold": 5}}
    new = ("absolute_error", "units_off", "relative_error")
    saved["rows"] = [{k: v for k, v in r.items() if k not in (*new, "cells")} for r in saved["rows"]]
    saved["policy"] = saved["basis"]["policy"] = "reprocrowd-compare/7"
    pkg2.path("comparison.json").write_text(json.dumps(saved))
    with pytest.raises(ApiError) as e:
        report.recorded_comparison(pkg2)
    assert e.value.code == "report_stale" and "interval" in e.value.message
    saved["policy"], saved["basis"]["policy"] = None, "reprocrowd-compare/7"  # an older file: the basis records the policy
    pkg2.path("comparison.json").write_text(json.dumps(saved))
    with pytest.raises(ApiError) as e:
        report.recorded_comparison(pkg2)
    assert e.value.code == "report_stale" and "interval" in e.value.message
    saved["policy"] = saved["basis"]["policy"] = "reprocrowd-compare/8"  # /8 already rejected the script's interval
    pkg2.path("comparison.json").write_text(json.dumps(saved))
    report.recorded_comparison(pkg2)
    saved["policy"] = saved["basis"]["policy"] = "reprocrowd-compare/7"
    # without a declared interval, the earlier policy scored the recreation the same way and the report stands
    results = json.loads(pkg2.path("outputs/results.json").read_text())
    results["results"] = [{k: v for k, v in r.items() if k != "interval"} for r in results["results"]]
    pkg2.path("outputs/results.json").write_text(json.dumps(results))
    saved["basis"]["results_sha256"] = evidence.digest(pkg2, "outputs/results.json")
    pkg2.path("comparison.json").write_text(json.dumps(saved))
    report.recorded_comparison(pkg2)


@pytest.mark.parametrize("bad_runs", [(1,), (2,)])
def test_an_interval_in_either_recreation_run_is_rejected(client, pkg, bad_runs):
    root = package_with_targets(client, pkg)
    P = f"/v1/packages/{pkg}"
    (root / "analysis.py").write_text(f"""import json, os
n = 2 if 'reprocrowd-run-2-' in os.environ.get('HOME', '') else 1
os.makedirs('outputs', exist_ok=True)
row = {{'id': 'T001', 'value': 2.31, 'step': 'A01'}}
if n in {bad_runs}:
    row['interval'] = ['2.3', '2.32']
json.dump({{'results': [row]}}, open('outputs/results.json', 'w'))
""")
    job = wait(client, pkg, client.post(P + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    det = job["result"]["determinism"]
    assert det["status"] == "failed" and det["invalid_runs"] == list(bad_runs)
    assert any(INTERVAL_NOTE in e for e in det["run1_output_errors"]) == (1 in bad_runs)
    assert any(INTERVAL_NOTE in e for e in job["result"]["output_errors"]) == (2 in bad_runs)


def test_a_track_a_console_value_keeps_its_interval(client, pkg_a, tmp_path, monkeypatch):
    """Track A writes the interval itself, from the console token it read: 0.26 agrees with the paper's 0.263."""
    from reprocrowd.config import settings
    from test_original_code_run import configure, entry, mapping, run_job, target

    monkeypatch.setattr(settings(), "run_enforce_sandbox", False)
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": "print('Mean: 0.26')\n"}, targets=[target("0.263")],
                       entrypoints=[entry(path="a.py", runner="python_script")],
                       mappings=[mapping(artifact_relpath="stdout.log", kind="log_regex", selector={"pattern": r"^Mean: ([0-9.]+)$"})])
    job = run_job(client, pkg_a, url, allow_unconfined=True)
    assert job["status"] == "succeeded" and job["result"]["output_errors"] == [], job
    assert json.loads(pkg_a.path("outputs/results.json").read_text())["results"][0]["interval"] == ["0.255", "0.265"]
    row = client.get(url + "/comparison").json()["rows"][0]
    assert row["status"] == "match" and "known to lie in" in row["reproduced_text"]


@pytest.mark.parametrize("lo,hi,share", [("-0.01", "0", "some"), ("0", "0", "all"), ("0.001", "0.02", "all"), ("-0.02", "-0.01", "none"), ("0.03", "0.04", "none")])
def test_zero_is_the_last_accepted_value_of_an_interval(lo, hi, share):
    """0 is one unit from 0.01, as ``compare_num`` counts it; a negative value has the opposite sign."""
    from decimal import Decimal

    from reprocrowd.numbers import share_within

    assert share_within(Decimal("0.01"), "=", -2, 1, Decimal(lo), Decimal(hi)) == share
