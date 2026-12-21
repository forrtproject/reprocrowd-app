"""Item-level provenance of frozen targets and plan steps (#179): a reader of the shareable package can tell a manual item from a
model's, as extracted or edited, and trace a model's item to its recorded call, without any prompt or paper text."""
import json
import zipfile
from pathlib import Path

from reprocrowd import __version__
from test_jobs import wait
from test_run import FIXTURES

REF = [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]


def curated_package(client, pkg) -> tuple[Path, dict]:
    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.tei.xml")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-tei"})
    runs = [client.post(P + "/targets/runs", json={"extraction": "ex-paper-tei", "scope": scope, "instructions": "PRIVATE-INSTRUCTIONS", "profile": "structured"}).json()
            for scope in ({"sections": ["sec3"]}, {})]
    first, second = ([e["base"]["id"] for e in r["entries"]] for r in runs)
    manual = client.post(P + "/targets", json={"type": "number", "description": "added by hand", "expected": "2.31", "refs": REF}).json()["id"]
    assert client.patch(f"{P}/targets/{first[0]}", json={"description": "edited by a person"}).status_code == 200
    assert client.patch(f"{P}/targets/{first[1]}", json={"description": "edited, then restored"}).status_code == 200
    assert client.delete(f"{P}/targets/{first[1]}/edit").status_code == 200
    assert client.patch(f"{P}/targets/{second[0]}", json={"disabled": True}).status_code == 200  # left out: not frozen, so no origin
    produced = [first[0], first[1], manual]
    assert client.post(P + "/actions", json={"kind": "analysis", "summary": "by hand", "refs": REF, "produces": produced}).status_code == 201
    assert client.put(P + "/script", json={"template": "python"}).status_code == 201
    ids = {"first": first, "second": second, "manual": manual, "runs": runs}
    return Path(client.get(P).json()["path"]), ids


def test_frozen_targets_and_steps_keep_their_origin(client, pkg):
    root, ids = curated_package(client, pkg)
    frozen = json.loads((root / "results_schema.json").read_text())
    assert frozen["producer"] == {"name": "ReproCrowd", "version": __version__} and frozen["schema_version"] == "1.1"
    origins = {o["id"]: o for o in frozen["origins"]}
    assert [o["id"] for o in frozen["origins"]] == [t["id"] for t in frozen["results"]]
    first, second, run1, run2 = ids["first"], ids["second"], *ids["runs"]
    assert origins[ids["manual"]] == {"id": ids["manual"], "source": "manual"}
    edited, restored = origins[first[0]], origins[first[1]]
    assert (edited["source"], restored["source"]) == ("model_edited", "model")
    assert edited | {"source": "model"} == restored | {"id": first[0]}  # the same call, told apart by the edit only
    assert (edited["run"], edited["llm_call"], edited["extraction"], edited["task"], edited["recipe"]) == ("run1", run1["call"]["id"], "ex-paper-tei", "targets", run1["call"]["recipe"])
    assert (edited["model_requested"], edited["model_reported"]) == ("fake-1", "fake-1-2026")
    assert second[0] not in origins and origins[second[1]]["llm_call"] == run2["call"]["id"]  # several runs, each item traced to its own

    plan = json.loads((root / "analysis_plan.json").read_text())
    assert plan["producer"]["version"] == __version__
    assert plan["origins"] == [{"id": "A01", "source": "manual"}]  # load steps and the results step are generated, not origins

    # a later edit doesn't rewrite the frozen record; the curation keeps the current state
    P = f"/v1/packages/{pkg}"
    assert client.patch(f"{P}/targets/{ids['first'][1]}", json={"description": "edited after freezing"}).status_code == 200
    assert json.loads((root / "results_schema.json").read_text())["origins"] == frozen["origins"]


def test_the_shareable_zip_carries_origins_but_no_prompt(client, pkg):
    root, ids = curated_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    targets = [o["id"] for o in json.loads((root / "results_schema.json").read_text())["origins"]]
    types = {r["id"]: r["type"] for r in json.loads((root / "results_schema.json").read_text())["results"]}
    out = [{"id": t, "table": [["A", 2.31]]} if types[t] == "table" else {"id": t, "value": 2.31} for t in targets if types[t] != "figure"]
    (root / "analysis.py").write_text(f"import json, os\nos.makedirs('outputs', exist_ok=True)\njson.dump({{'results': {out!r}}}, open('outputs/results.json', 'w'))\n")
    assert wait(client, pkg, client.post(P + "/jobs", json={"type": "run"}).json()["id"])["status"] == "succeeded"
    assert client.put(P + "/report", json={}).status_code == 201
    archived = client.put(P + "/archive")
    assert archived.status_code == 201, archived.text
    z = zipfile.ZipFile(root / archived.json()["path"])
    exported = json.loads(z.read("results_schema.json"))
    assert exported["origins"] == json.loads((root / "results_schema.json").read_text())["origins"]
    assert json.loads(z.read("analysis_plan.json"))["origins"] == [{"id": "A01", "source": "manual"}]
    prompt = ids["runs"][0]["call"]["prompt"]
    blob = b"".join(z.read(n) for n in z.namelist())
    assert b"PRIVATE-INSTRUCTIONS" not in blob and prompt.encode() not in blob and "targets.json" not in z.namelist()
    keys = {k for o in exported["origins"] for k in o}
    assert not keys & {"prompt", "instructions", "output", "argv"}


def test_an_older_frozen_file_reads_without_origins(client, pkg):
    root, _ = curated_package(client, pkg)
    from reprocrowd.schemas.exports import AnalysisPlan, ResultsSchema

    from reprocrowd.curation import load_frozen
    from reprocrowd.package import Registry

    old = json.loads((root / "results_schema.json").read_text())
    for k in ("producer", "origins", "selection"):
        old.pop(k)
    (root / "results_schema.json").write_text(json.dumps(old))  # as an older version wrote it
    frozen = load_frozen(Registry().get(pkg))
    assert frozen.origins is None and frozen.producer is None  # read as unknown, never back-filled from today's curation
    plan = json.loads((root / "analysis_plan.json").read_text())
    (root / "analysis_plan.json").write_text(json.dumps({"steps": plan["steps"]}))
    read = AnalysisPlan.model_validate_json((root / "analysis_plan.json").read_text())
    assert read.origins is None and read.producer is None


def test_origins_must_match_the_items_they_describe(client, pkg):
    import pytest
    from pydantic import ValidationError
    from reprocrowd.schemas.exports import AnalysisPlan, ResultsSchema

    root, _ = curated_package(client, pkg)
    frozen = json.loads((root / "results_schema.json").read_text())
    plan = json.loads((root / "analysis_plan.json").read_text())
    for bad in (frozen["origins"][1:], frozen["origins"][::-1], []):
        if bad != frozen["origins"]:
            with pytest.raises(ValidationError):
                ResultsSchema.model_validate(frozen | {"origins": bad})
    with pytest.raises(ValidationError):
        AnalysisPlan.model_validate(plan | {"origins": []})


def test_refreezing_the_same_targets_keeps_the_file_and_the_version_that_froze_them(client, tmp_path, monkeypatch):
    from reprocrowd import writer
    from reprocrowd.package import Registry

    pkg = Registry().create(tmp_path / "original", None, track="original_code")
    url = f"/v1/packages/{pkg.id}"
    assert client.post(url + "/targets", json={"type": "number", "description": "m", "expected": "1.23", "unreferenced": True, "note": "n"}).status_code == 201
    assert client.post(url + "/targets:freeze").status_code == 200
    before = pkg.path("results_schema.json").read_bytes()
    monkeypatch.setattr(writer, "__version__", "9.9.9")
    assert client.post(url + "/targets:freeze").status_code == 200
    assert pkg.path("results_schema.json").read_bytes() == before
    assert json.loads(before)["origins"] == [{"id": "T001", "source": "manual"}]


def test_an_edit_put_back_by_hand_is_no_edit(client, pkg):
    root, ids = curated_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    tid = ids["second"][1]
    base = next(e["base"] for e in ids["runs"][1]["entries"] if e["base"]["id"] == tid)
    assert client.patch(f"{P}/targets/{tid}", json={"description": "changed"}).status_code == 200
    assert client.patch(f"{P}/targets/{tid}", json={"description": base["description"]}).status_code == 200  # typed back, not restored
    from reprocrowd.curation import item_origins
    from reprocrowd.package import Registry

    assert item_origins(Registry().get(pkg), "targets", [tid])[0].source == "model"
    data = json.loads((root / "targets.json").read_text())  # an edit left on disk that equals the base, and one no target accepts
    entries = data["llm_runs"][1]["entries"]
    same, odd = (e for e in entries if e["base"]["id"] == tid), (e for e in entries if e["base"]["id"] != tid)
    next(same)["edit"] = {"description": base["description"]}
    other = next(odd)
    other["edit"] = {"no_such_field": 1}
    (root / "targets.json").write_text(json.dumps(data))
    assert item_origins(Registry().get(pkg), "targets", [tid])[0].source == "model"  # the other item's edit is not read
    assert item_origins(Registry().get(pkg), "targets", [other["base"]["id"]])[0].source == "model_edited"


def test_running_the_script_step_again_keeps_unchanged_frozen_files(client, pkg, monkeypatch):
    from reprocrowd import writer

    root, ids = curated_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    before = {f: (root / f).read_bytes() for f in ("results_schema.json", "analysis_plan.json")}
    monkeypatch.setattr(writer, "__version__", "9.9.9")  # a later version, with the same targets and steps
    assert client.put(P + "/script", json={"template": "python", "on_modified": "overwrite"}).status_code in (200, 201)
    assert {f: (root / f).read_bytes() for f in before} == before
    assert client.patch(f"{P}/targets/{ids['manual']}", json={"description": "changed by hand"}).status_code == 200
    assert client.put(P + "/script", json={"template": "python", "on_modified": "overwrite"}).status_code in (200, 201)
    assert json.loads((root / "results_schema.json").read_text())["producer"]["version"] == "9.9.9"
    assert (root / "analysis_plan.json").read_bytes() == before["analysis_plan.json"]  # its steps did not change


def test_a_changed_reason_keeps_the_version_and_origins_that_froze_the_targets(client, pkg, monkeypatch):
    from reprocrowd import writer

    root, ids = curated_package(client, pkg)
    P = f"/v1/packages/{pkg}"
    before = json.loads((root / "results_schema.json").read_text())
    monkeypatch.setattr(writer, "__version__", "9.9.9")
    assert client.patch(f"{P}/targets/{ids['second'][0]}", json={"disabled": True, "disabled_reason": "a new reason"}).status_code == 200
    assert client.put(P + "/script", json={"template": "python", "on_modified": "overwrite"}).status_code in (200, 201)
    after = json.loads((root / "results_schema.json").read_text())
    assert after["selection"]["left_out"][0]["reason"] == "a new reason"
    assert {k: v for k, v in after.items() if k != "selection"} == {k: v for k, v in before.items() if k != "selection"}
