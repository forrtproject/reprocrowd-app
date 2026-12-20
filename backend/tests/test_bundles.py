"""Bundles: the findings that targets belong to (issue #288), and the recipe each run records (issue #269)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from reprocrowd import recipes
from reprocrowd.curation import Curation, load_frozen, target_set_sha256
from reprocrowd.package import Registry
from reprocrowd.schemas.common import LlmCall
from reprocrowd.schemas.curation import Target, TargetBundle, TargetFields, bundle_errors, with_ancestors
from reprocrowd.schemas.exports import ResultsSchema
from test_jobs import wait
from test_run import FIXTURES

EX = "ex-paper-tei"
REF = [{"extraction": EX, "id": "sec3.p1.s1"}]
NUMBER = {"type": "number", "description": "d", "expected": "1.5", "refs": REF}


def bundle(id: str, parent: str | None = None, **more) -> TargetBundle:
    return TargetBundle(id=id, parent=parent, description=f"finding {id}", **more)


@pytest.fixture
def curated(client, pkg):
    """Two runs of two targets each, and bundles: B001 (run1) > B002 (run1), B003 (run1, no target), B004 > B005 (run2)."""
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    runs = [client.post(P + "/targets/runs", json={"extraction": EX, "profile": "structured"}).json() for _ in range(2)]
    first, second = ([e["base"]["id"] for e in r["entries"]] for r in runs)
    set_bundles(pkg, [bundle("B001", run="run1", kind="comparison", measure="mean difference", method="t test", refs=REF),
                      bundle("B002", "B001", run="run1"), bundle("B003", run="run1"), bundle("B004", run="run2"), bundle("B005", "B004", run="run2")],
                {first[0]: "B002", second[0]: "B005"})
    return P, first, second


def set_bundles(pkg: str, bundles: list[TargetBundle], members: dict[str, str]) -> None:
    """Write bundles as a run of a bundled recipe would: into the file and the extracted version of its targets."""
    cur = Curation(Registry().get(pkg), "targets")
    with cur.pkg.locked():
        f = cur.load()
        f.bundles = bundles
        for e in (e for r in f.llm_runs for e in r.entries if e.base.id in members):
            e.base = e.base.model_copy(update={"bundle": members[e.base.id]})
        cur._save(f)


def stored(pkg: str, name: str = "targets.json") -> dict:
    return json.loads((Path(Registry().get(pkg).root) / name).read_text())


def ids(data: dict) -> list[str]:
    return [b["id"] for b in data["bundles"]]


# ---------- the models ----------


def test_a_role_needs_a_number_in_a_bundle():
    assert TargetFields(**NUMBER, bundle="B001", role="whatever the recipe calls it").role == "whatever the recipe calls it"  # free text for now
    for type_, expected in (("categorical", "higher"), ("table", [["a"]]), ("figure", None)):
        item = {"type": type_, "description": "d", "expected": expected, "refs": REF, "bundle": "B001"}
        assert TargetFields(**item).bundle == "B001"
        with pytest.raises(ValidationError, match="role only applies"):
            TargetFields(**item, role="point")
    with pytest.raises(ValidationError, match="role only applies"):
        TargetFields(**NUMBER, role="point")


def test_the_published_schemas_refuse_what_the_models_refuse(client, pkg, curated):
    """A role outside a bundle, and a call without (only) what names its prompt: the recipe or the template."""
    schema = json.loads((Path(__file__).parents[1] / "schemas/targets.schema.json").read_text())
    check = Draft202012Validator(schema)
    data = stored(pkg)
    assert check.is_valid(data)
    entry = next(e for e in data["llm_runs"][0]["entries"] if e["base"]["type"] == "number" and "bundle" in e["base"])
    entry["base"]["role"] = "point"
    assert check.is_valid(data)
    for outside in ({"bundle": None}, {}):
        kept = {k: v for k, v in entry["base"].items() if k != "bundle"}
        entry["base"] = kept | outside
        assert not check.is_valid(data)
        entry["base"]["role"] = None
        assert check.is_valid(data)
        entry["base"]["role"] = "point"
    entry["base"].pop("role")
    call = data["llm_runs"][0]["call"]
    recipe = call.pop("recipe")
    for named, ok in (({"recipe": recipe}, True), ({"recipe": recipe, "template": None}, True), ({}, False), ({"template": "default"}, False),
                      ({"recipe": recipe, "template": "default"}, False), ({"task": "reconcile", "template": "default"}, True),
                      ({"task": "reconcile", "recipe": recipe}, False), ({"task": "reconcile"}, False)):
        changed = call | named
        assert check.is_valid(data | {"llm_runs": [data["llm_runs"][0] | {"call": changed}]}) is ok, named
        if ok:
            LlmCall.model_validate(changed)
        else:
            with pytest.raises(ValidationError):
                LlmCall.model_validate(changed)


def test_bundle_errors_name_each_problem():
    assert bundle_errors([bundle("B001"), bundle("B002", "B001")]) == []
    assert bundle_errors([bundle("B001"), bundle("B001")]) == ["B001: more than one bundle has this id"]
    assert bundle_errors([bundle("B002", "B009")]) == ["B002: parent: no bundle 'B009'"]
    assert bundle_errors([bundle("B001", "B001")]) == ["bundles: cycle B001 → B001"]
    assert bundle_errors([bundle("B001", "B003"), bundle("B002", "B001"), bundle("B003", "B002")]) == ["bundles: cycle B001 → B003 → B002 → B001"]
    target = Target(id="T001", **NUMBER, bundle="B009")
    assert bundle_errors([], [target]) == ["T001: bundle: no bundle 'B009'"]
    with pytest.raises(ValidationError, match="no bundle 'B009'"):
        ResultsSchema(paper={}, results=[target])


def test_ancestors_are_found_up_to_the_root_and_a_cycle_ends():
    chain = [bundle("B003", "B002"), bundle("B002", "B001"), bundle("B001"), bundle("B004")]
    assert [b.id for b in with_ancestors(chain, ["B003"])] == ["B003", "B002", "B001"]
    assert [b.id for b in with_ancestors([bundle("B001", "B002"), bundle("B002", "B001")], ["B001"])] == ["B001", "B002"]


def test_a_target_without_a_bundle_hashes_as_before():
    """Track A's mapping confirmations are bound to the hash of the targets."""
    t = Target(id="T001", **NUMBER)
    assert target_set_sha256([t]) != target_set_sha256([t.model_copy(update={"bundle": "B001"})])
    assert "bundle" not in t.model_dump(exclude_none=True)


# ---------- curation ----------


def test_a_target_can_only_join_a_bundle_that_exists(client, pkg, curated):
    P, first, _ = curated
    r = client.post(P + "/targets", json={**NUMBER, "bundle": "B009"})
    assert r.status_code == 422 and r.json()["code"] == "invalid_reference" and "bundle: no bundle 'B009'" in r.text
    made = client.post(P + "/targets", json={**NUMBER, "bundle": "B001", "role": "point"})
    assert made.status_code == 201 and (made.json()["bundle"], made.json()["role"]) == ("B001", "point")
    assert client.patch(f"{P}/targets/{first[1]}", json={"bundle": "B009"}).status_code == 422
    assert client.post(P + "/targets:import", json={"items": [{**NUMBER, "external_id": "x", "bundle": "B009"}]}).status_code == 422


@pytest.mark.parametrize("change", [{"bundle": None}, {"type": "categorical", "expected": "higher"}])
def test_leaving_the_bundle_or_the_type_number_drops_the_role(client, pkg, curated, change):
    P = curated[0]
    tid = client.post(P + "/targets", json={**NUMBER, "bundle": "B001", "role": "point"}).json()["id"]
    r = client.patch(f"{P}/targets/{tid}", json=change)
    assert r.status_code == 200 and r.json()["item"]["role"] is None, r.text


def test_the_blinded_view_leaves_bundles_out(client, pkg, curated):
    P = curated[0]
    items = client.get(P + "/targets", params={"view": "blinded"})
    assert items.status_code == 200 and not any({"bundle", "role"} & set(i["item"]) for i in items.json())


def test_deleting_a_run_deletes_the_bundles_only_it_used(client, pkg, curated):
    P = curated[0]
    assert client.delete(P + "/targets/runs/run1").status_code == 204
    data = stored(pkg)
    assert ids(data) == ["B004", "B005"] and data["last_bundle"] == 5
    assert client.delete(P + "/targets/runs/run2").status_code == 204
    data = stored(pkg)
    assert ids(data) == [] and data["last_bundle"] == 5  # no id is used twice


def test_a_deleted_runs_bundle_stays_while_something_is_in_it(client, pkg, curated):
    P, _, second = curated
    manual = client.post(P + "/targets", json={**NUMBER, "bundle": "B002", "role": "point"}).json()["id"]
    assert client.delete(P + "/targets/runs/run1").status_code == 204
    assert ids(stored(pkg)) == ["B001", "B002", "B004", "B005"]  # B001 encloses B002; B003 was only run1's
    assert client.get(P + "/validation").json()["valid"]
    # the extracted version of an edited target counts too: dropping the edit restores it
    assert client.patch(f"{P}/targets/{second[0]}", json={"bundle": "B002"}).status_code == 200
    assert client.delete(f"{P}/targets/{manual}").status_code == 204
    assert client.delete(f"{P}/targets/{second[0]}/edit").json()["bundle"] == "B005"


def test_a_bundle_that_encloses_another_runs_bundle_stays(client, pkg, curated):
    P = curated[0]
    set_bundles(pkg, [bundle("B001", run="run1"), bundle("B002", "B001", run="run2")], {curated[1][0]: "B001", curated[2][0]: "B002"})
    assert client.delete(P + "/targets/runs/run1").status_code == 204
    assert ids(stored(pkg)) == ["B001", "B002"] and client.get(P + "/validation").json()["valid"]


def test_validation_reports_bundles_that_dont_resolve(client, pkg, curated):
    P = curated[0]
    set_bundles(pkg, [bundle("B001", "B002"), bundle("B002", "B001", refs=[{"extraction": EX, "id": "sec99.p1.s1"}])], {})
    report = client.get(P + "/validation").json()
    messages = [e["message"] for e in report["errors"]]
    assert not report["valid"] and "bundles: cycle B001 → B002 → B001" in messages
    assert f"B002: refs: 'sec99.p1.s1' is not in {EX}" in messages and any("no bundle 'B005'" in m for m in messages)
    r = client.post(P + "/targets:freeze")
    assert r.status_code == 422 and r.json()["code"] == "invalid_reference"
    assert not (Path(Registry().get(pkg).root) / "results_schema.json").exists()


def test_an_extraction_that_a_bundle_cites_is_in_use(client, pkg, curated):
    P = curated[0]
    r = client.delete(f"{P}/extractions/{EX}")
    assert r.status_code == 409 and "B001" in r.json()["used_by"]
    assert client.post(P + "/targets:freeze").status_code == 200
    assert "results_schema.json:B001" in client.delete(f"{P}/extractions/{EX}").json()["used_by"]


@pytest.mark.parametrize("bundles", ["B001", {"B001": {}}, None])
def test_frozen_bundles_that_cant_be_read_protect_the_extraction(client, pkg, curated, bundles):
    P = curated[0]
    assert client.post(P + "/targets:freeze").status_code == 200
    path = Path(Registry().get(pkg).root) / "results_schema.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"bundles": bundles}))
    assert "results_schema.json (unreadable)" in client.delete(f"{P}/extractions/{EX}").json()["used_by"]


# ---------- freezing ----------


def test_freezing_refuses_a_bundle_whose_refs_dont_resolve(client, pkg, curated):
    P, first, _ = curated
    missing = [{"extraction": EX, "id": "sec99.p1.s1"}, {"extraction": "ex-gone", "id": "sec1.p1.s1"}]
    set_bundles(pkg, [bundle("B001", refs=missing), bundle("B002", "B001"), bundle("B003", refs=missing), bundle("B005")], {first[0]: "B002"})
    r = client.post(P + "/targets:freeze")
    assert r.status_code == 422 and r.json()["code"] == "invalid_reference"
    assert r.json()["errors"] == [f"B001: refs: 'sec99.p1.s1' is not in {EX}", "B001: refs: no extraction 'ex-gone'"]  # B003 isn't copied
    assert not (Path(Registry().get(pkg).root) / "results_schema.json").exists()


def test_the_bundles_of_enabled_targets_are_frozen_with_their_ancestors(client, pkg, curated):
    P = curated[0]
    frozen = client.post(P + "/targets:freeze").json()
    assert ids(frozen) == ["B001", "B002", "B004", "B005"] and frozen["schema_version"] == "1.1"
    assert frozen["bundles"][0] | {"parent": None} == stored(pkg)["bundles"][0] | {"parent": None}
    assert client.patch(P + "/targets/runs/run1", json={"disabled": True}).status_code == 200
    assert ids(client.post(P + "/targets:freeze").json()) == ["B004", "B005"]
    assert ids(stored(pkg)) == ["B001", "B002", "B003", "B004", "B005"]  # disabling deletes nothing


def test_a_changed_bundle_is_frozen_again_without_making_the_run_stale(client, pkg, curated):
    P, first, _ = curated
    assert client.post(P + "/actions", json={"kind": "analysis", "summary": "by hand", "refs": REF, "produces": [first[0]]}).status_code == 201
    assert client.put(P + "/script", json={"template": "python"}).status_code == 201
    root = Path(Registry().get(pkg).root)
    assert ids(stored(pkg, "results_schema.json")) == ["B001", "B002", "B004", "B005"]
    (root / "analysis.py").write_text("import json, os\nos.makedirs('outputs', exist_ok=True)\njson.dump({'results': []}, open('outputs/results.json', 'w'))\n")
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    before = load_frozen(Registry().get(pkg))
    cur = Curation(Registry().get(pkg), "targets")
    with cur.pkg.locked():
        f = cur.load()
        f.bundles[0].description = "reworded"
        cur._save(f)
    assert client.put(P + "/script", json={"template": "python", "on_modified": "keep"}).status_code == 200
    after = load_frozen(Registry().get(pkg))
    assert after.bundles[0].description == "reworded" and after.origins == before.origins
    from reprocrowd import evidence

    assert "results_schema.json" not in evidence.collect(Registry().get(pkg)).stale


# ---------- the recipe of a run ----------


def test_a_run_records_its_recipe(client, pkg, curated):
    P = curated[0]
    default = recipes.default("targets")
    published = json.loads((Path(recipes.__file__).parent / "published" / f"{default.name}.json").read_text())
    use = {"name": default.name, "digest": published["digest"], "custom_prompt": False}
    data = stored(pkg)
    call = data["llm_runs"][0]["call"]
    assert call["recipe"] == use and "template" not in call
    assert stored(pkg, f"llm-calls/{call['id']}/call.json")["recipe"] == use
    assert client.post(P + "/targets:freeze").json()["origins"][0]["recipe"] == use


def test_a_custom_prompt_is_recorded_with_its_own_digest(client, pkg, curated):
    P = curated[0]
    default = recipes.default("targets")
    uses = [client.post(P + "/targets/runs", json={"extraction": EX, "profile": "structured", "prompt": p}).json()["call"]["recipe"]
            for p in (default.prompt + "Mine.", default.prompt + "Mine.", default.prompt + "Other.", default.prompt)]
    assert all(u["name"] == default.name and u["custom_prompt"] for u in uses)
    assert uses[0] == uses[1] and len({u["digest"] for u in uses} | {default.digest()}) == 3
    assert uses[3]["digest"] == default.digest()  # the recipe's own prompt, passed by hand
