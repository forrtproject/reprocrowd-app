"""Dependencies of original-code packages: names, the install job (with a fake installer: no network), and isolated libraries."""
import json
import os
import subprocess
import sys
import zipfile

import pytest

from reprocrowd import deps, discovery, files, gitrepo, lint, sandbox
from reprocrowd.config import load_settings, settings
from reprocrowd.mcp_files import SKIP
from reprocrowd.run import find_program
from test_api import problem
from test_jobs import wait
from test_original_code_e2e import cell, confined, py, report, verdict_of, writes  # noqa: F401
from test_original_code_run import configure, read, require_r, run_job
from test_original_code_stage1 import FakeProbe, add_inputs, entry, pkg_a, target  # noqa: F401


# ---------- settings ----------


def test_scope_setting(client, tmp_path, monkeypatch):
    config = tmp_path / "run.toml"
    assert load_settings(config).run_dependency_install_scope == "isolated"
    config.write_text('[run]\ndependency_install_scope = "global"\n')
    assert load_settings(config).run_dependency_install_scope == "global"
    config.write_text('[run]\ndependency_install_scope = "everywhere"\n')
    with pytest.raises(ValueError):
        load_settings(config)
    assert client.get("/v1/run-isolation").json()["dependency_install_scope"] == "isolated"
    monkeypatch.setattr(settings(), "run_dependency_install_scope", "global")
    assert client.get("/v1/run-isolation").json()["dependency_install_scope"] == "global"


# ---------- names ----------


def test_bad_names_are_refused(client, pkg_a):
    for language, bad in [
        *[("r", n) for n in ("", "car; rm -rf /", "car|x", "$(x)", "../car", "/tmp/car", "https://x.org/car.tar.gz", "--no-lock", "-e", "car\n", "car ", "car\tx", "1car", "car.", "c_ar", "car==1", "github::a/b")],
        *[("python", n) for n in ("", "a b", "a;b", "a&&b", "`a`", "git+https://x.org/a", "https://x.org/a.whl", "./a", "../a", "/tmp/a", "a.whl", "a-1.0.tar.gz", "-r", "--index-url", "a\n",
                                  "a[extra]", "a @ https://x", "a==1;python_version>'3'", "a>=1,<2", "~a")],
    ]:
        with pytest.raises(ValueError):
            deps.check_names(language, [bad])
        problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps", language: [bad]}), 422, "request_invalid")
        assert not pkg_a.path("jobs").exists() and not pkg_a.path(".reprocrowd").exists()


def test_good_names():
    assert deps.check_names("r", ["car", "R", "data.table", "car", "ggplot2"]) == ["car", "R", "data.table", "ggplot2"]
    assert deps.check_names("python", ["numpy==1.26.4", "scikit-learn", "Scikit_Learn", "pandas>=2", "x~=1.0"]) == ["numpy==1.26.4", "scikit-learn", "pandas>=2", "x~=1.0"]


def test_requests_are_checked(client, pkg, pkg_a):
    url = f"/v1/packages/{pkg_a.id}/jobs"
    problem(client.post(url, json={"type": "install_deps"}), 422, "request_invalid")
    problem(client.post(url, json={"type": "install_deps", "r": ["car"], "scope": "system"}), 422, "request_invalid")
    problem(client.post(url, json={"type": "install_deps", "r": ["car"], "repos": "https://x"}), 422, "request_invalid")


def test_r_sources_are_checked_before_creating_a_job(client, pkg_a):
    for body in [
        {"r": ["car@latest"]}, {"r": ["car@../3.1-2"]}, {"r": ["car@3.1-2", "car@3.1-3"]},
        {"r": ["car", "car@3.1-2"]}, {"r": ["car@3.1-2"], "r_forge": ["car"]}, {"r_forge": ["https://example.com/carEx"]},
    ]:
        problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps"} | body), 422, "request_invalid")
        assert not pkg_a.path("jobs").exists() and not pkg_a.path(".reprocrowd").exists()


def test_missing_interpreter(client, pkg_a, monkeypatch):
    monkeypatch.setattr("reprocrowd.run.find_program", lambda name: None)
    problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps", "r": ["car"]}), 409, "program_not_found")


# ---------- the job ----------


class Installer:
    """R, Python and pip as far as deps uses them, with a CRAN and a PyPI of its own."""

    def __init__(self, have=(), cran=(), pypi=(), broken=()):
        self.have = {"r": {n: "1.0" for n in have}, "python": {n: "1.0" for n in have}}
        self.cran, self.pypi, self.broken, self.calls, self.fail = set(cran), set(pypi), set(broken), [], None
        self.no_pip: set[str] = set()  # Pythons (argv[0]) without pip

    def __call__(self, ctx, argv, cwd, env):
        assert os.listdir(cwd) == [] and not any(c in " ".join(argv[-1:]) for c in ";|&")
        self.calls.append((argv, env))
        ctx.stdout.write(b"installer output\n")
        if argv[1:] == ["-m", "pip", "--version"]:
            return (1, f"{argv[0]}: No module named pip\n") if argv[0] in self.no_pip else (0, "pip 26.0\n")
        if "-c" in argv and "RC-EXE" in argv[-1]:
            return 0, f"\nRC-EXE\t{argv[0]}.real\n"
        if self.fail and ("install.packages" in str(argv) or "pip" in argv):
            return self.fail
        if "-e" in argv:
            assert argv[1:3] == ["--vanilla", "-e"] and env["R_PROFILE_USER"] != os.environ.get("R_PROFILE_USER")
            if argv[3] == deps._R_STATE:
                return 0, "".join(f"\nRC-VERSION\t{n}\t{self.have['r'][n]}\t/site/R" for n in argv[4:] if n in self.have["r"]) + "\n"
            if argv[3] == deps._R_INSTALL_SOURCES:
                assert argv[4] == "https://cloud.r-project.org"
                assert argv[6] == "https://R-Forge.R-project.org"
                lib, specs = argv[5] or "/user/R", argv[8:]
                lines = [f"\nRC-LIB\t{lib}"]
                for spec in specs:
                    source, request = spec.split(":", 1)
                    repo, _, pin = request.partition("@")
                    pkg_name = repo.split("/")[-1]
                    version = pin if source == "archive" else "0.1.0"
                    if source == "github" and repo in self.cran | self.broken:
                        lines.append(f"\nRC-GITHUB-PACKAGE\t{spec}\t{pkg_name}")
                    if repo in self.broken:  # the update failed and R kept the old version: still visible, but a failure
                        lines.append(f"\nRC-SOURCE-OK\t{spec}\t{pkg_name}\t{self.have['r'].get(pkg_name, '0.0.1')}")
                        lines.append(f"\nRC-SOURCE-FAIL\t{spec}\tR CMD INSTALL ended with status 1")
                    elif repo in self.cran:
                        self.have["r"][pkg_name] = version
                        lines.append(f"\nRC-SOURCE-OK\t{spec}\t{pkg_name}\t{version}")
                    elif repo != "owner/cutoff":  # cutoff: R stopped before reaching it
                        lines.append(f"\nRC-SOURCE-FAIL\t{spec}\tthe source download failed")
                return 0, "".join(lines) + "\n"
            assert argv[3] == deps._R_INSTALL and argv[4] == "https://cloud.r-project.org"
            lib, wanted = argv[5] or "/user/R", argv[7:]
            self.have["r"] |= {n: "2.0" for n in wanted if n in self.cran - self.broken}
            return 0, f"\nRC-LIB\t{lib}" + "".join(f"\nRC-MISSING\t{n}" for n in wanted if n not in self.cran) + "\n"
        if "-c" in argv:
            names, lib = json.loads(argv[-1])
            return 0, "\nRC-STATE\t" + json.dumps([{n: self.have["python"][n] for n in names if n in self.have["python"]}, "/user/python"]) + "\n"
        assert "install" in argv and "pip" in argv[:argv.index("install")]
        specs = argv[argv.index("--") + 1:]
        if any(deps.python_name(s) not in self.pypi for s in specs):
            return 1, "ERROR: No matching distribution found"
        self.have["python"] |= {deps.python_name(s): "3.0" for s in specs}
        return 0, ""


@pytest.fixture
def install(client, pkg_a, monkeypatch):
    monkeypatch.setattr("reprocrowd.run.find_program", lambda name: [f"/fake/{name}"])

    def go(installer, **body):
        monkeypatch.setattr(deps, "_run", installer)
        r = client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps"} | body)
        assert r.status_code == 202, r.text
        return wait(client, pkg_a.id, r.json()["id"])
    return go


def test_installs_what_exists_and_reports_the_rest(install, pkg_a):
    i = Installer(have=["lme4"], cran=["car", "effects"], pypi=["pandas", "scikit-learn"], broken=["effects"])
    job = install(i, r=["car", "carEx", "lme4", "effects"], python=["pandas", "no-such-thing", "scikit_learn"])
    assert job["status"] == "succeeded" and job["exit_code"] == 0 and job["type"] == "install_deps", job
    res = job["result"]
    libs = {lang: str(pkg_a.root.resolve() / f".reprocrowd/libs/{lang}") for lang in ("r", "python")}
    assert (res["type"], res["scope"], res["r_lib_path"], res["python_lib_path"]) == ("install_deps", "isolated", libs["r"], libs["python"])
    assert res["installed"] == {"r": {"car": "2.0"}, "python": {"pandas": "3.0", "scikit-learn": "3.0"}}
    assert res["already_installed"] == {"r": ["lme4"], "python": []}
    assert [(u["language"], u["package"]) for u in res["unavailable"]] == [("r", "carEx"), ("r", "effects"), ("python", "no-such-thing")]
    assert "no package of this name" in res["unavailable"][0]["reason"] and "installation failed" in res["unavailable"][1]["reason"]
    pip = [argv for argv, _ in i.calls if "install" in argv]
    assert all(argv[argv.index("--target") + 1] == libs["python"] and "--user" not in argv for argv in pip)
    assert [argv[argv.index("--") + 1:] for argv in pip] == [["pandas", "no-such-thing", "scikit_learn"], ["pandas"], ["no-such-thing"], ["scikit_learn"]]
    assert all(env["R_LIBS"].split(os.pathsep)[0] == libs["r"] and "PYTHONPATH" not in env for _, env in i.calls)
    assert "installer output" in pkg_a.path(job["stdout"]).read_text()
    assert job["request"]["r"] == ["car", "carEx", "lme4", "effects"]


def test_only_unavailable_packages_still_succeeds(install):
    job = install(Installer(), r=["carEx"])
    assert job["status"] == "succeeded" and [u["package"] for u in job["result"]["unavailable"]] == ["carEx"]
    assert job["result"]["installed"] == {"r": {}, "python": {}} and job["result"].get("python_lib_path") is None


def test_global_scope(install, pkg_a, monkeypatch):
    i = Installer(cran=["car"], pypi=["pandas"])
    res = install(i, r=["car"], python=["pandas"], scope="global")["result"]
    assert (res["scope"], res["r_lib_path"], res["python_lib_path"]) == ("global", "/user/R", "/user/python")
    assert not pkg_a.path(".reprocrowd").exists()
    argv = next(argv for argv, _ in i.calls if "install" in argv)
    assert "--user" in argv and "--target" not in argv
    monkeypatch.setattr(settings(), "run_dependency_install_scope", "global")
    assert install(Installer(cran=["x"]), r=["x"])["result"]["scope"] == "global"
    assert install(Installer(cran=["x"]), r=["x"], scope="isolated")["result"]["scope"] == "isolated"


def test_pinned_versions_are_left_to_pip(install):
    i = Installer(have=["numpy"], pypi=["numpy"])
    res = install(i, python=["numpy==1.26.4"])["result"]
    assert res["installed"]["python"] == {"numpy": "3.0"} and res["already_installed"]["python"] == []
    assert "--upgrade" in next(argv for argv, _ in i.calls if "install" in argv)


def test_only_the_installed_version_is_described(pkg_a):
    lib = python_library(pkg_a, version="1.2")
    (lib / "rcdemo-1.10.dist-info").mkdir()
    (lib / "rcdemo-1.10.dist-info/METADATA").write_text("Name: rcdemo\nVersion: 1.10\n")
    os.utime(lib / "rcdemo-1.2.dist-info", ns=(1, 1))
    deps.drop_replaced(lib)
    assert deps.library_versions("python", lib) == {"rcdemo": "1.10"}


def test_an_installer_that_cant_work_fails_the_job(install):
    for output, body, text in [
        ((1, "error: externally-managed-environment\n"), {"python": ["six"], "scope": "global"}, "PEP 668"),
        ((1, "/fake/python3: No module named pip\n"), {"python": ["six"]}, "no pip"),
        ((1, "WARNING: Retrying: NewConnectionError('nodename nor servname provided')\nERROR: No matching distribution"), {"python": ["six"]}, "can't be reached"),
        ((2, "error: Request failed after 3 retries\n  Caused by: error sending request for url (https://pypi.org/simple/six/)\n"), {"python": ["six"]}, "can't be reached"),  # uv
        ((2, "error: Failed to fetch: `https://pypi.org/simple/six/`\n  Caused by: dns error: failed to lookup address information\n"), {"python": ["six"]}, "can't be reached"),  # uv
        ((3, "\nRC-LIB\t/x\nRC-NOINDEX\n"), {"r": ["car"]}, "package index"),
        ((1, "Segmentation fault"), {"r": ["car"]}, "status 1"),
    ]:
        i = Installer(cran=["car"], pypi=["six"])
        i.fail = output
        job = install(i, **body)
        assert job["status"] == "failed" and text in job["error"]
        assert job["result"]["unavailable"] == []  # nothing follows about the packages


def test_a_python_without_pip_borrows_reprocrowds(install, pkg_a):
    """A Linux distribution's Python has no pip of its own: ReproCrowd's own Python's pip installs for it (pip --python)."""
    i = Installer(pypi=["six"])
    i.no_pip = {"/fake/python3"}
    job = install(i, python=["six"])
    assert job["status"] == "succeeded" and job["result"]["installed"]["python"] == {"six": "3.0"}, job
    argv = next(argv for argv, _ in i.calls if "install" in argv)
    assert argv[:6] == [sys.executable, "-m", "pip", "--python", "/fake/python3.real", "install"]
    assert argv[argv.index("--target") + 1] == str(pkg_a.root.resolve() / ".reprocrowd/libs/python")


def test_without_any_pip_uv_installs_into_the_isolated_library(install, pkg_a, monkeypatch):
    def pipless():
        i = Installer(pypi=["six"])
        i.no_pip = {"/fake/python3", sys.executable}
        return i
    monkeypatch.setattr(deps.shutil, "which", lambda name: "/fake/uv" if name == "uv" else None)
    i = pipless()
    job = install(i, python=["six"])
    assert job["status"] == "succeeded", job
    argv = next(argv for argv, _ in i.calls if "install" in argv)
    assert argv[:5] == ["/fake/uv", "pip", "install", "--python", "/fake/python3.real"] and "--target" in argv
    assert "--no-input" not in argv  # pip's options, which uv doesn't know
    job = install(pipless(), python=["six"], scope="global")  # uv has no --user
    assert job["status"] == "failed" and "use the isolated scope" in job["error"]
    monkeypatch.setattr(deps.shutil, "which", lambda name: None)
    job = install(pipless(), python=["six"])
    assert job["status"] == "failed" and "has none to lend" in job["error"]
    job = install(pipless(), python=["six"], scope="global")
    assert job["status"] == "failed" and "isolated scope" not in job["error"]  # without uv it wouldn't help


def test_from_discovery(client, install, pkg_a, tmp_path, monkeypatch):
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(carEx)\nlibrary(car)\n", "b.py": "import sklearn\nimport os\n"})
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe())
    i = Installer(cran=["car", "extra"], pypi=["scikit-learn"])
    job = install(i, r=["extra"], from_discovery=True)
    assert job["request"]["r"] == ["extra", "car", "carEx"] and job["request"]["python"] == ["scikit-learn"]  # import name → distribution
    assert job["result"]["installed"] == {"r": {"extra": "2.0", "car": "2.0"}, "python": {"scikit-learn": "3.0"}}
    assert [u["package"] for u in job["result"]["unavailable"]] == ["carEx"]


def test_explicit_r_sources_take_precedence_over_discovery(client, install, pkg_a, tmp_path, monkeypatch):
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(carEx)\nlibrary(car)\nlibrary(ghpkg)\nlibrary(other)\n"})
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe())
    installer = Installer(cran=["car", "carEx", "owner/ghpkg", "other"])
    job = install(installer, r=["car@3.1-2"], r_forge=["carEx"], r_github=[f"owner/ghpkg@{SHA}"], allow_github=True, from_discovery=True)
    assert job["status"] == "succeeded"
    assert job["request"]["r_forge"] == ["carEx"]
    assert job["result"]["installed"]["r"] == {"car": "3.1-2", "carEx": "0.1.0", "ghpkg": "0.1.0", "other": "2.0"}
    assert not job["result"]["unavailable"]
    cran_args = next(args for args, _ in installer.calls if args[3] == deps._R_INSTALL)
    assert cran_args[6:] == ["car,carEx,ghpkg", "other"]


def test_failed_github_download_defers_discovered_r_packages(client, install, pkg_a, tmp_path, monkeypatch):
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(ghpkg)\n", "b.py": "import pandas\n"})
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe())
    installer = Installer(cran=["ghpkg", "other"], pypi=["pandas"])
    spec = f"owner/renamed-repository@{SHA}"
    job = install(installer, r=["other"], r_github=[spec], allow_github=True, from_discovery=True)
    assert job["status"] == "succeeded"
    assert job["result"]["installed"] == {"r": {"other": "2.0"}, "python": {"pandas": "3.0"}}
    reasons = {item["package"]: item["reason"] for item in job["result"]["unavailable"]}
    assert "download failed" in reasons[spec]
    assert "GitHub package name" in reasons["ghpkg"]


def test_names_from_author_code_are_checked_too(client, install, pkg_a, monkeypatch):
    report_ = discovery.discover(pkg_a, FakeProbe()).model_copy(update={"missing_libraries": {"r": ["--bad", "car"], "python": []}})
    monkeypatch.setattr(discovery, "discover", lambda pkg: report_)
    i = Installer(cran=["car"])
    res = install(i, from_discovery=True)["result"]
    assert res["installed"]["r"] == {"car": "2.0"} and [(u["package"], u["reason"]) for u in res["unavailable"]] == [("--bad", "not a valid package name")]
    assert not any("--bad" in argv for argv, _ in i.calls)


def test_already_installed_global_packages_name_their_library(install, pkg_a):
    """#130: nothing to install still says where the R packages are."""
    res = install(Installer(have=["lme4"]), r=["lme4"], scope="global")["result"]
    assert (res["r_lib_path"], res["already_installed"]["r"], res["installed"]["r"]) == ("/site/R", ["lme4"], {})


def test_discovery_without_a_runtime_lists_its_packages_as_unavailable(client, install, pkg_a, tmp_path, monkeypatch):
    """#130: without R nothing can tell which R packages are missing; say so, and still install the Python ones."""
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(car)\n", "b.py": "import sklearn\nimport scikit_learn\n"})
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe(missing=("Rscript",)))
    i = Installer(cran=["car"], pypi=["scikit-learn"])
    job = install(i, from_discovery=True)
    assert job["status"] == "succeeded" and job["result"]["installed"] == {"r": {}, "python": {"scikit-learn": "3.0"}}
    assert [(u["language"], u["package"]) for u in job["result"]["unavailable"]] == [("r", "car")]
    assert "Rscript isn't installed" in job["result"]["unavailable"][0]["reason"]
    assert not any("--vanilla" in argv for argv, _ in i.calls)
    monkeypatch.setattr(discovery, "LocalProbe", lambda libs=None: FakeProbe(missing=("python3",)))
    i = Installer(cran=["car"])
    job = install(i, from_discovery=True)  # the installable name, as for a missing package, once for two imports
    assert [(u["language"], u["package"]) for u in job["result"]["unavailable"]] == [("python", "scikit-learn")]
    assert "python3 isn't installed" in job["result"]["unavailable"][0]["reason"]
    assert job["result"]["installed"] == {"r": {"car": "2.0"}, "python": {}}
    assert not any("pip" in " ".join(argv) for argv, _ in i.calls)


def test_nothing_missing(client, install, pkg_a):
    job = install(Installer(), from_discovery=True)
    assert job["status"] == "succeeded" and job["result"]["unavailable"] == [] and not pkg_a.path(".reprocrowd").exists()


def test_cancelling_an_install(client, pkg_a, monkeypatch):
    monkeypatch.setattr("reprocrowd.run.find_program", lambda name: [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(60)"])
    url = f"/v1/packages/{pkg_a.id}/jobs"
    jid = client.post(url, json={"type": "install_deps", "r": ["car"]}).json()["id"]
    import time
    end = time.monotonic() + 10
    while "started" not in pkg_a.path(f"jobs/{jid}/stdout.log").read_text() and time.monotonic() < end:
        time.sleep(0.05)
    problem(client.post(url, json={"type": "run"}), 409, "job_running")
    assert client.delete(f"{url}/{jid}").status_code == 202
    assert wait(client, pkg_a.id, jid)["status"] == "cancelled"


def test_a_linked_library_folder_is_refused(client, pkg_a, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    pkg_a.path(".reprocrowd").symlink_to(tmp_path / "elsewhere")
    assert deps.isolated_libs(pkg_a) == {}
    if find_program("Rscript"):
        problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps", "r": ["car"], "scope": "isolated"}), 409, "library_unusable")
    assert list((tmp_path / "elsewhere").iterdir()) == []


# ---------- isolated libraries ----------


def python_library(pkg, name="rcdemo", version="1.2"):
    lib = deps.make_isolated_lib(pkg, "python")
    (lib / name).mkdir(parents=True)
    (lib / name / "__init__.py").write_text(f"VALUE = 42\nVERSION = {version!r}\n")
    (lib / f"{name}-{version}.dist-info").mkdir()
    (lib / f"{name}-{version}.dist-info/METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nbody\n")
    (lib / f"{name}-{version}.dist-info/top_level.txt").write_text(name + "\n")
    return lib


def r_library(pkg, tmp_path, name="rcdemo", version="1.2", github=None):
    """A real R package, built and installed offline; github: owner/repo@sha it says it came from."""
    require_r()
    src = tmp_path / "rsrc" / name
    (src / "R").mkdir(parents=True)
    (src / "DESCRIPTION").write_text(f"Package: {name}\nVersion: {version}\nTitle: T\nDescription: D.\nAuthor: A\nMaintainer: A <a@example.org>\nLicense: MIT\n"
                                     + (f"RemoteType: github\nRemoteUsername: {github.split('/')[0]}\nRemoteRepo: {github.split('/')[1].split('@')[0]}\n"
                                        f"RemoteSha: {github.split('@')[1]}\n" if github else ""))
    (src / "NAMESPACE").write_text("export(answer)\n")
    (src / "R/a.R").write_text("answer <- function() 42\n")
    lib = deps.make_isolated_lib(pkg, "r")
    r = subprocess.run([find_program("Rscript")[0], "--vanilla", "-e", f'install.packages("{src.as_posix()}", lib = "{lib.as_posix()}", repos = NULL, type = "source")'],
                       capture_output=True, text=True, timeout=110, cwd=tmp_path)
    assert (lib / name / "DESCRIPTION").is_file(), r.stdout + r.stderr
    return lib


def test_libraries_are_bookkeeping(confined, pkg_a, tmp_path):
    lib = python_library(pkg_a)
    (lib / "sitecustomize.py").write_text("raise SystemExit(1)\n")
    (lib / "data.csv").write_text("x\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "import rcdemo\n" + writes(res__csv="n\n42\n")}, mappings=[cell()])
    assert files.sync(pkg_a) == {"added": [], "updated": [], "removed": []}
    assert not any(".reprocrowd" in f["path"] for f in confined.get(url + "/files").json())
    assert confined.get(f"{url}/files/.reprocrowd/libs/python/data.csv").status_code == 404
    v = confined.get(url + "/validation").json()
    assert v["valid"] and not any(".reprocrowd" in w["message"] for w in v["warnings"])
    assert not any(".reprocrowd" in (f.file or "") for f in lint.check_package(pkg_a).findings) and "rcdemo" not in lint._local_py_modules(pkg_a.root, [])
    assert ".reprocrowd" in SKIP

    pkg_a.path(".gitignore").write_text("jobs/\n")  # as an older version of the app wrote it
    assert run_job(confined, pkg_a, url, runs=2)["status"] == "succeeded"
    tracked = gitrepo._git(pkg_a, "ls-files").stdout.splitlines()
    assert "original_code.json" in tracked and not any(f.startswith(".reprocrowd") for f in tracked)
    report(confined, url)
    r = confined.put(url + "/archive")
    assert r.status_code == 201, r.text
    z = zipfile.ZipFile(pkg_a.path(r.json()["path"]))
    assert not any(".reprocrowd" in n for n in z.namelist()) and ".reprocrowd" not in z.read("datapackage.json").decode()
    assert verdict_of(confined, url)["package_status"] == "reproduced_original"


def test_new_packages_ignore_the_folder(client, pkg_a):
    if not gitrepo.available():
        pytest.skip("no git")
    gitrepo.ensure(pkg_a)
    assert ".reprocrowd/" in pkg_a.path(".gitignore").read_text().splitlines()
    (pkg_a.root / ".git/info/exclude").write_text("mine\n")
    for _ in range(2):
        gitrepo.ensure(pkg_a)
    assert (pkg_a.root / ".git/info/exclude").read_text().splitlines() == ["mine", "/.reprocrowd/", "/llm-calls/"]


def test_discovery_recognises_isolated_python_packages(client, pkg_a, tmp_path):
    if not find_program("python3"):
        pytest.skip("no Python")
    add_inputs(client, pkg_a, tmp_path, {"a.py": "import rcdemo\nimport rcnone\n"})
    assert discovery.discover(pkg_a).missing_libraries["python"] == ["rcdemo", "rcnone"]
    python_library(pkg_a)
    d = client.post(f"/v1/packages/{pkg_a.id}/original-code:discover").json()
    assert d["installed_libraries"]["python"] == ["rcdemo"] and d["missing_libraries"]["python"] == ["rcnone"]


def test_discovery_recognises_isolated_r_packages(client, pkg_a, tmp_path):
    add_inputs(client, pkg_a, tmp_path, {"a.R": "library(rcdemo)\nlibrary(rcnone)\nlibrary(stats)\n"})
    r_library(pkg_a, tmp_path)
    d = discovery.discover(pkg_a)
    assert d.installed_libraries["r"] == ["rcdemo"] and d.missing_libraries["r"] == ["rcnone"]


@pytest.mark.parametrize("in_home", [False, True])
def test_python_library_is_read_only_in_the_sandbox(client, pkg_a, tmp_path, monkeypatch, in_home):
    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    if in_home:
        monkeypatch.setenv("HOME", str(tmp_path))
        assert pkg_a.root.resolve().is_relative_to(type(tmp_path).home().resolve())
    lib = python_library(pkg_a)
    secret = pkg_a.path(".reprocrowd/secret.txt")
    secret.write_text("x")
    code = f"""
import os, rcdemo
from pathlib import Path
assert rcdemo.__file__.startswith({str(lib)!r})
def refused(f):
    try:
        f()
    except OSError:
        return True
assert refused(lambda: Path({str(lib / 'new.py')!r}).write_text('x'))
assert refused(lambda: Path({str(lib / 'rcdemo/__init__.py')!r}).write_text('x'))
assert refused(lambda: Path({str(secret)!r}).read_text())
assert refused(lambda: Path({str(pkg_a.path('datapackage.json').resolve())!r}).read_text())
assert refused(lambda: Path({str(pkg_a.path('inputs/proj/a.py').resolve())!r}).read_text())
def root_hidden():
    try:
        entries = set(os.listdir({str(pkg_a.root.resolve())!r}))
    except OSError:
        return True
    if not (entries <= {{'.reprocrowd'}}):
        return False
    return '.reprocrowd' not in entries or set(os.listdir({str(pkg_a.path('.reprocrowd').resolve())!r})) <= {{'libs'}}
assert root_hidden()
Path('res.csv').write_text(f'n\\n{{rcdemo.VALUE}}\\n')
"""
    url, _ = configure(client, pkg_a, tmp_path, {"a.py": code}, mappings=[cell()])
    job = run_job(client, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", pkg_a.path(job["stdout"]).read_text()
    env = job["result"]["environment_snapshot"]
    assert (env["dependency_install_scope"], env["isolated_libraries"], env["installed_libraries"]["python"]) == ("isolated", {"python": {"rcdemo": "1.2"}}, {"rcdemo": "1.2"})
    assert str(pkg_a.root) not in json.dumps(env)
    assert verdict_of(client, url)["package_status"] == "reproduced_original"
    assert not (lib / "new.py").exists() and not (lib / "rcdemo/__pycache__").exists()
    report(client, url)
    assert read(pkg_a, "evidence/execution.json")["environment_snapshot"]["isolated_libraries"] == {"python": {"rcdemo": "1.2"}}
    assert "installed for this package only" in pkg_a.path("report.html").read_text()


def test_r_library_is_read_only_in_the_sandbox(client, pkg_a, tmp_path):
    if not sandbox.probe_sandbox().available:
        pytest.skip("no OS sandbox on this machine")
    lib = r_library(pkg_a, tmp_path, github=f"o/rcdemo@{SHA}")
    code = f"""
library(rcdemo)
stopifnot(startsWith(normalizePath(find.package("rcdemo")), {json.dumps(str(lib))}))
stopifnot(file.access({json.dumps(str(lib))}, 2) != 0 || !suppressWarnings(file.create({json.dumps(str(lib / 'new'))})))
stopifnot(inherits(try(readLines({json.dumps(str(pkg_a.path('datapackage.json').resolve()))}), silent = TRUE), "try-error"))
write.csv(data.frame(n = answer()), "res.csv", row.names = FALSE)
"""
    url, _ = configure(client, pkg_a, tmp_path, {"a.R": code}, entrypoints=[entry(path="inputs/proj/a.R")], mappings=[cell()])
    job = run_job(client, pkg_a, url, runs=2)
    assert job["status"] == "succeeded", pkg_a.path(job["stdout"]).read_text()
    env = job["result"]["environment_snapshot"]
    assert env["isolated_libraries"] == {"r": {"rcdemo": "1.2"}} and env["installed_libraries"]["r"] == {"rcdemo": "1.2"}
    assert env["r_github_packages"] == {"rcdemo": f"o/rcdemo@{SHA}"}  # the commit, not only the version
    assert not (lib / "new").exists()


def test_the_isolated_library_comes_before_others(confined, pkg_a, tmp_path, monkeypatch):
    """Also for the processes a script starts."""
    other = tmp_path / "other"
    (other / "rcdemo").mkdir(parents=True)
    (other / "rcdemo/__init__.py").write_text("VALUE = 1\nVERSION = '0.1'\n")
    monkeypatch.setenv("PYTHONPATH", str(other))
    python_library(pkg_a)
    code = ("import rcdemo, subprocess, sys\nassert rcdemo.VALUE == 42\n"
            "assert subprocess.run([sys.executable, '-c', 'import rcdemo; print(rcdemo.VALUE)'], capture_output=True, text=True).stdout.strip() == '42'\n") + writes(res__csv="n\n42\n")
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": code}, mappings=[cell()])
    job = run_job(confined, pkg_a, url)
    assert job["status"] == "succeeded", pkg_a.path(job["stdout"]).read_text()


def test_a_link_never_grants_reads(confined, pkg_a, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (pkg_a.root / ".reprocrowd/libs").mkdir(parents=True)
    pkg_a.path(".reprocrowd/libs/python").symlink_to(elsewhere)
    assert deps.isolated_lib(pkg_a, "python") is None
    url, _ = configure(confined, pkg_a, tmp_path, {"a.py": "import sys\nassert not any('elsewhere' in p for p in sys.path)\n" + writes(res__csv="n\n42\n")}, mappings=[cell()])
    job = run_job(confined, pkg_a, url)
    assert job["status"] == "succeeded" and job["result"]["environment_snapshot"]["isolated_libraries"] == {}


# ---------- rc ----------


def test_cli(client, pkg_a, monkeypatch):
    from typer.testing import CliRunner

    from reprocrowd import cli

    sent = []
    monkeypatch.setattr(cli, "call", lambda method, path, body=None, **kw: sent.append((method, path, body)) or {"id": "job-x"})
    runner = CliRunner()
    r = runner.invoke(cli.app, ["install-deps", "p", "--r", "car@3.1-2, dplyr", "--r-forge", "carEx", "--python", "pandas", "--from-discovery", "--scope", "global", "--detach"])
    assert r.exit_code == 0, r.output
    assert sent == [("POST", "/packages/p/jobs", {"type": "install_deps", "r": ["car@3.1-2", "dplyr"], "r_forge": ["carEx"], "python": ["pandas"], "from_discovery": True, "scope": "global"})]
    sent.clear()
    r = runner.invoke(cli.app, ["original-code", "assist", "p", "--allow-install", "--instructions", "hurry", "--model", "m", "--detach"])
    assert r.exit_code == 0 and sent[0][2] == {"type": "original_code_assist", "profile": None, "model": "m", "allow_install": True, "instructions": "hurry"}
    sent.clear()
    r = runner.invoke(cli.app, ["original-code", "approve-port", "p", "E01", "--by", "LW", "--port-sha256", "a", "--source-sha256", "b"])
    assert r.exit_code == 0 and sent == [("POST", "/packages/p/original-code/ports/E01:approve", {"attested_by": "LW", "expected_port_sha256": "a", "expected_source_sha256": "b"})]
    monkeypatch.setattr(cli, "follow", lambda pkg, jid: {"id": jid, "status": "succeeded", "result": {
        "type": "install_deps", "scope": "isolated", "installed": {"r": {"car": "1"}, "python": {}}, "already_installed": {"r": [], "python": ["pandas"]},
        "unavailable": [{"language": "r", "package": "carEx", "reason": "no such package"}]}})
    r = runner.invoke(cli.app, ["install-deps", "p", "--r", "car"])
    assert r.exit_code == 0 and "car 1" in r.output and "carEx: no such package" in r.output


SHA = "0123456789abcdef0123456789abcdef01234567"


def test_bad_github_specs_and_gating(client, pkg_a):
    for bad in ["", "bwrappers", "owner/pkg", "owner/pkg@main", f"owner/pkg@{SHA[:12]}", f"https://github.com/a/b@{SHA}",
                                     f"a/b;rm@{SHA}", f"a/..@{SHA}", f"a/b@../{SHA}", f"a/b/c@{SHA}", f"owner/pkg@{SHA.upper()}"]:
        with pytest.raises(ValueError):
            deps.check_github_specs([bad])
        problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps", "r_github": [bad], "allow_github": True}), 422, "request_invalid")


def test_github_specs_are_pinned_and_gated(client, pkg_a):
    assert deps.check_github_specs([f"owner/pkg@{SHA}", f"Owner/Pkg@{SHA}"]) == [f"owner/pkg@{SHA}"]
    with pytest.raises(ValueError, match="two commits"):
        deps.check_github_specs([f"owner/pkg@{SHA}", f"owner/pkg@{'f' * 40}"])
    # a valid spec without allow_github=true is refused
    problem(client.post(f"/v1/packages/{pkg_a.id}/jobs", json={"type": "install_deps", "r_github": [f"owner/pkg@{SHA}"]}), 422, "request_invalid")


def test_github_r_install_when_opted_in(install, pkg_a):
    i = Installer(have=["old"], cran=["owner/bwrappers"], broken=["owner/old"])
    specs = [f"owner/bwrappers@{SHA}", f"owner/missing@{SHA}", f"owner/old@{SHA}", f"owner/cutoff@{SHA}"]
    job = install(i, r_github=specs, allow_github=True)
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["installed"]["r"] == {"bwrappers": "0.1.0"} and res["r_github"] == {"bwrappers": f"owner/bwrappers@{SHA}"}
    reasons = {u["package"]: u["reason"] for u in res["unavailable"]}
    assert list(reasons) == specs[1:]
    assert "download" in reasons[specs[1]]
    assert "status 1" in reasons[specs[2]]  # a failure wins over an older version still in the library
    assert "before this package" in reasons[specs[3]]
    assert job["request"]["r_github"] == specs and job["request"]["allow_github"] is True


def _r_package(root, repo, description, namespace='exportPattern(".")\n'):
    import tarfile

    top = root / repo / f"o-{repo}-abc"
    (top / "R").mkdir(parents=True)
    (top / "DESCRIPTION").write_text("Title: t\nDescription: d.\nLicense: MIT\nAuthor: a\nMaintainer: a <a@b.c>\n" + description)
    (top / "NAMESPACE").write_text(namespace)
    (top / "R" / "f.R").write_text("f <- function() 1\n")
    with tarfile.open(root / f"{repo}.tar.gz", "w:gz") as t:
        t.add(top, arcname=top.name)


def test_archive_and_r_forge_install_with_r(tmp_path, monkeypatch):
    rscript = find_program("Rscript")
    if rscript is None:
        pytest.skip("R is not installed")
    archives, cran, forge, lib = (tmp_path / folder for folder in ("archives", "cran", "forge", "lib"))
    lib.mkdir()
    parent = "Package: rcparent\nVersion: 3.1-2\n"
    child = "Package: rcchild\nVersion: 1.0\nImports: rcparent (>= 3.1-2)\n"
    newer = "Package: rcparent\nVersion: 4.0\n"
    incompatible = "Package: rcincompatible\nVersion: 1.0\nImports: rcparent (>= 4.0)\n"
    for file, description, dest in [
        ("parent", parent, cran / "src/contrib/Archive/rcparent/rcparent_3.1-2.tar.gz"),
        ("wrong", newer, cran / "src/contrib/Archive/rcwrong/rcwrong_2.0.tar.gz"),
        ("child", child, forge / "src/contrib/rcchild_1.0.tar.gz"),
        ("newer", newer, cran / "src/contrib/rcparent_4.0.tar.gz"),
        ("incompatible", incompatible, cran / "src/contrib/rcincompatible_1.0.tar.gz"),
    ]:
        namespace = 'importFrom(rcparent, f)\n' if file in ("child", "incompatible") else 'exportPattern(".")\n'
        _r_package(archives, file, description, namespace)
        dest.parent.mkdir(parents=True, exist_ok=True)
        (archives / f"{file}.tar.gz").replace(dest)
    (forge / "src/contrib/PACKAGES").write_text(child)
    (cran / "src/contrib/PACKAGES").write_text(newer + "\n" + incompatible)
    monkeypatch.setattr(deps, "R_REPOSITORY", cran.as_uri())
    monkeypatch.setattr(deps, "R_FORGE", forge.as_uri())
    env = os.environ | {"R_LIBS": str(lib)}
    logs = []

    def run(argv, env):
        argv = [*argv[:3], 'options(pkgType = "source")\n' + argv[3], *argv[4:]]
        result = subprocess.run(argv, env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        logs.append(result.stdout)
        return result.returncode, result.stdout

    report = deps.Report("isolated")
    reserved, unidentified_github = deps.install_r_sources(
        rscript, ["forge:rcchild", "archive:rcparent@3.1-2", "archive:rcwrong@2.0", "forge:rcmissing"], lib, env, run, report, [],
    )
    assert not unidentified_github
    deps.install_r(rscript, ["rcincompatible"], lib, env, run, report, reserved)
    assert report.installed["r"] == {"rcparent": "3.1-2", "rcchild": "1.0"}, "\n".join(logs)
    reasons = {item.package: item.reason for item in report.unavailable}
    assert "does not contain rcwrong version 2.0" in reasons["rcwrong@2.0"]
    assert "no package of this name on R-Forge" in reasons["rcmissing"]
    assert "installation failed" in reasons["rcincompatible"]
    assert deps.library_versions("r", lib) == report.installed["r"]  # the CRAN dependency could not replace the pin
    subprocess.run([*rscript, "--vanilla", "-e", 'library(rcchild); stopifnot(packageVersion("rcparent") == "3.1-2")'],
                   env=env, check=True, timeout=60)


def test_github_installer_with_r(tmp_path):
    """The real R installer, offline: GitHub downloads come from local archives. Each spec gets an outcome; a package counts
    as installed only after R CMD INSTALL succeeded with the declared version; requested packages install in dependency order."""
    rscript = find_program("Rscript")
    if rscript is None:
        pytest.skip("R is not installed")
    archives, lib = tmp_path / "archives", tmp_path / "lib"
    lib.mkdir()
    for repo, desc, ns in [
        ("dupa", "Package: dup\nVersion: 2.0\n", None), ("dupb", "Package: dup\nVersion: 1.0\n", None),
        ("toonew", "Package: toonew\nVersion: 1.0\nImports: parent (>= 9.0)\n", None),
        ("badmin", "Package: badmin\nVersion: 1.0\nImports: parent (>= not.a.version)\n", None),
        ("broken", "Package: broken\nVersion: 1.0\n", "this is not R ((\n"),
        ("child", "Package: child\nVersion: 1.0\nImports: parent (>= 0.5)\nRemotes: o/parent\n", 'importFrom(parent, f)\n'),
        ("parent", "Package: parent\nVersion: 0.5\n", None), ("alsocran", "Package: lonely\nVersion: 1.0\n", None)]:
        _r_package(archives, repo, desc, *([ns] if ns else []))
    mock = f'''ns <- asNamespace("utils"); unlockBinding("download.file", ns)
assign("download.file", function(url, destfile, ...) {{
  repo <- sub("/tarball/.*", "", sub(".*/repos/o/", "", url))
  file.copy(file.path("{archives.as_posix()}", paste0(repo, ".tar.gz")), destfile, overwrite = TRUE); 0L }}, envir = ns)
'''
    specs = [f"github:o/{r}@{SHA}" for r in ("dupa", "dupb", "toonew", "badmin", "broken", "child", "parent", "alsocran")]
    out = subprocess.run([*rscript, "--vanilla", "-e", mock + deps._R_INSTALL_SOURCES, deps.R_REPOSITORY, str(lib), deps.R_FORGE, "lonely", *specs],
                         capture_output=True, text=True, timeout=600).stdout
    ok = {x[0]: x[1:] for x in deps._lines(out, "RC-SOURCE-OK")}
    failed = {x[0]: x[1] for x in deps._lines(out, "RC-SOURCE-FAIL")}
    assert ok == {specs[5]: ["child", "1.0"], specs[6]: ["parent", "0.5"]}, out
    assert set(failed) == {*specs[:5], specs[7]}, out
    assert "also requested from CRAN" in failed[specs[7]]
    assert "also the R package dup" in failed[specs[0]] and "also the R package dup" in failed[specs[1]]
    assert "needs parent (>= 9.0)" in failed[specs[2]] and "invalid version" in failed[specs[3]] and "R CMD INSTALL ended" in failed[specs[4]]
    assert out.index(f"RC-SOURCE-OK\t{specs[6]}") < out.index(f"RC-SOURCE-OK\t{specs[5]}")
    assert sorted(p.name for p in lib.iterdir() if not p.name.startswith("00")) == ["child", "parent"]
    # the commit is stamped where remotes puts it, so runs can record it
    assert deps.library_github_sources(lib) == {"child": f"o/child@{SHA}", "parent": f"o/parent@{SHA}"}
    assert deps.github_source("RemoteType: github\nRemoteUsername: o\nRemoteRepo: r\nRemoteSha: main\n") is None  # not a commit
    meta = subprocess.run([*rscript, "--vanilla", "-e", f'd <- packageDescription("child", lib.loc = "{lib.as_posix()}"); cat(d$RemoteType, d$RemoteSha)'],
                          capture_output=True, text=True, timeout=60).stdout
    assert meta == f"github {SHA}"
    assert "Remotes: o/parent" in (lib / "child" / "DESCRIPTION").read_text()  # the package's own field stays


def test_r_install_passes_ncpus_and_runs_r_and_python_concurrently(install, pkg_a):
    import threading

    assert "Ncpus = max(1L, parallel::detectCores(logical = FALSE), na.rm = TRUE)" in deps._R_SETUP
    assert 'Ncpus = getOption("Ncpus", 1L)' in deps._R_INSTALL
    assert 'Ncpus = getOption("Ncpus", 1L)' in deps._R_INSTALL_SOURCES

    barrier = threading.Barrier(2, timeout=5)
    seen: set[str] = set()
    seen_lock = threading.Lock()
    base = Installer(cran=["car"], pypi=["pandas"])

    def concurrent_installer(ctx, argv, cwd, env):
        # First install step for each language synchronizes on a barrier to prove true overlap.
        lang = ("r" if "-e" in argv and argv[3] == deps._R_INSTALL else
                "python" if "install" in argv and "pip" in argv[:argv.index("install")] else None)
        if lang:
            wait_now = False
            with seen_lock:
                if lang not in seen:
                    seen.add(lang)
                    wait_now = True
            if wait_now:
                barrier.wait()
        return base(ctx, argv, cwd, env)

    job = install(concurrent_installer, r=["car", "missingR"], python=["pandas", "missingPy"])
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["installed"] == {"r": {"car": "2.0"}, "python": {"pandas": "3.0"}}
    assert [(u["language"], u["package"]) for u in res["unavailable"]] == [("r", "missingR"), ("python", "missingPy")]
