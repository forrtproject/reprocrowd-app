"""Run real child processes against synthetic, mixed study deposits."""
import json
import os
import sys
import zipfile

import pytest

from reprocrowd import sandbox
from reprocrowd.config import AgentProfile, LlmProfile, settings
from reprocrowd.errors import ApiError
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


@pytest.mark.parametrize("allow_exec", [False, True])
def test_agent_and_run_cannot_read_author_code(client, pkg, tmp_path, monkeypatch, allow_exec):
    root, url = deposit(client, pkg, tmp_path)
    for name in ("AGENT_PROMPT.md", "analysis_plan.json", "analysis.R"):
        text = (root / name).read_text()
        assert "supplement/data.csv" in text
        assert all(word not in text for word in ("renamed.csv", "renamed.xlsx", "model.PY", "private.txt", "original method", "supplement.zip", "supplement/analysis.R"))
    if not sandbox.probe_sandbox().available:
        pytest.skip("mixed-project enforcement requires an OS sandbox")
    script = PROBE + """
Path("probe.txt").write_text("done")
"""
    monkeypatch.setitem(settings().agent_profiles, "probe", AgentProfile(argv=[sys.executable, "-c", script, "{tools}"], events="text"))
    response = client.post(url + "/jobs", json={"type": "codegen", "profile": "probe", "allow_exec": allow_exec})
    assert response.status_code == 202, response.text
    job = wait(client, pkg, response.json()["id"])
    assert job["status"] == "succeeded", (root / job["stderr"]).read_text()
    assert job["request"]["code_context"] == sandbox.probe_sandbox().backend
    assert set(job["request"]["code_files_on_disk"]) >= {"inputs/model.PY", "inputs/private.txt"}
    assert (root / "inputs/private.txt").read_text() == "original analysis"
    assert client.put(url + "/script", json={"template": "python", "on_modified": "overwrite"}).is_success
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (root / "analysis.py").write_text(PROBE + '''
import os
assert "PYTHONPATH" not in os.environ
Path("outputs").mkdir(exist_ok=True)
Path("outputs/results.json").write_text('{"results":[{"id":"T001","value":2.31}]}')
''')
    run = wait(client, pkg, client.post(url + "/jobs", json={"type": "run", "runs": 2}).json()["id"])
    assert run["status"] == "succeeded", (root / run["stdout"]).read_text()
    assert run["result"]["determinism"]["status"] == "identical"
    assert "inputs/model.PY" not in run["result"]["snapshot"]


def test_model_call_has_the_same_boundary(client, pkg, tmp_path, monkeypatch):
    root, url = deposit(client, pkg, tmp_path)
    if not sandbox.probe_sandbox().available:
        pytest.skip("mixed-project enforcement requires an OS sandbox")
    script = PROBE + """\nimport sys
assert 'original method' not in sys.stdin.read()
"""
    action = {"kind": "analysis", "summary": "Estimate", "refs": ["sec2.p1.s1"]}
    answer = {"actions": [
        action | {"key": "hidden", "inputs": ["private.txt"]},
        action | {"key": "accepted", "inputs": ["supplement/data.csv"]},
        action | {"key": "dependent", "depends_on": ["hidden"]},
    ]}
    script += f"print({json.dumps(answer)!r})"
    monkeypatch.setitem(settings().llm_profiles, "probe", LlmProfile(argv=[sys.executable, "-c", script]))
    r = client.post(url + "/actions/runs", json={"profile": "probe", "extraction": "ex-paper-tei"})
    assert r.is_success, r.text
    assert len(r.json()["entries"]) == 1
    assert [entry["item"]["key"] for entry in r.json()["rejected"]] == ["hidden", "dependent"]


def test_mixed_project_fails_closed_before_launch(client, pkg, tmp_path, monkeypatch):
    root, url = deposit(client, pkg, tmp_path)
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    before = client.get(url + "/jobs").json()
    for body in ({"type": "codegen", "allow_exec": True}, {"type": "run", "allow_unconfined": True}):
        problem(client.post(url + "/jobs", json=body), 409, "isolation_unavailable")
    assert client.get(url + "/jobs").json() == before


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


def test_deleted_author_script_in_history_blocks_unconfined_launch(client, pkg, monkeypatch):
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
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    problem(client.post(url + "/jobs", json={"type": "codegen"}), 409, "isolation_unavailable")


def test_registered_author_package_blocks_unconfined_agent(client, pkg, monkeypatch, tmp_path):
    ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    assert client.put(url + "/script", json={"template": "r"}).is_success
    other = client.post("/v1/packages", json={"path": str(tmp_path / "author"), "track": "original_code"}).json()["id"]
    source = tmp_path / "author.R"
    source.write_text("original analysis")
    assert client.post(f"/v1/packages/{other}/inputs", json={"path": str(source)}).is_success
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    problem(client.post(url + "/jobs", json={"type": "codegen"}), 409, "isolation_unavailable")


def _unconfined(monkeypatch):
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))


EXAMPLES = __import__("pathlib").Path(__file__).resolve().parents[2] / "resources/examples"


def _example(tmp_path, name="geers-lassiter-2003"):
    """A bundled example as the desktop app opens it: copied without example.json, with the marker naming it."""
    import shutil

    from reprocrowd.package import Registry

    meta = json.loads((EXAMPLES / name / "example.json").read_text())
    root = shutil.copytree(EXAMPLES / name, tmp_path / name, ignore=shutil.ignore_patterns("example.json"))
    (root / ".reprocrowd-example").write_text(f"{name}@{meta['revision']}" if meta.get("revision") else name)
    return Registry().create(root, None, adopt=True), root


def test_only_an_unmodified_example_may_stay_registered_beside_an_unconfined_run(client, pkg, monkeypatch, tmp_path):
    """#115/#126: without an OS sandbox every registered project is readable and could hold the authors' code. A bundled
    example exactly as shipped (checked file by file against the app's copy) is the one exception."""
    from reprocrowd import recreation
    from reprocrowd.package import Registry

    ready_package(client, pkg)
    _unconfined(monkeypatch)
    monkeypatch.setenv("REPROCROWD_EXAMPLES", str(EXAMPLES))
    package = Registry().get(pkg)
    _example(tmp_path)
    _example(tmp_path, "gummy-bears")
    assert recreation.access(package).backend == "data_only"

    def refused_for(root, reason):
        with pytest.raises(ApiError) as refused:
            recreation.access(package)
        assert refused.value.code == "isolation_unavailable"
        assert [(x["path"], x["reason"]) for x in refused.value.details["projects"]] == [(str(root), reason)]
        assert refused.value.details["blocking_projects"][0].endswith(f"{root} — {reason}")  # listed in the desktop's pop-up
        assert "Remove" in refused.value.message and "Open a package folder" in refused.value.message

    _, root = _example(tmp_path / "second")
    could = "could hold the authors' code (only an unmodified bundled example may stay registered)"
    for change in (lambda: (root / "notes.txt").write_text("x"),                     # a file added anywhere
                   lambda: (root / "jobs" / "x.log").write_text("x") if (root / "jobs").is_dir() else (root / "x").write_text("x"),
                   lambda: (root / "analysis.R").write_text("changed"),            # a shipped file changed
                   lambda: (root / "analysis.R").write_bytes(bytes(len((root / "analysis.R").read_bytes()))),  # same size
                   lambda: os.link(root / "analysis.R", tmp_path / f"link-{id(root)}")):  # a second hard link
        change()
        refused_for(root, could)
        shutil_rm(root)
        _, root = _example(tmp_path / "again" / str(id(change)))
    (root / ".reprocrowd-example").write_text("gummy-bears")  # the marker names another example
    refused_for(root, could)
    for marker in ("C:..", "..", "../examples/geers-lassiter-2003", "x" * 300):  # nothing outside the shipped examples
        (root / ".reprocrowd-example").write_text(marker)
        refused_for(root, could)
    shutil_rm(root)
    _, root = _example(tmp_path / "folders")
    (root / "extra").mkdir()  # an added folder, even empty
    refused_for(root, could)
    if os.name != "nt":
        (root / "extra").chmod(0)  # one the check can't read
        try:
            refused_for(root, could)
        finally:
            (root / "extra").chmod(0o755)
    shutil_rm(root)
    monkeypatch.delenv("REPROCROWD_EXAMPLES")  # nothing to compare with: no exception
    with pytest.raises(ApiError):
        recreation.access(package)


def shutil_rm(root):
    import shutil

    from reprocrowd.package import Registry

    for other in Registry().list():
        if other.root.resolve() == root.resolve():
            Registry().remove(other.id)
    shutil.rmtree(root)


def test_the_refusal_lists_the_blocking_projects_for_the_desktop(client, pkg, monkeypatch, tmp_path):
    """The 409 the desktop shows: what to do there, and every project to remove, as a list its error pop-up displays."""
    from reprocrowd.package import Registry

    ready_package(client, pkg)
    url = f"/v1/packages/{pkg}"
    _unconfined(monkeypatch)
    other = Registry().create(tmp_path / "other", None, track="recreation")
    r = client.post(url + "/jobs", json={"type": "codegen"})
    problem(r, 409, "isolation_unavailable")
    body = r.json()
    assert [p["id"] for p in body["projects"]] == [other.id] and body["projects"][0]["path"] == str(other.root)
    assert len(body["blocking_projects"]) == 1 and str(other.root) in body["blocking_projects"][0]
    for words in ("choose Remove", "rc package rm", "Open a package folder", "doesn't move or hide their files"):
        assert words in body["detail"]


def test_an_ordinary_or_nested_or_unreadable_project_blocks_an_unconfined_run(client, pkg, monkeypatch, tmp_path):
    from reprocrowd import recreation
    from reprocrowd.package import Registry

    root = ready_package(client, pkg)
    _unconfined(monkeypatch)
    monkeypatch.setenv("REPROCROWD_EXAMPLES", str(EXAMPLES))
    package = Registry().get(pkg)
    nested = Registry().create(root / "notes", None)
    with pytest.raises(ApiError) as refused:  # not liftable by removing it from the list: its files stay in reach
        recreation.access(package)
    assert refused.value.code == "package_invalid"
    Registry().remove(nested.id)
    plain = Registry().create(tmp_path / "data-only", None, track="recreation")  # even a fresh, data-only project
    with pytest.raises(ApiError) as refused:
        recreation.access(package)
    assert refused.value.details["projects"][0]["path"] == str(plain.root)


def test_bundled_example_contains_only_independent_inputs(client, tmp_path):
    import shutil
    from pathlib import Path

    from reprocrowd import evidence, recreation
    from reprocrowd.package import Registry
    from reprocrowd.validation import validate_package

    source = Path(__file__).resolve().parents[2] / "resources/examples/geers-lassiter-2003"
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
    assert example.read_json("comparison.json")["summary"] == {"match": 26, "deviation": 18}


def test_missing_used_data_prevents_plan(client, pkg, tmp_path):
    root, url = deposit(client, pkg, tmp_path)
    (root / "inputs/supplement/data.csv").unlink()
    problem(client.put(url + "/script", json={"template": "python", "on_modified": "overwrite"}), 409, "package_invalid")


def test_no_mask_rejects_changed_input_history(client, pkg, monkeypatch):
    from reprocrowd import gitrepo, recreation
    from reprocrowd.errors import ApiError
    from reprocrowd.package import Registry

    if not gitrepo.available():
        pytest.skip("requires git")
    root = ready_package(client, pkg)
    package = Registry().get(pkg)
    data = root / "inputs/data.csv"
    body = data.read_bytes()
    gitrepo.commit(package, "initial")
    monkeypatch.setattr(sandbox, "probe_sandbox", lambda: sandbox.SandboxCapability("windows", "none", False, False, "test"))
    assert recreation.access(package).backend == "data_only"
    data.write_bytes(body + b"old data\n")
    gitrepo.commit(package, "previous contents")
    data.write_bytes(body)
    with pytest.raises(ApiError, match="isolate excluded"):
        recreation.access(package)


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
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: answers.pop(0))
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
