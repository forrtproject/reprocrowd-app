"""The backend used as a Python library, without the service."""
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import reprocrowd
from reprocrowd import ApiError, JobHandle, PackageHandle, Settings, Workspace, automation, library
from reprocrowd.config import AgentProfile, LlmProfile

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
MODEL = ["--model", "{model}", "--effort", "{effort}"]


def settings(folder: Path, model: str = "fake-1") -> Settings:
    """A configuration with the offline stand-ins for a model and a coding agent."""
    return Settings(
        registry=folder / "registry.json", llm_default_profile="fake", agent_default_profile="fake",
        llm_profiles={"fake": LlmProfile(argv=[sys.executable, str(HERE / "fake_llm.py"), "scenario", *MODEL], model=model, effort="low", timeout_s=30)},
        agent_profiles={"fake": AgentProfile(argv=[sys.executable, str(HERE / "fake_agent.py"), "python-ok", *MODEL, "--tools", "{tools}"],
                                             model="fake-agent-1", effort="low", timeout_s=30)})


@pytest.fixture(autouse=True)
def _no_user_file(tmp_path, monkeypatch):
    """Reading the user's configuration would be a mistake in every test here: each gives its own."""
    cfg = tmp_path / "broken.toml"
    cfg.write_text("not toml")
    monkeypatch.setenv("REPROCROWD_CONFIG", str(cfg))
    reprocrowd.config.file_settings.cache_clear()
    automation.start_accepting()  # a service stopped by an earlier test in this process accepts no more workflows
    yield
    reprocrowd.config.file_settings.cache_clear()


@pytest.fixture
def ws(tmp_path):
    return Workspace(settings(tmp_path))


def ready(ws: Workspace, path: Path) -> PackageHandle:
    """A package with a parsed paper and its data."""
    pkg = ws.create_package(path)
    fulltext = pkg.add_fulltext(FIXTURES / "scenario.jats.xml")
    pkg.parse_fulltext(fulltext.name)
    pkg.add_input(FIXTURES / "data.csv")
    return pkg


def test_a_reproduction_from_paper_to_report(ws, tmp_path):
    pkg = ready(ws, tmp_path / "pkg")
    extraction, = pkg.extractions()
    assert pkg.document(extraction.name).sections
    assert pkg.extract_targets(extraction.name).entries and pkg.extract_actions(extraction.name).entries
    assert [t.id for t in pkg.targets()] and [a.id for a in pkg.actions()]
    script = pkg.write_script("python")
    assert pkg.path / "analysis.py" in script and all(f.is_file() for f in script)

    coding = pkg.generate_code()
    assert isinstance(coding, JobHandle) and coding.wait(60).status == "succeeded"
    running = pkg.run(runs=2)  # at once: the job before it has let go of the package
    events = list(running.events())
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert [e.text for e in events].count("Computed group means and their difference from inputs/data.csv.") == 2  # once per run
    record = running.wait(60)
    assert record.status == "succeeded" and record.result.determinism.status == "identical", running.output()
    assert [j.id for j in pkg.jobs()] == [coding.id, running.id] and pkg.job(running.id).record() == record

    compared = pkg.compare()
    assert compared.summary["match"] == 3 and compared.settings.partial_units == 5
    assert pkg.compare(partial_units=2).settings.partial_units == 2
    pkg.compare()
    assert pkg.evidence().results_match_run
    assert pkg.write_report() == pkg.path / "report.html" and "fake-agent-1" in (pkg.path / "report.html").read_text(encoding="utf-8")
    assert pkg.activity().compared.matched == 3 and pkg.validate().valid


def test_the_automated_workflow(ws, tmp_path):
    pkg = ready(ws, tmp_path / "pkg")
    assert pkg.automation() is None and pkg.wait_for_automation() is None
    assert pkg.automate().status == "running"
    state = pkg.wait_for_automation(60)
    assert (state.status, state.problem.code) == ("paused", "execution_consent_required")
    pkg.automate("resume", allow_execution=True)
    assert pkg.wait_for_automation(60).outcome.matched == 3


def test_two_configurations_side_by_side(tmp_path):
    """As in a benchmark: the same paper with two models, in one process."""
    packages = [ready(Workspace(settings(tmp_path / m, model=m)), tmp_path / f"pkg-{m}") for m in ("model-a", "model-b")]
    for pkg in packages:
        pkg.automate()
    for pkg, model in zip(packages, ("model-a", "model-b")):
        assert pkg.wait_for_automation(60).problem.code == "execution_consent_required"
        calls = [json.loads(p.read_text(encoding="utf-8")) for p in (pkg.path / "llm-calls").glob("*/call.json")]
        assert calls and {c["model"] for c in calls} == {model}
        assert [p.id for p in pkg.workspace.packages()] == [pkg.id]


def test_packages_are_found_by_id_and_by_folder(ws, tmp_path):
    pkg = ws.create_package(tmp_path / "pkg", "10.1371/journal.pbio.1002106", track="original_code")
    assert pkg.manifest().reprocrowd.track == "original_code" and pkg.manifest().reprocrowd.identifier.value == "10.1371/journal.pbio.1002106"
    assert ws.package("pkg").path == ws.open_package(tmp_path / "pkg").path == pkg.path
    ws.unregister("pkg")
    assert ws.packages() == [] and pkg.path.is_dir()
    assert ws.open_package(str(tmp_path / "pkg")).id == "pkg" and len(ws.packages()) == 1  # registered again
    (tmp_path / "empty").mkdir()
    for missing in (tmp_path / "empty", tmp_path / "nowhere"):
        with pytest.raises(ApiError) as e:
            ws.open_package(missing)
        assert e.value.code == "not_found" and not (missing / "datapackage.json").exists()
    with pytest.raises(ApiError) as e:
        ws.create_package(tmp_path / "new", fetch_metadata=True)
    assert e.value.code == "no_identifier" and not (tmp_path / "new").exists()


def test_a_paper_folder_has_a_package_for_each_track(ws, tmp_path):
    made = ws.create_paper(tmp_path / "paper", "10.1234/x")
    assert ws.paper(tmp_path / "paper") == made
    assert {p.id for p in ws.packages()} == {"paper-original-code", "paper-recreation"}


def test_only_allowed_folders_are_used(tmp_path):
    ws = Workspace(settings(tmp_path).model_copy(update={"allowed_roots": [tmp_path / "mine"]}))
    pkg = ws.create_package(tmp_path / "mine" / "pkg")
    for refused in (lambda: ws.create_package(tmp_path / "other"), lambda: ws.create_paper(tmp_path / "other"), lambda: ws.paper(tmp_path),
                    lambda: pkg.add_input(FIXTURES / "data.csv")):
        with pytest.raises(ApiError) as e:
            refused()
        assert e.value.code == "path_not_allowed"


def test_a_paper_json_that_links_outside_the_allowed_folders_is_not_read(tmp_path):
    cfg = settings(tmp_path)
    Workspace(cfg).create_paper(tmp_path / "elsewhere")
    (tmp_path / "mine").mkdir()
    try:
        (tmp_path / "mine" / "paper.json").symlink_to(tmp_path / "elsewhere" / "paper.json")
    except OSError:
        pytest.skip("this account can't create links")
    with pytest.raises(ApiError) as e:
        Workspace(cfg.model_copy(update={"allowed_roots": [tmp_path / "mine"]})).paper(tmp_path / "mine")
    assert e.value.code == "path_not_allowed" and str(tmp_path / "elsewhere" / "paper.json") in e.value.message


def test_invalid_values_are_api_errors(ws, tmp_path):
    pkg = ws.create_package(tmp_path / "pkg", track="original_code")
    for wrong in (lambda: pkg.set_original_code({"no_such_field": 1}), lambda: pkg.automate(no_such_option="x"), lambda: pkg.automate(mode="some"),
                  lambda: pkg.compare(partial_units=10), lambda: pkg.compare(partial_units=-1), lambda: pkg.compare(partial_units="bad"), lambda: pkg.write_report(partial_units=None)):
        with pytest.raises(ApiError) as e:
            wrong()
        assert (e.value.status, e.value.code) == (422, "request_invalid") and {"loc", "msg", "type"} == set(e.value.details["errors"][0])


def test_the_public_names_are_spelt_out():
    """For type checkers, which read ``__all__`` only as literal strings."""
    assert set(reprocrowd.__all__) == {*reprocrowd._EXPORTS, "API_VERSION", "__version__"}


def test_a_package_of_a_newer_version_is_left_alone(ws, tmp_path):
    pkg = ws.create_package(tmp_path / "pkg")
    manifest = pkg.path / "datapackage.json"
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    raw["reprocrowd"]["version"] = "99.0"
    manifest.write_text(json.dumps(raw), encoding="utf-8")
    before = manifest.read_bytes()
    assert pkg.version().access == "newer"
    for use in (pkg.manifest, pkg.targets, lambda: pkg.write_script("python"), pkg.run, pkg.automate):
        with pytest.raises(ApiError) as e:
            use()
        assert e.value.code == "package_version_newer"
    assert manifest.read_bytes() == before and not (pkg.path / "jobs").exists()


def test_every_method_checks_the_version_first():
    """Anything added later, too: only these work whatever the version, or go through a method that checks."""
    free = {"version", "validate", "wait_for_automation"}
    methods = {n for n, f in vars(PackageHandle).items() if inspect.isfunction(f) and not n.startswith("_")}
    assert {n for n in methods if not hasattr(getattr(PackageHandle, n), "__wrapped__")} == free


def test_waiting_and_cancelling(ws, tmp_path):
    cfg = settings(tmp_path)
    cfg.agent_profiles["slow"] = cfg.agent_profiles["fake"].model_copy(
        update={"argv": [sys.executable, str(HERE / "fake_agent.py"), "slow", *MODEL, "--tools", "{tools}"]})
    pkg = ready(Workspace(cfg), tmp_path / "pkg")
    pkg.extract_targets("ex-scenario-jats"), pkg.extract_actions("ex-scenario-jats")
    pkg.write_script("python")
    job = pkg.generate_code(profile="slow")
    said = next(e for e in job.events() if e.text == "I will implement the steps.")  # while the job runs
    assert next(job.events(after=said.seq)).seq == said.seq + 1
    with pytest.raises(TimeoutError):
        job.wait(0.2)
    assert job.record().status == "running"  # waiting less long doesn't stop it
    job.cancel()
    assert job.wait(30).status == "cancelled"


SCRIPT = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_library import Workspace, settings
from reprocrowd import jobs

ws = Workspace(settings(Path(sys.argv[2])))
pkg = ws.create_package(Path(sys.argv[2]) / "pkg")

def worker(ctx):
    with ctx.process([sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(60)"], stdout=ctx.stdout) as p:
        p.wait()
    return "succeeded", 0

job = jobs.start_custom(pkg._pkg, jid=jobs.new_id(pkg._pkg), type="run", argv=[], stdin="", timeout_s=60, events_format="text",
                        profile=None, request={}, worker=worker, finish=lambda job: None)
handle = pkg.job(job.id)
next(handle.events())  # the program runs
if sys.argv[3] == "error":
    raise SystemExit("the script failed")
"""


@pytest.mark.parametrize("end", ["normal", "error"])
def test_jobs_end_with_the_script_that_started_them(tmp_path, end):
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, "-c", SCRIPT, str(HERE), str(tmp_path), end], capture_output=True, text=True, timeout=50, env=os.environ.copy())
    assert r.returncode == (1 if end == "error" else 0), r.stderr
    assert time.monotonic() - t0 < 40  # it didn't wait for the program
    job, = Workspace(settings(tmp_path)).package("pkg").jobs()
    raw = json.loads((tmp_path / "pkg" / "jobs" / f"{job.id}.json").read_text(encoding="utf-8"))
    assert raw["status"] == "interrupted" and raw["finished_at"]  # written by the script itself, not by the reading above
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(job.output().split()[0]), 0)


def test_a_forked_child_doesnt_stop_its_parents_work(monkeypatch):
    from reprocrowd import lifecycle

    stopped, registered = [], []
    monkeypatch.setattr(lifecycle.atexit, "register", registered.append)
    monkeypatch.setattr(lifecycle, "_registered", None)
    monkeypatch.setattr(lifecycle, "stop_all", lambda: stopped.append(os.getpid()))
    lifecycle.stop_at_exit(), lifecycle.stop_at_exit()
    at_exit, = registered  # once per process
    with monkeypatch.context() as m:
        m.setattr(lifecycle.os, "getpid", lambda: -1)
        at_exit()
    assert stopped == []
    at_exit()
    assert len(stopped) == 1


def test_the_package_exports_what_it_names():
    assert all(getattr(reprocrowd, name) is not None for name in reprocrowd.__all__)
    assert reprocrowd.Workspace is library.Workspace and "Workspace" in dir(reprocrowd)
    with pytest.raises(AttributeError):
        reprocrowd.nothing_like_this
    # Importing the package alone loads none of it.
    loaded = subprocess.run([sys.executable, "-c", "import reprocrowd, sys; print([m for m in sys.modules if m.startswith('reprocrowd.')])"],
                            capture_output=True, text=True, timeout=30)
    assert loaded.stdout.strip() == "[]", loaded.stderr


def test_only_serving_needs_the_server_packages(tmp_path):
    """reprocrowd without its ``server`` extra: the library and rc work, and ``rc serve`` says what is missing."""
    block = """
import sys
class Missing:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("fastapi", "starlette", "uvicorn", "multipart", "python_multipart"):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
sys.meta_path.insert(0, Missing())
"""
    use = block + """
from pathlib import Path
from reprocrowd import Settings, Workspace
folder = Path(sys.argv[1])
ws = Workspace(Settings(registry=folder / "registry.json"))
print(ws.create_package(folder / "pkg").validate().valid)
"""
    r = subprocess.run([sys.executable, "-c", use, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "True", r.stderr
    rc = lambda *args: subprocess.run([sys.executable, "-c", block + "from reprocrowd.cli import main\nsys.argv = ['rc', *sys.argv[1:]]\nmain()", *args],  # noqa: E731
                                      capture_output=True, text=True, timeout=60)
    assert rc("--help").returncode == 0
    serve = rc("serve")
    assert serve.returncode == 1 and 'pip install "reprocrowd[server]"' in serve.stderr and "Traceback" not in serve.stderr
