"""Offline computational workflow with a scripted editing agent and real analysis drivers."""
import pytest

from reprocrowd import discovery, drivers, original_code, repairs, sandbox
from reprocrowd.errors import ApiError
from reprocrowd.package import Registry
from test_automation import client, job_types, new_package, post, settle
from test_original_code_run import require_r
from test_original_code_stage1 import add_inputs, target


def package(client, tmp_path, tree, *, paper=False):
    url = new_package(client, tmp_path, track="original_code", data=False, paper=paper)
    pkg = Registry().get("pkg")
    add_inputs(client, pkg, tmp_path, tree)
    if not paper:
        assert client.post(url + "/targets", json=target("987.654", note="SECRET_NOTE")).status_code == 201
    return url, pkg


def complete(client, url, pkg, matched=1, **options):
    post(client, url, action="start", allow_execution=True, **options)
    state = settle(client, url, timeout=120)
    assert state["status"] == "completed", (state, [pkg.path(j["stderr"]).read_text()[-500:] for j in client.get(url + "/jobs").json()])
    assert state["outcome"]["matched"] == matched, (state, client.get(url + "/jobs").json())
    assert pkg.path("comparison.json").exists() and pkg.path("report.html").exists()
    assert all(not x.confirmed_by for x in original_code.get_spec(pkg).mappings)
    return client.get(url + "/jobs").json()


def test_from_paper_repairs_nested_folder_then_fixes_failed_regex(client, tmp_path):
    require_r()
    source = """d <- read.csv('../data.csv')
write.csv(d, '../plots/table.csv', row.names=FALSE)
cat(sprintf('Mean: %.1f\\n', d$M[1]))
cat(sprintf('Difference: %.2f\\n', d$M[1] - d$M[2]))
"""
    url, pkg = package(client, tmp_path, {"code/fit.R": source, "data.csv": "Group,M\nA,512.4\nB,498.1\n"}, paper=True)
    jobs = complete(client, url, pkg, matched=3)
    assert [j["type"] for j in jobs] == ["original_code_assist", "run"] * 3
    assert jobs[1]["status"] == "failed"
    assert jobs[-1]["request"]["reextracted_from"] == jobs[3]["id"]
    assert jobs[-1]["result"]["entrypoints"][0]["provenance"] == "technical_adaptation"
    assert repairs.load(pkg).patches[0].working_dir == "code"
    assert pkg.path("inputs/proj/code/fit.R").read_text() == source


def test_maps_after_first_knit(client, tmp_path):
    require_r("rmarkdown", pandoc=True)
    source = "---\ntitle: Synthetic\noutput: html_document\n---\n\n```{r}\nwrite.csv(read.csv('data.csv'), 'result.csv', row.names=FALSE)\n```\n"
    url, pkg = package(client, tmp_path, {"knit.Rmd": source, "data.csv": "x\n987.654\n"})
    jobs = complete(client, url, pkg)
    assert [j["type"] for j in jobs] == ["original_code_assist", "run"] * 2
    assert not jobs[1]["result"]["results_file"]
    assert jobs[-1]["request"]["reextracted_from"] == jobs[1]["id"]


@pytest.mark.parametrize("suffix", ["sps", "do", "sas", "jl", "m"])
def test_translation_and_staged_fallback(client, tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "No sandbox"))
    monkeypatch.setattr(drivers, "find_stata_cli", lambda: None)
    monkeypatch.setattr(discovery, "find_stata", lambda path: None)
    source = {"sps": "DESCRIPTIVES VARIABLES=x.", "do": "summarize x", "sas": "proc means; var x; run;",
              "jl": "mean(x)", "m": "mean(x)"}[suffix]
    url, pkg = package(client, tmp_path, {f"syntax.{suffix}": source, "data.csv": "x\n987.653\n987.655\n"})
    Registry().create(tmp_path / "other", None, track="original_code")
    jobs = complete(client, url, pkg)
    assert [j["request"]["code_context"] for j in jobs] == ["staged", "staged"]
    assert jobs[-1]["result"]["isolation"]["confined"] is False
    saved = pkg.read_json("evidence/execution.json")
    assert saved["run"]["assistants"] == [{"id": jobs[0]["id"], "code_context": "staged"}]
    html = pkg.path("report.html").read_text()
    assert "staged copy" in html and "other files" in html and "Assistant workspace" in html
    assert client.get(url + "/evidence").json()["run"]["code_context"] == "staged"
    assert jobs[-1]["result"]["entrypoints"][0]["provenance"] == "translated"
    assert any("staged" in w for w in client.get(url + "/automation").json()["warnings"])
    assert "AI" in pkg.path("REPRODUCTION-NOTES.txt").read_text() and "unreviewed" in pkg.path("REPRODUCTION-NOTES.txt").read_text()
    diff = pkg.path(f"jobs/{jobs[0]['id']}/applied.diff").read_text()
    assert f"--- inputs/proj/syntax.{suffix}" in diff and "+++ ports/model.py" in diff
    pkg.path("ports/model.py").write_text("print('changed')")
    with pytest.raises(ApiError, match="changed"):
        original_code.require_ports(pkg, original_code.get_spec(pkg))


def test_ai_change_and_rejection_are_recorded(client, tmp_path):
    url, pkg = package(client, tmp_path, {"broken.py": "import csv; row = next(csv.DictReader(open('data.csv')))\nvalue = row['y']\n"
                                        "open('result.csv', 'w').write('n\\n' + value)\n", "data.csv": "x\n987.654\n"})
    jobs = complete(client, url, pkg)
    assert jobs[-1]["result"]["entrypoints"][0]["provenance"] == "approved_change"
    patch, = repairs.load(pkg).patches
    assert "AI" in patch.attested_by and "unreviewed" in patch.attested_by
    assert patch.rationale and patch.edits[0].expected_lines != patch.edits[0].replacement_lines
    diff = pkg.path(f"jobs/{jobs[0]['id']}/applied.diff").read_text()
    assert "-value = row['y']" in diff and "+value = row['x']" in diff
    assert jobs[0]["result"]["rejected"]
    assert "Bad folder" in pkg.path(f"jobs/{jobs[0]['id']}/rejected/repairs.json").read_text()


def test_retry_limit_still_reports_failed_extractions(client, tmp_path):
    url, pkg = package(client, tmp_path, {"changing.py": "print('no table')"})
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed" and pkg.path("report.html").exists()
    assert [kind for kind, _ in job_types(client, url)] == ["original_code_assist", "run"] * 3
    assert state["outcome"]["not_extracted"][0]["target_id"] == "T001"
    assert any("limit" in w for w in state["warnings"])


def test_disagreement_is_not_a_reason_to_revise_an_extraction(client, tmp_path):
    url, pkg = package(client, tmp_path, {"different.py": "open('result.csv', 'w').write('n\\n123.45\\n')"})
    jobs = complete(client, url, pkg, matched=0)
    assert [j["type"] for j in jobs] == ["original_code_assist", "run"]


def test_no_execution_or_installation_without_consent(client, tmp_path):
    url, pkg = package(client, tmp_path, {"syntax.sps": "DESCRIPTIVES VARIABLES=x."})
    post(client, url, action="start")
    state = settle(client, url)
    assert state["problem"]["code"] == "execution_consent_required" and not job_types(client, url)
    assert "allow_execution" not in pkg.path("jobs/automation.json").read_text()


def test_translation_failure_keeps_reason_and_viewer_output_is_not_code(client, tmp_path):
    url, pkg = package(client, tmp_path, {"viewer.spv": "output only"})
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["place"] == "inputs" and not job_types(client, url)
    syntax = tmp_path / "syntax.sps"
    syntax.write_text("untranslatable")
    assert client.post(url + "/inputs", json={"path": str(syntax)}).status_code == 201
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "original_code_blocked" and "macro" in state["problem"]["detail"]
    assert original_code.get_spec(pkg).suggested_blockers[0].code == "unsupported_language"
    assert job_types(client, url) == [("original_code_assist", "succeeded")]


def test_execution_consent_uses_validated_installer_and_keeps_agent_editing_only(client, tmp_path, monkeypatch):
    from reprocrowd import deps
    from test_original_code_stage1 import FakeProbe
    from test_track_a_deps import Installer

    installer = Installer(pypi=["scikit-learn"])
    monkeypatch.setattr(deps, "_run", installer)
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe())
    url, pkg = package(client, tmp_path, {"analysis.py": "if False:\n    import sklearn\n"})
    post(client, url, action="start")
    paused = settle(client, url)
    assert paused["problem"]["data"]["packages"]["python"] == ["scikit-learn"] and not installer.calls
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    assert state["status"] == "completed", state
    jobs = client.get(url + "/jobs").json()
    assert jobs[0]["type"] == "install_deps" and jobs[0]["result"]["installed"]["python"] == {"scikit-learn": "3.0"}
    assert jobs[1]["type"] == "original_code_assist" and jobs[1]["request"]["exec_restriction"] == "tool_allowlist"
    assert [j["type"] for j in jobs[2:]] == ["run", "original_code_assist"]  # no change to the launch basis


@pytest.mark.parametrize("available", [False, True])
def test_consent_covers_translation_dependency(client, tmp_path, monkeypatch, available):
    from pathlib import Path

    from reprocrowd import deps
    from test_track_a_deps import Installer

    installer = Installer(pypi=["rcdemo"] if available else [])

    def offline_install(ctx, argv, cwd, env):
        result = installer(ctx, argv, cwd, env)
        if "install" in argv and not result[0]:
            library = Path(argv[argv.index("--target") + 1])
            (library / "rcdemo.py").write_text("def mean(values): return sum(values) / len(values)\n")
        return result

    monkeypatch.setattr(deps, "_run", offline_install)
    url, pkg = package(client, tmp_path, {"syntax.sps": "* rcdemo.\nDESCRIPTIVES VARIABLES=x.", "data.csv": "x\n987.653\n987.655\n"})
    post(client, url, action="start")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required" and not installer.calls
    post(client, url, action="resume", allow_execution=True)
    state = settle(client, url)
    jobs = client.get(url + "/jobs").json()
    assert state["status"] == "completed", state
    assert all(j["request"]["exec_restriction"] == "tool_allowlist" for j in jobs if j["type"] == "original_code_assist")
    if available:
        assert [j["type"] for j in jobs] == ["original_code_assist", "install_deps", "run"]
        assert state["installed_packages"]["python"] == {"rcdemo": "3.0"}
        assert jobs[1]["result"]["installed"]["python"] == {"rcdemo": "3.0"}
        assert state["outcome"]["matched"] == 1
    else:
        assert [j["type"] for j in jobs] == ["original_code_assist", "install_deps", "run", "original_code_assist"]
        assert any("rcdemo" in warning for warning in state["warnings"])
        assert "could not install rcdemo" in pkg.path(f"jobs/{jobs[-1]['id']}/stdin.txt").read_text()
    assert state["schema_version"] == "10"


def test_stopped_setup_needs_explicit_resume_and_renewed_consent(client, tmp_path):
    url, pkg = package(client, tmp_path, {"unconfigured.sps": "DESCRIPTIVES VARIABLES=x."})
    post(client, url, action="start", allow_execution=True)
    state = settle(client, url)
    assert state["problem"]["code"] == "original_code_blocked"
    assert client.get(url + "/automation").json()["status"] == "paused"
    assert job_types(client, url) == [("original_code_assist", "succeeded")] * 3
    post(client, url, action="resume")
    assert settle(client, url)["problem"]["code"] == "execution_consent_required"
    assert len(job_types(client, url)) == 3
    post(client, url, action="resume", allow_execution=True)
    assert settle(client, url)["problem"]["code"] == "original_code_blocked"
    assert job_types(client, url) == [("original_code_assist", "succeeded")] * 6
