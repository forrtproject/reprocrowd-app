"""Track A, stage 1: discovery, target import/freeze/blinding, original_code.json and repairs. Synthetic fixtures only."""
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from reprocrowd import discovery, files, repairs
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry, sha256_file
from reprocrowd.schemas.original_code import EntrypointSpec, ExtractionMapping, RepairPatch, RuntimeProbe
from test_api import problem


class FakeProbe:
    """Every runtime but the missing ones, and no package but the installed ones."""

    def __init__(self, missing=(), installed=()):
        self.missing, self.have, self.asked = missing, set(installed), []

    def runtimes(self):
        return [RuntimeProbe(name=n, available=n not in self.missing, path=None if n in self.missing else f"/fake/{n}")
                for n in ("Rscript", "python3", "pandoc", "quarto", "jupyter", "stata")]

    def installed(self, language, names, program):
        self.asked.append((language, names, program))
        return self.have & set(names)


@pytest.fixture
def pkg_a(client, tmp_path):
    return Registry().create(tmp_path / "original", None, track="original_code")


def add_inputs(client, pkg, tmp_path, tree, name="proj"):
    src = tmp_path / "src" / name
    for rel, text in tree.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
    r = client.post(f"/v1/packages/{pkg.id}/inputs", json={"path": str(src)})
    assert r.status_code == 201, r.text
    return {x["path"]: x["name"] for x in r.json()}


def target(expected="1.23", **kw):
    return {"type": "number", "description": "mean RT", "expected": expected, "unreferenced": True, "note": "Table 1, p. 4: 1.23"} | kw


def codes(report):
    return {b.code for b in report.suggested_blockers}


# ---------- track ----------


def test_track_is_stored_and_adopted(client, tmp_path, pkg_a):
    P = f"/v1/packages/{pkg_a.id}"
    assert client.get(P).json()["track"] == "original_code" and client.get(P + "/evidence").json()["track"] == "original_code"
    assert client.get(P + "/validation").json()["valid"]
    root = pkg_a.root
    Registry().remove(pkg_a.id)
    with pytest.raises(ApiError) as e:
        Registry().create(root, None, adopt=True, track="recreation")
    assert e.value.code == "track_mismatch"
    problem(client.post("/v1/packages", json={"path": str(root), "adopt": True, "track": "recreation"}), 409, "track_mismatch")
    r = client.post("/v1/packages", json={"path": str(root), "adopt": True})  # no explicit track: the stored one stays
    assert r.status_code == 201 and r.json()["track"] == "original_code"
    r = client.post("/v1/packages", json={"path": str(tmp_path / "x"), "track": "original_code"})
    assert r.status_code == 201 and r.json()["track"] == "original_code"


def test_track_guards(client, pkg, pkg_a, tmp_path):
    P, B = f"/v1/packages/{pkg_a.id}", f"/v1/packages/{pkg}"
    problem(client.put(P + "/script", json={"template": "r"}), 409, "track_mismatch")
    for url in ("/jobs", "/jobs:preview"):
        problem(client.post(P + url, json={"type": "codegen", "allow_exec": True}), 409, "track_exec_disallowed")
        problem(client.post(P + url, json={"type": "codegen", "allow_exec": False}), 409, "script_missing")  # only execution is refused
    problem(client.put(B + "/original-code", json={"source_bundle": {}}), 409, "track_mismatch")
    problem(client.post(B + "/repairs", json={"target_file": "inputs/a.R", "category": "bugfix", "rationale": "r",
                                              "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["a"], "replacement_lines": ["b"]}]}), 409, "track_mismatch")
    assert not (Registry().get(pkg).root / "original_code.json").exists()


# ---------- inputs and files ----------


def test_here_marker_is_imported_other_hidden_files_are_not(client, pkg_a, tmp_path):
    added = add_inputs(client, pkg_a, tmp_path, {
        ".here": "", "a.R": "x <- 1\n", "sub/.here": "", ".git/.here": "", ".git/config": "x", ".DS_Store": "x", ".Rproj.user/s": "x", ".hereabouts": "x", ".Rprofile": "stop()"})
    assert sorted(added) == ["inputs/proj/.here", "inputs/proj/a.R", "inputs/proj/sub/.here"]
    assert client.get(f"/v1/packages/{pkg_a.id}/validation").json()["valid"]  # an empty hidden file is a valid resource
    assert files.sync(pkg_a) == {"added": [], "updated": [], "removed": []}


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file names")
def test_sync_skips_names_no_manifest_can_hold(client, pkg):
    package = Registry().get(pkg)
    out = package.root / "outputs"
    out.mkdir()
    for name in ("bad\nname.csv", "tab\there.csv", "back\\slash.csv"):
        (out / name).write_text("x")
    if sys.platform != "darwin":  # APFS refuses bytes that aren't UTF-8
        (Path(os.fsdecode(os.fsencode(out) + b"/latin\xe9.csv"))).write_text("x")
    (out / "good.csv").write_text("x")
    P = f"/v1/packages/{pkg}"
    assert files.sync(package)["added"] == ["outputs/good.csv"]
    listed = client.get(P + "/files")
    assert listed.status_code == 200 and [f["path"] for f in listed.json() if f["path"].startswith("outputs/")] == ["outputs/good.csv"]
    assert client.get(P + "/validation").json()["valid"]


@pytest.mark.parametrize("leftover", [False, True])
def test_sync_restores_the_schema_results_are_checked_against(client, pkg, leftover):
    """Older packages may lack the results-output schema, as a resource or altogether."""
    package = Registry().get(pkg)
    with package.edit() as m:
        package.remove(m, "schema-results-output", delete_file=not leftover)
    (package.root / "outputs").mkdir()
    (package.root / "outputs" / "results.json").write_text('{"results": []}')
    files.sync(package)
    m = package.load()
    assert m.get("schema-results-output") is not None
    assert [r for r in m.resources if r.path == "outputs/results.json"][0].jsonSchema == "schemas/results-output.schema.json"
    assert client.get(f"/v1/packages/{pkg}/validation").json()["valid"]


def test_sync_updates_an_outdated_results_schema(client, pkg):
    """A copy written by an older version may lack a newer field (interval), which would make valid results fail validation."""
    package = Registry().get(pkg)
    (package.root / "outputs").mkdir()
    (package.root / "outputs" / "results.json").write_text('{"results": [{"id": "T001", "value": 0.26, "interval": ["0.255", "0.265"]}]}')
    files.sync(package)
    copy = package.root / "schemas" / "results-output.schema.json"
    old = json.loads(copy.read_text())
    del old["$defs"]["OutputResult"]["properties"]["interval"]
    copy.write_text(json.dumps(old))
    files.sync(package)
    assert "interval" in copy.read_text()
    assert client.get(f"/v1/packages/{pkg}/validation").json()["valid"]


# ---------- targets ----------


def test_import_targets(client, pkg_a):
    P = f"/v1/packages/{pkg_a.id}"
    items = [target("0.1700", external_id="c1", unit="s"), target("< .001", external_id="c2"),
             {"type": "figure", "description": "Fig 1", "external_id": "c3", "unreferenced": True, "note": "Fig 1"}]
    body = {"source_namespace": "src", "items": items}
    r = client.post(P + "/targets:import", json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"imported": 3, "id_map": {"c1": "T001", "c2": "T002", "c3": "T003"}}
    t1 = client.get(P + "/targets/T001").json()["item"]
    assert (t1["printed"], t1["decimals"], t1["unit"], t1["external_id"]) == ("0.1700", 4, "s", "src:c1")
    t2 = client.get(P + "/targets/T002").json()["item"]
    assert (t2["printed"], t2["comparator"]) == (".001", "<")
    before = (pkg_a.root / "targets.json").read_bytes()
    assert client.post(P + "/targets:import", json=body).json() == {"imported": 0, "id_map": r.json()["id_map"]}  # idempotent
    assert (pkg_a.root / "targets.json").read_bytes() == before

    def refused(items, code, status, ns="src"):
        problem(client.post(P + "/targets:import", json={"source_namespace": ns, "items": items}), status, code)
        assert (pkg_a.root / "targets.json").read_bytes() == before  # all or nothing

    refused([target("2", external_id="new"), target("9", external_id="c1")], "duplicate_external_id", 409)  # known id, other value
    refused([target("2", external_id="new"), target("2", external_id="new")], "duplicate_external_id", 409)
    refused([target("2", external_id="new"), target("3")], "schema_invalid", 422)  # no external id
    refused([target("2", external_id="new", unreferenced=False, note=None, refs=[{"extraction": "ex-no", "id": "fig1"}])], "schema_invalid", 422)
    # the same ids of another source are other targets
    assert client.post(P + "/targets:import", json={"source_namespace": "other", "items": items[:1]}).json() == {"imported": 1, "id_map": {"c1": "T004"}}
    # an external id stays unique however targets are added or edited
    problem(client.post(P + "/targets", json=target(external_id="src:c1")), 409, "duplicate_external_id")
    problem(client.patch(P + "/targets/T002", json={"external_id": "src:c1"}), 409, "duplicate_external_id")


def test_blinded_view(client, pkg_a):
    P = f"/v1/packages/{pkg_a.id}"
    client.post(P + "/targets:import", json={"items": [
        target("1.23", external_id="n"),
        {"type": "categorical", "description": "direction", "expected": "higher", "external_id": "k", "unreferenced": True, "note": "SECRET"},
        {"type": "table", "description": "Table 2", "expected": [["a", "4.56"]], "external_id": "t", "unreferenced": True, "note": "SECRET"},
        {"type": "figure", "description": "Fig 1", "external_id": "f", "unreferenced": True, "note": "SECRET"}]})
    r = client.get(P + "/targets", params={"view": "blinded"})
    assert r.status_code == 200 and len(r.json()) == 4
    for row in r.json():
        assert not {"expected", "printed", "note"} & set(row["item"])
        assert row["item"]["id"] and row["item"]["description"] and row["item"]["blinded"] is True
    assert not any(s in r.text for s in ("1.23", "higher", "4.56", "SECRET"))
    assert client.get(P + "/targets").json()[0]["item"]["printed"] == "1.23"  # other views are unchanged
    assert client.get(P + "/actions", params={"view": "blinded"}).status_code == 422


def test_freeze_is_track_neutral_and_discloses_disabled_targets(client, pkg, monkeypatch):
    from reprocrowd.curation import Curation
    from reprocrowd.schemas.curation import Target

    P = f"/v1/packages/{pkg}"
    client.post(P + "/targets", json=target("1.23"))
    client.post(P + "/targets", json=target("4.56"))
    both = client.post(P + "/targets:freeze").json()
    assert [t["id"] for t in both["results"]] == ["T001", "T002"] and both["target_set_sha256"].startswith("sha256:")
    written = json.loads((Registry().get(pkg).root / "results_schema.json").read_text())
    assert written["target_set_sha256"] == both["target_set_sha256"] and "disabled_targets" not in written
    with Registry().get(pkg).edit() as m:
        m.title = "a title"  # the paper's metadata isn't part of the target set
    assert client.post(P + "/targets:freeze").json()["target_set_sha256"] == both["target_set_sha256"]
    effective = Curation.effective

    def one_disabled(self, include_disabled=False):
        rows = effective(self, include_disabled)
        if self.spec.kind != "targets":
            return rows
        rows = [(t, o | {"disabled": t.id == "T002"}) for t, o in rows]
        return rows if include_disabled else [r for r in rows if not r[1]["disabled"]]

    monkeypatch.setattr(Curation, "effective", one_disabled)
    one = client.post(P + "/targets:freeze").json()
    assert [t["id"] for t in one["results"]] == ["T001"] and one["disabled_targets"] == ["T002"]
    assert one["target_set_sha256"] != both["target_set_sha256"]
    assert client.get(P + "/validation").json()["valid"]
    assert Target.model_validate(one["results"][0]).printed == "1.23"


def test_script_step_writes_results_schema_with_its_selection(client, pkg):
    """The script step writes no freeze fields; it records the scope of the check, as the Track A freeze does, and the producer and
    each result's origin."""
    from test_run import package_with_targets

    root = package_with_targets(client, pkg)
    frozen = json.loads((root / "results_schema.json").read_text())
    assert set(frozen) == {"schema_version", "paper", "results", "bundles", "selection", "producer", "origins"}
    assert frozen["selection"]["selected"] == frozen["selection"]["by_hand"] == ["T001", "T002", "T003", "T004"]


# ---------- original_code.json ----------


def entry(**kw):
    return {"id": "E01", "path": "inputs/proj/a.R", "runner": "r_script"} | kw


def mapping(tid="T001", **kw):
    return {"target_id": tid, "entrypoint": "E01", "artifact_relpath": "out/res.csv", "kind": "csv_cell", "selector": {"row": 1, "column": "m"}} | kw


def spec(**kw):
    return {"source_bundle": {"source_url": "https://example.org/r"}, "author_root": "inputs/proj", "entrypoints": [entry()]} | kw


@pytest.fixture
def ready(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {"a.R": "x <- 1\n", "b.R": "y <- 1\n", "unused.R": "", "data/d.csv": "x\n1\n"})
    unused = next(r.name for r in pkg_a.load().by_kind("input") if r.path.endswith("unused.R"))
    client.patch(f"/v1/packages/{pkg_a.id}/inputs/{unused}", json={"used": False})
    client.post(f"/v1/packages/{pkg_a.id}/targets", json=target())
    client.post(f"/v1/packages/{pkg_a.id}/targets", json=target("2.5"))
    return f"/v1/packages/{pkg_a.id}"


def test_original_code_put_get(client, pkg_a, ready):
    problem(client.get(ready + "/original-code"), 404, "not_found")
    assert not (pkg_a.root / "results_schema.json").exists()
    r = client.put(ready + "/original-code", json=spec(mappings=[mapping()], blockers=[{"code": "missing_input", "detail": "d", "origin": "backend"}]))
    assert r.status_code == 201, r.text
    s = r.json()
    frozen = json.loads((pkg_a.root / "results_schema.json").read_text())  # frozen on the way
    assert s["mappings"][0]["target_freeze_sha256"] == frozen["target_set_sha256"]
    assert s["mappings"][0]["mapping_fingerprint"].startswith("sha256:") and s["mappings"][0]["confirmed_at"] is None
    assert s["source_bundle"]["bundle_fingerprint"].startswith("sha256:")
    assert s["blockers"][0]["origin"] == "declared"  # only the backend's own checks are the backend's
    assert client.get(ready + "/original-code").json() == s
    assert client.put(ready + "/original-code", json=s).status_code == 200
    assert client.get(ready + "/validation").json()["valid"]
    assert not any(x for v in files.sync(pkg_a).values() for x in v)
    # the fingerprint covers what is on disk
    (pkg_a.root / "inputs/proj/data/d.csv").write_text("x\n2\n")
    assert client.put(ready + "/original-code", json=s).json()["source_bundle"]["bundle_fingerprint"] != s["source_bundle"]["bundle_fingerprint"]


@pytest.mark.parametrize("bad", [
    {"entrypoints": [entry(path="inputs/proj/missing.R")]},
    {"entrypoints": [entry(path="unused.R")]},
    {"entrypoints": [entry(depends_on=["E09"])]},
    {"entrypoints": [entry(depends_on=["E02"]), entry(id="E02", path="b.R", depends_on=["E01"])]},
    {"entrypoints": [entry(produces_targets=["T099"])]},
    {"mappings": [mapping("T099")]},
    {"mappings": [mapping(entrypoint="E09")]},
    {"quarantine_preexisting": ["inputs/proj/nothing.csv"]},
    {"quarantine_preexisting": ["inputs/proj/a.R"]},  # an entrypoint that is never staged
    {"staged_paths": {"inputs/proj/nothing.csv": "x.csv"}},
    {"blockers": [{"code": "missing_input", "detail": "d", "target_ids": ["T099"]}]},
])
def test_original_code_references_must_resolve(client, pkg_a, ready, bad):
    problem(client.put(ready + "/original-code", json=spec(**bad)), 422, "invalid_reference")
    assert not (pkg_a.root / "original_code.json").exists() and not (pkg_a.root / "results_schema.json").exists()


def test_staging_strips_the_author_root_once(client, pkg_a, tmp_path):
    from reprocrowd.original_code import load_spec, staging_map

    add_inputs(client, pkg_a, tmp_path, {"inputs/raw.csv": "1", "a.R": "x"})
    add_inputs(client, pkg_a, tmp_path, {"b.R": "x"}, name="other")
    client.put(f"/v1/packages/{pkg_a.id}/original-code", json={"source_bundle": {}, "author_root": "inputs/proj"})
    assert staging_map(pkg_a, load_spec(pkg_a)) == {"inputs/proj/a.R": "a.R", "inputs/proj/inputs/raw.csv": "inputs/raw.csv", "inputs/other/b.R": "other/b.R"}


def test_stored_attestations_load_again():
    from reprocrowd.package import dump_json
    from reprocrowd.schemas.original_code import AttestationsFile

    f = AttestationsFile.model_validate({"figures": [{"target_id": "T001", "attempt_job_id": "j", "original_figure_sha256": None, "reproduced_figure_sha256": "x",
                                                      "verdict": "match", "attested_by": "LW", "attested_at": "2026-01-01T00:00:00Z"}]})
    assert AttestationsFile.model_validate_json(dump_json(f)) == f


def test_entrypoints_by_either_path_and_staging_collisions(client, ready):
    assert client.put(ready + "/original-code", json=spec(entrypoints=[entry(path="a.R")])).status_code == 201
    problem(client.put(ready + "/original-code", json=spec(staged_paths={"inputs/proj/b.R": "A.R"})), 409, "staging_collision")  # one file on macOS/Windows
    problem(client.put(ready + "/original-code", json=spec(staged_paths={"inputs/proj/b.R": "data"})), 409, "staging_collision")  # a file where a folder is
    problem(client.put(ready + "/original-code", json=spec(mappings=[mapping(), mapping()])), 422, "request_invalid")


@pytest.mark.parametrize("bad", [
    {"path": "../a.R"}, {"path": "/a.R"}, {"path": "a\\b.R"}, {"path": "a\nb.R"}, {"path": "C:/a.R"}, {"path": "-e.R"}, {"path": "a.py"}, {"id": "X1"},
    {"working_dir": "../x"}, {"working_dir": "~"}, {"args": ["a; rm -rf x"]}, {"args": ["$(x)"]}, {"args": ["a\nb"]}, {"args": ["`x`"]}, {"args": ["a|b"]}, {"args": ["'x'"]},
])
def test_entrypoints_are_safe(bad):
    with pytest.raises(ValidationError):
        EntrypointSpec.model_validate(entry() | bad)
    EntrypointSpec.model_validate(entry(path="my code/über.R", working_dir="./sub//x", args=["--n=10", "plain"]))


def test_a_different_specification_needs_a_reason():
    with pytest.raises(ValidationError):
        ExtractionMapping.model_validate(mapping(specification_status="different"))
    with pytest.raises(ValidationError):
        ExtractionMapping.model_validate(mapping(selector={"x": float("nan")}))


def put_mapping(client, ready, **kw):
    r = client.put(ready + "/original-code", json=spec(mappings=[mapping(**kw)]))
    assert r.status_code in (200, 201), r.text
    return r.json()["mappings"][0]


def test_confirmations_do_not_outlive_changes(client, ready):
    m = put_mapping(client, ready, confirmed_by="LW")
    assert m["confirmed_by"] == "LW" and m["confirmed_at"]
    kept = {"confirmed_by": "LW", "confirmed_at": m["confirmed_at"]}
    assert put_mapping(client, ready, **kept)["confirmed_at"] == m["confirmed_at"]  # unchanged
    for change in ({"selector": {"row": 2, "column": "m"}}, {"unit": "%"}, {"specification_status": "different", "specification_note": "other model"},
                   {"artifact_relpath": "out/other.csv"}, {"uses_shipped_intermediate": True}):
        put_mapping(client, ready, **kept)
        got = put_mapping(client, ready, **kept, **change)
        assert got["confirmed_by"] is None and got["confirmed_at"] is None, change
        put_mapping(client, ready)
        for stale in ({}, {"mapping_fingerprint": m["mapping_fingerprint"]}):
            assert put_mapping(client, ready, **kept, **change, **stale)["confirmed_by"] is None, change  # sent again, it doesn't come back either
        put_mapping(client, ready, confirmed_by="LW")
        kept = {k: v for k, v in put_mapping(client, ready, confirmed_by="LW").items() if k.startswith("confirmed")}
    # removing and adding the mapping again, or claiming a later time, doesn't bring it back
    client.put(ready + "/original-code", json=spec())
    assert put_mapping(client, ready, **kept)["confirmed_by"] is None
    assert put_mapping(client, ready, confirmed_by="LW", confirmed_at="2999-01-01T00:00:00Z")["confirmed_by"] is None
    # a new confirmation of the changed mapping counts: without a time, or naming the fingerprint it is for; the server sets the time
    assert put_mapping(client, ready, unit="%", confirmed_by="LW")["confirmed_by"] == "LW"
    changed = put_mapping(client, ready, unit="proportion")
    again = put_mapping(client, ready, unit="proportion", confirmed_by="LW", confirmed_at="2999-01-01T00:00:00Z", mapping_fingerprint=changed["mapping_fingerprint"])
    assert again["confirmed_by"] == "LW" and not again["confirmed_at"].startswith("2999")
    assert put_mapping(client, ready, unit="%", confirmed_by="LW", mapping_fingerprint=changed["mapping_fingerprint"])["confirmed_by"] is None  # names other content
    # someone else confirming the same content is a new confirmation, not a relabelled one
    put_mapping(client, ready, unit="%", confirmed_by="LW")
    assert put_mapping(client, ready, unit="%", confirmed_by="XX", confirmed_at=again["confirmed_at"], mapping_fingerprint="sha256:" + "0" * 64)["confirmed_by"] is None


def test_refreezing_changed_targets_clears_confirmations(client, ready):
    m = put_mapping(client, ready, confirmed_by="LW")
    client.post(ready + "/targets:freeze")
    assert client.get(ready + "/original-code").json()["mappings"][0]["confirmed_by"] == "LW"  # same targets
    assert client.patch(ready + "/targets/T001", json={"expected": "9.99"}).status_code == 200
    assert client.get(ready + "/original-code").json()["mappings"][0]["confirmed_by"] == "LW"  # not frozen yet
    frozen = client.post(ready + "/targets:freeze").json()
    now_ = client.get(ready + "/original-code").json()["mappings"][0]
    assert now_["confirmed_by"] is None and now_["confirmed_at"] is None
    assert now_["target_freeze_sha256"] == frozen["target_set_sha256"] != m["target_freeze_sha256"]
    assert now_["mapping_fingerprint"] != m["mapping_fingerprint"]
    # a client that still holds the old confirmation can't bring it back
    for keys in (("confirmed_by", "confirmed_at", "target_freeze_sha256"), ("confirmed_by", "confirmed_at"), ("confirmed_by", "mapping_fingerprint"), tuple(m)):
        assert put_mapping(client, ready, **{k: m[k] for k in keys if k not in mapping()})["confirmed_by"] is None, keys
    assert client.get(ready + "/validation").json()["valid"]


# ---------- discovery ----------


def test_discover_r_project_with_shipped_results(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {
        "study.Rproj": "Version: 1.0\n", ".here": "", "renv.lock": "{}", "DESCRIPTION": "Package: x\n",
        "01_clean.R": 'library(dplyr)\nd <- read.csv(here::here("data", "raw.csv"))\nsaveRDS(d, "data/clean.rds")\n',
        "02_fit.R": 'source("R/helpers.R")\nd <- readRDS("data/clean.rds")\nlme4::lmer(y ~ 1, d)\nx <- rnorm(5)\n'
                    'write.csv(x, file = "results/table1.csv")\nggsave("results/fig1.png")\nz <- read.csv(paste0(dir, "/x.csv"))\n',
        "03_old.R": 'setwd("C:/Users/someone/study")\nread.csv("C:/Users/someone/study/data/raw.csv")\nread.csv("gone.csv")\n',
        "R/helpers.R": "f <- function(x) x\n", "renv/activate.R": "stop('never')\n",
        "data/raw.csv": "y\n1\n", "results/table1.csv": "x\n1\n", "results/fig1.png": b"\x89PNG", "README.md": "hi\n"})
    inputs_before = {p: sha256_file(p) for p in pkg_a.root.rglob("*") if p.is_file()}
    r = discovery.discover(pkg_a, FakeProbe(missing={"Rscript"}))
    assert {p: sha256_file(p) for p in pkg_a.root.rglob("*") if p.is_file()} == inputs_before  # read-only
    I = "inputs/proj/"
    assert r.author_root_candidates[0] == "inputs/proj" and r.renv_lock_detected
    by_path = {e.path.removeprefix(I): e for e in r.executable_entrypoints}
    assert set(by_path) == {"01_clean.R", "02_fit.R", "03_old.R", "R/helpers.R"}
    assert by_path["02_fit.R"].enabled and not by_path["R/helpers.R"].enabled  # called by another script
    assert {I + "study.Rproj", I + ".here", I + "renv.lock", I + "DESCRIPTION", I + "renv/activate.R"} <= set(r.metadata_code_files)
    edges = {(e.source_file.removeprefix(I), e.target_expr): e for e in r.dependency_edges}
    assert edges["01_clean.R", "data/raw.csv"].resolved_path == I + "data/raw.csv"
    assert edges["02_fit.R", "R/helpers.R"].kind == "script" and edges["02_fit.R", "R/helpers.R"].confidence == "resolved"
    assert edges["02_fit.R", "results/table1.csv"].kind == "output"
    assert edges["02_fit.R", 'paste0 ( dir , "/x.csv" )'].confidence == "unresolved"
    old = edges["03_old.R", "C:/Users/someone/study/data/raw.csv"]
    assert old.confidence == "ambiguous" and old.candidates == [I + "data/raw.csv"] and old.resolved_path is None  # same name is only a lead
    assert r.preexisting_outputs == [I + "results/fig1.png", I + "results/table1.csv"]
    assert r.detected_libraries["r"] == ["dplyr", "here", "lme4"] and r.missing_libraries["r"] == []  # unknown without R
    assert {"external_path", "unseeded_stochastic"} <= {h.rule for h in r.hazards}
    assert codes(r) == {"missing_input"} and I + "01_clean.R" in discovery.translation_candidates(r)
    assert "gone.csv" in next(b.detail for b in r.suggested_blockers if b.code == "missing_input")  # clean.rds is made by step 1
    assert all(b.origin == "backend" for b in r.suggested_blockers)
    r = discovery.discover(pkg_a, FakeProbe(installed={"dplyr"}))
    assert r.installed_libraries["r"] == ["dplyr"] and r.missing_libraries["r"] == ["here", "lme4"] and "missing_dependency" in codes(r)


def test_discover_mixed_rmd_and_stata(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {
        "analysis.Rmd": "---\ntitle: It's a title\n---\n\nDon't parse `this`.\n\n```{r setup}\nlibrary(readxl)\nd <- read_excel('data/survey.xlsx')\n```\n",
        "analysis.html": "<html></html>", "notes.html": "<html></html>",
        "prep/prep.do": '* a comment: use "ignored.dta"\ncd "C:\\Users\\me"\nuse "../data/panel.dta", clear\n'
                        'merge 1:1 id using "../data/extra"\nimport delimited using "../data/x.csv"\ndo "sub"\nuse `tmp\'\nssc install estout\n'
                        'graph export "fig.png"\nsave "../data/out.dta"\n',
        "prep/prep.log": "log", "prep/sub.do": "display 1\n", "prep/helper.ado": "program x\nend\n",
        "data/survey.xlsx": b"PK", "data/panel.dta": b"x", "data/extra.dta": b"x", "data/x.csv": "a\n"})
    r = discovery.discover(pkg_a, FakeProbe(missing={"stata", "pandoc"}))
    I = "inputs/proj/"
    assert {e.path.removeprefix(I): e.runner for e in r.executable_entrypoints} == {"analysis.Rmd": "r_markdown", "prep/prep.do": "stata_do", "prep/sub.do": "stata_do"}
    edges = {e.target_expr: e for e in r.dependency_edges}
    assert edges["data/survey.xlsx"].source_file == I + "analysis.Rmd" and edges["data/survey.xlsx"].confidence == "resolved"
    assert edges["../data/panel.dta"].resolved_path == I + "data/panel.dta"
    assert edges["../data/extra"].resolved_path == I + "data/extra.dta" and edges["sub"].resolved_path == I + "prep/sub.do"
    assert edges["../data/x.csv"].resolved_path == I + "data/x.csv"
    assert edges["`tmp'"].confidence == "unresolved" and "ignored.dta" not in edges
    assert edges["fig.png"].kind == edges["../data/out.dta"].kind == "output"
    assert r.preexisting_outputs == [I + "analysis.html", I + "prep/prep.log"]  # notes.html isn't rendered from a script
    assert I + "prep/helper.ado" in r.metadata_code_files
    assert r.detected_libraries["r"] == ["readxl", "rmarkdown"]
    assert {"runtime_install"} <= {h.rule for h in r.hazards}
    assert discovery.translation_candidates(r) == [I + p for p in ("analysis.Rmd", "prep/prep.do", "prep/sub.do")]
    assert "missing_runtime" not in codes(r)


def test_discover_python(client, pkg_a, tmp_path):
    nb = {"metadata": {"kernelspec": {"language": "python"}}, "cells": [
        {"cell_type": "markdown", "source": "It's prose"}, {"cell_type": "code", "source": ["%matplotlib inline\n", "import seaborn\n", "open('data/d.csv')"]}]}
    matlab = {"metadata": {"kernelspec": {"language": "octave"}}, "cells": []}
    add_inputs(client, pkg_a, tmp_path, {
        "main.py": "import os, numpy as np\nimport helpers\nfrom pkg import thing\nimport pandas as pd\nd = pd.read_csv('data/d.csv')\n"
                   "open('log.txt', 'w')\nd.to_csv('out/res.csv')\npd.read_csv(os.path.join('a', 'b'))\n",
        "helpers.py": "x = 1\n", "pkg/__init__.py": "thing = 1\n", "broken.py": "def (\n", "nb.ipynb": json.dumps(nb), "m.ipynb": json.dumps(matlab),
        "requirements.txt": "numpy\n", "data/d.csv": "a\n"})
    r = discovery.discover(pkg_a, FakeProbe(installed={"numpy"}))
    I = "inputs/proj/"
    assert r.detected_libraries["python"] == ["numpy", "pandas", "seaborn"] and r.missing_libraries["python"] == ["pandas", "seaborn"]
    edges = {(e.source_file.removeprefix(I), e.target_expr): e for e in r.dependency_edges}
    assert edges["main.py", "helpers"].resolved_path == I + "helpers.py"
    assert edges["main.py", "data/d.csv"].resolved_path == I + "data/d.csv" and edges["nb.ipynb", "data/d.csv"].confidence == "resolved"
    assert edges["main.py", "log.txt"].kind == edges["main.py", "out/res.csv"].kind == "output"
    assert edges["main.py", "os.path.join('a', 'b')"].confidence == "unresolved"
    assert r.unsupported_language_files == [I + "m.ipynb"]
    assert [h.file for h in r.hazards if h.rule == "unparsed_script"] == [I + "broken.py"]


def test_discovery_keeps_an_input_updated_in_place(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {
        "prepare.py": 'from pathlib import Path\np = Path("raw.csv")\np.write_text(p.read_text().strip())',
        "raw.csv": "x\n1\n",
    })
    assert not discovery.discover(pkg_a, FakeProbe()).preexisting_outputs


def test_discover_python_package_imports(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {
        "main.py": "import pkg.nested.tools as tools\nfrom pkg import stats, CONSTANT\nfrom pkg.stats import mean\n",
        "pkg/__init__.py": "CONSTANT = 42\n", "pkg/stats.py": "def mean(): pass\n",
        "pkg/nested/__init__.py": "from . import tools\n", "pkg/nested/tools.py": "from .. import stats\n",
    })
    r = discovery.discover(pkg_a, FakeProbe())
    assert not r.detected_libraries["python"]
    assert [e.path for e in r.executable_entrypoints if e.enabled] == ["inputs/proj/main.py"]
    assert all(e.confidence == "resolved" for e in r.dependency_edges)
    edges = {(e.source_file.removeprefix("inputs/proj/"), e.resolved_path.removeprefix("inputs/proj/")) for e in r.dependency_edges}
    assert {("main.py", "pkg/__init__.py"), ("main.py", "pkg/nested/__init__.py"), ("main.py", "pkg/nested/tools.py"),
            ("main.py", "pkg/stats.py"), ("pkg/nested/tools.py", "pkg/stats.py"), ("pkg/nested/__init__.py", "pkg/nested/tools.py")} <= edges


def test_discover_python_namespace_imports(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {
        "main.py": "import ns.helper\nfrom ns.nested import stats\nimport external\n",
        "ns/helper.py": "", "ns/nested/stats.py": "", "other/external/unrelated.py": "",
    })
    r = discovery.discover(pkg_a, FakeProbe())
    assert r.detected_libraries["python"] == ["external"]
    assert {e.resolved_path for e in r.dependency_edges} == {"inputs/proj/ns/helper.py", "inputs/proj/ns/nested/stats.py"}
    assert {e.path for e in r.executable_entrypoints if e.enabled} == {"inputs/proj/main.py", "inputs/proj/other/external/unrelated.py"}


def test_provenance_deduplicates_declared_targets():
    from reprocrowd.provenance import original_code_plan
    from reprocrowd.schemas.original_code import OriginalCodeSpec

    config = spec(entrypoints=[entry(produces_targets=["T002", "T001", "T002", "T003"])], mappings=[mapping()])
    plan = original_code_plan(OriginalCodeSpec.model_validate(config), {"inputs/proj/a.R": "a.R"})
    assert plan.steps[0].produces == ["T001", "T002", "T003"]


def test_discover_no_author_code(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {"data.csv": "a\n", "codebook.pdf": b"%PDF", "DESCRIPTION": "x", "Makefile": "all:\n"})
    r = discovery.discover(pkg_a, FakeProbe())
    assert codes(r) == {"no_author_code"} and r.executable_entrypoints == [] and r.unsupported_language_files == []


def test_only_standalone_sql_and_stan_are_promoted_from_support_files(client, pkg_a, tmp_path):
    support = ["lib.ado", "helper.h", "helper.cpp", "config.mk", "analysis.Rproj", "Makefile"]
    add_inputs(client, pkg_a, tmp_path, {name: "" for name in support})
    report = discovery.discover(pkg_a, FakeProbe())
    assert codes(report) == {"no_author_code"} and not discovery.translation_candidates(report)
    add_inputs(client, pkg_a, tmp_path, {"analysis.SQL": "SELECT 1", "model.stan": "model {}"}, name="more")
    report = discovery.discover(pkg_a, FakeProbe())
    assert discovery.translation_candidates(report) == ["inputs/more/analysis.SQL", "inputs/more/model.stan"]
    assert sorted(report.metadata_code_files) == sorted("inputs/proj/" + name for name in support)


def test_discover_unsupported_languages(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {"main.sas": "data a;", "syntax.SPS": "x", "fit.m": "x", "sim.jl": "x", "data.csv": "a\n"})
    r = discovery.discover(pkg_a, FakeProbe())
    assert not codes(r) and len(discovery.translation_candidates(r)) == 4
    add_inputs(client, pkg_a, tmp_path, {"extra.R": "x <- 1\n"}, name="more")
    r = discovery.discover(pkg_a, FakeProbe())  # some of it can run; the rest is still disclosed
    assert not codes(r) and len(r.executable_entrypoints) == 1 and len(discovery.translation_candidates(r)) == 4


def test_discover_ignores_unused_inputs_and_runs_no_author_code(client, pkg_a, tmp_path):
    """Through the API, with the real probe: an author's startup file must not run."""
    z = tmp_path / "bundle.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr(".Rprofile", f'writeLines("x", "{(tmp_path / "ran").as_posix()}")')
        f.writestr("sitecustomize.py", f'open("{(tmp_path / "ran").as_posix()}", "w")')
        f.writestr("a.R", "library(dplyr)\n")
        f.writestr("b.py", "import numpy\n")
    client.post(f"/v1/packages/{pkg_a.id}/inputs", json={"path": str(z)})
    name = next(r.name for r in pkg_a.load().by_kind("input") if r.path.endswith("/b.py"))
    client.patch(f"/v1/packages/{pkg_a.id}/inputs/{name}", json={"used": False})
    r = client.post(f"/v1/packages/{pkg_a.id}/original-code:discover")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "inputs/bundle/a.R" in [e["path"] for e in body["executable_entrypoints"]]
    assert not any("b.py" in e["path"] or e["path"].endswith(".zip") for e in body["executable_entrypoints"])
    assert {"runtime_startup_file"} <= {h["rule"] for h in body["hazards"]}
    assert not (tmp_path / "ran").exists()
    assert {x["name"] for x in body["runtimes"]} == {"Rscript", "python3", "pandoc", "quarto", "jupyter", "stata"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX executables")
def test_find_stata_never_takes_the_gui(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery.Path, "glob", lambda self, pattern: iter(()))  # whatever is installed here
    for name in ("StataMP", "xstata"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "Stata").write_text("#!/bin/sh\n")  # on case-insensitive disks also found as "stata"
    (tmp_path / "Stata").chmod(0o755)
    assert discovery.find_stata(str(tmp_path)) is None
    (tmp_path / "stata-se").write_text("#!/bin/sh\n")
    (tmp_path / "stata-se").chmod(0o755)
    assert discovery.find_stata(str(tmp_path)) == str(tmp_path / "stata-se")


# ---------- repairs ----------

SCRIPT = ('# main analysis\n'
          'library(dplyr)\n'
          'd <- read.csv("C:/Users/author/study/survey.csv", sep = ";")  # raw data\n'
          'write.csv(d, "out.csv")\n'
          'm <- mean(d$y)\n'
          'e <- read.csv(here::here("old", "other.csv"))\n')


@pytest.fixture
def rep(client, pkg_a, tmp_path):
    names = add_inputs(client, pkg_a, tmp_path, {
        "main.R": SCRIPT, "data/survey.csv": "y\n1\n", "data/other.csv": "y\n2\n", "survey2.csv": "y\n3\n",
        "model.do": 'use "C:\\data\\survey.dta", clear\nimport excel "C:\\x\\s.xlsx", sheet("A")\nregress y x\n', "survey.dta": b"x", "s.xlsx": b"x",
        "fit.py": "import pandas as pd\nd = pd.read_csv('/Users/a/data/survey.csv', sep=';')\nd = d[d.y > 0]\n",
        "doc.Rmd": 'It\'s prose with read.csv("C:/x/survey.csv")\n\n```{r}\nx <- read.csv("C:/x/survey.csv")\n```\n'})
    client.put(f"/v1/packages/{pkg_a.id}/original-code", json={"source_bundle": {}, "author_root": "inputs/proj"})
    return client, f"/v1/packages/{pkg_a.id}/repairs", {k.removeprefix("inputs/proj/"): v for k, v in names.items()}, pkg_a


def edit_line(pkg, file, line, replacement):
    lines = (pkg.root / "inputs/proj" / file).read_text().split("\n")
    return {"start_line": line, "end_line": line, "expected_lines": [lines[line - 1]], "replacement_lines": [replacement]}


def propose(rep, file, *changes, category="path_portability", resource=None, **kw):
    client, url, names, pkg = rep
    return client.post(url, json={"target_file": f"inputs/proj/{file}", "category": category, "rationale": kw.pop("rationale", "absolute path on the author's machine"),
                                  "edits": [edit_line(pkg, file, n, text) for n, text in changes],
                                  "target_input_resource": names[resource] if resource else None} | kw)


def approval(p, **kw):
    return {"expected_plan_fingerprint": p["plan_fingerprint"], "expected_composed_plan_fingerprint": p["composed_plan_fingerprint"],
            "attested_by": "LW"} | kw


GOOD = 'd <- read.csv("data/survey.csv", sep = ";")  # raw data'


@pytest.mark.parametrize("file,line,text,resource,kw", [
    ("main.R", 3, GOOD, "data/survey.csv", {}),
    ("main.R", 3, GOOD.replace("data/", "../data/"), "data/survey.csv", {"working_dir": "code"}),
    ("main.R", 6, 'e <- read.csv(here::here("data", "other.csv"))', "data/other.csv", {}),
    ("model.do", 1, 'use "survey.dta", clear', "survey.dta", {}),
    ("model.do", 2, 'import excel "s.xlsx", sheet("A")', "s.xlsx", {}),
    ("fit.py", 2, "d = pd.read_csv('data/survey.csv', sep=';')", "data/survey.csv", {}),
    ("doc.Rmd", 4, 'x <- read.csv("data/survey.csv")', "data/survey.csv", {}),
])
def test_path_portability_accepted(rep, file, line, text, resource, kw):
    r = propose(rep, file, (line, text), resource=resource, **kw)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["output_changing"] is False and p["status"] == "approved" and p["attested_by"] == repairs.AUTO_ATTESTER and p["target_input_sha256"].startswith("sha256:")


def test_path_portability_names_the_input_by_its_package_path(rep):
    client, url, names, pkg = rep
    r = client.post(url, json={"target_file": "inputs/proj/main.R", "category": "path_portability", "rationale": "absolute path",
                               "edits": [edit_line(pkg, "main.R", 3, GOOD)], "target_input_resource": "inputs/proj/data/survey.csv"})
    assert r.status_code == 201, r.text
    assert r.json()["target_input_resource"] == names["data/survey.csv"] and r.json()["status"] == "approved"
    wrong = client.post(url, json={"target_file": "inputs/proj/main.R", "category": "path_portability", "rationale": "absolute path",
                                   "edits": [edit_line(pkg, "main.R", 3, GOOD)], "target_input_resource": "inputs/proj/data/none.csv"})
    assert wrong.status_code == 422 and wrong.json()["code"] == "invalid_reference" and "resource name or its package path" in wrong.json()["detail"]


@pytest.mark.parametrize("file,line,text,resource,kw", [
    ("main.R", 3, GOOD.replace("data/survey", "survey2"), "survey2.csv", {}),  # another file
    ("main.R", 3, GOOD.replace("data/survey", "data/other"), "data/other.csv", {}),
    ("main.R", 3, GOOD, "data/other.csv", {}),  # not the input it says
    ("main.R", 3, GOOD, None, {}),
    ("main.R", 3, GOOD, "data/survey.csv", {"working_dir": "elsewhere"}),  # doesn't resolve from there
    ("main.R", 3, GOOD.replace('";"', '","'), "data/survey.csv", {}),  # also a string, but no path
    ("main.R", 3, GOOD.replace("read.csv", "read.csv2"), "data/survey.csv", {}),
    ("main.R", 3, GOOD.replace("# raw data", "# data"), "data/survey.csv", {}),  # even a comment
    ("main.R", 3, GOOD.replace("# raw data", "") + "; d <- d[1, ]", "data/survey.csv", {}),
    ("main.R", 3, GOOD.replace("data/survey.csv", "/abs/survey.csv"), "data/survey.csv", {}),
    ("main.R", 3, GOOD.replace("data/survey.csv", "../../survey.csv"), "data/survey.csv", {}),
    ("main.R", 3, GOOD.replace("data/survey.csv", "data/survey.csv\\\\"), "data/survey.csv", {}),
    ("main.R", 4, 'write.csv(d, "data/survey.csv")', "data/survey.csv", {}),  # writes
    ("main.R", 5, "m <- median(d$y)", "data/survey.csv", {}),
    ("model.do", 1, 'use "survey.dta"', "survey.dta", {}),  # an option
    ("model.do", 2, 'import excel "s.xlsx", sheet("B")', "s.xlsx", {}),
    ("model.do", 3, "regress y z", "survey.dta", {}),
    ("fit.py", 2, "d = pd.read_csv('data/survey.csv', sep=',')", "data/survey.csv", {}),
    ("fit.py", 3, "d = d[d.y > 1]", "data/survey.csv", {}),
    ("doc.Rmd", 1, 'It\'s prose with read.csv("data/survey.csv")', "data/survey.csv", {}),
])
def test_path_portability_rejected(rep, file, line, text, resource, kw):
    problem(propose(rep, file, (line, text), resource=resource, **kw), 422, "patch_requires_output_changing")
    assert not (rep[3].root / "repairs.json").exists()
    r = propose(rep, file, (line, text), resource=resource, output_changing=True, **kw)  # the same patch, honestly labelled
    assert r.status_code == 201 and r.json()["output_changing"] is True


def portable(old, new, suffix=".R"):
    from reprocrowd.portability import NotPathOnly, path_changes
    from reprocrowd.schemas.original_code import LineEdit

    old_lines, new_lines = old.splitlines(), new.splitlines()
    try:
        edit = LineEdit(start_line=1, end_line=len(old_lines), expected_lines=old_lines, replacement_lines=new_lines)
        return [(c.old, c.new, c.kind) for c in path_changes(old, [edit], suffix).paths]
    except NotPathOnly:
        return None


def test_path_only_verifier():
    assert portable('x <- readRDS(file = "a/x.rds")', 'x <- readRDS(file = "x.rds")') == [("a/x.rds", "x.rds", "file")]
    assert portable(r'x <- readRDS("C:\\a\\x.rds")', 'x <- readRDS("x.rds")') == [("C:\\a\\x.rds", "x.rds", "file")]
    assert portable('setwd("C:/a/proj")', 'setwd("proj")') == [("C:/a/proj", "proj", "dir")]
    assert portable('f(load("a/x.rda"), source("b.R"))', 'f(load("x.rda"), source("b.R"))') == [("a/x.rda", "x.rda", "file")]
    assert portable('x <- readRDS("a")', 'x <- readRDS("a")') is None  # nothing changed
    for old, new in [
        ('x["a"]', 'x["b"]'),
        ('read.csv("a")', "read.csv('a', 'b')"),
        ('# read.csv("a")', '# read.csv("b")'),
    ]:
        assert portable(old, new) is None, old
    for old, new in [
        ("open('a')", "open('b')"), ("open('a', 'rb')", "open('b', 'rb')"),
        ("pandas.read_csv(filepath_or_buffer='a')", "pandas.read_csv(filepath_or_buffer='b')"),
    ]:
        assert portable(old, new, ".py") == [("a", "b", "file")], old
    for old, new in [
        ("open('a', 'w')", "open('b', 'w')"), ("open('a') # x", "open('b') # y"), ("print('a')", "print('b')"),
    ]:
        assert portable(old, new, ".py") is None, old
    assert portable('quietly use id y using "a/x.dta", clear', 'quietly use id y using "x.dta", clear', ".do") == [("a/x.dta", "x.dta", "file")]
    assert portable('do "a/x.do"', 'do "x.do"', ".do") == [("a/x.do", "x.do", "file")]
    for old, new in [('save "a/x.dta"', 'save "x.dta"'), ('* use "a"', '* use "b"'), ('use "a" // "x"', 'use "b" // "y"')]:
        assert portable(old, new, ".do") is None, old
    assert portable("{}", "{ }", ".ipynb") is None


def test_same_name_is_not_same_file(client, pkg_a, tmp_path):
    """Two inputs of the same name: the old path must point to the one the new path names."""
    names = add_inputs(client, pkg_a, tmp_path, {"a.R": 'x <- read.csv("wave1/d.csv")\ny <- read.csv("C:/p/wave2/d.csv")\nz <- read.csv("C:/p/d.csv")\n', "wave1/d.csv": "1", "wave2/d.csv": "2"})
    rep = client, f"/v1/packages/{pkg_a.id}/repairs", {k.removeprefix("inputs/proj/"): v for k, v in names.items()}, pkg_a
    client.put(f"/v1/packages/{pkg_a.id}/original-code", json={"source_bundle": {}, "author_root": "inputs/proj"})
    problem(propose(rep, "a.R", (1, 'x <- read.csv("wave2/d.csv")'), resource="wave2/d.csv"), 422, "patch_requires_output_changing")  # worked; now reads other data
    problem(propose(rep, "a.R", (2, 'y <- read.csv("wave1/d.csv")'), resource="wave1/d.csv"), 422, "patch_requires_output_changing")
    problem(propose(rep, "a.R", (3, 'z <- read.csv("wave1/d.csv")'), resource="wave1/d.csv"), 422, "patch_requires_output_changing")  # could be either
    assert propose(rep, "a.R", (2, 'y <- read.csv("wave2/d.csv")'), resource="wave2/d.csv").status_code == 201


def test_setwd_and_entrypoint_folder(client, pkg_a, tmp_path):
    names = add_inputs(client, pkg_a, tmp_path, {"code/a.R": 'setwd("C:/me/data")\nx <- read.csv("C:/me/data/d.csv")\n', "code/b.R": 'x <- read.csv("C:/d.csv")\n', "data/d.csv": "1"})
    rep = client, f"/v1/packages/{pkg_a.id}/repairs", {k.removeprefix("inputs/proj/"): v for k, v in names.items()}, pkg_a
    client.put(f"/v1/packages/{pkg_a.id}/original-code", json={"source_bundle": {}, "author_root": "inputs/proj", "entrypoints": [
        {"id": "E01", "path": "code/b.R", "runner": "r_script", "working_dir": "code"}]})
    assert propose(rep, "code/a.R", (1, 'setwd("data")'), resource="data/d.csv").status_code == 201
    problem(propose(rep, "code/a.R", (1, 'setwd(".")'), resource="data/d.csv"), 422, "patch_requires_output_changing")
    problem(propose(rep, "code/a.R", (2, 'x <- read.csv("data/d.csv")'), resource="data/d.csv"), 422, "patch_requires_output_changing")  # relative to what?
    problem(propose(rep, "code/b.R", (1, 'x <- read.csv("data/d.csv")'), resource="data/d.csv"), 422, "patch_requires_output_changing")  # runs in code/
    assert propose(rep, "code/b.R", (1, 'x <- read.csv("../data/d.csv")'), resource="data/d.csv", working_dir="code").status_code == 201


@pytest.mark.parametrize("category", ["dependency_compat", "bugfix", "seed_added", "estimator_change", "data_filter_change", "dependency_substitution"])
def test_categories_that_change_outputs(rep, category):
    problem(propose(rep, "main.R", (5, "m <- median(d$y)"), category=category, output_changing=False), 422, "patch_requires_output_changing")
    p = propose(rep, "main.R", (5, "m <- median(d$y)"), category=category).json()
    assert p["output_changing"] is True
    with pytest.raises(ValidationError):  # nor in the stored file
        RepairPatch.model_validate(p | {"output_changing": False})


def test_patches_must_apply(rep):
    client, url, names, pkg = rep
    body = {"target_file": "inputs/proj/main.R", "category": "bugfix", "rationale": "r"}
    ed = lambda a, b, old, new: {"start_line": a, "end_line": b, "expected_lines": old, "replacement_lines": new}  # noqa: E731
    problem(client.post(url, json=body | {"edits": [ed(5, 5, ["not the line"], ["x"])]}), 422, "patch_apply_failed")
    problem(client.post(url, json=body | {"edits": [ed(99, 99, ["x"], ["y"])]}), 422, "patch_apply_failed")
    problem(client.post(url, json=body | {"edits": [ed(5, 5, ["m <- mean(d$y)"], ["m <- mean(d$y)"])]}), 422, "patch_apply_failed")
    problem(client.post(url, json=body | {"edits": [ed(5, 5, ["m <- mean(d$y)"], ["a"]), ed(5, 5, ["m <- mean(d$y)"], ["b"])]}), 422, "patch_apply_failed")
    problem(client.post(url, json=body | {"edits": [ed(5, 4, ["x"], ["y"])]}), 422, "request_invalid")
    for f in ("inputs/proj/data/survey.csv", "inputs/proj/none.R", "results_schema.json"):
        problem(client.post(url, json=body | {"target_file": f, "edits": [ed(1, 1, ["y"], ["x"])]}), 422, "invalid_reference")  # never data
    problem(client.post(url, json=body | {"target_file": "../x.R", "edits": [ed(1, 1, ["y"], ["x"])]}), 422, "schema_invalid")


def test_edits_keep_every_other_byte():
    from reprocrowd.schemas.original_code import LineEdit

    def ed(a, b, old, new):
        return LineEdit(start_line=a, end_line=b, expected_lines=old, replacement_lines=new)

    assert repairs.apply_edits(b"a\r\nb\r\nc", [ed(2, 2, ["b"], ["x", "y"])]) == b"a\r\nx\r\ny\r\nc"
    assert repairs.apply_edits(b"a\nb", [ed(2, 2, ["b"], ["x"])]) == b"a\nx"  # no line end added
    assert repairs.apply_edits(b"a\nb\nc\n", [ed(3, 3, ["c"], []), ed(1, 1, ["a"], ["z"])]) == b"z\nb\n"
    assert repairs.apply_edits(b"\xef\xbb\xbfa\n\x0c\x85\n", [ed(1, 1, ["a"], ["b"])]) == b"\xef\xbb\xbfb\n\x0c\x85\n"  # BOM; form feed is no line end
    assert repairs.apply_edits(b"caf\xe9\nb\n", [ed(2, 2, ["b"], ["\xe9"])]) == b"caf\xe9\n\xe9\n"  # latin-1 stays latin-1
    with pytest.raises(ApiError) as e:
        repairs.apply_edits(b"caf\xe9\nb\n", [ed(2, 2, ["b"], ["\u20ac"])])
    assert e.value.code == "patch_apply_failed"


def test_approval_notes_and_untouched_inputs(rep):
    client, url, names, pkg = rep
    before = {p: sha256_file(p) for p in (pkg.root / "inputs").rglob("*") if p.is_file()}
    # Verified technical adaptation is auto-approved and immediately disclosed in REPRODUCTION-NOTES.txt
    p1 = propose(rep, "main.R", (3, GOOD), resource="data/survey.csv", rationale=f"absolute path\nin: {SCRIPT.splitlines()[2]}").json()
    assert (p1["id"], p1["status"], p1["attested_by"]) == ("P01", "approved", repairs.AUTO_ATTESTER) and p1["attested_at"]
    assert (pkg.root / repairs.NOTES).exists()
    # Code correction stays proposed until a person approves it
    p2 = propose(rep, "main.R", (5, "m <- median(d$y)"), category="estimator_change", rationale="printed median").json()
    assert (p2["id"], p2["status"]) == ("P02", "proposed")
    problem(client.post(f"{url}/P01:approve", json=approval(p1)), 409, "patch_stale")  # already approved
    r = client.post(f"{url}/P02:approve", json=approval(p2))
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["attested_by"] == "LW" and r.json()["attested_at"]
    notes = (pkg.root / repairs.NOTES).read_text()
    for p in (p1, p2):
        for s in (p["id"], p["target_file"], p["file_sha256"], p["resulting_sha256"], p["category"]):
            assert s in notes
    assert "lines: 3" in notes and "lines: 5" in notes and "printed median" in notes and "attested by: LW" in notes
    for line in (*SCRIPT.splitlines(), GOOD, "m <- median(d$y)"):
        assert line not in notes
    assert "[code omitted]" in notes
    assert {p: sha256_file(p) for p in (pkg.root / "inputs").rglob("*") if p.is_file()} == before
    patched = repairs.apply_approved(pkg)
    assert patched == {"inputs/proj/main.R": SCRIPT.replace("C:/Users/author/study/survey.csv", "data/survey.csv").replace("mean(d", "median(d").encode()}
    # the patches stay on this machine; the notes travel with the package
    P = f"/v1/packages/{pkg.id}"
    client.post(P + ":sync")
    m = pkg.load()
    assert not any(r.path == "repairs.json" for r in m.resources) and any(r.path == repairs.NOTES and r.reprocrowd.kind == "export" for r in m.resources)
    v = client.get(P + "/validation").json()
    assert v["valid"] and not any("repairs.json" in w["message"] for w in v["warnings"])
    assert client.get(P + "/files/repairs.json").status_code == 404
    # withdrawing P01 reopens P02, which was approved on top of it
    assert client.post(f"{url}/P01:reject").json()["status"] == "rejected"
    assert {p["id"]: p["status"] for p in client.get(url).json()["patches"]} == {"P01": "rejected", "P02": "proposed"}
    assert "No changes." in (pkg.root / repairs.NOTES).read_text() and repairs.apply_approved(pkg) == {}
    assert client.get(P + "/validation").json()["valid"]


def test_drift_is_stale(rep):
    client, url, names, pkg = rep
    p = propose(rep, "main.R", (5, "m <- median(d$y)"), category="bugfix").json()
    bad = "sha256:" + "0" * 64
    for field in ("plan_fingerprint", "composed_plan_fingerprint"):
        problem(client.post(f"{url}/P01:approve", json=approval(p, **{f"expected_{field}": bad})), 409, "patch_stale")
    data = pkg.root / "inputs/proj/data/survey.csv"
    original = data.read_bytes()
    data.write_text("y\n99\n")  # another input changed
    problem(client.post(f"{url}/P01:approve", json=approval(p)), 409, "patch_stale")
    data.write_bytes(original)
    main = pkg.root / "inputs/proj/main.R"
    main.write_text(SCRIPT + "# later\n")
    problem(client.post(f"{url}/P01:approve", json=approval(p)), 409, "patch_stale")
    main.write_text(SCRIPT)
    stored = json.loads((pkg.root / "repairs.json").read_text())
    stored["patches"][0]["edits"][0]["replacement_lines"] = ["d <- 1"]  # the stored patch was edited
    (pkg.root / "repairs.json").write_text(json.dumps(stored))
    problem(client.post(f"{url}/P01:approve", json=approval(p)), 409, "patch_stale")
    assert client.get(url).json()["patches"][0]["status"] == "proposed"


def test_approved_path_patch_is_checked_again_against_the_staging(rep):
    """A later change of where files are staged can make an approved path name another file."""
    client, url, names, pkg = rep
    p = propose(rep, "main.R", (3, GOOD), resource="data/survey.csv").json()
    assert p["status"] == "approved"
    P = f"/v1/packages/{pkg.id}/original-code"
    base = {"source_bundle": {}, "author_root": "inputs/proj"}
    for moved in ({"staged_paths": {"inputs/proj/data/survey.csv": "elsewhere/survey.csv"}}, {"quarantine_preexisting": ["inputs/proj/data/survey.csv"]},
                  {"author_root": "inputs"}, {"entrypoints": [{"id": "E01", "path": "main.R", "runner": "r_script", "working_dir": "data"}]}):
        assert client.put(P, json=base | moved).status_code == 200
        with pytest.raises(ApiError) as e:
            repairs.apply_approved(pkg)
        assert e.value.code == "patch_stale", moved
        assert client.put(P, json=base).status_code == 200
        assert repairs.apply_approved(pkg)


def test_new_proposals_replace_open_ones_for_the_same_lines(rep):
    client, url, names, pkg = rep
    first = propose(rep, "main.R", (5, "m <- median(d$y)"), category="bugfix").json()
    propose(rep, "main.R", (5, "m <- max(d$y)"), category="bugfix")
    assert [p["status"] for p in client.get(url).json()["patches"]] == ["superseded", "proposed"]
    problem(client.post(f"{url}/{first['id']}:approve", json=approval(first)), 409, "patch_stale")
    problem(client.post(f"{url}/P01:reject"), 409, "patch_stale")
    problem(client.post(f"{url}/P09:reject"), 404, "not_found")


def test_recreation_packages_keep_a_file_called_repairs_json(client, pkg):
    """Only original-code packages keep it local; elsewhere it is a file like any other."""
    package = Registry().get(pkg)
    (package.root / "repairs.json").write_text("{}")
    assert files.sync(package)["added"] == ["repairs.json"]


def test_run_libraries_follow_enabled_scripts_and_approved_repairs(client, pkg_a, tmp_path, monkeypatch):
    from reprocrowd import original_code

    monkeypatch.setattr(discovery, "LocalProbe", lambda libs: FakeProbe())
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(oldlib)", "main.py": "import helper, sklearn",
                                        "helper.py": "", "other.R": "library(disabledlib)"})
    url = f"/v1/packages/{pkg_a.id}"
    eps = [entry(), entry(id="E02", path="main.py", runner="python_script"), entry(id="E03", path="other.R", enabled=False)]
    assert client.put(url + "/original-code", json=spec(entrypoints=eps)).status_code == 201
    approved = original_code.get_spec(pkg_a)
    proposal = repairs.propose_repair(pkg_a, {"target_file": "inputs/proj/a.R", "category": "dependency_substitution",
                                              "edits": [edit_line(pkg_a, "a.R", 1, "library(newlib)")], "rationale": "Use a maintained library."})
    assert discovery.missing_for_run(pkg_a, approved) == {"r": ["oldlib"], "python": ["sklearn"]}
    repairs.approve_repair(pkg_a, proposal.id, **approval(proposal.model_dump()))
    assert discovery.missing_for_run(pkg_a, approved) == {"r": ["newlib"], "python": ["sklearn"]}
