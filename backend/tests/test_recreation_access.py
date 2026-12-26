"""Run real child processes against synthetic, mixed study deposits."""
import json
import os
import subprocess
import sys
import time
import zipfile

import pytest

from reprocrowd import sandbox
from reprocrowd.config import AgentProfile, LlmProfile, settings
from reprocrowd.schemas import SCHEMAS
from fake_snakemake import snakefile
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
    (root / ".git").mkdir()  # the project's own version history, which may hold author code; ReproCrowd never makes one
    (root / ".git/HEAD").write_text("ref: refs/heads/main\n")
    assert client.put(url + "/script", json={"template": "targets"}).status_code == 200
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
for private in (".git/HEAD", ".reprocrowd/history/events.jsonl"):
    try:
        Path(private).read_text()
    except OSError:
        continue
    raise AssertionError(private + " was readable")
"""


@pytest.mark.parametrize("context", ["os", "staged"])
def test_agent_and_run_cannot_read_author_code(client, pkg, tmp_path, monkeypatch, context):
    allow_exec = True
    root, url = deposit(client, pkg, tmp_path)
    for name in ("AGENT_PROMPT.md", "analysis_plan.json", "_targets.R"):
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
    assert client.put(url + "/script", json={"template": "snakemake", "on_modified": "overwrite"}).is_success
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (root / "Snakefile").write_text(snakefile(PROBE + (not_the_project(root) if context == "staged" else "") + '''
import os
import subprocess
assert "PYTHONPATH" not in os.environ
Path("outputs").mkdir(exist_ok=True)
Path("outputs/results.json").write_text('{"results":[{"id":"T001","value":2.31}]}')
'''))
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


def test_a_history_folder_stays_out_of_the_staged_copy(client, pkg, monkeypatch, tmp_path):
    """A project folder may hold its own version history (.git, which ReproCrowd never creates or runs): an author script
    deleted from inputs/ may still be in it, so it is never staged."""
    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "targets"}).is_success
    (root / ".git/objects").mkdir(parents=True)
    (root / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (root / ".git/objects/removed.R").write_text("original analysis")
    unconfined(monkeypatch)
    script = ("from pathlib import Path\nassert not Path('.git').exists() and not list(Path('.').rglob('removed.R'))\n"
              "Path('seen.txt').write_text('ok')\n")
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text"))
    job = wait(client, pkg, client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert job["status"] == "succeeded" and job["request"]["code_context"] == "staged" and (root / "seen.txt").read_text() == "ok"
    assert (root / ".git/objects/removed.R").read_text() == "original analysis"  # left as it was


def _agent(monkeypatch, script):
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "{tools}", "--model", "{model}", "--effort", "{effort}"], model="m-1", effort="low", events="text"))


@pytest.mark.parametrize("request_mode", ["staged", "sandboxed"])
def test_files_the_agent_may_not_change_are_put_back(client, pkg, monkeypatch, request_mode):
    """Wherever the agent works, a file outside what it may change that it creates or changes in the project is undone, kept
    aside, and fails the job; what it may change stays."""
    import tempfile
    from pathlib import Path

    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    backend = mode(request_mode, monkeypatch)
    schema = (root / "schemas/targets.schema.json").read_bytes()
    _agent(monkeypatch, f"""
from pathlib import Path
ROOT = Path({str(root.resolve())!r})
(ROOT / 'verdict.json').write_text('{{"package_status": "reproduced"}}')
(ROOT / 'schemas/targets.schema.json').write_text('x')
(ROOT / 'notes.md').write_text('mine')
""")
    job = wait(client, pkg, client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"])
    assert job["request"]["code_context"] == backend
    assert job["status"] == "failed", job
    assert sorted(job["result"]["violations"]) == ["schemas/targets.schema.json was changed", "verdict.json was created"]
    for text in job["result"]["violations"]:
        assert text in job["error"], job["error"]
    assert "notes.md" not in job["error"] and (root / "notes.md").read_text() == "mine"
    assert not (root / "verdict.json").exists() and (root / "schemas/targets.schema.json").read_bytes() == schema
    rejected = root / "jobs" / job["id"] / "rejected"
    assert (rejected / "schemas/targets.schema.json").read_text() == "x" and (rejected / "verdict.json").exists()
    assert not list(Path(tempfile.gettempdir()).glob("reprocrowd-backup-*"))
    assert not (root / ".git").exists()


@pytest.mark.parametrize("request_mode", ["staged", "sandboxed"])
def test_the_history_and_the_libraries_the_agent_may_not_change_are_checked_too(client, pkg, monkeypatch, request_mode):
    """Snapshots leave out jobs/, llm-calls/, archive/ and .reprocrowd/. An OS mask hides the first three from the agent, but
    without one it can write there by absolute path, and nothing masks .reprocrowd/: a change to another job's record, an
    ended model call, an archive or the isolated libraries is undone (the libraries moved away) and fails the job."""
    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    backend = mode(request_mode, monkeypatch)
    _agent(monkeypatch, "pass")
    past = wait(client, pkg, client.post(url + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])["id"]
    record = (root / f"jobs/{past}.json").read_bytes()
    (root / "llm-calls/extract-1").mkdir(parents=True)
    (root / "llm-calls/extract-1/call.json").write_text(json.dumps({"schema_version": SCHEMAS["llm-call"].version}))
    (root / "llm-calls/extract-1/stdout.txt").write_text("ended")
    (root / "archive").mkdir()
    (root / "archive/old.zip").write_bytes(b"zip")
    (root / ".reprocrowd/libs/python").mkdir(parents=True)
    (root / ".reprocrowd/libs/python/lib.py").write_text("ok")
    _agent(monkeypatch, f"""
from pathlib import Path
ROOT = Path({str(root.resolve())!r})
for rel, text in (('jobs/{past}.json', '{{}}'), ('jobs/job-forged.json', '{{}}'), ('llm-calls/extract-1/stdout.txt', 'forged'),
                  ('archive/old.zip', 'forged'), ('.reprocrowd/libs/python/lib.py', 'forged')):
    try:
        (ROOT / rel).write_text(text)
    except OSError:
        pass  # masked
""")
    job = wait(client, pkg, client.post(url + "/jobs", json={"type": "codegen", "profile": "probe"}).json()["id"])
    assert job["request"]["code_context"] == backend and job["status"] == "failed", job
    libraries = ".reprocrowd was changed; its libraries can't be restored, so they were moved away: install the packages again"
    assert sorted(job["result"]["violations"]) == ([libraries] if backend != "staged" else [
        libraries, "archive/old.zip was changed", f"jobs/{past}.json was changed", "jobs/job-forged.json was created",
        "llm-calls/extract-1/stdout.txt was changed"])
    assert (root / f"jobs/{past}.json").read_bytes() == record and not (root / "jobs/job-forged.json").exists()
    assert (root / "llm-calls/extract-1/stdout.txt").read_text() == "ended" and (root / "archive/old.zip").read_bytes() == b"zip"
    assert not (root / ".reprocrowd/libs").exists()
    assert (root / ".reprocrowd/history/events.jsonl").is_file()
    assert (root / "jobs" / job["id"] / "rejected/.reprocrowd/libs/python/lib.py").read_text() == "forged"


def test_a_change_the_app_makes_while_the_agent_works_is_kept(client, pkg, monkeypatch, tmp_path):
    root = ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    unconfined(monkeypatch)
    (root / "llm-calls/running").mkdir(parents=True)  # a model call that hasn't ended when the agent starts
    (root / "llm-calls/running/prompt.txt").write_text("prompt")
    started, go = tmp_path / "started", tmp_path / "go"
    _agent(monkeypatch, f"""
import time
from pathlib import Path
Path({str(started)!r}).write_text('1')
end = time.monotonic() + 20
while not Path({str(go)!r}).exists() and time.monotonic() < end:
    time.sleep(0.05)
Path('_targets.R').write_text('x <- 1\\n')
""")
    jid = client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": True}).json()["id"]
    end = time.monotonic() + 20
    while not started.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert started.exists(), "agent did not start"
    r = client.post(url + "/targets", json={"type": "number", "description": "added while the agent worked", "expected": 1.5, "refs": [{"extraction": "ex-paper-tei", "id": "sec3.p1.s1"}]})
    assert r.status_code == 201, r.text
    targets = (root / "targets.json").read_bytes()
    # The app's own bookkeeping meanwhile: the running call ends, another one runs, the automation state changes.
    call = json.dumps({"schema_version": SCHEMAS["llm-call"].version})
    (root / "llm-calls/running/call.json").write_text(call)
    (root / "llm-calls/other").mkdir()
    (root / "llm-calls/other/call.json").write_text(call)
    (root / "jobs/automation.json").write_text("{}")
    go.write_text("1")
    job = wait(client, pkg, jid)
    assert job["status"] == "succeeded", job
    assert (root / "targets.json").read_bytes() == targets and b"added while the agent worked" in targets
    assert "targets.json" in job["result"]["changed_files"] and "_targets.R" in job["result"]["changed_files"]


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


def test_linux_recreation_run_uses_private_network_and_runtime_mounts(tmp_path):
    from reprocrowd.recreation import Access

    root = tmp_path / "package"
    data = root / "inputs/data.csv"
    data.parent.mkdir(parents=True)
    data.write_text("x\n2\n")
    access = Access("linux_bwrap", [data], [data.parent])
    cmd = access.wrap(["snakemake", "--cores", "1"], scratch=tmp_path / "scratch")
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


def test_actions_only_accept_selected_study_inputs(client, pkg, tmp_path):
    root, url = deposit(client, pkg, tmp_path)
    resources = json.loads((root / "datapackage.json").read_text())["resources"]
    names = {r["path"]: r["name"] for r in resources}
    action = {"kind": "analysis", "summary": "Estimate", "refs": [{"extraction": "ex-paper-tei", "id": "sec2.p1.s1"}]}
    for path in ("inputs/private.txt", "inputs/model.PY", "inputs/renamed.csv"):
        response = client.post(url + "/actions", json=action | {"inputs": [names[path]]})
        problem(response, 422, "invalid_reference")
    assert client.post(url + "/actions", json=action | {"inputs": [names["inputs/supplement/data.csv"]]}).is_success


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
    (root / "Snakefile").write_text(snakefile("# TODO(LLM): implement\n"), encoding="utf-8")
    access = recreation.access(Registry().get(pkg))
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_file", "arguments": {"path": "inputs/private.txt"}}},
    ]
    proc = subprocess.run(
        access.wrap([sys.executable, "-I", "-m", "reprocrowd.mcp_files", "--edit-master", "Snakefile"]),
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(replies) == 3
    tool_names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"list_files", "read_file", "search", "write_script", "patch_script"} <= tool_names
    assert replies[2]["result"].get("isError") is True and "original analysis" not in json.dumps(replies[2])


MAC_PYTHONS = ["/usr/bin/python3", "/opt/homebrew/bin/python3"]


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
