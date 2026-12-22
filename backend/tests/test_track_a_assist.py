"""The assistant of an original-code package. The fake agent is a Python program that does what its test says, in the package folder;
what is tested is that the package doesn't depend on it behaving."""
import json
import os
import sys
import zipfile

import pytest

from reprocrowd import deps, discovery, files, gitrepo, repairs
from reprocrowd.config import AgentProfile, settings
from reprocrowd.package import sha256_file
from test_api import problem
from test_jobs import wait
from test_original_code_e2e import cell, claim, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import approve, configure, input_bytes, read, run_job
from test_original_code_stage1 import FakeProbe, add_inputs, approval, entry, mapping, pkg_a, propose, spec, target  # noqa: F401
from test_track_a_ports import PORT, STATA, approve_port, digest, ported, write_port

HEAD = "import json, os, shutil, sys\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"
NAME = "model.do"


@pytest.fixture
def assist(confined, pkg_a, monkeypatch):
    if not gitrepo.available():
        pytest.skip("no git")
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe(missing=("stata",)))

    def go(code="", expect=202, events="text", **body):
        profile = AgentProfile(argv=[sys.executable, "-c", HEAD + code, "--model", "{model}", "--effort", "{effort}", "{tools}"], model="fake-agent-1", effort="low", events=events, timeout_s=30)
        monkeypatch.setitem(settings().agent_profiles, "test", profile)
        r = confined.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "original_code_assist", "profile": "test"} | body)
        assert r.status_code == expect, r.text
        return wait(confined, pkg_a.id, r.json()["id"]) if expect == 202 else r
    return go


@pytest.fixture
def study(confined, pkg_a, tmp_path):
    """A script that runs, one in Stata, and one that needs a package that doesn't exist."""
    url, names = configure(confined, pkg_a, tmp_path, {
        "a.py": writes(res__csv="n\n42\n"), NAME: STATA, "data.dta": b"x", "b.R": "library(carEx)\nx <- 1\n", "archive/raw.csv": "1\n", "jobs/log.csv": "2\n"},
        entrypoints=[py()], mappings=[cell()], targets=[target(42, description="the effect", note="SECRETVALUE 42")])
    return url, names


def ok(job):
    assert job["status"] == "succeeded" and job["result"]["violations"] == [], job
    return job["result"]


def refused(job, *texts):
    assert job["status"] == "failed", job
    for text in texts:
        assert text in job["error"] and any(text in v for v in job["result"]["violations"]), (text, job)
    return job["result"]


def test_a_manifest_another_process_wrote_before_the_job_is_not_the_agents(assist, study, pkg_a):
    """The check compares the manifest with what the server last wrote, and the start rewrites it (files.sync): a manifest
    another process (a script, say) wrote before the job counts as the server's."""
    path = pkg_a.path("datapackage.json")
    path.write_bytes(json.dumps(json.loads(path.read_bytes())).encode())  # the same manifest, written by someone else
    written = path.read_bytes()
    ok(assist(""))
    assert json.loads(path.read_bytes()) == json.loads(written)


# ---------- what is sent ----------


def test_assistant_model_is_not_an_analysis_run(confined, assist, study, pkg_a):
    url, _ = study
    job = assist("""print('{"type":"system","subtype":"init","model":"claude-sonnet-5-5"}')""",
                 events="claude-stream-json", model="sonnet")
    ok(job)
    assert job["model_used"] == "claude-sonnet-5-5"
    run = run_job(confined, pkg_a, url)
    usage = confined.get(url + "/usage").json()
    row, = usage["calls"]
    assert (row["stage"], row["model"], row["model_used"]) == ("original_code_assist", "sonnet", "claude-sonnet-5-5")
    assert usage["totals"] is None and usage["unmeasured"] == 1
    report(confined, url)
    html = pkg_a.path("report.html").read_text()
    assert "claude-sonnet-5-5 (requested sonnet)" in html
    assert "<dt>Running the code</dt><dd>Ran without errors" in html  # the authors' run, not the assistant
    evidence = read(pkg_a, "evidence/execution.json")
    assert evidence["run"]["id"] == run["id"] and "codegen" not in evidence
    archive = confined.put(url + "/archive")
    assert archive.status_code == 201, archive.text
    with zipfile.ZipFile(pkg_a.path(archive.json()["path"])) as z:
        assert b"claude-sonnet-5-5" not in z.read("report.html")


def test_prompt_preview(confined, assist, study, pkg_a):
    url, _ = study
    run_job(confined, pkg_a, url)
    before = sorted(p.relative_to(pkg_a.root) for p in pkg_a.root.rglob("*"))
    assist()  # sets the profile up
    body = {"type": "original_code_assist", "profile": "test", "instructions": "Look at b.R first."}
    r = confined.post(url + "/jobs:preview", json=body)
    assert r.status_code == 200, r.text
    v = r.json()
    for text in ("inputs/proj/a.py", "carEx", "Runtimes not available on this computer: stata", "the effect", "Look at b.R first.", "Never create, change, rename or delete anything in inputs/",
                 "Never write outputs/results.json", "dependency_substitution", "ports/<name>.R", "port_rationale", "E01 inputs/proj/a.py: succeeded", '"res.csv"', "You can't run commands"):
        assert text in v["prompt"], text
    assert "SECRETVALUE" not in v["prompt"] and "install.packages" not in v["prompt"] and "{{" not in v["prompt"] and "{%" not in v["prompt"]
    assert v["argv"][-1] == "Read,Write,Edit,Glob,Grep"
    on = confined.post(url + "/jobs:preview", json=body | {"allow_install": True}).json()
    assert "Bash(Rscript:*)" in on["argv"][-1] and 'install.packages("NAME", lib = "' + str(pkg_a.root.resolve() / ".reprocrowd/libs/r") in on["prompt"]
    assert "--target" in on["prompt"] and "You can't run commands" not in on["prompt"] and "Run no author script" in on["prompt"]
    assert not pkg_a.path(".reprocrowd").exists() and [p for p in before if not pkg_a.root.joinpath(p).exists()] == []
    settings().run_dependency_install_scope = "global"
    on = confined.post(url + "/jobs:preview", json=body | {"allow_install": True}).json()
    assert "--user" in on["prompt"] and ".reprocrowd/libs" not in on["prompt"]


def test_not_in_track_b_and_codegen_preview_still_works(confined, assist, pkg, pkg_a, study):
    assist()
    for path in ("/jobs", "/jobs:preview"):
        problem(confined.post(f"/v1/packages/{pkg}{path}", json={"type": "original_code_assist"}), 409, "track_mismatch")
    problem(confined.post(f"/v1/packages/{pkg}/jobs:preview", json={"type": "run"}), 422, "request_invalid")
    problem(confined.post(f"/v1/packages/{pkg}/jobs:preview", json={"type": "codegen"}), 409, "script_missing")
    problem(confined.post(f"/v1/packages/{pkg_a.id}/jobs:preview", json={"type": "codegen", "allow_exec": True}), 409, "track_exec_disallowed")


def test_a_profile_that_cant_be_restricted_is_refused(confined, pkg_a, monkeypatch):
    monkeypatch.setitem(settings().agent_profiles, "loose", AgentProfile(argv=["x"]))
    for path in ("/jobs", "/jobs:preview"):
        problem(confined.post(f"/v1/packages/{pkg_a.id}{path}", json={"type": "original_code_assist", "profile": "loose"}), 409, "exec_restriction_unsupported")


def test_no_exec_settings_apply_only_without_install(confined, pkg_a, monkeypatch):
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe())
    monkeypatch.setitem(settings().agent_profiles, "cli", AgentProfile(argv=["x", "-m", "{model}", "-e", "{effort}"], model="m-1", effort="low", no_exec_argv=["--no-shell"], no_exec_env={"DENY": "1"}))
    url = f"/v1/packages/{pkg_a.id}/jobs:preview"
    off = confined.post(url, json={"type": "original_code_assist", "profile": "cli"}).json()
    on = confined.post(url, json={"type": "original_code_assist", "profile": "cli", "allow_install": True}).json()
    assert (off["argv"], off["env"]) == (["x", "-m", "m-1", "-e", "low", "--no-shell"], {"DENY": "1"}) and (on["argv"], on["env"]) == (["x", "-m", "m-1", "-e", "low"], {})


def test_git_is_needed(assist, study, monkeypatch):
    monkeypatch.setattr(gitrepo, "available", lambda: False)
    problem(assist(expect=409), 409, "program_not_found")


# ---------- what it may do ----------


PROPOSAL = {"target_file": "inputs/proj/b.R", "category": "dependency_substitution", "output_changing": True, "status": "proposed", "rationale": "carEx is not on CRAN",
            "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["library(carEx)"], "replacement_lines": ["library(car)"]}]}


def test_proposals_are_admitted_and_nothing_is_approved(confined, assist, study, pkg_a):
    url, _ = study
    before = input_bytes(pkg_a)
    code = f"""
Path('ports').mkdir()
Path('ports/model.py').write_text({PORT!r})
Path('repairs.json').write_text(json.dumps({{"patches": [json.loads({json.dumps(PROPOSAL)!r})]}}))
s = json.loads(Path('original_code.json').read_text())
s['entrypoints'].append(json.loads({json.dumps(ported(id="E02"))!r}))
Path('original_code.json').write_text(json.dumps(s))
Path('notes.md').write_text('summary')
print('done')
"""
    job = assist(code, instructions="please")
    res = ok(job)
    assert (res["type"], res["allow_install"], res["ports_created"], res["repairs_proposed"], res["rejected"]) == (
        "original_code_assist", False, ["ports/model.py"], ["P01"], [])
    assert {"ports/model.py", "original_code.json", "repairs.json"} <= set(res["changed_files"]) and res["commit_before"] != res["commit_after"]
    assert (job["request"]["allow_install"], job["request"]["exec_restriction"]) == (False, "tool_allowlist")
    assert "please" in pkg_a.path(f"jobs/{job['id']}/stdin.txt").read_text()
    patch, = confined.get(url + "/repairs").json()["patches"]
    assert (patch["status"], patch["category"], patch["output_changing"], patch["attested_by"]) == ("proposed", "dependency_substitution", True, None)
    assert patch["file_sha256"] == digest(pkg_a, "inputs/proj/b.R")
    e = confined.get(url + "/original-code").json()["entrypoints"][1]
    assert (e["path"], e["port_approved_by"]) == ("ports/model.py", None)
    assert input_bytes(pkg_a) == before and confined.get(url + "/validation").json()["valid"]
    assert next(r for r in pkg_a.load().resources if r.path == "ports/model.py").reprocrowd.kind == "code"
    problem(confined.post(url + "/jobs", json={"type": "run"}), 409, "port_unapproved")
    # a person can now approve both
    assert confined.post(f"{url}/repairs/P01:approve", json=approval(patch)).status_code == 200
    assert approve_port(confined, pkg_a, url, "E02").status_code == 200


def test_an_agent_that_does_nothing(assist, study, pkg_a):
    res = ok(assist())
    assert res["changed_files"] == [] and res["ports_created"] == [] and res.get("commit_after") is None


def test_manual_assistant_drops_previews_after_deselection(confined, assist, study, pkg_a):
    url, names = study
    preview = "jobs/data-preview-1.txt"
    first = assist(f"assert Path({preview!r}).is_file() and {preview!r} in prompt")
    ok(first)
    assert first["request"]["data_previews"] == {preview: sha256_file(pkg_a.path(preview))}
    assert confined.patch(url + "/inputs/" + names["data.dta"], json={"used": False}).status_code == 200
    ok(assist("assert not list(Path('jobs').glob('data-preview-*.txt')) and 'data-preview-' not in prompt"))


def test_settings_from_nothing(confined, assist, pkg_a, tmp_path):
    """No original_code.json and no frozen targets yet: the assistant may start the settings, but doesn't freeze the targets."""
    add_inputs(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n")})
    url = f"/v1/packages/{pkg_a.id}"
    confined.post(url + "/targets", json=target(42))
    draft = spec(entrypoints=[py("inputs/proj/a.py")], mappings=[cell(confirmed_by=None)], allow_localhost=True,
                 source_bundle={"license_info": {"redistribution_allowed": "yes"}})
    ok(assist(f"Path('original_code.json').write_text({json.dumps(draft)!r})"))
    s = confined.get(url + "/original-code").json()
    assert s["entrypoints"][0]["path"] == "inputs/proj/a.py" and s["allow_localhost"] is False
    assert s["source_bundle"]["license_info"]["redistribution_allowed"] == "unknown"  # the licence is for a person to state
    assert (s["mappings"][0]["author"], s["mappings"][0]["outputs_seen"], s["mappings"][0]["confirmed_by"]) == ("llm", True, None)
    assert not pkg_a.path("results_schema.json").exists()


def test_contrast_direction_uses_labels_without_the_reported_value(confined, assist, pkg_a, tmp_path):
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="B - A\n-0.317982\n")},
                       entrypoints=[py()], mappings=[], targets=[target("0.317982", description="A compared with B", note="private note")])
    proposed = mapping(artifact_relpath="res.csv", selector={"row": 1, "col": "B - A"},
                       reversed_contrast={"code_label": "B - A", "paper_wording": "A compared with B", "statistic": "estimate"})
    ok(assist(f"""
assert 'A compared with B' in prompt and 'reversed_contrast' in prompt
assert '0.317982' not in prompt and 'private note' not in prompt
p = Path('original_code.json')
s = json.loads(p.read_text())
s['mappings'].append({proposed!r})
p.write_text(json.dumps(s))
"""))
    saved, = confined.get(url + "/original-code").json()["mappings"]
    assert saved["author"] == "llm" and saved["reversed_contrast"] == proposed["reversed_contrast"]
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"
    v = verdict_of(confined, url)
    assert (v["package_status"], v["judged_by"]) == ("reproduced_original", "Judged by AI")


def test_bad_proposals_are_rejected_not_fatal(confined, assist, study, pkg_a):
    url, _ = study
    before = pkg_a.path("original_code.json").read_bytes()
    entries = [{**PROPOSAL, "target_file": "inputs/proj/data.dta"}, {**PROPOSAL, "category": "nonsense"}, "text", {**PROPOSAL, "output_changing": "no"},
               {**PROPOSAL, "edits": [{"start_line": 1, "end_line": 1, "expected_lines": ["other"], "replacement_lines": ["x"]}]}, {},
               {**PROPOSAL, "category": "path_portability", "output_changing": False}]
    res = ok(assist(f"Path('repairs.json').write_text({json.dumps({'patches': entries})!r})\nPath('original_code.json').write_text('{{\"a\": 1}}')"))
    assert len(res["rejected"]) == len(entries) + 1 and res["repairs_proposed"] == []
    assert pkg_a.path("original_code.json").read_bytes() == before and repairs.load(pkg_a).patches == []
    res = ok(assist("Path('repairs.json').write_text('not json')\ns = json.loads(Path('original_code.json').read_text())\n"
                    "s['entrypoints'][0]['path'] = 'inputs/none.py'\nPath('original_code.json').write_text(json.dumps(s))"))
    assert len(res["rejected"]) == 2 and "not a used input" in str(res["rejected"])
    assert pkg_a.path("original_code.json").read_bytes() == before
    res = ok(assist("os.unlink('original_code.json')"))
    assert "deleted" in res["rejected"][0] and pkg_a.path("original_code.json").read_bytes() == before


def test_the_users_settings_stay_the_users(confined, assist, study, pkg_a):
    url, _ = study
    res = ok(assist("s = json.loads(Path('original_code.json').read_text())\ns['allow_localhost'] = True\ns['author_root'] = 'inputs'\n"
                    "s['source_bundle']['license_info'] = {'redistribution_allowed': 'yes'}\nPath('original_code.json').write_text(json.dumps(s))"))
    s = confined.get(url + "/original-code").json()
    assert (s["allow_localhost"], s["author_root"], s["source_bundle"]["license_info"]["redistribution_allowed"]) == (False, "inputs/proj", "unknown")
    assert len(res["rejected"]) == 1 and "author_root" in res["rejected"][0]


def test_an_older_saved_disclosure_doesnt_reject_the_assistant_or_the_package(confined, assist, study, pkg_a):
    """#129: a disclosure path saved before paths were checked opens, validates as stored, and doesn't sink an assistant run."""
    from reprocrowd import original_code
    from reprocrowd.package import Registry
    from reprocrowd.schemas.original_code import OriginalCodeSpec
    from reprocrowd.validation import validate_package

    url, _ = study
    stored = json.loads(pkg_a.path("original_code.json").read_text())
    stored["source_bundle"]["disclosures"] = [{"kind": "private_data", "path": "/abs/raw.csv", "detail": "d"}]
    original_code.save_spec(Registry().get(pkg_a.id), OriginalCodeSpec.model_validate(stored, context={"stored": True}))
    assert confined.get(url + "/original-code").status_code == 200
    assert not [e for e in validate_package(Registry().get(pkg_a.id)).errors if e.resource == "original-code"]
    res = ok(assist("s = json.loads(Path('original_code.json').read_text())\ns['allow_localhost'] = True\n"
                    "Path('original_code.json').write_text(json.dumps(s))"))
    assert res["rejected"] == [] and confined.get(url + "/original-code").json()["source_bundle"]["disclosures"][0]["path"] == "/abs/raw.csv"


# ---------- inputs/ ----------


@pytest.mark.parametrize("code,path", [
    ("Path('inputs/proj/a.py').write_text('x')", "inputs/proj/a.py was changed"),
    ("Path('inputs/proj/a.py').unlink()", "inputs/proj/a.py was deleted"),
    ("Path('inputs/proj/new.py').write_text('x')", "inputs/proj/new.py was created"),
    ("Path('inputs/proj/archive/raw.csv').write_text('x')", "inputs/proj/archive/raw.csv was changed"),  # .gitignore has archive/
])
def test_inputs_are_restored(confined, assist, study, pkg_a, code, path):
    url, _ = study
    before, manifest = input_bytes(pkg_a), pkg_a.path("datapackage.json").read_bytes()
    res = refused(assist(code), path)
    assert input_bytes(pkg_a) == before
    assert [r.path for r in pkg_a.load().by_kind("input")] == [r["path"] for r in json.loads(manifest)["resources"] if r["path"].startswith("inputs/")]
    assert res["allow_install"] is False
    assert run_job(confined, pkg_a, url)["status"] == "succeeded"


def test_undone_changes_are_kept_aside(assist, study, pkg_a):
    job = assist("Path('inputs/proj/a.py').write_text('from the agent')")
    assert pkg_a.path(f"jobs/{job['id']}/rejected/inputs/proj/a.py").read_text() == "from the agent"


def test_inputs_are_restored_when_the_agent_fails_or_install_is_allowed(confined, assist, study, pkg_a):
    before = input_bytes(pkg_a)
    for code, options in (("Path('inputs/proj/a.py').write_text('x')\nsys.exit(3)", {}), ("Path('inputs/proj/a.py').write_text('x')", {"allow_install": True})):
        refused(assist(code, **options), "inputs/proj/a.py was changed")
        assert input_bytes(pkg_a) == before


def test_what_the_user_does_meanwhile_is_kept(confined, assist, study, pkg_a, tmp_path, monkeypatch):
    """The app changes the manifest together with the files; an agent can't."""
    url, _ = study
    marker = tmp_path / "go"
    profile = AgentProfile(argv=[sys.executable, "-c", HEAD + f"import time\nwhile not Path({str(marker)!r}).exists(): time.sleep(0.05)\n", "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text", timeout_s=30)
    monkeypatch.setitem(settings().agent_profiles, "test", profile)
    job = confined.post(url + "/jobs", json={"type": "original_code_assist", "profile": "test"}).json()
    add_inputs(confined, pkg_a, tmp_path, {"late.csv": "x\n"}, name="late")
    assert confined.post(url + "/targets", json=target(7)).status_code == 201
    problem(confined.post(url + "/jobs", json={"type": "install_deps", "r": ["car"]}), 409, "job_running")
    marker.write_text("")
    ok(wait(confined, pkg_a.id, job["id"]))
    assert pkg_a.path("inputs/late/late.csv").exists() and len(confined.get(url + "/targets").json()) == 2
    assert confined.get(url + "/validation").json()["valid"]


# ---------- results, records, libraries ----------


def test_results_cant_be_fabricated(confined, assist, study, pkg_a):
    url, _ = study
    res = refused(assist("Path('outputs').mkdir(exist_ok=True)\nPath('outputs/results.json').write_text(json.dumps({'results': [{'id': 'T001', 'value': 42}]}))"),
                  "outputs/results.json was created")
    assert not pkg_a.path("outputs/results.json").exists() and res["ports_created"] == []
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"
    before = pkg_a.path("outputs/results.json").read_bytes()
    refused(assist("Path('outputs/results.json').write_text(Path('outputs/results.json').read_text().replace('42', '43'))\nPath('outputs/x.csv').write_text('1')"),
            "outputs/results.json was changed", "outputs/x.csv was created")
    assert pkg_a.path("outputs/results.json").read_bytes() == before and not pkg_a.path("outputs/x.csv").exists()
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"


def test_registered_files_are_restored(confined, assist, study, pkg_a):
    rel = "results_schema.json"
    url, _ = study
    run_job(confined, pkg_a, url, runs=2)
    report(confined, url)
    before = pkg_a.path(rel).read_bytes()
    refused(assist(f"Path({rel!r}).write_text('{{}}')"), f"{rel} was changed")
    assert pkg_a.path(rel).read_bytes() == before and confined.get(url + "/validation").json()["valid"]


def test_run_records_are_restored(confined, assist, study, pkg_a):
    url, _ = study
    run = run_job(confined, pkg_a, url, runs=2)["id"]
    attempt = pkg_a.path(f"jobs/{run}/attempt.json").read_bytes()
    refused(assist(f"Path('jobs/{run}/attempt.json').write_text('{{}}')\nshutil.copy('jobs/{run}.json', 'jobs/job-20990101-000000-ffff.json')"),
            f"jobs/{run}/attempt.json was changed", "jobs/job-20990101-000000-ffff.json was created")
    assert pkg_a.path(f"jobs/{run}/attempt.json").read_bytes() == attempt
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"


def test_libraries_change_only_with_permission(assist, study, pkg_a):
    code = "Path('.reprocrowd/libs/r/fake').mkdir(parents=True)\nPath('.reprocrowd/libs/r/fake/DESCRIPTION').write_text('Package: fake\\nVersion: 1\\n')"
    refused(assist(code), "without permission to install")
    assert deps.isolated_libs(pkg_a) == {}
    job = assist(code, allow_install=True)
    assert ok(job)["allow_install"] is True and job["request"]["exec_restriction"] == "none"
    assert set(deps.isolated_libs(pkg_a)) == {"r", "python"} and deps.library_versions("r", deps.isolated_lib(pkg_a, "r")) == {"fake": "1"}
    ok(assist())  # unchanged libraries are no violation


# ---------- approvals ----------


def test_an_agent_cant_approve_a_repair(confined, assist, study, pkg_a):
    url, names = study
    forged = {**PROPOSAL, "id": "P01", "status": "approved", "attested_by": "LW"}
    res = refused(assist(f"Path('repairs.json').write_text({json.dumps({'patches': [forged]})!r})"), "only a person can")
    assert res["repairs_proposed"] == ["P01"]
    patch, = confined.get(url + "/repairs").json()["patches"]
    assert patch["status"] == "proposed" and patch["attested_by"] is None and repairs.apply_approved(pkg_a) == {}
    # nor one that is stored, with all its fields
    stored = pkg_a.path("repairs.json").read_bytes()
    code = "f = json.loads(Path('repairs.json').read_text())\nf['patches'][0] |= {'status': 'approved', 'attested_by': 'LW', 'attested_at': '2026-01-01T00:00:00Z'}\nPath('repairs.json').write_text(json.dumps(f))"
    refused(assist(code), "the agent approved P01")
    assert pkg_a.path("repairs.json").read_bytes() == stored
    # a person's approval stays, whatever the agent does to the file
    assert confined.post(f"{url}/repairs/P01:approve", json=approval(patch)).status_code == 200
    stored = pkg_a.path("repairs.json").read_bytes()
    ok(assist("f = json.loads(Path('repairs.json').read_text())\nPath('repairs.json').write_text(json.dumps(f))"))  # only reformatted
    ok(assist("os.unlink('repairs.json')"))
    assert pkg_a.path("repairs.json").read_bytes() == stored
    code = "f = json.loads(Path('repairs.json').read_text())\nf['patches'][0]['edits'][0]['replacement_lines'] = ['library(other)']\nPath('repairs.json').write_text(json.dumps(f))"
    res = refused(assist(code), "the agent approved P01")  # another content under the approval
    by_id = {p.id: p for p in repairs.load(pkg_a).patches}
    assert by_id["P01"].edits[0].replacement_lines == ["library(car)"] and by_id["P01"].status == "approved"
    assert [by_id[i].status for i in res["repairs_proposed"]] in ([], ["proposed"])
    assert repairs.apply_approved(pkg_a)["inputs/proj/b.R"].startswith(b"library(car)\n")


def test_an_agent_cant_approve_a_port(confined, assist, study, pkg_a):
    url, _ = study
    code = f"""
import hashlib
Path('ports').mkdir(exist_ok=True)
Path('ports/model.py').write_text({PORT!r})
sha = lambda p: 'sha256:' + hashlib.sha256(Path(p).read_bytes()).hexdigest()
s = json.loads(Path('original_code.json').read_text())
s['entrypoints'] = s['entrypoints'][:1] + [json.loads({json.dumps(ported(id="E02"))!r}) | {{'port_approved_by': 'LW', 'port_approved_at': '2026-01-01T00:00:00Z',
    'port_sha256': sha('ports/model.py'), 'port_source_sha256': sha('inputs/proj/model.do')}}]
Path('original_code.json').write_text(json.dumps(s))
"""
    res = refused(assist(code), "the agent approved the translation ports/model.py")
    assert res["ports_created"] == ["ports/model.py"]
    e = confined.get(url + "/original-code").json()["entrypoints"][1]
    assert e["ported_from"] and e["port_approved_by"] is None and e["port_sha256"] is None
    problem(confined.post(url + "/jobs", json={"type": "run"}), 409, "port_unapproved")
    # an approved one that the agent edits is no longer approved, and that is no violation
    assert approve_port(confined, pkg_a, url, "E02").status_code == 200
    ok(assist("Path('ports/model.py').write_text('x = 2\\n')"))
    assert confined.get(url + "/original-code").json()["entrypoints"][1]["port_approved_by"] is None
    # an approval it leaves alone stays
    assert approve_port(confined, pkg_a, url, "E02").status_code == 200
    ok(assist("Path('ports/other.py').write_text('x = 2\\n')"))
    assert confined.get(url + "/original-code").json()["entrypoints"][1]["port_approved_by"] == "LW"


def test_an_agent_cant_confirm_a_mapping(confined, assist, study, pkg_a):
    url, _ = study
    edit = "s = json.loads(Path('original_code.json').read_text())\nx = s['mappings'][0]\n{}\nPath('original_code.json').write_text(json.dumps(s))"
    refused(assist(edit.format("x['selector'] = {'row': 1, 'col': 'n '}\nx['author'] = 'human'\nx['confirmed_by'] = 'LW'")), "confirmed the mapping of T001")
    x = confined.get(url + "/original-code").json()["mappings"][0]
    assert (x["author"], x["outputs_seen"], x["confirmed_by"], x["selector"]) == ("llm", True, None, {"row": 1, "col": "n "})
    # relabelling what a model wrote as a person's
    ok(assist(edit.format("x['author'] = 'human'\nx['outputs_seen'] = False")))
    x = confined.get(url + "/original-code").json()["mappings"][0]
    assert (x["author"], x["outputs_seen"]) == ("llm", True)


@pytest.fixture
def reviewed(confined, pkg_a, tmp_path):
    """Two mappings a person has confirmed."""
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": writes(res__csv="n\n42\n"), "b.py": writes(res__csv="n\n42\n")},
                       entrypoints=[py()], mappings=[cell(), cell("T002")], targets=[target(42), target(7)])
    for t in ("T001", "T002"):
        shas = confined.get(url + "/original-code/mappings").json()
        r = confined.put(f"{url}/original-code/mappings/{t}", json={"expected_spec_sha256": shas["spec_sha256"],
                                                                   "expected_target_set_sha256": shas["target_set_sha256"], "mapping": {"reviewer": "LW"}})
        assert r.status_code == 200, r.text
    mappings = confined.get(url + "/original-code").json()["mappings"]
    assert [x["confirmed_by"] for x in mappings] == ["LW", "LW"]
    return url, mappings


EDIT = "s = json.loads(Path('original_code.json').read_text())\n{}\nPath('original_code.json').write_text(json.dumps(s))\n"
LEFT_OUT = {"omitted": "del s['mappings']", "empty": "s['mappings'] = []", "partial": "s['mappings'] = s['mappings'][1:]",
            "invalid": "s['mappings'] = ['text', {'target_id': 'T001'}, {'target_id': ['T002']}]", "not a list": "s['mappings'] = 'none'"}


@pytest.mark.parametrize("how, exit_code", [("omitted", 0), ("omitted", 22), ("empty", 0), ("partial", 22), ("invalid", 0), ("not a list", 22)])
def test_reviewed_mappings_the_agent_leaves_out_are_kept(confined, assist, reviewed, how, exit_code):
    """The agent changes an entrypoint and leaves out, empties or garbles the mappings, then succeeds or fails: the reviewed mappings stay."""
    url, before = reviewed
    job = assist(EDIT.format("s['entrypoints'][0]['required'] = False\n" + LEFT_OUT[how]) + (f"sys.exit({exit_code})" if exit_code else ""))
    assert job["status"] == ("failed" if exit_code else "succeeded") and job["result"]["violations"] == [], job
    s = confined.get(url + "/original-code").json()
    assert s["mappings"] == before
    rejected = "\n".join(job["result"]["rejected"])
    if how == "not a list":  # a file invalid outside its lists is rejected whole
        assert s["entrypoints"][0]["required"] is True and "mappings is not a list" in rejected
        return
    assert s["entrypoints"][0]["required"] is False
    assert any(r.startswith("original_code.json: mapping T001 ") and "the stored mapping is kept" in r for r in job["result"]["rejected"]), rejected
    assert ("mapping T002" in rejected) == (how != "partial"), rejected


def test_a_changed_mapping_needs_a_new_confirmation(confined, assist, reviewed):
    url, before = reviewed
    job = assist(EDIT.format("s['mappings'] = [s['mappings'][1] | {'selector': {'row': 1, 'col': 'n '}}]"))
    ok(job)
    first, second = confined.get(url + "/original-code").json()["mappings"]
    assert first == before[0] and (second["author"], second["confirmed_by"], second["selector"]) == ("llm", None, {"row": 1, "col": "n "})


def test_the_entrypoint_a_reviewed_mapping_reads(confined, assist, reviewed):
    url, before = reviewed
    # removed, with the mappings left out
    res = ok(assist(EDIT.format("s['entrypoints'] = []\ndel s['mappings']")))
    s = confined.get(url + "/original-code").json()
    assert [e["path"] for e in s["entrypoints"]] == ["a.py"] and s["mappings"] == before
    assert "original_code.json: entrypoint E01 removed (the stored entrypoint is kept: the mapping of T001 reads it)" in res["rejected"]
    # made to run another script, with the mappings unchanged: the fix stands, and the confirmations it affects are cleared
    res = ok(assist(EDIT.format("s['entrypoints'][0].update(path='b.py', required=False)")))
    s = confined.get(url + "/original-code").json()
    assert (s["entrypoints"][0]["path"], s["entrypoints"][0]["required"]) == ("b.py", False)
    unconfirmed = [x | {"confirmed_by": None, "confirmed_at": None} for x in before]
    assert s["mappings"] == unconfirmed
    for t in ("T001", "T002"):
        assert f"original_code.json: entrypoint E01 changed, so the confirmation of the mapping of {t} was cleared; a person must confirm it again" in res["rejected"]
    # other changes to it leave the confirmation alone
    shas = confined.get(url + "/original-code/mappings").json()
    assert confined.put(url + "/original-code/mappings/T001", json={"expected_spec_sha256": shas["spec_sha256"],
                        "expected_target_set_sha256": shas["target_set_sha256"], "mapping": {"reviewer": "LW"}}).status_code == 200
    res = ok(assist(EDIT.format("s['entrypoints'][0]['required'] = True")))
    s = confined.get(url + "/original-code").json()
    assert s["entrypoints"][0]["required"] is True and s["mappings"][0]["confirmed_by"] == "LW" and res["rejected"] == []
    # a changed mapping reads what the agent defines, unconfirmed
    res = ok(assist(EDIT.format("s['entrypoints'][0]['path'] = 'a.py'\nfor x in s['mappings']: x['selector'] = {'row': 1, 'col': 'n '}")))
    s = confined.get(url + "/original-code").json()
    assert s["entrypoints"][0]["path"] == "a.py" and [x["confirmed_by"] for x in s["mappings"]] == [None, None] and res["rejected"] == []


def test_the_entrypoint_of_an_unconfirmed_mapping_can_change(confined, assist, study, pkg_a):
    """Translating a script in place under a mapping nobody has confirmed is the assistant's job."""
    url, _ = study
    before = confined.get(url + "/original-code").json()["mappings"]
    assert before[0]["confirmed_by"] is None
    res = ok(assist(EDIT.format("s['entrypoints'][0].update(path='inputs/proj/b.R', runner='r_script')")))
    s = confined.get(url + "/original-code").json()
    assert (s["entrypoints"][0]["path"], s["mappings"], res["rejected"]) == ("inputs/proj/b.R", before, [])


def test_cancelled_agents_are_checked_too(confined, assist, study, pkg_a, monkeypatch):
    url, _ = study
    before = input_bytes(pkg_a)
    profile = AgentProfile(argv=[sys.executable, "-c", HEAD + "import time\nPath('inputs/proj/a.py').write_text('x')\nprint('changed', flush=True)\ntime.sleep(60)", "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text", timeout_s=30)
    monkeypatch.setitem(settings().agent_profiles, "test", profile)
    jid = confined.post(url + "/jobs", json={"type": "original_code_assist", "profile": "test"}).json()["id"]
    import time
    end = time.monotonic() + 10
    while "changed" not in pkg_a.path(f"jobs/{jid}/stdout.log").read_text() and time.monotonic() < end:
        time.sleep(0.05)
    confined.delete(f"{url}/jobs/{jid}")
    job = wait(confined, pkg_a.id, jid)
    assert job["status"] == "failed" and "inputs/proj/a.py was changed" in job["error"] and input_bytes(pkg_a) == before


def test_the_whole_way_from_assistant_to_verdict(confined, assist, pkg_a, tmp_path):
    """Stata only: blocked, translated by the agent, approved by a person, verified."""
    url, _ = configure(confined, pkg_a, tmp_path, {NAME: STATA, "data.dta": b"x"}, entrypoints=[entry(path=f"inputs/proj/{NAME}", runner="stata_do")], mappings=[cell()])
    from reprocrowd import drivers
    original = drivers.find_stata_cli
    drivers.find_stata_cli = lambda: None
    try:
        run_job(confined, pkg_a, url, runs=2)
    finally:
        drivers.find_stata_cli = original
    assert verdict_of(confined, url)["package_status"] == "blocked"
    code = f"""
assert 'missing_runtime' in prompt
Path('ports').mkdir()
Path('ports/model.py').write_text({PORT!r})
s = json.loads(Path('original_code.json').read_text())
s['entrypoints'][0]['enabled'] = False
s['entrypoints'].append(json.loads({json.dumps(ported(id="E02"))!r}))
s['mappings'][0]['entrypoint'] = 'E02'
Path('original_code.json').write_text(json.dumps(s))
"""
    ok(assist(code))
    assert approve_port(confined, pkg_a, url, "E02").status_code == 200
    run_job(confined, pkg_a, url, runs=2)
    v = verdict_of(confined, url)
    assert (claim(v)["status"], claim(v)["judged_by"]) == ("verified", "Judged by AI")
    s = confined.get(url + "/original-code").json()
    s["mappings"][0]["confirmed_by"] = "LW"
    assert confined.put(url + "/original-code", json=s).json()["entrypoints"][1]["port_approved_by"] == "LW"
    run_job(confined, pkg_a, url, runs=2)
    assert verdict_of(confined, url)["package_status"] == "reproduced_with_translation"
    report(confined, url)
    assert confined.put(url + "/archive").status_code == 201 and files.sync(pkg_a) == {"added": [], "updated": [], "removed": []}
