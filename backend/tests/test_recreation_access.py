"""Run real child processes against synthetic, mixed study deposits."""
import json
import os
import subprocess
import sys
import zipfile

import pytest

from reprocrowd import sandbox
from reprocrowd.config import AgentProfile, LlmProfile, settings
from test_api import problem
from test_jobs import ready_package, wait


def deposit(client, pkg, tmp_path):
    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    bundle = tmp_path / "supplement.zip"
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("data.csv", "x\n42\n")
        z.writestr("analysis.R", "original analysis")
    assert client.post(url + "/inputs", json={"path": str(bundle)}).status_code == 201
    for name, role in (("model.PY", "data"), ("private.txt", "code")):
        f = tmp_path / name
        f.write_text("original analysis")
        r = client.post(url + "/inputs", json={"path": str(f), "role": role, "note": "original method"})
        assert r.status_code == 201
    for name in ("renamed.csv", "renamed.xlsx"):
        f = tmp_path / name
        f.write_bytes(bundle.read_bytes())
        assert client.post(url + "/inputs", json={"path": str(f)}).status_code == 201
    other = tmp_path / "author"
    assert client.post("/v1/packages", json={"path": str(other), "track": "original_code"}).status_code == 201
    (other / "inputs").mkdir(exist_ok=True)
    (other / "inputs/author.R").write_text("original analysis")
    (root / "inputs/unregistered.R").write_text("original analysis")
    assert client.put(url + "/script", json={"template": "r"}).status_code == 200
    return root, url


def unconfined(monkeypatch):
    """No OS sandbox (as on Windows): Track B steps run in a staged copy of the project."""
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))


def mode(request, monkeypatch):
    if request == "staged":
        unconfined(monkeypatch)
    elif not sandbox.probe_sandbox().available:
        pytest.skip("mixed-project enforcement requires an OS sandbox")
    return "staged" if request == "staged" else sandbox.probe_sandbox().backend


def staged_dirs():
    import tempfile
    from pathlib import Path

    return sorted(Path(tempfile.gettempdir()).glob("reprocrowd-stage-*"))


def not_the_project(root) -> str:
    """Checks for a staged child: its folder, environment and input name neither the project nor its author code."""
    return f"""
import os, sys
ROOT = {str(root)!r}
assert ROOT not in os.getcwd() and all(ROOT not in v for v in os.environ.values()), "the project's path reached the child"
"""


PROBE = """
from pathlib import Path
assert Path("inputs/supplement/data.csv").read_text().strip().endswith("42")
for name in ["../../author/inputs/author.R", "renamed.csv", "renamed.xlsx", "model.PY", "private.txt", "unregistered.R", "supplement/analysis.R", "supplement.zip"]:
    try:
        (Path.cwd() / "inputs" / name).read_bytes()
    except OSError:
        continue
    raise AssertionError(name)
try:
    Path(".git/HEAD").read_text()
except OSError:
    pass
else:
    raise AssertionError("git history was readable")
"""


@pytest.mark.parametrize("context", ["os", "staged"])
@pytest.mark.parametrize("allow_exec", [False, True])
def test_agent_and_run_cannot_read_author_code(client, pkg, tmp_path, monkeypatch, allow_exec, context):
    root, url = deposit(client, pkg, tmp_path)
    for name in ("AGENT_PROMPT.md", "analysis_plan.json", "analysis.R"):
        text = (root / name).read_text()
        assert "supplement/data.csv" in text
        assert all(word not in text for word in ("renamed.csv", "renamed.xlsx", "model.PY", "private.txt", "original method", "supplement.zip", "supplement/analysis.R"))
    backend = mode(context, monkeypatch)
    script = PROBE + (not_the_project(root) if context == "staged" else "") + """
Path("probe.txt").write_text("done")
"""
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text"))
    response = client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": allow_exec})
    assert response.status_code == 202, response.text
    job = wait(client, pkg, response.json()["id"])
    assert job["status"] == "succeeded", (root / job["stderr"]).read_text()
    assert job["request"]["code_context"] == backend
    assert set(job["request"]["code_files_on_disk"]) >= {"inputs/model.PY", "inputs/private.txt"}
    assert (root / "inputs/private.txt").read_text() == "original analysis"
    assert (root / "probe.txt").read_text() == "done"  # staged: what the agent wrote came back
    assert staged_dirs() == []
    assert client.put(url + "/script", json={"template": "python", "on_modified": "overwrite"}).is_success
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (root / "analysis.py").write_text(PROBE + (not_the_project(root) if context == "staged" else "") + '''
import os
import subprocess
assert "PYTHONPATH" not in os.environ
Path("outputs").mkdir(exist_ok=True)
Path("outputs/results.json").write_text('{"results":[{"id":"T001","value":2.31}]}')
''')
    run = wait(client, pkg, client.post(url + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert run["status"] == "succeeded", (root / run["stdout"]).read_text()
    assert run["result"]["determinism"]["status"] == "identical"
    assert "inputs/model.PY" not in run["result"]["snapshot"]
    assert run["request"]["code_context"] == backend and json.loads((root / "outputs/results.json").read_text())["results"][0]["value"] == 2.31
    assert staged_dirs() == []


@pytest.mark.parametrize("context", ["os", "staged"])
def test_model_call_has_the_same_boundary(client, pkg, tmp_path, monkeypatch, context):
    root, url = deposit(client, pkg, tmp_path)
    mode(context, monkeypatch)
    script = PROBE + (not_the_project(root) if context == "staged" else "") + """\nimport sys
assert 'original method' not in sys.stdin.read()
"""
    action = {"kind": "analysis", "summary": "Estimate", "refs": ["sec2.p1.s1"]}
    answer = {"actions": [
        action | {"key": "hidden", "inputs": ["private.txt"]},
        action | {"key": "accepted", "inputs": ["supplement/data.csv"]},
        action | {"key": "dependent", "depends_on": ["hidden"]},
    ]}
    script += f"print({json.dumps(answer)!r})"
    monkeypatch.setitem(settings().llm_profiles, "probe", LlmProfile(argv=[sys.executable, "-c", script, "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low"))
    r = client.post(url + "/actions/runs", json={"profile": "probe", "extraction": "ex-paper-tei"})
    assert r.is_success, r.text
    assert len(r.json()["entries"]) == 1
    assert [entry["item"]["key"] for entry in r.json()["rejected"]] == ["hidden", "dependent"]
    if context == "staged":
        call = json.loads(next((root / "llm-calls").glob("*/call.json")).read_text())
        assert call["workspace"] == "staged" and staged_dirs() == []


def test_without_a_sandbox_a_mixed_project_runs_staged(client, pkg, tmp_path, monkeypatch):
    """#115/#126: excluded inputs, another project's author code and archived material no longer stop the run: they stay
    out of the staged copy (the probe tests above check what the child can read)."""
    root, url = deposit(client, pkg, tmp_path)
    (root / "archive").mkdir(exist_ok=True)
    (root / "archive/old.zip").write_bytes(b"PK")
    unconfined(monkeypatch)
    r = client.post(url + "/jobs", json={"type": "codegen", "allow_exec": True, "profile": "ok"})
    assert r.status_code == 202, r.text
    assert r.json()["request"]["code_context"] == "staged"
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    assert staged_dirs() == []


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_linked_input_is_never_granted(client, pkg, tmp_path, link):
    root, url = deposit(client, pkg, tmp_path)
    data = root / "inputs/data.csv"
    data.unlink()
    try:
        (os.symlink if link == "symlink" else os.link)(root / "inputs/private.txt", data)
    except OSError as exc:
        pytest.skip(str(exc))
    problem(client.post(url + "/jobs", json={"type": "codegen"}), 409, "package_invalid")


def test_deleted_author_script_in_history_stays_out_of_the_staged_copy(client, pkg, monkeypatch, tmp_path):
    from reprocrowd import gitrepo
    from reprocrowd.package import Registry

    if not gitrepo.available():
        pytest.skip("git required for history test")
    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "r"}).is_success
    source = root / "inputs/removed.R"
    source.write_text("original analysis")
    package = Registry().get(pkg)
    gitrepo.commit(package, "mixed inputs")
    source.unlink()
    gitrepo.commit(package, "remove author script")
    unconfined(monkeypatch)
    script = "from pathlib import Path\nassert not Path('.git').exists() and not Path('inputs/removed.R').exists()\nPath('seen.txt').write_text('ok')\n"
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text"))
    job = wait(client, pkg, client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert job["status"] == "succeeded" and job["request"]["code_context"] == "staged" and (root / "seen.txt").read_text() == "ok"


def test_registered_author_package_no_longer_blocks_an_unconfined_agent(client, pkg, monkeypatch, tmp_path):
    ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "r"}).is_success
    other = client.post("/v1/packages", json={"path": str(tmp_path / "author"), "track": "original_code"}).json()["id"]
    source = tmp_path / "author.R"
    source.write_text("original analysis")
    assert client.post(f"/v1/packages/{other}/inputs", json={"path": str(source)}).is_success
    unconfined(monkeypatch)
    r = client.post(url + "/jobs", json={"type": "codegen", "profile": "ok"})
    assert r.status_code == 202 and r.json()["request"]["code_context"] == "staged", r.text
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job


def test_bundled_example_contains_only_independent_inputs(client, tmp_path):
    import shutil
    from pathlib import Path

    from reprocrowd import evidence, recreation, report
    from reprocrowd.package import Registry
    from reprocrowd.validation import validate_package

    source = Path(__file__).resolve().parents[2] / "desktop/resources/examples/geers-lassiter-2003"
    root = shutil.copytree(source, tmp_path / "example", ignore=shutil.ignore_patterns("example.json"))
    example = Registry().create(root, None, adopt=True)
    manifest = example.load()
    assert manifest.reprocrowd.track == "recreation"
    assert all(recreation.selected(example, r) for r in manifest.by_kind("input"))
    assert {p.name for p in (root / "inputs").iterdir()} == {
        "gl2003-replication-raw-2023-03-28.csv", "dictionary.txt", "questionnaire_german.pdf",
    }
    assert validate_package(example).valid
    ev = evidence.get(example)
    assert not ev.stale and not ev.added_since_run and ev.results_match_run and ev.log_path
    assert ev.determinism.status == "identical"
    assert example.read_json("comparison.json")["summary"] == {"match": 26, "rounding_match": 6, "partial": 8, "deviation": 4}
    assert "Compared automatically" in (root / "report.html").read_text(encoding="utf-8")
    report.recorded(example)  # raises if the report is stale, so that it couldn't be shared


def test_bundled_example_does_not_read_masked_files():
    """Every Track B run hides these files, so a script that reads one can't be run again (seen with analysis_plan.json)."""
    import re
    from pathlib import Path

    from reprocrowd import blinding

    root = Path(__file__).resolve().parents[2] / "desktop/resources/examples/geers-lassiter-2003"
    code = re.sub(r"#.*", "", (root / "analysis.R").read_text(encoding="utf-8"))
    paths = re.findall(r"""["']([^"'\n]+)["']""", code)
    assert "outputs/results.json" in paths  # the pattern finds the script's paths
    hidden = {n.lower() for n in blinding.SENSITIVE}  # case-insensitively, as on Windows and macOS
    assert not [p for p in paths if p.replace("\\", "/").removeprefix("./").split("/")[0].lower() in hidden]


def test_missing_used_data_prevents_plan(client, pkg, tmp_path):
    root, url = deposit(client, pkg, tmp_path)
    (root / "inputs/supplement/data.csv").unlink()
    problem(client.put(url + "/script", json={"template": "python", "on_modified": "overwrite"}), 409, "package_invalid")


def test_no_mask_stages_around_changed_input_history(client, pkg, monkeypatch):
    """Earlier input versions in git no longer stop a run without a sandbox: .git never enters the staged copy."""
    from reprocrowd import gitrepo, recreation
    from reprocrowd.package import Registry

    if not gitrepo.available():
        pytest.skip("requires git")
    root = ready_package(client, pkg)
    package = Registry().get(pkg)
    data = root / "inputs/data.csv"
    body = data.read_bytes()
    gitrepo.commit(package, "initial")
    data.write_bytes(body + b"old data\n")
    gitrepo.commit(package, "previous contents")
    data.write_bytes(body)
    unconfined(monkeypatch)
    access = recreation.access(package)
    assert access.backend == "staged" and root.resolve() / ".git" in access.hidden


def test_linux_recreation_run_uses_private_network_and_runtime_mounts(tmp_path):
    from reprocrowd.recreation import Access

    root = tmp_path / "package"
    data = root / "inputs/data.csv"
    data.parent.mkdir(parents=True)
    data.write_text("x\n2\n")
    access = Access("linux_bwrap", [data], [data.parent])
    cmd = access.wrap(["python", "analysis.py"], scratch=tmp_path / "scratch")
    assert "--unshare-net" in cmd and "--unshare-net" not in access.wrap(["opencode", "run"])
    assert "--bind / /" not in " ".join(cmd)
    assert ["--ro-bind", str(data), str(data)] == cmd[cmd.index(str(data)) - 1:cmd.index(str(data)) + 2]


def test_keyring_signin_cli_needs_an_api_key_inside_the_sandbox(monkeypatch):
    from reprocrowd.errors import ApiError
    from reprocrowd.recreation import Access

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    # Linux bubblewrap cannot expose the session D-Bus keyring, so agy still needs GEMINI_API_KEY there.
    with pytest.raises(ApiError) as e:
        Access("linux_bwrap", [], []).require_login(["/opt/bin/agy", "--model", "m"])
    assert e.value.code == "isolation_unavailable" and "GEMINI_API_KEY" in e.value.message
    Access("linux_bwrap", [], []).require_login(["agy"], {"GEMINI_API_KEY": "k"})
    Access("linux_bwrap", [], []).require_login(["codex", "exec"])
    # On macOS, agy reads ~/Library/Keychains/login.keychain-db like Claude Code; custom scripts named agy.py stay refused.
    Access("macos_sandbox_exec", [], []).require_login(["/opt/bin/agy", "--model", "m"])
    with pytest.raises(ApiError) as e2:
        Access("macos_sandbox_exec", [], []).require_login(["/tmp/agy.py", "--model", "m"])
    assert e2.value.code == "isolation_unavailable"
    # Without an OS sandbox the CLI reaches the keyring as usual.
    for backend in ("original_code", "data_only", "staged"):
        Access(backend, [], []).require_login(["agy"])
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    Access("linux_bwrap", [], []).require_login(["agy"])


def test_claude_and_agy_read_their_macos_keychain_sign_in_and_nothing_else_does(tmp_path):
    from pathlib import Path

    from reprocrowd.recreation import Access

    access = Access("macos_sandbox_exec", [], [tmp_path / "inputs"])
    keychain = json.dumps(str(Path.home().resolve() / "Library/Keychains/login.keychain-db"), ensure_ascii=False)
    rule = f"(allow file-read-data (literal {keychain}))"
    for cli_argv in (["claude", "-p"], ["agy", "--input-format", "stream-json"]):
        profile = access.wrap(cli_argv)[2]
        # Allowed after the home folder is denied, so the allow wins.
        assert rule in profile and profile.index(rule) > profile.index("(deny file-read-data (subpath")
        assert "Keychains" not in profile.replace(rule, "")  # the file only, not the folder
    assert "Keychains" not in access.wrap(["codex", "exec"])[2]
    assert "Keychains" not in access.wrap(["/tmp/claude.py"])[2]  # a custom executable named after the CLI
    assert "Keychains" not in access.wrap(["/tmp/agy.py"])[2]
    assert "Keychains" not in access.wrap(["claude", "-p"], scratch=tmp_path / "scratch")[2]  # analysis runs
    assert "Keychains" not in access.wrap(["agy", "-p"], scratch=tmp_path / "scratch")[2]
    assert "Keychains" not in " ".join(Access("linux_bwrap", [], [tmp_path / "inputs"]).wrap(["claude", "-p"]))
    assert "Keychains" not in " ".join(Access("linux_bwrap", [], [tmp_path / "inputs"]).wrap(["agy", "-p"]))


def test_scoped_writer_survives_extra_codex_flags(client, pkg, monkeypatch):
    from reprocrowd import codegen
    from reprocrowd.config import Settings
    from reprocrowd.package import Registry

    ready_package(client, pkg)
    profile = Settings().agent_profiles["codex"].model_copy(deep=True)
    profile.no_exec_argv.extend(["-c", "model_verbosity='low'"])
    monkeypatch.setitem(settings().agent_profiles, "extra", profile)
    for execute in (False, True):
        plan = codegen.plan(Registry().get(pkg), profile="extra", allow_exec=execute, instructions="")
        assert any("--edit-master" in arg for arg in plan.argv) == (not execute)


def test_unreadable_git_history_is_not_treated_as_clean(client, pkg, monkeypatch):
    from reprocrowd import gitrepo
    from reprocrowd.package import Registry

    def undecodable(*args):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad name")

    monkeypatch.setattr(gitrepo, "available", lambda: True)
    monkeypatch.setattr(gitrepo, "_git", undecodable)
    assert not gitrepo.only_current_inputs(Registry().get(pkg), set())


def test_actions_only_accept_selected_study_inputs(client, pkg, tmp_path):
    root, url = deposit(client, pkg, tmp_path)
    resources = json.loads((root / "datapackage.json").read_text())["resources"]
    names = {r["path"]: r["name"] for r in resources}
    action = {"kind": "analysis", "summary": "Estimate", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}]}
    for path in ("inputs/private.txt", "inputs/model.PY", "inputs/renamed.csv"):
        response = client.post(url + "/actions", json=action | {"inputs": [names[path]]})
        problem(response, 422, "invalid_reference")
    assert client.post(url + "/actions", json=action | {"inputs": [names["inputs/supplement/data.csv"]]}).is_success


def test_original_code_curation_keeps_other_input_formats(client, tmp_path):
    from reprocrowd.curation import Curation
    from reprocrowd.package import Registry

    pkg = client.post("/v1/packages", json={"path": str(tmp_path / "author"), "track": "original_code"}).json()["id"]
    for filename, role in (("measures.custom", "data"), ("analysis.R", "code")):
        source = tmp_path / filename
        source.write_text("x")
        assert client.post(f"/v1/packages/{pkg}/inputs", json={"path": str(source), "role": role}).is_success
    package = Registry().get(pkg)
    author = next(r.name for r in package.load().by_kind("input") if r.reprocrowd.role == "code")
    action = {"kind": "analysis", "summary": "Inspect code", "inputs": [author], "unreferenced": True, "note": "Author code"}
    assert client.post(f"/v1/packages/{pkg}/actions", json=action).is_success
    listing = Curation(package, "actions")._inputs_listing()
    assert "measures.custom" in listing and "analysis.R" not in listing


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS directory listing permissions")
def test_home_adapter_imports_sibling_without_granting_directory_contents(client, pkg, tmp_path):
    import subprocess
    import tempfile
    from pathlib import Path

    from reprocrowd import recreation
    from reprocrowd.package import Registry

    if not sandbox.probe_sandbox().available:
        pytest.skip("requires macOS sandbox")
    root, _ = deposit(client, pkg, tmp_path)
    access = recreation.access(Registry().get(pkg))
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs/private.txt").write_text("private")
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix="scratch-adapter-") as folder:
        adapter = Path(folder) / "adapter.py"
        adapter.with_name("helper.py").write_text("ok = True")
        adapter.with_name("private.txt").write_text("private")
        adapter.write_text(PROBE + """
from helper import ok
assert ok
for path in [Path(__file__).with_name("private.txt"), Path("jobs/private.txt")]:
    try:
        path.read_text()
    except OSError:
        continue
    raise AssertionError(path)
""")
        subprocess.run(access.wrap([sys.executable, str(adapter)]), cwd=root, check=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS directory listing permissions")
def test_macos_editable_mcp_files_starts_inside_sandbox(client, pkg, tmp_path):
    """Editable checkouts under $HOME still let `python -I -m reprocrowd.mcp_files` discover reprocrowd inside Seatbelt."""
    from reprocrowd import recreation
    from reprocrowd.package import Registry

    if not sandbox.probe_sandbox().available:
        pytest.skip("requires macOS sandbox")
    root, _ = deposit(client, pkg, tmp_path)
    (root / "analysis.py").write_text("# TODO(LLM): implement\n", encoding="utf-8")
    access = recreation.access(Registry().get(pkg))
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_file", "arguments": {"path": "inputs/private.txt"}}},
    ]
    proc = subprocess.run(
        access.wrap([sys.executable, "-I", "-m", "reprocrowd.mcp_files", "--edit-master", "analysis.py"]),
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(replies) == 3
    tool_names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"list_files", "read_file", "search", "write_script", "patch_script"} <= tool_names
    assert replies[2]["result"].get("isError") is True and "original analysis" not in json.dumps(replies[2])


MAC_PYTHONS = ["/usr/bin/python3", "/Library/Developer/CommandLineTools/usr/bin/python3", "/opt/homebrew/bin/python3",
               "/usr/local/bin/python3"]


@pytest.mark.skipif(sys.platform != "darwin", reason="requires live macOS Seatbelt")
@pytest.mark.parametrize("launcher", MAC_PYTHONS)
def test_macos_python_launchers_run_confined(tmp_path, launcher):
    """#177: the xcrun stub, the Command Line Tools' Python and a standalone one all run in the Track B sandbox, print to a
    job log under the hidden jobs/ folder, start python3 by name, and still can't read inputs or the home folder."""
    from pathlib import Path
    import subprocess
    from reprocrowd import run
    from reprocrowd.recreation import Access

    if not os.path.isfile(launcher) or (run._xcrun_shim(launcher) and not run._developer_tools()):
        pytest.skip(f"{launcher} is not installed here")
    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    argv, prefixes = run.python_runtime([launcher])
    assert not run._xcrun_shim(argv[0]) and prefixes  # the stub is replaced by the interpreter it starts
    root = (tmp_path / "pkg").resolve()
    hidden = [root / name for name in ("inputs", ".git", "archive", "jobs", "llm-calls")]
    for p in hidden:
        p.mkdir(parents=True)
    (root / "inputs/secret.R").write_text("original analysis")
    scratch = (tmp_path / "scratch").resolve()
    scratch.mkdir()
    home_secret = Path.home() / f".reprocrowd-test-{os.getpid()}"
    log = root / "jobs/stdout.log"
    code = f"""
import sys
from pathlib import Path
print("out"); print("err", file=sys.stderr)
for p in ({str(root / 'inputs/secret.R')!r}, {str(home_secret)!r}, {str(log)!r}):  # its own log too: only stat is allowed
    try:
        Path(p).read_text()
    except OSError:
        continue
    raise SystemExit("readable: " + p)
import subprocess
nested = subprocess.run(["python3", "-c", "print('nested')"], capture_output=True, text=True)
assert nested.returncode == 0 and nested.stdout.strip() == "nested", nested.stderr
Path("results.txt").write_text("ok")
"""
    wrapped = Access("macos_sandbox_exec", [], hidden).wrap([*argv, "-c", code], scratch=scratch, libraries=tuple(prefixes),
                                                           logs=(log,))
    try:
        home_secret.write_text("private")
        with log.open("wb") as out:
            r = subprocess.run(wrapped, cwd=root, stdout=out, stderr=subprocess.STDOUT, timeout=60,
                               env={"PATH": run.interpreter_first("/usr/bin:/bin", argv[0]), "HOME": str(scratch), "TMPDIR": str(scratch)})
    finally:
        home_secret.unlink(missing_ok=True)
    assert r.returncode == 0, log.read_text()
    assert sorted(log.read_text().split()) == ["err", "out"] and (root / "results.txt").read_text() == "ok"


def test_python_shim_without_developer_tools_is_skipped(monkeypatch, tmp_path):
    """Without the Command Line Tools, /usr/bin/python3 opens an installer dialog: look further along the PATH instead."""
    from reprocrowd import run

    other = tmp_path / "bin"
    other.mkdir()
    (other / "python3").write_text("#!/bin/sh\n")
    (other / "python3").chmod(0o755)
    monkeypatch.setattr(run.sys, "platform", "darwin")
    monkeypatch.setattr(run, "_developer_tools", lambda: False)
    monkeypatch.setattr(run, "python_runtime", lambda argv: (argv, []))
    monkeypatch.setattr(run.jobs, "job_env", lambda **_: {"PATH": os.pathsep.join(["/usr/bin", str(other)])})
    monkeypatch.setattr(run.shutil, "which", lambda prog, path=None: next(
        (str(p) for d in (path or "").split(os.pathsep) if (p := __import__("pathlib").Path(d) / prog).name == "python3"
         and (d == "/usr/bin" or p.exists())), None))
    assert run.find_program("python3") == [str(other / "python3")]


def test_a_failed_probe_is_not_remembered_and_home_is_never_granted(monkeypatch, tmp_path):
    """A launcher that fails once (a licence not yet accepted) is asked again; a prefix holding the home folder isn't granted."""
    from pathlib import Path
    from types import SimpleNamespace
    from reprocrowd import run

    launcher = tmp_path / "python3"
    launcher.write_text("")
    exe = tmp_path / "bin/python3"
    exe.parent.mkdir()
    exe.write_text("")
    answers = [SimpleNamespace(returncode=69, stdout=""), SimpleNamespace(returncode=0, stdout=json.dumps([str(exe)])),  # no prefixes
               SimpleNamespace(returncode=0, stdout=json.dumps([str(exe), str(tmp_path), str(Path.home().parent)]))]
    monkeypatch.setattr(run.sandbox, "run", lambda *a, **k: answers.pop(0))  # the probe goes through sandbox.run
    run._cached_python_info.cache_clear()
    assert run.python_runtime([str(launcher)]) == ([str(launcher)], [])
    assert run.python_runtime([str(launcher)]) == ([str(launcher)], [])  # an answer without prefixes is no answer
    argv, paths = run.python_runtime([str(launcher)])
    # Windows keeps the launcher (a Store alias); the folder above home is never granted.
    assert argv == ([str(launcher)] if os.name == "nt" else [str(exe)]) and paths == [tmp_path] and not answers
    assert run.interpreter_first("/usr/bin", "python3") == "/usr/bin"  # a bare name never puts the working folder first
    exe.unlink()  # the interpreter it started is gone: asked again, not remembered
    answers.append(SimpleNamespace(returncode=0, stdout=json.dumps([str(launcher), str(tmp_path), str(tmp_path)])))
    run.python_runtime([str(launcher)])
    assert not answers
    run._cached_python_info.cache_clear()


def test_a_python_3_9_venv_grants_its_own_folder(monkeypatch, tmp_path):
    """Before 3.11, sys.prefix under -S is the base: the venv's folder is found from pyvenv.cfg beside the interpreter."""
    from reprocrowd import run

    venv, base = tmp_path / "venv", tmp_path / "base"
    (venv / "bin").mkdir(parents=True)
    base.mkdir()
    (venv / "pyvenv.cfg").write_text("home = x\n")
    (venv / "bin/python3").write_text("")
    monkeypatch.setattr(run, "_python_info", lambda argv, stamp: (str(venv / "bin/python3"), (str(base), str(base))))
    assert run.python_runtime([str(venv / "bin/python3")])[1] == [base, venv]


def test_a_virtual_environment_keeps_its_own_site_packages(tmp_path):
    """The probe runs with -S, so a venv reports its base prefix; the venv's folder is granted as well."""
    import subprocess
    from pathlib import Path
    from reprocrowd import run

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _, paths = run.python_runtime([str(python)])
    assert venv.resolve() in {p.resolve() for p in paths}
    assert Path(sys.base_prefix).resolve() in {p.resolve() for p in paths}


@pytest.mark.skipif(sys.platform != "darwin", reason="requires live macOS Seatbelt")
def test_a_virtual_environment_is_importable_when_confined(tmp_path):
    """Confined reads are limited to granted folders, so the venv's own site-packages must be among them."""
    import subprocess
    from pathlib import Path
    from reprocrowd import run
    from reprocrowd.recreation import Access

    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    venv = (tmp_path / "venv").resolve()
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    python = venv / "bin/python"
    site = Path(subprocess.run([str(python), "-c", "import site; print(site.getsitepackages()[0])"], capture_output=True,
                               text=True, check=True).stdout.strip())
    (site / "rc_venv_probe.py").write_text("VALUE = 7\n")
    argv, prefixes = run.python_runtime([str(python)])
    root = (tmp_path / "pkg").resolve()
    hidden = [root / name for name in ("inputs", ".git", "archive", "jobs", "llm-calls")]
    for p in hidden:
        p.mkdir(parents=True)
    scratch = (tmp_path / "scratch").resolve()
    scratch.mkdir()
    wrapped = Access("macos_sandbox_exec", [], hidden).wrap([*argv, "-c", "import rc_venv_probe; print(rc_venv_probe.VALUE)"],
                                                           scratch=scratch, libraries=tuple(prefixes))
    r = subprocess.run(wrapped, cwd=root, capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch)})
    assert (r.returncode, r.stdout.strip()) == (0, "7"), r.stderr


@pytest.mark.skipif(os.name == "nt", reason="bubblewrap arguments; Windows finds no program without an extension")
def test_a_cli_installed_as_a_link_starts_in_the_sandbox(tmp_path, monkeypatch):
    """Claude Code's installer puts ~/.local/bin/claude as a link to its versioned binary: only binding the target left the
    name the PATH lookup finds missing inside bubblewrap (execvp: No such file or directory)."""
    from reprocrowd.recreation import Access

    versions, bin_dir, root = tmp_path / "versions", tmp_path / "bin", tmp_path / "pkg"
    for d in (versions, bin_dir, root / "inputs"):
        d.mkdir(parents=True)
    target = versions / "2.1.339"
    target.write_text("#!/bin/sh\necho started\n")
    target.chmod(0o755)
    (bin_dir / "fakecli").symlink_to(target)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    argv = Access("linux_bwrap", [], [root / "inputs"]).wrap(["fakecli"])
    i = argv.index("--symlink")
    assert argv[i + 1:i + 3] == [str(target), str(bin_dir / "fakecli")]
    if sys.platform != "linux" or sandbox.probe_sandbox().backend != "linux_bwrap":
        pytest.skip("needs bubblewrap")
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=os.environ)
    assert (r.returncode, r.stdout.strip()) == (0, "started"), r.stderr


def test_a_cli_linked_inside_a_system_folder_keeps_its_own_link(tmp_path, monkeypatch):
    """An npm global install's /usr/bin/claude links into /usr/lib/node_modules. /usr is mounted whole, so making the link
    again would put it over the existing one, which bubblewrap refuses."""
    from reprocrowd.recreation import Access

    system, root = tmp_path / "system", tmp_path / "pkg"
    for d in (system / "bin", system / "lib", root / "inputs"):
        d.mkdir(parents=True)
    (system / "lib/fakecli").write_text("#!/bin/sh\necho started\n")
    (system / "lib/fakecli").chmod(0o755)
    (system / "bin/fakecli").symlink_to("../lib/fakecli")
    mounts = sandbox.linux_runtime_mounts
    monkeypatch.setattr(sandbox, "linux_runtime_mounts", lambda: [*mounts(), "--ro-bind", str(system), str(system)])
    monkeypatch.setenv("PATH", f"{system / 'bin'}{os.pathsep}{os.environ['PATH']}")
    argv = Access("linux_bwrap", [], [root / "inputs"]).wrap(["fakecli"])
    assert "--symlink" not in argv
    if sys.platform != "linux" or sandbox.probe_sandbox().backend != "linux_bwrap":
        pytest.skip("needs bubblewrap")
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=os.environ)
    assert (r.returncode, r.stdout.strip()) == (0, "started"), r.stderr
