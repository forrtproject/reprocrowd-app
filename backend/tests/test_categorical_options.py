"""The answers a categorical claim chooses among (``options``): validated with the target, invisible in old hashes, shown to
the coding assistant sorted (never in an order that gives the paper's answer away), and binding on its predicate labels."""
import itertools
import json

import pytest
from pydantic import ValidationError

from reprocrowd import curation
from reprocrowd.recipes import extract
from reprocrowd.api.models import BlindedTarget
from reprocrowd.package import dump_json
from reprocrowd.schemas.curation import Target, TargetFields
from reprocrowd.schemas.exports import ResultsSchema
from test_api import problem
from test_original_code_e2e import confined, py, writes  # noqa: F401
from test_original_code_run import configure
from test_original_code_stage1 import mapping, pkg_a, target  # noqa: F401
from test_track_a_assist import assist, ok  # noqa: F401

ANSWERS = ["favors M2", "no difference", "favors M1"]


def cat(expected="favors M1", options=ANSWERS, **kw):
    return target(expected, type="categorical", description="which model the AIC favours", options=options) | kw


# ---------- the target ----------


def test_options_hold_the_papers_answer():
    assert TargetFields.model_validate(cat()).options == ANSWERS
    assert TargetFields.model_validate(cat("Favors  m1")).options == ANSWERS  # compared like the comparison compares text
    assert TargetFields.model_validate(cat(options=[])).options is None
    for bad, why in ((cat("favors M3"), "one of the options"), (cat(options=["favors M1"]), "at least 2"),
                     (cat(options=["favors M1", "FAVORS m1"]), "must differ"), (cat(options=["favors M1", " "]), "at least 1"),
                     (target("1.2", options=["1.2", "1.3"]), "only apply to categorical")):
        with pytest.raises(ValidationError, match=why):
            TargetFields.model_validate(bad)


def test_a_models_options_that_are_no_set_of_answers_are_dropped_not_the_target():
    from reprocrowd.schemas.curation import TargetLlmItem

    def extracted(**kw):
        item = TargetLlmItem.model_validate({"type": "categorical", "description": "AIC", "expected": "favors M1", "refs": ["s1"]} | kw)
        data = curation._normalize_target(item.model_dump(exclude={"refs"}) | {"id": "T001", "unreferenced": True, "note": "x"})
        return Target.model_validate(data).options
    assert extracted(options=ANSWERS) == ANSWERS
    for bad in (["M1 has lower AIC", "favors M2"], ["favors M1"], ["favors M1", "Favors M1"], ["favors M1", ""], ["favors M1", "x" * 201]):
        assert extracted(options=bad) is None, bad
    assert extracted(type="number", expected="2", options=["2", "3"]) is None


def test_a_models_malformed_options_are_dropped_before_the_target_is_validated(pkg_a):
    cur = curation.Curation(pkg_a, "targets")
    item = {"key": "k1", "type": "categorical", "description": "AIC", "expected": "favors M1", "refs": ["sec1.p1.s1"]}
    index = {"sec1.p1.s1": None}

    def saved(raw):
        c = extract._candidate("targets", raw, "x1", index, set(index))
        assert c.errors == []
        return cur._from_llm(c.item, "T001", "x1", {}, None)
    for bad in (["favors M1", None], ["favors M1", 2], "favors M1", {"a": "favors M1"}):
        t = saved(item | {"options": bad})
        assert (t.expected, t.options) == ("favors M1", None), bad
    assert saved(item | {"options": ANSWERS}).options == ANSWERS


def test_old_frozen_targets_keep_their_hash_and_bytes():
    """A target frozen before options existed: same set hash, same results_schema.json bytes."""
    old = {"id": "T001", "type": "categorical", "description": "direction", "expected": "higher", "refs": [], "unreferenced": True,
           "note": "p. 3", "unit": None}
    t = Target.model_validate(old)
    expected_hash = "sha256:2b2fa3f67516fb896174a84fd657439762e8757fe684bb95d97adba999cf3f68"  # as computed before options existed
    assert curation.target_set_sha256([t]) == expected_hash
    raw = dump_json(ResultsSchema(paper={}, results=[t], target_set_sha256=expected_hash))
    assert b"options" not in raw and dump_json(ResultsSchema.model_validate_json(raw)) == raw
    assert json.loads(raw)["results"] == [{k: v for k, v in old.items() if v is not None}]
    # with options, the hash covers them
    assert curation.target_set_sha256([t.model_copy(update={"options": ["higher", "lower"]})]) != expected_hash


def test_the_blinded_view_sorts_the_options():
    views = []
    for order in itertools.permutations(ANSWERS):
        b = curation.blinded(Target.model_validate(cat(options=list(order)) | {"id": "T001"}))
        BlindedTarget.model_validate(b)
        views.append(b)
    assert all(v == views[0] for v in views) and views[0]["options"] == ["favors M1", "favors M2", "no difference"]
    assert "expected" not in views[0]


def test_options_are_edited_with_the_target(client, pkg_a):
    P = f"/v1/packages/{pkg_a.id}"
    assert client.post(P + "/targets", json=cat()).status_code == 201
    problem(client.patch(P + "/targets/T001", json={"expected": "favours M1"}), 422, "schema_invalid")
    r = client.patch(P + "/targets/T001", json={"expected": "favours M1", "options": ["favours M1", "favours M2", "no difference"]})
    assert r.status_code == 200 and r.json()["item"]["options"][0] == "favours M1"
    assert client.patch(P + "/targets/T001", json={"type": "number", "expected": "2"}).json()["item"]["options"] is None
    row, = client.get(P + "/targets", params={"view": "blinded"}).json()
    assert row["item"]["options"] is None


# ---------- the assistant ----------


def predicate(tid, yes, no):
    """Three answers, so each label the predicate gives has its own conditions (test_predicate_outcomes)."""
    a, b = {"row": 1, "col": "aic1"}, {"row": 1, "col": "aic2"}
    return mapping(tid, artifact_relpath="res.csv", kind="categorical_predicate", selector={"outcomes": [
        {"label": yes, "conditions": [{"left": a, "op": "<", "right": b}]}, {"label": no, "conditions": [{"left": a, "op": ">", "right": b}]}]})


def test_the_assistant_sees_sorted_options_and_must_use_them(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="aic1,aic2\n10,12\n")}, entrypoints=[py()], mappings=[],
                       targets=[cat(), cat(), target("42")])
    assist()  # sets the profile up
    prompt = confined.post(url + "/jobs:preview", json={"type": "original_code_assist", "profile": "test"}).json()["prompt"]
    assert 'Possible answers: "favors M1" | "favors M2" | "no difference"' in prompt
    agent = {"mappings": [predicate("T001", "Favors M1", "favors M2"), predicate("T002", "M1 has lower AIC", "favors M2")]}
    edit = ("s = json.loads(Path('original_code.json').read_text())\ns.update(json.loads(" + repr(json.dumps(agent)) + "))\n"
            "Path('original_code.json').write_text(json.dumps(s))")
    result = ok(assist(edit))
    s = confined.get(url + "/original-code").json()
    assert [m["target_id"] for m in s["mappings"]] == ["T001"]
    dropped, = result["rejected"]
    assert "mapping T002 dropped" in dropped and "'M1 has lower AIC' isn't one of the target's answers" in dropped


# ---------- a person's mappings and package validation ----------


def test_a_persons_predicate_must_use_the_answers_too(client, pkg_a, tmp_path, monkeypatch):
    from reprocrowd import original_code
    from reprocrowd.schemas.original_code import OriginalCodeSpec

    url = f"/v1/packages/{pkg_a.id}"
    for t in (cat(), cat()):
        assert client.post(url + "/targets", json=t).status_code == 201
    effective = curation.Curation.effective

    def t002_disabled(self, include_disabled=False):  # only a model's targets can be disabled; a disabled one keeps its mapping
        rows = [(t, o | {"disabled": t.id == "T002"}) for t, o in effective(self, include_disabled)] if self.spec.kind == "targets" else \
            effective(self, include_disabled)
        return rows if include_disabled else [r for r in rows if not r[1].get("disabled")]

    monkeypatch.setattr(curation.Curation, "effective", t002_disabled)
    configure(client, pkg_a, tmp_path, {"a.py": writes(res__csv="aic1,aic2\n10,12\n")}, entrypoints=[py()], mappings=[], targets=[])
    s = client.get(url + "/original-code").json()
    for tid in ("T001", "T002"):  # T002 isn't in the frozen results, but its answers still bind its predicate
        body = problem(client.put(url + "/original-code", json=s | {"mappings": [predicate(tid, "M1 has lower AIC", "favors M2")]}),
                       422, "invalid_reference")
        assert f"mapping {tid}: 'M1 has lower AIC' isn't one of the target's answers" in json.dumps(body)
    assert client.put(url + "/original-code", json=s | {"mappings": [predicate("T001", "Favors M1", "favors M2")]}).status_code == 200
    assert client.get(url + "/validation").json()["valid"]

    # a predicate stored before its labels were checked (or its target's answers changed): package validation reports it,
    # which makes the verdict stale_or_invalid; saving it unchanged isn't refused, confirming it is
    stored = client.get(url + "/original-code").json()
    stored["mappings"] = [predicate("T001", "M1 has lower AIC", "favors M2"), predicate("T002", "M1 has lower AIC", "favors M2")]
    original_code._write(pkg_a, OriginalCodeSpec.model_validate(stored))
    report = client.get(url + "/validation").json()
    labels = lambda issues: [e["message"].split(":")[0] for e in issues if e["stage"] == "semantic" and e["resource"] == "original-code"  # noqa: E731
                             and "isn't one of the target's answers" in e["message"]]
    assert not report["valid"] and labels(report["errors"]) == ["mapping T001"]
    assert labels(report["warnings"]) == ["mapping T002"]  # a disabled target isn't in the verdict: a warning
    assert client.get(url + "/verdict").json()["package_status"] == "stale_or_invalid"
    s = client.get(url + "/original-code").json()
    assert client.put(url + "/original-code", json=s).status_code == 200
    s["mappings"][0]["confirmed_by"] = "LW"
    problem(client.put(url + "/original-code", json=s), 422, "invalid_reference")
