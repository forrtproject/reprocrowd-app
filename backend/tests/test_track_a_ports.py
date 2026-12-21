"""Translated scripts (ports/): validation, approval bound to the exact files, execution, disclosure, verdict and publication."""
import json
import zipfile

import pytest
import respx
from pydantic import ValidationError

from reprocrowd import evidence, files, original_code, repairs, sandbox
from reprocrowd.package import Registry, sha256_file
from reprocrowd.schemas.original_code import EntrypointSpec
from test_api import mock_openalex, problem
from test_original_code_e2e import DOI, cell, claim, confined, edit_json, latest, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import approve, configure, input_bytes, read, run_job
from test_original_code_stage1 import entry, pkg_a, propose, spec, target  # noqa: F401
from test_pilots import FORK, REPO, TOKEN, gh  # noqa: F401
from test_zenodo import ME, mock_zenodo, uploaded_zip

STATA = "* secret author line\nuse data.dta\nregress y x, vce(robust)\n"
PORT = "# translates model.do\n" + writes(res__csv="n\n42\n")


def ported(**kw):
    return {"id": "E01", "path": "ports/model.py", "runner": "python_script", "ported_from": "inputs/proj/model.do",
            "port_rationale": "Stata is unavailable; see regress y x, vce(robust)"} | kw


def digest(pkg, rel):
    return "sha256:" + sha256_file(pkg.path(rel))


def write_port(pkg, text=PORT, name="model.py"):
    p = pkg.path(f"ports/{name}")
    p.parent.mkdir(exist_ok=True)
    p.write_text(text)


def approve_port(client, pkg, url, eid="E01", **kw):
    e = next(e for e in client.get(url + "/original-code").json()["entrypoints"] if e["id"] == eid)
    body = {"expected_port_sha256": digest(pkg, e["path"]), "expected_source_sha256": digest(pkg, e["ported_from"]), "attested_by": "LW"} | kw
    return client.post(f"{url}/original-code/ports/{eid}:approve", json=body)


def package(client, pkg, tmp_path, *, port=PORT, entrypoints=None, tree=None, targets=None, mappings=None, **options):
    write_port(pkg, port)
    url, names = configure(client, pkg, tmp_path, {"model.do": STATA, "data.dta": b"x"} | (tree or {}), entrypoints=entrypoints or [ported()],
                           targets=targets, mappings=mappings if mappings is not None else [cell()], **options)
    return url, names


# ---------- validation ----------


@pytest.mark.parametrize("bad", [
    {"path": "inputs/proj/model.py"}, {"path": "ports/../inputs/a.py"}, {"path": "ports/model.R"}, {"path": "/ports/model.py"}, {"path": "Ports/model.py"},
    {"ported_from": "ports/x.do"}, {"ported_from": "inputs/../x.do"}, {"ported_from": "/inputs/x.do"}, {"port_rationale": None}, {"port_rationale": "  "},
    {"ported_from": None}, {"port_sha256": "abc"},
])
def test_ported_entrypoints_are_checked(bad):
    with pytest.raises(ValidationError):
        EntrypointSpec.model_validate(ported(**bad))
    assert EntrypointSpec.model_validate(ported()).ported_from == "inputs/proj/model.do"


def test_references_must_exist(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path)
    for bad, text in (({"ported_from": "inputs/proj/none.do"}, "not a used input"), ({"path": "ports/none.py"}, "doesn't exist")):
        body = problem(confined.put(url + "/original-code", json=spec(entrypoints=[ported(**bad)], mappings=[cell()])), 422, "invalid_reference")
        assert text in json.dumps(body)
    pkg_a.path("ports/link.py").symlink_to(pkg_a.path("inputs/proj/model.do"))
    problem(confined.put(url + "/original-code", json=spec(entrypoints=[ported(path="ports/link.py")], mappings=[cell()])), 422, "invalid_reference")
    unused = next(r.name for r in pkg_a.load().by_kind("input") if r.path.endswith("model.do"))
    confined.patch(f"{url}/inputs/{unused}", json={"used": False})
    problem(confined.put(url + "/original-code", json=spec(entrypoints=[ported()], mappings=[cell()])), 422, "invalid_reference")


def test_a_port_never_takes_an_author_files_place(confined, pkg_a, tmp_path):
    write_port(pkg_a)
    from test_original_code_stage1 import add_inputs
    add_inputs(confined, pkg_a, tmp_path, {"model.do": STATA, "ports/model.py": "x = 1\n"})
    problem(confined.put(f"/v1/packages/{pkg_a.id}/original-code", json=spec(entrypoints=[ported()])), 409, "staging_collision")


# ---------- approval ----------


def test_approval_names_the_exact_files(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path)
    s = confined.get(url + "/original-code").json()
    assert s["entrypoints"][0]["port_approved_by"] is None
    bad = "sha256:" + "0" * 64
    problem(approve_port(confined, pkg_a, url, expected_port_sha256=bad), 409, "port_stale")
    problem(approve_port(confined, pkg_a, url, expected_source_sha256=bad), 409, "port_stale")
    problem(approve_port(confined, pkg_a, url, attested_by=" "), 422, "schema_invalid")
    problem(approve_port(confined, pkg_a, url, expected_port_sha256="x"), 422, "request_invalid")
    problem(confined.post(url + "/original-code/ports/E09:approve", json={"expected_port_sha256": bad, "expected_source_sha256": bad, "attested_by": "LW"}), 404, "not_found")
    # approval fields in a PUT are ignored, even with the right hashes
    forged = ported(port_approved_by="LW", port_approved_at="2026-01-01T00:00:00Z", port_sha256=digest(pkg_a, "ports/model.py"),
                    port_source_sha256=digest(pkg_a, "inputs/proj/model.do"))
    assert confined.put(url + "/original-code", json=spec(entrypoints=[forged], mappings=[cell()])).json()["entrypoints"][0]["port_approved_by"] is None
    problem(confined.post(url + "/jobs", json={"type": "run"}), 409, "port_unapproved")
    assert not pkg_a.path("jobs").exists()

    r = approve_port(confined, pkg_a, url)
    assert r.status_code == 200, r.text
    e = r.json()
    assert (e["port_approved_by"], e["port_sha256"], e["port_source_sha256"]) == ("LW", digest(pkg_a, "ports/model.py"), digest(pkg_a, "inputs/proj/model.do")) and e["port_approved_at"]
    s = confined.get(url + "/original-code").json()
    assert s["entrypoints"][0] == e
    # kept when the settings are saved without them, or round-tripped
    for body in (s, spec(entrypoints=[ported()], mappings=[cell()])):
        assert confined.put(url + "/original-code", json=body).json()["entrypoints"][0] == e
    # never transferred to other content
    for change in ({"port_rationale": "another reason"}, {"id": "E02"}):
        body = json.loads(json.dumps(s))
        body["entrypoints"][0] |= change
        body["mappings"] = []
        assert confined.put(url + "/original-code", json=body).json()["entrypoints"][0]["port_approved_by"] is None
        assert confined.put(url + "/original-code", json=s).json()["entrypoints"][0]["port_approved_by"] is None  # the copy of an old approval is no approval
        assert approve_port(confined, pkg_a, url).status_code == 200


@pytest.mark.parametrize("rel", ["ports/model.py", "inputs/proj/model.do"])
def test_drift_before_a_run_is_refused(confined, pkg_a, tmp_path, rel):
    url, _ = package(confined, pkg_a, tmp_path)
    assert approve_port(confined, pkg_a, url).status_code == 200
    original = pkg_a.path(rel).read_text()
    pkg_a.path(rel).write_text(original + "# later\n")
    problem(confined.post(url + "/jobs", json={"type": "run"}), 409, "port_stale")
    s = confined.get(url + "/original-code").json()
    assert confined.put(url + "/original-code", json=s).json()["entrypoints"][0]["port_approved_by"] is None
    pkg_a.path(rel).write_text(original)
    problem(confined.post(url + "/jobs", json={"type": "run"}), 409, "port_unapproved")
    s["entrypoints"][0]["enabled"] = False  # an unapproved translation that isn't run stops nothing else
    s["entrypoints"].append(entry(id="E02", path="inputs/proj/b.py", runner="python_script"))
    problem(confined.put(url + "/original-code", json=s), 422, "invalid_reference")


def test_not_in_track_b_and_not_for_author_scripts(confined, pkg, pkg_a, tmp_path):
    body = {"expected_port_sha256": "sha256:" + "0" * 64, "expected_source_sha256": "sha256:" + "0" * 64, "attested_by": "LW"}
    problem(confined.post(f"/v1/packages/{pkg}/original-code/ports/E01:approve", json=body), 409, "track_mismatch")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": PORT})
    problem(confined.post(url + "/original-code/ports/E01:approve", json=body), 422, "invalid_reference")


# ---------- running ----------


def test_ported_run_disclosure_report_and_archive(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path, port=PORT + "# regress y x, vce(robust)\nfrom pathlib import Path\nassert Path('ports/model.py').is_file() and Path('model.do').is_file()\n")
    before = input_bytes(pkg_a)
    assert approve_port(confined, pkg_a, url).status_code == 200
    job = run_job(confined, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", job
    record = job["result"]["entrypoints"][0]
    assert (record["path"], record["staged_path"], record["provenance"]) == ("ports/model.py", "ports/model.py", "translated")
    assert job["result"]["snapshot"]["ports/model.py"] == digest(pkg_a, "ports/model.py")
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["status"], claim(v)["provenance"], v["provenance_counts"]) == (
        "reproduced_with_translation", "verified", "translated", {"translated": 1})
    assert input_bytes(pkg_a) == before

    notes = pkg_a.path("REPRODUCTION-NOTES.txt").read_text()
    for text in ("E01", "inputs/proj/model.do " + digest(pkg_a, "inputs/proj/model.do"), "ports/model.py " + digest(pkg_a, "ports/model.py"), "Stata is unavailable", "approved by: LW, 20"):
        assert text in notes, text
    assert "[code omitted]" in notes and not any(line in notes for line in STATA.splitlines())
    assert report(confined, url)["package_status"] == "reproduced_with_translation"
    html = pkg_a.path("report.html").read_text()
    for text in ("Reproduced (translation of the authors&#39; code)", "Translated scripts", "translated from", "ports/model.py", "provenance: translation"):
        assert text in html, text
    assert "correction" not in html.lower()
    r = confined.put(url + "/archive")
    assert r.status_code == 201, r.text
    names = set(zipfile.ZipFile(pkg_a.path(r.json()["path"])).namelist())
    assert {"ports/model.py", "REPRODUCTION-NOTES.txt"} <= names and not any(n.startswith((".reprocrowd", "jobs/")) for n in names)
    entry_ = next(f for f in read(pkg_a, "licenses.json")["files"] if f["path"] == "ports/model.py")
    assert (entry_["kind"], entry_["rights"], entry_["license"]) == ("code", "ours", "MIT") and "translation" in entry_["note"]
    assert confined.get(url + "/validation").json()["valid"]
    from reprocrowd.pilot_copy import _from_zip
    s, code = _from_zip(pkg_a.path(r.json()["path"]).read_bytes())
    assert s["verdict"]["package_status"] == "reproduced_with_translation" and code == "MIT"


def test_a_wrong_port_fails(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path, port=writes(res__csv="n\n43\n"))
    assert approve_port(confined, pkg_a, url).status_code == 200
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (v["package_status"], claim(v)["status"], claim(v)["provenance"]) == ("failed_reproduction", "failed_verification", "translated")


@pytest.mark.parametrize("ai_step", ["translation", "repair"])
def test_ai_code_still_counts_after_a_person_confirms_the_mapping(confined, pkg_a, tmp_path, ai_step):
    tree = {"b.py": "x = 1\n" + writes(two__csv="n\n42\n"), "first.py": writes(first__csv="n\n42\n")}
    url, names = package(confined, pkg_a, tmp_path, tree=tree, targets=[target(42)] * 3, entrypoints=[
        py("inputs/proj/first.py"), ported(id="E02", depends_on=["E01"]), py("inputs/proj/b.py", id="E03", depends_on=["E02"])],
        mappings=[cell(tid, file, entrypoint=eid, author="llm", confirmed_by="Reviewer")
                  for tid, eid, file in [("T001", "E01", "first.csv"), ("T002", "E02", "res.csv"), ("T003", "E03", "two.csv")]])
    if ai_step == "repair":
        patch = propose((confined, url + "/repairs", names, pkg_a), "b.py", (1, "x = 2"), category="bugfix").json()
        repairs.approve_repair(pkg_a, patch["id"], expected_plan_fingerprint=patch["plan_fingerprint"],
                               expected_composed_plan_fingerprint=patch["composed_plan_fingerprint"], attested_by=repairs.AI_ATTESTER)
    actor = repairs.AI_ATTESTER if ai_step == "translation" else "Reviewer"
    assert approve_port(confined, pkg_a, url, "E02", attested_by=actor).is_success
    assert all(m.confirmed_by for m in original_code.get_spec(pkg_a).mappings)
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert v["judged_by"] == "Judged by AI"
    assert [c["judged_by"] for c in v["claims"]] == ["Judged by a person", "Judged by AI" if ai_step == "translation" else "Judged by a person", "Judged by AI"]
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert repairs.AI_ATTESTER in html and "approved translation" not in html.lower() and "approved by Applied by AI" not in html


def test_provenance_goes_downstream_and_keeps_both_facts(confined, pkg_a, tmp_path):
    """E03 depends on the translation and has a change: it keeps both facts, and so does the package. E01 ran before it."""
    tree = {"b.py": "x = 1\n" + writes(two__csv="n\n42\n"), "c.py": writes(three__csv="n\n42\n")}
    url, names = package(confined, pkg_a, tmp_path, tree=tree, targets=[target(42)] * 3, entrypoints=[
        ported(id="E02", depends_on=["E01"]), py("inputs/proj/c.py"), py("inputs/proj/b.py", id="E03", depends_on=["E02"])],
        mappings=[cell(entrypoint="E02"), cell("T002", "two.csv", entrypoint="E03"), cell("T003", "three.csv")])
    approve(confined, url, propose((confined, url + "/repairs", names, pkg_a), "b.py", (1, "x = 2"), category="bugfix"))
    assert approve_port(confined, pkg_a, url, "E02").status_code == 200
    result = run_job(confined, pkg_a, url, runs=2)["result"]
    assert [(r["id"], r["provenance"]) for r in result["entrypoints"]] == [
        ("E01", "unmodified_author_code"), ("E02", "translated"), ("E03", "translated_with_approved_change")]
    v = verdict_of(confined, url)
    assert v["package_status"] == "reproduced_with_translation_and_approved_changes"
    assert v["provenance_counts"] == {"unmodified_author_code": 1, "translated": 1, "translated_with_approved_change": 1}
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert "Reproduced (translation and changes that may affect results)" in html and "correction" not in html.lower()
    # a run recorded before reprocrowd-verdict/2 let the translation hide the change: the verdict still finds it in the applied patches
    def as_before(x):
        if isinstance(x, dict):
            return {k: "translated" if k == "provenance" and v == "translated_with_approved_change" else as_before(v) for k, v in x.items()}
        return [as_before(v) for v in x] if isinstance(x, list) else x

    jid = evidence.latest_run(pkg_a).id
    for path in [pkg_a.path(f"jobs/{jid}.json"), *pkg_a.path(f"jobs/{jid}").glob("*.json")]:
        path.write_text(json.dumps(as_before(json.loads(path.read_text()))))
    # Keep the simulated script records and their independently saved digests consistent.
    from reprocrowd.curation import canonical_sha256

    for repeat in read(pkg_a, result["attempt_file"])["runs"]:
        path = pkg_a.path(repeat["extraction_file"])
        path.write_text(json.dumps(json.loads(path.read_text()) | {"entrypoints_sha256": canonical_sha256(repeat["entrypoints"])}))
    assert "translated_with_approved_change" not in pkg_a.path(f"jobs/{jid}.json").read_text()
    old = verdict_of(confined, url)
    assert (old["package_status"], old["provenance_counts"]) == (v["package_status"], v["provenance_counts"]), old["reason"]
    ev = confined.get(url + "/evidence").json()  # the published evidence names it as the verdict does
    assert [e["provenance"] for e in ev["entrypoints"]] == ["unmodified_author_code", "translated", "translated_with_approved_change"]
    assert [t["provenance"] for t in ev["targets"]] == ["translated", "translated_with_approved_change", "unmodified_author_code"]


def test_all_enabled_by_default_order_taints_later_steps(confined, pkg_a, tmp_path):
    """Without depends_on, a step may read whatever earlier steps left in the workspace."""
    url, _ = package(confined, pkg_a, tmp_path, tree={"b.py": writes(two__csv="n\n42\n")}, entrypoints=[ported(), py("inputs/proj/b.py", id="E02")])
    approve_port(confined, pkg_a, url)
    result = run_job(confined, pkg_a, url)["result"]
    assert [r["provenance"] for r in result["entrypoints"]] == ["translated", "translated"]


# ---------- after the run ----------


@pytest.fixture
def ran(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path)
    assert approve_port(confined, pkg_a, url).status_code == 200
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_with_translation"
    return confined, pkg_a, url


def test_an_edited_port_is_stale(ran):
    client, pkg, url = ran
    pkg.path("ports/model.py").write_text(PORT + "# edited\n")
    for _ in range(2):
        v = verdict_of(client, url)
        assert v["package_status"] == "stale_or_invalid" and claim(v)["blocker_code"] == "stale_or_invalid"
        assert files.sync(pkg) is not None  # registering the change doesn't make it the approved file
    assert evidence.get(pkg).stale == ["ports/model.py"]
    pkg.path("ports/model.py").unlink()
    files.sync(pkg)
    assert verdict_of(client, url)["package_status"] == "stale_or_invalid"


def test_a_draft_beside_it_changes_nothing(ran):
    client, pkg, url = ran
    write_port(pkg, "print(1)\n", "draft.py")
    files.sync(pkg)
    assert verdict_of(client, url)["package_status"] == "reproduced_with_translation"


def test_a_report_from_before_the_translation_status_must_be_regenerated(ran):
    """verdict.json of reprocrowd-verdict/1 gave a translation and a change one status: nothing publishes it."""
    client, pkg, url = ran
    report(client, url)
    old = read(pkg, "verdict.json") | {"policy": "reprocrowd-verdict/1", "package_status": "reproduced_with_code_corrections"}
    old["basis"]["policy"] = "reprocrowd-verdict/1"
    pkg.path("verdict.json").write_text(json.dumps(old))
    assert client.get(url + "/evidence").json()["verdict_summary"] is None  # shown as out of date, not an error
    problem(client.put(url + "/archive"), 409, "report_stale")
    assert report(client, url)["package_status"] == "reproduced_with_translation" and client.put(url + "/archive").status_code == 201


def test_verbatim_and_compat_stay_what_they_were(confined, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "model.do": STATA}, mappings=[cell()])
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    assert not pkg_a.path("REPRODUCTION-NOTES.txt").exists()
    # an unapproved, disabled translation in the settings doesn't change what a run of the authors' code is
    write_port(pkg_a)
    s = confined.get(url + "/original-code").json()
    s["entrypoints"].append(ported(id="E02", enabled=False))
    assert confined.put(url + "/original-code", json=s).status_code == 200
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    assert not pkg_a.path("REPRODUCTION-NOTES.txt").exists()


def test_the_approval_of_a_changed_port_leaves_the_notes(confined, pkg_a, tmp_path):
    url, _ = package(confined, pkg_a, tmp_path)
    approve_port(confined, pkg_a, url)
    assert "ports/model.py" in pkg_a.path("REPRODUCTION-NOTES.txt").read_text()
    pkg_a.path("ports/model.py").write_text("x = 2\n")
    s = confined.get(url + "/original-code").json()
    assert confined.put(url + "/original-code", json=s).status_code == 200
    assert "ports/model.py" not in pkg_a.path("REPRODUCTION-NOTES.txt").read_text()
    files.sync(pkg_a)
    assert confined.get(url + "/validation").json()["valid"]


# ---------- publication ----------


def published(client, tmp_path, name="pub"):
    pkg = Registry().create(tmp_path / name, None, track="original_code")
    with pkg.edit() as m:
        m.reprocrowd.identifiers = {"doi": DOI}
    url, _ = package(client, pkg, tmp_path)
    assert approve_port(client, pkg, url).status_code == 200
    run_job(client, pkg, url, runs=2)
    report(client, url)
    assert client.put(url + "/archive").status_code == 201
    return pkg, url


@respx.mock
def test_deposit_of_a_ported_package(confined, tmp_path):
    mock_openalex()
    _, url = published(confined, tmp_path)
    z = mock_zenodo()
    r = confined.post(url + "/deposits", json={"creators": ME, "zenodo_token": "t", "exclude": ["inputs"]})
    assert r.status_code == 201, r.text
    names = set(uploaded_zip(z["upload"]).namelist())
    assert "ports/model.py" in names and not any(n.startswith("inputs/") for n in names)


def test_the_script_an_entrypoint_runs():
    assert original_code.resolve_script({}, EntrypointSpec.model_validate(ported())) == "ports/model.py"
    assert original_code.resolve_script({"inputs/a.R": "a.R"}, EntrypointSpec.model_validate(entry(path="a.R"))) == "inputs/a.R"


def test_report_disclosure_never_quotes_a_changed_original(confined, pkg_a, tmp_path):
    """The rationale is redacted against the files on disk: once they differ from the approved ones, it is withheld."""
    from reprocrowd import original_code, repairs

    url, _ = package(confined, pkg_a, tmp_path)
    assert approve_port(confined, pkg_a, url).status_code == 200
    port = repairs.disclosure(pkg_a, original_code.load_spec(pkg_a))["ports"][0]
    assert "[code omitted]" in port["rationale"] and "vce(robust)" not in port["rationale"] and not port["changed"]
    pkg_a.path("inputs/proj/model.do").write_text("* rewritten\n")
    port = repairs.disclosure(pkg_a, original_code.load_spec(pkg_a))["ports"][0]
    assert port["changed"] and "vce(robust)" not in port["rationale"] + port["approved_by"]
    pkg_a.path(repairs.FILE).write_text("{")
    d = repairs.disclosure(pkg_a, original_code.load_spec(pkg_a))
    assert d["error"].startswith("repairs.json can't be read") and d["patches"] == []
