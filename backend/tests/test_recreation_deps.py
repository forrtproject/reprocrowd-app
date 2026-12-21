"""Dependencies of a recreation: what its scripts load and its install.R / requirements.txt declare, the install job (with the fake
installer of the Track A tests: no network), runs that read the package's own library, and the hints of a run that lacked one."""
import io
import json
from types import SimpleNamespace

import pytest

from reprocrowd import deps, recreation, sandbox
from reprocrowd.package import Registry
from reprocrowd.run import classify_failure
from test_jobs import wait
from test_run import package_with_targets
from test_track_a_deps import Installer, python_library


@pytest.fixture
def fake(monkeypatch):
    """Use ``installer`` for the install job and for the checks of what is installed, with programs that 'exist'."""
    def go(installer):
        monkeypatch.setattr("reprocrowd.run.find_program", lambda name: [f"/fake/{name}"])
        monkeypatch.setattr(deps, "_run", installer)
        monkeypatch.setattr(deps, "_check", lambda argv, cwd, env: installer(SimpleNamespace(stdout=io.BytesIO()), argv, cwd, env))
        return installer
    return go


def scripts(client, pkg, analysis="import sklearn\nimport json\n", requirements="rcdemo==1.0\n", install_r='install.packages(c("effectsize", "jsonlite"))\n'):
    root = package_with_targets(client, pkg)
    (root / "analysis.py").write_text(analysis)
    (root / "requirements.txt").write_text(requirements)
    (root / "install.R").write_text(install_r)  # read for its names, never run
    client.post(f"/v1/packages/{pkg}:sync")
    return root


def test_missing_is_what_the_scripts_load_or_declare_and_isnt_installed(client, pkg, fake):
    scripts(client, pkg)
    fake(Installer(have=["jsonlite"]))
    # sklearn is imported as a distribution; requirements.txt's pin is left to the installer, which checks names
    assert deps.missing(Registry().get(pkg)) == ({"r": ["effectsize"], "python": ["rcdemo", "scikit-learn"]}, [])
    fake(Installer(have=["jsonlite", "effectsize", "rcdemo", "scikit-learn"]))
    assert deps.missing(Registry().get(pkg)) == ({"r": [], "python": []}, [])


def test_a_check_that_cant_run_counts_everything_as_missing(client, pkg, fake, monkeypatch):
    scripts(client, pkg)
    fake(Installer(have=["jsonlite", "effectsize", "rcdemo", "scikit-learn"]))
    monkeypatch.setattr(deps, "_check", lambda argv, cwd, env: (1, ""))
    assert deps.missing(Registry().get(pkg)).install == {"r": ["effectsize", "jsonlite"], "python": ["rcdemo", "scikit-learn"]}


def test_without_a_runtime_nothing_is_installed(client, pkg, monkeypatch):
    scripts(client, pkg)
    monkeypatch.setattr("reprocrowd.run.find_program", lambda name: None)
    need = deps.missing(Registry().get(pkg))
    assert need.install == {"r": [], "python": []}
    assert {(u.language, u.package) for u in need.unavailable} == {
        ("r", "effectsize"), ("r", "jsonlite"), ("python", "rcdemo"), ("python", "scikit-learn")}
    assert all("isn't installed" in u.reason for u in need.unavailable)


def test_the_install_job_takes_a_recreation(client, pkg, fake):
    scripts(client, pkg)
    i = fake(Installer(have=["jsonlite"], cran=["effectsize"], pypi=["rcdemo", "scikit-learn"]))
    r = client.post(f"/v1/packages/{pkg}/jobs", json={"type": "install_deps", "from_discovery": True})
    assert r.status_code == 202, r.text
    job = wait(client, pkg, r.json()["id"])
    assert job["status"] == "succeeded", job
    assert (job["request"]["r"], job["request"]["python"]) == (["effectsize"], ["rcdemo", "scikit-learn"])
    assert job["result"]["installed"] == {"r": {"effectsize": "2.0"}, "python": {"rcdemo": "3.0", "scikit-learn": "3.0"}}
    root = Registry().get(pkg).root.resolve()
    assert job["result"]["r_lib_path"] == str(root / ".reprocrowd/libs/r")
    assert not any("install.R" in " ".join(argv) for argv, _ in i.calls)  # install.R itself never runs


def test_a_run_reads_the_package_library_and_records_it(client, pkg):
    root = package_with_targets(client, pkg)
    lib = python_library(Registry().get(pkg))
    (root / "analysis.py").write_text(
        "import pathlib, rcdemo\n"
        "print('VALUE', rcdemo.VALUE)\n"
        "try:\n"
        f"    pathlib.Path({str(lib / 'planted.py')!r}).write_text('x')\n"
        "    print('WROTE')\n"
        "except OSError:\n"
        "    print('READ-ONLY')\n"
        # renaming the library's parent away would leave a writable libs/ behind, for later runs to load from
        "import os\n"
        "try:\n"
        f"    os.rename({str(lib.parent)!r}, {str(lib.parent.with_name('old'))!r})\n"
        f"    os.rename({str(lib.parent.with_name('old'))!r}, {str(lib.parent)!r})  # no OS sandbox: put it back\n"
        "    print('RENAMED')\n"
        "except OSError:\n"
        "    print('KEPT')\n")
    client.post(f"/v1/packages/{pkg}:sync")
    job = wait(client, pkg, client.post(f"/v1/packages/{pkg}/jobs", json={"type": "run"}).json()["id"])
    log = (root / job["stdout"]).read_text()
    assert "VALUE 42" in log, log
    assert job["result"]["environment_snapshot"]["isolated_libraries"] == {"python": {"rcdemo": "1.2"}}
    if job["request"]["code_context"] in ("linux_bwrap", "macos_sandbox_exec"):
        assert "READ-ONLY" in log and not (lib / "planted.py").exists(), log
        assert "KEPT" in log and (lib / "rcdemo").exists() and not lib.parent.with_name("old").exists(), log


def test_bubblewrap_binds_the_libraries_read_only_after_the_package(tmp_path, monkeypatch):
    root = tmp_path / "pkg"
    lib = root / ".reprocrowd/libs/r"
    lib.mkdir(parents=True)
    monkeypatch.setattr(sandbox, "linux_runtime_mounts", lambda: [])
    argv = recreation.Access("linux_bwrap", [], [root / "inputs"]).wrap(["Rscript", "a.R"], scratch=tmp_path / "s", readonly=(lib,))
    package = argv.index(str(root))
    assert argv[package - 1] == "--bind"
    ro = [i for i, a in enumerate(argv) if a == "--ro-bind" and argv[i + 1] == str(lib.resolve())]
    assert ro and ro[0] > package


@pytest.mark.parametrize("log,lang,text", [
    ("Error in loadNamespace(x) : there is no package called \u2018effectsize\u2019", "r", "`install.R` lists it, but nothing has installed it yet."),
    ("Error in library(car) : there is no package called \u2018car\u2019", "r", "Add it to `install.R`."),
    ("ModuleNotFoundError: No module named 'sklearn'", "python", "`requirements.txt` lists it"),
    ("ModuleNotFoundError: No module named 'yaml'", "python", "Add it to `requirements.txt`."),
])
def test_missing_package_hints_follow_the_declarations(log, lang, text):
    declared = {"r": {"effectsize"}, "python": {"scikit-learn"}}
    [hint] = [h for h in classify_failure(log, declared=declared) if h.kind == "missing_package"]
    assert text in hint.suggestion and "automated workflow installs" in hint.suggestion
    # the authors' code has no install.R of ours: the hint names the install job instead
    [hint] = [h for h in classify_failure(log) if h.kind == "missing_package"]
    assert "install.R" not in hint.suggestion and "requirements.txt" not in hint.suggestion and "rc install-deps" in hint.suggestion
