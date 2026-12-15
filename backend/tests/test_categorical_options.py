"""The answers a categorical claim chooses among (``options``): validated with the target, invisible in old hashes, shown to
the coding assistant sorted (never in an order that gives the paper's answer away), and binding on its predicate labels."""
import itertools
import json

import pytest
from pydantic import ValidationError

from reprocrowd import curation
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


def test_old_frozen_targets_keep_their_hash_and_bytes():
    """A target frozen before options existed: same set hash, same results_schema.json bytes."""
    old = {"id": "T001", "type": "categorical", "description": "direction", "expected": "higher", "refs": [], "unreferenced": True,
           "note": "p. 3", "unit": None}
    t = Target.model_validate(old)
    expected_hash = curation.canonical_sha256([{k: v for k, v in old.items() if v is not None} | {"unreferenced": True}])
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
    return mapping(tid, artifact_relpath="res.csv", kind="categorical_predicate", selector={
        "conditions": [{"left": {"row": 1, "col": "aic1"}, "op": "<", "right": {"row": 1, "col": "aic2"}}], "when_true": yes, "when_false": no})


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
