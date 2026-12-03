"""Stored comparison settings: one per package, read by every grading path."""
import json

from test_api import problem  # noqa: F401
from test_claims_results import _run, _status, _targets
from test_claims_script import _claims


def test_defaults_then_stored(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.get(P + "/compare-settings").json() == {"rounding": "reported", "threshold": 5}
    r = client.put(P + "/compare-settings", json={"rounding": 2, "threshold": 10})
    assert r.status_code == 200 and r.json() == {"rounding": 2, "threshold": 10}
    assert client.get(P + "/compare-settings").json() == {"rounding": 2, "threshold": 10}
    assert (root / "compare_settings.json").exists()
    res = {r["name"]: r for r in json.loads((root / "datapackage.json").read_text())["resources"]}
    assert "compare-settings" in res
    assert client.put(P + "/compare-settings", json={"rounding": "x"}).status_code == 422


def test_stored_settings_grade_everywhere(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "prepare.py").write_text("")
    targets = _targets(client, P)
    lines = [f"record({t!r}, {targets[t]['expected'] * 1.07!r}, 'A')" for t in claims_["C1"]["evidence"]]  # 7 % off
    (root / "claims" / "C1.py").write_text("\n".join(lines) + "\n")
    _run(client, P, pkg)
    assert _status(client, P)["C1"]["state"] == "not_reproduced"
    assert client.put(P + "/compare-settings", json={"rounding": 2, "threshold": 10}).status_code == 200
    assert _status(client, P)["C1"]["state"] == "reproduced"  # stored 10 %, no parameters
    assert client.get(P + "/claims:trace").json()["claims"][0]["result"]["verdict"] == "reproduced"
    cmp = client.get(P + "/comparison").json()
    assert cmp["settings"] == {"rounding": 2, "threshold": 10}
    # explicit parameters still win
    st = {s["claim"]: s for s in client.get(P + "/claims:status", params={"threshold": 5}).json()}
    assert st["C1"]["state"] == "not_reproduced"
    assert client.get(P + "/comparison", params={"threshold": 5}).json()["settings"]["threshold"] == 5
    assert client.put(P + "/report", json={}).status_code in (200, 201)
    assert json.loads((root / "comparison.json").read_text())["settings"] == {"rounding": 2, "threshold": 10}
    assert client.put(P + "/report", json={"threshold": 7}).status_code in (200, 201)
    assert json.loads((root / "comparison.json").read_text())["settings"] == {"rounding": 2, "threshold": 7}


def test_rounding_alone_decides(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "prepare.py").write_text("")
    targets = _targets(client, P)
    # each value is the paper's rounded to a whole number plus 0.1: equal after rounding to 0 decimals, not within 0 % otherwise
    lines = [f"record({t!r}, {round(targets[t]['expected']) + 0.1!r}, 'A')" for t in claims_["C1"]["evidence"]]
    (root / "claims" / "C1.py").write_text("\n".join(lines) + "\n")
    _run(client, P, pkg)
    assert client.put(P + "/compare-settings", json={"rounding": "reported", "threshold": 0}).status_code == 200
    assert _status(client, P)["C1"]["state"] == "not_reproduced"
    assert client.put(P + "/compare-settings", json={"rounding": 0, "threshold": 0}).status_code == 200
    assert _status(client, P)["C1"]["state"] == "reproduced"
    assert client.get(P + "/claims:trace").json()["claims"][0]["result"]["verdict"] == "reproduced"


def test_report_archive_and_deposit_follow_the_report(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.put(P + "/script", json={"template": "python"}).status_code == 200
    (root / "prepare.py").write_text("")
    targets = _targets(client, P)
    lines = [f"record({t!r}, {targets[t]['expected'] * 1.07!r}, 'A')" for t in claims_["C1"]["evidence"]]  # 7 % off
    (root / "claims" / "C1.py").write_text("\n".join(lines) + "\n")
    _run(client, P, pkg)
    assert client.put(P + "/report", json={"threshold": 10}).status_code in (200, 201)
    assert client.put(P + "/compare-settings", json={"rounding": "reported", "threshold": 5}).status_code == 200
    assert _status(client, P)["C1"]["state"] == "not_reproduced"  # the app: the stored settings
    assert client.put(P + "/archive").status_code == 201
    trace = json.loads((root / "claims_trace.json").read_text())
    assert trace["claims"][0]["result"]["verdict"] == "reproduced"  # the archive: the report's settings


def test_corrupt_settings_fall_back_to_defaults(client, pkg):
    P, root, claims_, _ = _claims(client, pkg, tick=("C1",))
    assert client.put(P + "/compare-settings", json={"rounding": 2, "threshold": 10}).status_code == 200
    for bad in ("{not json", '{"rounding": "x"}'):
        (root / "compare_settings.json").write_text(bad)
        assert client.get(P + "/claims:status").status_code == 200
        assert client.get(P + "/compare-settings").json() == {"rounding": "reported", "threshold": 5}
